"""Nostr push-wake: verification, subscription, and the idle poll loop."""

from __future__ import annotations

import base64
import hashlib
import json
import socket
import struct
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import ClassVar

import pytest
from pynostr.event import Event
from pynostr.key import PrivateKey

from chartremotely import relay, wake
from chartremotely.answer import Answer

AGENT = "a1"
KIND = 24101


def _sign(key: PrivateKey, *, agent_id: str = AGENT, created_at: int | None = None,
          kind: int = KIND, tags=None, content: str = "") -> dict:
    event = Event(
        kind=kind,
        content=content,
        pubkey=key.public_key.hex(),
        created_at=int(time.time() if created_at is None else created_at),
        tags=tags if tags is not None else [["d", agent_id], ["t", "chartremotely-wake"]],
    )
    event.sign(key.hex())
    return event.to_dict()


@pytest.fixture
def operator_key():
    return PrivateKey()


# -- verification -------------------------------------------------------------

def test_a_fresh_signed_wake_is_accepted(operator_key):
    event = _sign(operator_key)
    assert wake.verify_wake(event, agent_id=AGENT, operator_pubkey=operator_key.public_key.hex())


def test_the_wrong_kind_is_refused(operator_key):
    event = _sign(operator_key, kind=1)
    assert not wake.verify_wake(event, agent_id=AGENT, operator_pubkey=operator_key.public_key.hex())


def test_a_wake_from_another_key_is_refused(operator_key):
    event = _sign(operator_key)
    other = PrivateKey().public_key.hex()
    assert not wake.verify_wake(event, agent_id=AGENT, operator_pubkey=other)


def test_a_wake_for_another_agent_is_refused(operator_key):
    event = _sign(operator_key, agent_id="ffffffffffff")
    assert not wake.verify_wake(event, agent_id=AGENT, operator_pubkey=operator_key.public_key.hex())


def test_a_missing_d_tag_is_refused(operator_key):
    event = _sign(operator_key, tags=[["t", "chartremotely-wake"]])
    assert not wake.verify_wake(event, agent_id=AGENT, operator_pubkey=operator_key.public_key.hex())


def test_a_tampered_signature_is_refused(operator_key):
    event = _sign(operator_key)
    event["sig"] = "00" * 64
    assert not wake.verify_wake(event, agent_id=AGENT, operator_pubkey=operator_key.public_key.hex())


def test_a_tampered_id_is_refused(operator_key):
    event = _sign(operator_key)
    event["id"] = "11" * 32
    assert not wake.verify_wake(event, agent_id=AGENT, operator_pubkey=operator_key.public_key.hex())


def test_tampered_tags_are_refused(operator_key):
    event = _sign(operator_key)
    event["tags"] = [["d", AGENT], ["t", "other"]]
    assert not wake.verify_wake(event, agent_id=AGENT, operator_pubkey=operator_key.public_key.hex())


def test_a_stale_wake_is_refused(operator_key):
    now = time.time()
    event = _sign(operator_key, created_at=int(now - 121))
    assert not wake.verify_wake(event, agent_id=AGENT,
                                operator_pubkey=operator_key.public_key.hex(), now=now)


def test_a_future_wake_is_refused(operator_key):
    now = time.time()
    event = _sign(operator_key, created_at=int(now + 61))
    assert not wake.verify_wake(event, agent_id=AGENT,
                                operator_pubkey=operator_key.public_key.hex(), now=now)


def test_the_timestamp_bounds_are_inclusive(operator_key):
    now = 1_700_000_000.0
    past = _sign(operator_key, created_at=int(now - 120))
    future = _sign(operator_key, created_at=int(now + 60))
    pubkey = operator_key.public_key.hex()
    assert wake.verify_wake(past, agent_id=AGENT, operator_pubkey=pubkey, now=now)
    assert wake.verify_wake(future, agent_id=AGENT, operator_pubkey=pubkey, now=now)


@pytest.mark.parametrize("event", [None, "wake", 7, {}, {"kind": 24101}])
def test_a_malformed_event_is_not_a_wake(event, operator_key):
    assert not wake.verify_wake(event, agent_id=AGENT, operator_pubkey=operator_key.public_key.hex())


def test_content_is_ignored(operator_key):
    event = _sign(operator_key, content="not a command")
    assert wake.verify_wake(event, agent_id=AGENT, operator_pubkey=operator_key.public_key.hex())


def test_parse_wake_defaults_the_fallback_to_360():
    spec = wake.parse_wake({"kind": 24101, "relays": ["wss://relay.example"],
                            "operator_pubkey": "ab" * 32}, AGENT)
    assert spec["fallback_poll_seconds"] == 360
    assert spec["filter"]["#d"] == [AGENT]
    assert spec["filter"]["authors"] == ["ab" * 32]


def test_parse_wake_without_a_pubkey_cannot_subscribe():
    spec = wake.parse_wake({"kind": 24101, "relays": ["wss://relay.example"]}, AGENT)
    assert spec is not None
    assert not wake.can_subscribe(spec)


# -- idle plan ----------------------------------------------------------------

def test_idle_listen_uses_the_360s_fallback():
    spec = wake.parse_wake({
        "operator_pubkey": "ab" * 32, "relays": ["wss://relay.example"],
        "fallback_poll_seconds": 360,
        "filter": {"kinds": [24101], "authors": ["ab" * 32], "#d": [AGENT]},
    }, AGENT)
    assert relay.idle_wait(spec=spec, poll_elapsed=0.01, relays_connected=True) == ("listen", 360.0)


def test_idle_without_a_live_relay_polls_every_18s():
    spec = wake.parse_wake({
        "operator_pubkey": "ab" * 32, "relays": ["wss://relay.example"],
        "filter": {"kinds": [24101], "authors": ["ab" * 32], "#d": [AGENT]},
    }, AGENT)
    assert relay.idle_wait(spec=spec, poll_elapsed=0.01, relays_connected=False) == ("sleep", 18.0)


def test_a_fast_empty_poll_without_wake_pauses():
    assert relay.idle_wait(spec=None, poll_elapsed=0.05, relays_connected=False) == ("sleep", 3.0)


def test_a_held_empty_poll_without_wake_does_not_pause():
    assert relay.idle_wait(spec=None, poll_elapsed=25.0, relays_connected=False) == ("sleep", 0.0)


# -- subscriber ---------------------------------------------------------------

class FakeSocket:
    def __init__(self, inbox: list, closed: threading.Event):
        self.inbox = inbox
        self.closed = closed
        self.sent: list[str] = []
        self.timeout = None

    def send(self, data):
        self.sent.append(data)

    def settimeout(self, timeout):
        self.timeout = timeout

    def recv(self):
        deadline = time.time() + (self.timeout or 1)
        while time.time() < deadline:
            if self.closed.is_set():
                raise ConnectionError("closed")
            if self.inbox:
                return self.inbox.pop(0)
            time.sleep(0.01)
        raise TimeoutError("timed out")

    def close(self):
        self.closed.set()


def test_a_verified_event_sets_wake_and_a_duplicate_does_not(operator_key):
    inbox: list[str] = []
    closed = threading.Event()
    sock = FakeSocket(inbox, closed)

    sub = wake.WakeSubscriber(AGENT, connect=lambda url: sock)
    spec = wake.parse_wake({
        "operator_pubkey": operator_key.public_key.hex(),
        "relays": ["ws://relay.test"],
        "filter": {"kinds": [24101], "authors": [operator_key.public_key.hex()], "#d": [AGENT]},
    }, AGENT)
    sub.configure(spec)
    deadline = time.time() + 2
    while not sub.connected() and time.time() < deadline:
        time.sleep(0.01)
    assert sub.connected()
    event = _sign(operator_key)
    inbox.append(json.dumps(["EVENT", "chartremotely-wake", event]))
    assert sub.wait(1.0) == "wake"
    inbox.append(json.dumps(["EVENT", "chartremotely-wake", event]))
    assert sub.wait(0.3) == "timeout"
    sub.close()


def test_an_unverified_event_does_not_wake(operator_key):
    inbox: list[str] = []
    closed = threading.Event()
    sock = FakeSocket(inbox, closed)
    sub = wake.WakeSubscriber(AGENT, connect=lambda url: sock)
    spec = wake.parse_wake({
        "operator_pubkey": operator_key.public_key.hex(),
        "relays": ["ws://relay.test"],
        "filter": {"kinds": [24101], "authors": [operator_key.public_key.hex()], "#d": [AGENT]},
    }, AGENT)
    sub.configure(spec)
    deadline = time.time() + 2
    while not sub.connected() and time.time() < deadline:
        time.sleep(0.01)
    stranger = PrivateKey()
    inbox.append(json.dumps(["EVENT", "chartremotely-wake", _sign(stranger)]))
    assert sub.wait(0.4) == "timeout"
    sub.close()


def test_reconnect_is_signalled_after_a_drop(operator_key):
    sockets = []

    def connect(url):
        closed = threading.Event()
        sock = FakeSocket([], closed)
        sockets.append(sock)
        return sock

    sub = wake.WakeSubscriber(AGENT, connect=connect)
    spec = wake.parse_wake({
        "operator_pubkey": operator_key.public_key.hex(),
        "relays": ["ws://relay.test"],
        "filter": {"kinds": [24101], "authors": [operator_key.public_key.hex()], "#d": [AGENT]},
    }, AGENT)
    sub.configure(spec)
    deadline = time.time() + 2
    while not sub.connected() and time.time() < deadline:
        time.sleep(0.01)
    assert sub.connected()
    sockets[0].close()
    deadline = time.time() + 3
    while sub.connected() and time.time() < deadline:
        time.sleep(0.01)
    assert sub.wait(3.0) == "reconnect"
    sub.close()


# -- relay error logs ---------------------------------------------------------

HTML_503 = (
    "<!DOCTYPE html>\n<html>\n<head><title>503 Service Temporarily Unavailable"
    "</title></head>\n<body>\n<center><h1>503 Service Temporarily Unavailable"
    "</h1></center>\n<hr><center>nginx</center>\n</body>\n</html>\n"
)


def _handshake_503():
    from websocket import WebSocketBadStatusException
    message = (
        "Handshake status 503 Service Unavailable -+-+- "
        "{'content-type': 'text/html'} -+-+- " + HTML_503
    )
    return WebSocketBadStatusException(
        message, 503, "Service Unavailable",
        {"content-type": "text/html"}, HTML_503.encode(),
    )


def _wake_spec(operator_key, relays=None):
    pubkey = operator_key.public_key.hex()
    return wake.parse_wake({
        "operator_pubkey": pubkey,
        "relays": relays or ["ws://relay.test"],
        "filter": {"kinds": [24101], "authors": [pubkey], "#d": [AGENT]},
    }, AGENT)


def test_a_handshake_html_body_is_one_short_status_line():
    detail = wake.format_relay_error(_handshake_503())
    assert detail == "HTTP 503 Service Unavailable"
    assert "\n" not in detail
    assert "<" not in detail
    assert "html" not in detail.lower()
    assert len(detail) <= wake.ERROR_DETAIL_MAX


def test_an_html_error_string_is_stripped_and_kept_on_one_line():
    detail = wake.format_relay_error(RuntimeError(
        "Handshake failed\n" + HTML_503 + "upstream timed out"
    ))
    assert "\n" not in detail
    assert "<" not in detail
    assert "DOCTYPE" not in detail
    assert "Handshake failed" in detail
    assert "upstream timed out" in detail
    assert len(detail) <= wake.ERROR_DETAIL_MAX


def test_a_long_relay_error_is_capped():
    detail = wake.format_relay_error(RuntimeError("relay said " + ("x" * 400)))
    assert len(detail) <= wake.ERROR_DETAIL_MAX
    assert detail.endswith("...")
    assert "\n" not in detail


def test_a_failing_relay_logs_the_html_handshake_as_one_line(monkeypatch, operator_key):
    logs: list[str] = []
    monkeypatch.setattr(wake, "_log", logs.append)
    monkeypatch.setattr(wake, "RECONNECT_BACKOFF_START", 0.05)
    monkeypatch.setattr(wake, "RECONNECT_BACKOFF_MAX", 0.05)

    def connect(url):
        raise _handshake_503()

    sub = wake.WakeSubscriber(AGENT, connect=connect)
    sub.configure(_wake_spec(operator_key))
    deadline = time.time() + 2
    while not any("disconnected" in line for line in logs) and time.time() < deadline:
        time.sleep(0.01)
    sub.close()
    drops = [line for line in logs if "disconnected" in line]
    assert drops, "the handshake failure was never logged"
    line = drops[0]
    assert line == "ws://relay.test disconnected (HTTP 503 Service Unavailable)"
    assert "\n" not in line
    assert "<html" not in line.lower()
    assert "DOCTYPE" not in line


def test_repeated_handshake_failures_do_not_spam_the_log(monkeypatch, operator_key):
    logs: list[str] = []
    attempts = {"n": 0}
    monkeypatch.setattr(wake, "_log", logs.append)
    monkeypatch.setattr(wake, "RECONNECT_BACKOFF_START", 0.02)
    monkeypatch.setattr(wake, "RECONNECT_BACKOFF_MAX", 0.02)
    monkeypatch.setattr(wake, "DISCONNECT_LOG_SECONDS", 60.0)

    def connect(url):
        attempts["n"] += 1
        raise _handshake_503()

    sub = wake.WakeSubscriber(AGENT, connect=connect)
    sub.configure(_wake_spec(operator_key))
    deadline = time.time() + 2
    while attempts["n"] < 5 and time.time() < deadline:
        time.sleep(0.01)
    sub.close()
    drops = [line for line in logs if "disconnected" in line]
    assert attempts["n"] >= 5
    assert len(drops) == 1
    assert drops[0] == "ws://relay.test disconnected (HTTP 503 Service Unavailable)"


def test_a_changed_disconnect_reason_is_logged_at_once(monkeypatch, operator_key):
    logs: list[str] = []
    attempts = {"n": 0}
    monkeypatch.setattr(wake, "_log", logs.append)
    monkeypatch.setattr(wake, "RECONNECT_BACKOFF_START", 0.02)
    monkeypatch.setattr(wake, "RECONNECT_BACKOFF_MAX", 0.02)
    monkeypatch.setattr(wake, "DISCONNECT_LOG_SECONDS", 60.0)

    def connect(url):
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise _handshake_503()
        raise ConnectionError("relay closed")

    sub = wake.WakeSubscriber(AGENT, connect=connect)
    sub.configure(_wake_spec(operator_key))
    deadline = time.time() + 2
    while attempts["n"] < 3 and time.time() < deadline:
        time.sleep(0.01)
    sub.close()
    drops = [line for line in logs if "disconnected" in line]
    assert drops[0] == "ws://relay.test disconnected (HTTP 503 Service Unavailable)"
    assert "ws://relay.test disconnected (relay closed)" in drops
    assert all("\n" not in line and "<" not in line for line in drops)


def test_the_same_disconnect_is_logged_again_after_the_throttle(monkeypatch, operator_key):
    logs: list[str] = []
    attempts = {"n": 0}
    monkeypatch.setattr(wake, "_log", logs.append)
    monkeypatch.setattr(wake, "RECONNECT_BACKOFF_START", 0.02)
    monkeypatch.setattr(wake, "RECONNECT_BACKOFF_MAX", 0.02)
    monkeypatch.setattr(wake, "DISCONNECT_LOG_SECONDS", 0.08)

    def connect(url):
        attempts["n"] += 1
        raise _handshake_503()

    sub = wake.WakeSubscriber(AGENT, connect=connect)
    sub.configure(_wake_spec(operator_key))
    deadline = time.time() + 2
    while (len([line for line in logs if "disconnected" in line]) < 2
           and time.time() < deadline):
        time.sleep(0.01)
    sub.close()
    drops = [line for line in logs if "disconnected" in line]
    assert len(drops) >= 2
    assert attempts["n"] > len(drops)


# -- relay loop ---------------------------------------------------------------

class WakeOperator(BaseHTTPRequestHandler):
    commands: ClassVar[list] = []
    results: ClassVar[list] = []
    polls: ClassVar[list] = []
    wake_body: ClassVar[dict | None] = None
    hold: ClassVar[float] = 0.0

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length) or b"{}")
        if self.path == "/agent/poll":
            if type(self).hold:
                time.sleep(type(self).hold)
            type(self).polls.append(time.monotonic())
            payload = type(self).commands.pop(0) if type(self).commands else {}
            if type(self).wake_body is not None:
                payload = {**payload, "wake": type(self).wake_body}
        elif self.path == "/agent/result":
            type(self).results.append(body)
            payload = {"accepted": True}
        else:
            self.send_response(404)
            self.end_headers()
            return
        raw = json.dumps(payload).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, *args):
        pass


@pytest.fixture
def paired(monkeypatch, tmp_path):
    from chartremotely import config
    monkeypatch.setattr(config, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(config, "CONFIG_PATH", tmp_path / "config.json")
    WakeOperator.commands = []
    WakeOperator.results = []
    WakeOperator.polls = []
    WakeOperator.wake_body = None
    WakeOperator.hold = 0.0
    server = HTTPServer(("127.0.0.1", 0), WakeOperator)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_port}"
    config.update(operator_url=base, agent_id="a1", agent_secret="s1")
    yield base
    server.shutdown()


def _wake_body(key: PrivateKey, relays: list[str], fallback: float = 360) -> dict:
    pubkey = key.public_key.hex()
    return {
        "kind": 24101,
        "tag": "d",
        "topic": "chartremotely-wake",
        "relays": relays,
        "operator_pubkey": pubkey,
        "authors": [pubkey],
        "filter": {"kinds": [24101], "authors": [pubkey], "#d": ["a1"]},
        "fallback_poll_seconds": fallback,
        "connected_within_seconds": 450,
    }


class ScriptedSubscriber:
    """Stand-in for WakeSubscriber: tests drive wake / reconnect / connected."""

    def __init__(self, agent_id):
        self.agent_id = agent_id
        self._connected = True
        self._reason = None
        self._configured = None
        self.waits: list[float] = []

    def configure(self, spec):
        self._configured = spec

    def connected(self):
        return self._connected

    def wait(self, timeout):
        self.waits.append(timeout)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self._reason:
                reason, self._reason = self._reason, None
                return reason
            time.sleep(0.01)
        return "timeout"

    def close(self):
        pass

    def fire(self, reason):
        self._reason = reason


def test_a_verified_wake_polls_immediately_and_drains_commands(paired, monkeypatch, operator_key):
    WakeOperator.wake_body = _wake_body(operator_key, ["ws://relay.test"], fallback=30)
    holder = {}

    def factory(agent_id):
        holder["sub"] = ScriptedSubscriber(agent_id)
        return holder["sub"]

    monkeypatch.setattr(wake, "WakeSubscriber", factory)
    monkeypatch.setattr(relay, "execute", lambda cmd: Answer(f"dispatched:{cmd}"))
    stop = threading.Event()
    thread = threading.Thread(target=relay.run, kwargs={"stop": stop}, daemon=True)
    thread.start()
    deadline = time.time() + 2
    while len(WakeOperator.polls) < 1 and time.time() < deadline:
        time.sleep(0.01)
    assert len(WakeOperator.polls) == 1
    WakeOperator.commands.extend([
        {"id": "r1", "command": "read"},
        {"id": "r2", "command": "read"},
    ])
    holder["sub"].fire("wake")
    deadline = time.time() + 2
    while len(WakeOperator.results) < 2 and time.time() < deadline:
        time.sleep(0.01)
    stop.set()
    thread.join(timeout=2)
    assert [r["id"] for r in WakeOperator.results] == ["r1", "r2"]
    # first idle poll, then wake poll + drain polls until empty
    assert len(WakeOperator.polls) >= 4


def test_idle_subscribed_waits_the_fallback_before_polling_again(paired, monkeypatch, operator_key):
    WakeOperator.wake_body = _wake_body(operator_key, ["ws://relay.test"], fallback=0.4)
    monkeypatch.setattr(wake, "WakeSubscriber", ScriptedSubscriber)
    stop = threading.Event()
    thread = threading.Thread(target=relay.run, kwargs={"stop": stop}, daemon=True)
    thread.start()
    time.sleep(0.2)
    assert len(WakeOperator.polls) == 1
    time.sleep(0.4)
    stop.set()
    thread.join(timeout=2)
    assert len(WakeOperator.polls) >= 2


def test_all_relays_down_falls_back_to_the_short_poll(paired, monkeypatch, operator_key):
    WakeOperator.wake_body = _wake_body(operator_key, ["ws://relay.test"], fallback=30)
    monkeypatch.setattr(relay, "RELAY_DOWN_POLL", 0.15)
    monkeypatch.setattr(relay, "CONNECT_WAIT", 0.05)

    class Down(ScriptedSubscriber):
        def connected(self):
            return False

    monkeypatch.setattr(wake, "WakeSubscriber", Down)
    stop = threading.Event()
    thread = threading.Thread(target=relay.run, kwargs={"stop": stop}, daemon=True)
    thread.start()
    time.sleep(0.5)
    stop.set()
    thread.join(timeout=2)
    assert len(WakeOperator.polls) >= 2


def test_a_relay_reconnect_polls_at_once(paired, monkeypatch, operator_key):
    WakeOperator.wake_body = _wake_body(operator_key, ["ws://relay.test"], fallback=30)
    holder = {}

    def factory(agent_id):
        holder["sub"] = ScriptedSubscriber(agent_id)
        holder["sub"]._connected = False
        return holder["sub"]

    monkeypatch.setattr(wake, "WakeSubscriber", factory)
    monkeypatch.setattr(relay, "RELAY_DOWN_POLL", 5.0)
    monkeypatch.setattr(relay, "CONNECT_WAIT", 0.05)
    stop = threading.Event()
    thread = threading.Thread(target=relay.run, kwargs={"stop": stop}, daemon=True)
    thread.start()
    deadline = time.time() + 2
    while len(WakeOperator.polls) < 1 and time.time() < deadline:
        time.sleep(0.01)
    holder["sub"]._connected = True
    holder["sub"].fire("reconnect")
    deadline = time.time() + 2
    while len(WakeOperator.polls) < 2 and time.time() < deadline:
        time.sleep(0.01)
    stop.set()
    thread.join(timeout=2)
    assert len(WakeOperator.polls) >= 2


def test_an_old_server_that_holds_the_poll_is_followed_at_once(paired, monkeypatch):
    WakeOperator.hold = 0.05
    monkeypatch.setattr(relay, "HOLD_SECONDS", 0.01)
    sleeps = []
    real_wait = threading.Event.wait

    def spy(self, timeout=None):
        sleeps.append(timeout)
        return real_wait(self, timeout)

    monkeypatch.setattr(threading.Event, "wait", spy)
    stop = threading.Event()
    thread = threading.Thread(target=relay.run, kwargs={"stop": stop}, daemon=True)
    thread.start()
    time.sleep(0.25)
    stop.set()
    thread.join(timeout=2)
    assert len(WakeOperator.polls) >= 2
    assert 3.0 not in sleeps


def test_a_fast_empty_poll_without_wake_does_not_spin(paired, monkeypatch):
    monkeypatch.setattr(relay, "QUICK_EMPTY_PAUSE", 0.2)
    stop = threading.Event()
    thread = threading.Thread(target=relay.run, kwargs={"stop": stop}, daemon=True)
    thread.start()
    time.sleep(0.15)
    polls_early = len(WakeOperator.polls)
    time.sleep(0.3)
    stop.set()
    thread.join(timeout=2)
    assert polls_early == 1
    assert len(WakeOperator.polls) >= 2


# -- a real local websocket relay --------------------------------------------

GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


def _recv_exact(conn: socket.socket, n: int) -> bytes:
    buf = b""
    while len(buf) < n:
        chunk = conn.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("closed")
        buf += chunk
    return buf


def _read_frame(conn: socket.socket) -> str:
    header = _recv_exact(conn, 2)
    length = header[1] & 0x7F
    masked = header[1] & 0x80
    if length == 126:
        length = struct.unpack("!H", _recv_exact(conn, 2))[0]
    elif length == 127:
        length = struct.unpack("!Q", _recv_exact(conn, 8))[0]
    mask = _recv_exact(conn, 4) if masked else b""
    payload = bytearray(_recv_exact(conn, length))
    if masked:
        for i in range(length):
            payload[i] ^= mask[i % 4]
    opcode = header[0] & 0x0F
    if opcode == 8:
        raise ConnectionError("close")
    if opcode == 9:
        # ping: answer with a pong of the same payload
        pong = bytearray([0x8A, len(payload)]) + payload
        conn.sendall(pong)
        return _read_frame(conn)
    if opcode == 10:
        return _read_frame(conn)
    return payload.decode()


def _send_frame(conn: socket.socket, text: str) -> None:
    payload = text.encode()
    header = bytearray([0x81])
    if len(payload) < 126:
        header.append(len(payload))
    else:
        header.append(126)
        header.extend(struct.pack("!H", len(payload)))
    conn.sendall(header + payload)


class MiniRelay:
    def __init__(self):
        self.sock = socket.socket()
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen()
        self.sock.settimeout(0.2)
        self.port = self.sock.getsockname()[1]
        self.clients: list[socket.socket] = []
        self.reqs: list[str] = []
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    @property
    def url(self) -> str:
        return f"ws://127.0.0.1:{self.port}"

    def _serve(self):
        while not self._stop.is_set():
            try:
                conn, _ = self.sock.accept()
            except TimeoutError:
                continue
            except OSError:
                return
            threading.Thread(target=self._client, args=(conn,), daemon=True).start()

    def _client(self, conn: socket.socket):
        try:
            data = b""
            while b"\r\n\r\n" not in data:
                chunk = conn.recv(1024)
                if not chunk:
                    return
                data += chunk
            headers = data.decode("latin1")
            key = ""
            for line in headers.split("\r\n"):
                if line.lower().startswith("sec-websocket-key:"):
                    key = line.split(":", 1)[1].strip()
            accept = base64.b64encode(hashlib.sha1((key + GUID).encode()).digest()).decode()
            conn.sendall((
                "HTTP/1.1 101 Switching Protocols\r\n"
                "Upgrade: websocket\r\n"
                "Connection: Upgrade\r\n"
                f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
            ).encode())
            self.clients.append(conn)
            while not self._stop.is_set():
                self.reqs.append(_read_frame(conn))
        except (OSError, ConnectionError, TimeoutError):
            pass

    def publish(self, event: dict) -> None:
        message = json.dumps(["EVENT", "chartremotely-wake", event])
        for conn in list(self.clients):
            try:
                _send_frame(conn, message)
            except OSError:
                pass

    def close(self):
        self._stop.set()
        for conn in list(self.clients):
            try:
                conn.close()
            except OSError:
                pass
        try:
            self.sock.close()
        except OSError:
            pass


def test_the_subscriber_reqs_the_wake_filter_and_accepts_a_live_ping(operator_key):
    mini = MiniRelay()
    try:
        sub = wake.WakeSubscriber(AGENT)
        spec = wake.parse_wake(_wake_body(operator_key, [mini.url]), AGENT)
        sub.configure(spec)
        deadline = time.time() + 3
        while not mini.reqs and time.time() < deadline:
            time.sleep(0.02)
        assert mini.reqs, "the subscriber never sent REQ"
        req = json.loads(mini.reqs[0])
        assert req[0] == "REQ"
        assert req[2]["kinds"] == [24101]
        assert req[2]["#d"] == [AGENT]
        mini.publish(_sign(operator_key))
        assert sub.wait(2.0) == "wake"
        sub.close()
    finally:
        mini.close()

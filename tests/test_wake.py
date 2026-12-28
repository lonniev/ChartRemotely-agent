"""Shared WakeListener: kind-30078 wakes, drain, idle, reconnect, duplicates."""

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
from urllib.parse import urlsplit

import pytest
from pynostr.key import PrivateKey
from tollbooth.wake import build_wake_event

from chartremotely import relay, wake
from chartremotely.answer import Answer

AGENT = "a1"
TOPIC = f"chartremotely:{AGENT}"
GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


def _d_tag(event: dict) -> str | None:
    for tag in event.get("tags") or []:
        if isinstance(tag, list) and len(tag) >= 2 and tag[0] == "d":
            return str(tag[1])
    return None


def _wake_event(key: PrivateKey, *, expires_in: float = 600, created_at: int | None = None,
                topic: str = TOPIC, payload=None) -> dict:
    now = int(time.time() if created_at is None else created_at)
    return build_wake_event(
        key.nsec,
        topic,
        expires_at=now + expires_in,
        created_at=now,
        payload=payload,
    )


# -- spec helpers -------------------------------------------------------------

def test_topic_is_chartremotely_and_the_agent_id():
    assert wake.topic_for(AGENT) == "chartremotely:a1"


def test_parse_wake_reads_the_operator_key_and_relays():
    spec = wake.parse_wake({
        "operator_pubkey": "ab" * 32,
        "relays": ["wss://relay.example", "https://not-a-relay"],
    }, AGENT)
    assert spec["operator_pubkey"] == "ab" * 32
    assert spec["relays"] == ["wss://relay.example"]
    assert wake.can_subscribe(spec)


def test_parse_wake_without_a_pubkey_cannot_subscribe():
    spec = wake.parse_wake({"relays": ["wss://relay.example"]}, AGENT)
    assert spec is not None
    assert not wake.can_subscribe(spec)


def test_snort_is_dropped_when_bootstrap_relays_are_passed():
    chosen = wake.listen_relays([
        "wss://relay.primal.net",
        "wss://relay.snort.social",
        "wss://relay.tollbooth-dpyc.org",
    ])
    assert chosen == [
        "wss://relay.primal.net",
        "wss://relay.tollbooth-dpyc.org",
    ]


def test_omitted_relays_leave_the_listener_defaults():
    assert wake.listen_relays(None) is None
    assert wake.listen_relays([]) is None


def test_make_listener_uses_the_agent_topic_and_filters_snort(operator_key):
    listener = wake.make_listener(
        AGENT,
        operator_key.public_key.hex(),
        lambda _signal: None,
        ["wss://relay.primal.net", "wss://relay.snort.social"],
    )
    assert listener.topic == TOPIC
    assert listener.operator_pubkey == operator_key.public_key.hex()
    assert listener.relays == ["wss://relay.primal.net"]
    assert all(urlsplit(url).hostname != "relay.snort.social" for url in listener.relays)


@pytest.fixture
def operator_key():
    return PrivateKey()


# -- a real local websocket relay --------------------------------------------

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


class LocalNostrRelay:
    """In-process relay: store replaceable events, answer REQ, push live."""

    def __init__(self):
        self.sock = socket.socket()
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen()
        self.sock.settimeout(0.2)
        self.port = self.sock.getsockname()[1]
        self.clients: list[socket.socket] = []
        self.subs: dict[socket.socket, dict[str, dict]] = {}
        self.events: dict[tuple[str, int, str], dict] = {}
        self.reqs: list[str] = []
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    @property
    def url(self) -> str:
        return f"ws://127.0.0.1:{self.port}"

    def _matches(self, event: dict, filt: dict) -> bool:
        kinds = filt.get("kinds")
        if kinds is not None and event.get("kind") not in kinds:
            return False
        authors = filt.get("authors")
        if authors is not None and event.get("pubkey") not in authors:
            return False
        d_wanted = filt.get("#d")
        return d_wanted is None or _d_tag(event) in d_wanted

    def store(self, event: dict) -> None:
        key = (str(event["pubkey"]), int(event["kind"]), _d_tag(event) or "")
        with self._lock:
            current = self.events.get(key)
            if current is None or int(event["created_at"]) >= int(current["created_at"]):
                self.events[key] = dict(event)

    def publish(self, event: dict) -> None:
        self.store(event)
        self._fanout(event)

    def drop_clients(self) -> None:
        with self._lock:
            clients = list(self.clients)
        for conn in clients:
            try:
                conn.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                conn.close()
            except OSError:
                pass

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
            with self._lock:
                self.clients.append(conn)
                self.subs[conn] = {}
            while not self._stop.is_set():
                self._handle(conn, _read_frame(conn))
        except (OSError, ConnectionError, TimeoutError):
            pass
        finally:
            with self._lock:
                if conn in self.clients:
                    self.clients.remove(conn)
                self.subs.pop(conn, None)

    def _handle(self, conn: socket.socket, raw: str) -> None:
        try:
            frame = json.loads(raw)
        except json.JSONDecodeError:
            return
        if not isinstance(frame, list) or not frame:
            return
        kind = frame[0]
        if kind == "REQ" and len(frame) >= 3:
            sub_id = str(frame[1])
            filt = frame[2] if isinstance(frame[2], dict) else {}
            with self._lock:
                self.reqs.append(raw)
                self.subs.setdefault(conn, {})[sub_id] = filt
                matched = [ev for ev in self.events.values() if self._matches(ev, filt)]
            matched.sort(key=lambda ev: int(ev.get("created_at", 0)), reverse=True)
            limit = filt.get("limit")
            if isinstance(limit, int):
                matched = matched[:limit]
            for event in matched:
                _send_frame(conn, json.dumps(["EVENT", sub_id, event]))
            _send_frame(conn, json.dumps(["EOSE", sub_id]))
        elif kind == "CLOSE" and len(frame) >= 2:
            with self._lock:
                self.subs.get(conn, {}).pop(str(frame[1]), None)

    def _fanout(self, event: dict) -> None:
        with self._lock:
            targets = [
                (conn, sub_id)
                for conn, subs in self.subs.items()
                for sub_id, filt in subs.items()
                if self._matches(event, filt)
            ]
        for conn, sub_id in targets:
            try:
                _send_frame(conn, json.dumps(["EVENT", sub_id, event]))
            except OSError:
                pass

    def close(self):
        self._stop.set()
        self.drop_clients()
        try:
            self.sock.close()
        except OSError:
            pass


# -- relay loop ---------------------------------------------------------------

class WakeOperator(BaseHTTPRequestHandler):
    commands: ClassVar[list] = []
    results: ClassVar[list] = []
    polls: ClassVar[list] = []
    wake_body: ClassVar[dict | None] = None

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length) or b"{}")
        if self.path == "/agent/poll":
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


def _wake_body(key: PrivateKey, relays: list[str]) -> dict:
    pubkey = key.public_key.hex()
    return {
        "kind": 30078,
        "topic": TOPIC,
        "relays": relays,
        "operator_pubkey": pubkey,
        "authors": [pubkey],
    }


@pytest.fixture
def local_relay():
    server = LocalNostrRelay()
    try:
        yield server
    finally:
        server.close()


@pytest.fixture
def paired(monkeypatch, tmp_path, operator_key, local_relay):
    from chartremotely import config
    monkeypatch.setattr(config, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(config, "CONFIG_PATH", tmp_path / "config.json")
    WakeOperator.commands = []
    WakeOperator.results = []
    WakeOperator.polls = []
    WakeOperator.wake_body = _wake_body(operator_key, [local_relay.url])
    server = HTTPServer(("127.0.0.1", 0), WakeOperator)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_port}"
    config.update(
        operator_url=base,
        agent_id=AGENT,
        agent_secret="s1",
        operator_pubkey=operator_key.public_key.hex(),
        wake_relays=[local_relay.url],
    )
    yield base
    server.shutdown()


def _start_relay_loop():
    stop = threading.Event()
    thread = threading.Thread(target=relay.run, kwargs={"stop": stop}, daemon=True)
    thread.start()
    return stop, thread


def _wait_until(predicate, timeout=3.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return
        time.sleep(0.02)
    raise AssertionError("condition not reached in time")


def _wait_for_drain(expected_polls: int, timeout=6.0):
    """Wait until the wake drain has issued its terminating empty poll."""
    _wait_until(lambda: len(WakeOperator.polls) >= expected_polls, timeout=timeout)


def test_the_listener_reqs_kind_30078_for_this_agent(paired, local_relay, operator_key):
    stop, thread = _start_relay_loop()
    try:
        _wait_until(lambda: bool(local_relay.reqs))
        req = json.loads(local_relay.reqs[0])
        assert req[0] == "REQ"
        assert req[2]["kinds"] == [30078]
        assert req[2]["#d"] == [TOPIC]
        assert req[2]["authors"] == [operator_key.public_key.hex()]
        assert req[2]["limit"] == 1
    finally:
        stop.set()
        thread.join(timeout=3)


def test_a_kind_30078_wake_polls_and_drains_commands(paired, monkeypatch, local_relay, operator_key):
    monkeypatch.setattr(relay, "execute", lambda cmd: Answer(f"dispatched:{cmd}"))
    stop, thread = _start_relay_loop()
    try:
        _wait_until(lambda: bool(local_relay.reqs))
        time.sleep(0.2)
        assert WakeOperator.polls == []
        WakeOperator.commands.extend([
            {"id": "r1", "command": "read"},
            {"id": "r2", "command": "read"},
        ])
        local_relay.publish(_wake_event(operator_key, payload={"reason": "queued"}))
        _wait_until(lambda: len(WakeOperator.results) == 2)
        # wake poll, drain poll, empty poll — the result lands before the empty poll
        _wait_for_drain(3)
        assert [r["id"] for r in WakeOperator.results] == ["r1", "r2"]
        assert len(WakeOperator.polls) >= 3
    finally:
        stop.set()
        thread.join(timeout=3)


def test_idle_does_not_poll(paired, local_relay):
    stop, thread = _start_relay_loop()
    try:
        _wait_until(lambda: bool(local_relay.reqs))
        time.sleep(0.6)
        assert WakeOperator.polls == []
    finally:
        stop.set()
        thread.join(timeout=3)


def test_reconnect_without_a_new_wake_does_not_poll(paired, local_relay, operator_key):
    stop, thread = _start_relay_loop()
    try:
        _wait_until(lambda: bool(local_relay.reqs))
        local_relay.store(_wake_event(operator_key))
        local_relay.drop_clients()
        _wait_until(lambda: len(local_relay.reqs) >= 2, timeout=6.0)
        # The stored event is re-read on reconnect. The first delivery may
        # wake once; if it does, wait for that drain's terminating empty poll.
        if WakeOperator.polls:
            _wait_for_drain(1)
        time.sleep(0.4)
        polls_after_first = len(WakeOperator.polls)
        local_relay.drop_clients()
        _wait_until(lambda: len(local_relay.reqs) >= 3, timeout=6.0)
        time.sleep(0.4)
        assert len(WakeOperator.polls) == polls_after_first
    finally:
        stop.set()
        thread.join(timeout=3)


def test_reconnect_with_a_missed_wake_polls_once(paired, monkeypatch, local_relay, operator_key):
    monkeypatch.setattr(relay, "execute", lambda cmd: Answer(f"dispatched:{cmd}"))
    stop, thread = _start_relay_loop()
    try:
        _wait_until(lambda: bool(local_relay.reqs))
        time.sleep(0.15)
        assert WakeOperator.polls == []
        local_relay.drop_clients()
        WakeOperator.commands.append({"id": "r1", "command": "read"})
        local_relay.store(_wake_event(operator_key, payload="caught-up"))
        _wait_until(lambda: WakeOperator.results, timeout=6.0)
        # Result r1 is posted before the drain's terminating empty poll.
        _wait_for_drain(2)
        assert [r["id"] for r in WakeOperator.results] == ["r1"]
        polls = len(WakeOperator.polls)
        time.sleep(0.3)
        assert len(WakeOperator.polls) == polls
    finally:
        stop.set()
        thread.join(timeout=3)


def test_a_duplicate_wake_does_not_poll_twice(paired, monkeypatch, local_relay, operator_key):
    monkeypatch.setattr(relay, "execute", lambda cmd: Answer(f"dispatched:{cmd}"))
    stop, thread = _start_relay_loop()
    try:
        _wait_until(lambda: bool(local_relay.reqs))
        event = _wake_event(operator_key)
        local_relay.publish(event)
        _wait_for_drain(1)
        polls = len(WakeOperator.polls)
        local_relay.publish(event)
        time.sleep(0.4)
        assert len(WakeOperator.polls) == polls
    finally:
        stop.set()
        thread.join(timeout=3)


def test_an_expired_wake_does_not_poll(paired, local_relay, operator_key):
    stop, thread = _start_relay_loop()
    try:
        _wait_until(lambda: bool(local_relay.reqs))
        expired = _wake_event(operator_key, expires_in=-5, created_at=int(time.time()) - 10)
        local_relay.publish(expired)
        time.sleep(0.4)
        assert WakeOperator.polls == []
        local_relay.publish(_wake_event(operator_key, payload="ok"))
        _wait_for_drain(1)
    finally:
        stop.set()
        thread.join(timeout=3)


def test_a_wake_from_another_key_does_not_poll(paired, local_relay):
    stop, thread = _start_relay_loop()
    try:
        _wait_until(lambda: bool(local_relay.reqs))
        local_relay.publish(_wake_event(PrivateKey()))
        time.sleep(0.4)
        assert WakeOperator.polls == []
    finally:
        stop.set()
        thread.join(timeout=3)


def test_an_unpaired_restart_learns_the_key_from_one_poll_then_sleeps(
        monkeypatch, tmp_path, operator_key, local_relay):
    from chartremotely import config
    monkeypatch.setattr(config, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(config, "CONFIG_PATH", tmp_path / "config.json")
    WakeOperator.commands = []
    WakeOperator.results = []
    WakeOperator.polls = []
    WakeOperator.wake_body = _wake_body(operator_key, [local_relay.url])
    server = HTTPServer(("127.0.0.1", 0), WakeOperator)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_port}"
    config.update(operator_url=base, agent_id=AGENT, agent_secret="s1")
    stop, loop = _start_relay_loop()
    try:
        _wait_until(lambda: len(WakeOperator.polls) == 1)
        _wait_until(lambda: bool(local_relay.reqs))
        time.sleep(0.5)
        assert len(WakeOperator.polls) == 1
        assert config.load()["operator_pubkey"] == operator_key.public_key.hex()
    finally:
        stop.set()
        loop.join(timeout=3)
        server.shutdown()

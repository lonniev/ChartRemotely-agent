"""Listen for the operator's Nostr wake ping, then poll once.

The operator no longer holds ``POST /agent/poll`` open. When a command is
queued it publishes a signed ephemeral event (kind 24101) whose only
meaning is "poll now". This module keeps a WebSocket subscription open to
the relays named in the ``wake`` object, verifies each event, and tells
the relay loop to claim the work.

The ping carries no command and no secret. An unverified event is dropped.
Signing checks reuse ``pynostr`` (the same library ``setup`` already uses
via ``tollbooth-dpyc[nostr]``); the sockets reuse ``websocket-client``,
which that extra already ships. Both are imported lazily so this file
stays importable on CI, where those extras are not installed.
"""

from __future__ import annotations

import json
import re
import sys
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from contextlib import suppress
from typing import Any

#: NIP-01 ephemeral kind. Relays forward it and do not store it.
WAKE_KIND = 24101
WAKE_TAG = "d"
WAKE_TOPIC = "chartremotely-wake"
#: Accept a ping at most this many seconds in the future.
MAX_FUTURE_SECONDS = 60
#: Accept a ping at most this many seconds in the past.
MAX_AGE_SECONDS = 120
#: Idle poll while subscribed. Longer than Neon NewEngland's 5-minute autosuspend.
DEFAULT_FALLBACK_POLL_SECONDS = 360.0
#: How many recent event ids to remember so two relays do not wake twice.
DEDUP_LIMIT = 256
RECONNECT_BACKOFF_START = 1.0
RECONNECT_BACKOFF_MAX = 60.0
RECV_TIMEOUT = 1.0
CONNECT_TIMEOUT = 10.0
SUBSCRIPTION_ID = "chartremotely-wake"
#: Handshake bodies (an HTML 502/503 page) must never land in the relay log.
ERROR_DETAIL_MAX = 140
#: Repeat the same disconnect for a failing relay at most this often.
DISCONNECT_LOG_SECONDS = 60.0

_HTML_TAG = re.compile(r"<[^>]*>")
_WHITESPACE = re.compile(r"\s+")


def _log(message: str) -> None:
    print(f"wake: {message}", file=sys.stderr, flush=True)


def _one_line(text: str) -> str:
    """Strip tags and collapse whitespace so a log line stays one line."""
    return _WHITESPACE.sub(" ", _HTML_TAG.sub(" ", text)).strip()


def _cap(text: str, limit: int = ERROR_DETAIL_MAX) -> str:
    if len(text) <= limit:
        return text
    if limit <= 3:
        return text[:limit]
    return text[: limit - 3] + "..."


def format_relay_error(exc: BaseException) -> str:
    """A handshake or drop, as one short line: status and reason, never a body.

    websocket-client puts the HTTP status, headers, and response body into
    ``str(exc)``. A relay that answers 503 with an HTML page would otherwise
    dump that page into the Mac mini log.
    """
    status = getattr(exc, "status_code", None)
    if isinstance(status, int):
        reason = _one_line(str(getattr(exc, "status_message", None) or ""))
        detail = f"HTTP {status}" + (f" {reason}" if reason else "")
        return _cap(detail)
    text = _one_line(str(exc) or type(exc).__name__)
    return _cap(text or type(exc).__name__)


def parse_wake(raw: object, agent_id: str) -> dict[str, Any] | None:
    """Normalise a ``wake`` object from collect or poll. None if unusable as a hint.

    A dict is still returned when the operator omitted its public key: the
    caller can see that this is a wake-capable server, but must not treat
    any ping as authentic.
    """
    if not isinstance(raw, dict):
        return None
    relays = [url for url in (raw.get("relays") or [])
              if isinstance(url, str) and url.startswith(("ws://", "wss://"))]
    pubkey = raw.get("operator_pubkey") or ""
    if not pubkey:
        authors = raw.get("authors") or []
        if authors and isinstance(authors[0], str):
            pubkey = authors[0]
    if not isinstance(pubkey, str):
        pubkey = ""
    fallback = raw.get("fallback_poll_seconds", raw.get("fallback_seconds",
                                                        DEFAULT_FALLBACK_POLL_SECONDS))
    try:
        fallback_s = float(fallback)
    except (TypeError, ValueError):
        fallback_s = DEFAULT_FALLBACK_POLL_SECONDS
    if fallback_s <= 0:
        fallback_s = DEFAULT_FALLBACK_POLL_SECONDS
    filt = raw.get("filter") if isinstance(raw.get("filter"), dict) else None
    if filt is None and pubkey:
        filt = {"kinds": [WAKE_KIND], "authors": [pubkey], f"#{WAKE_TAG}": [agent_id]}
    return {
        "kind": int(raw.get("kind") or WAKE_KIND),
        "operator_pubkey": pubkey,
        "relays": relays,
        "filter": filt,
        "fallback_poll_seconds": fallback_s,
        "topic": raw.get("topic") or WAKE_TOPIC,
        "tag": raw.get("tag") or WAKE_TAG,
    }


def libraries_available() -> bool:
    """Whether the Nostr extras this subscriber needs can be imported."""
    try:
        import pynostr.event  # noqa: F401
        import websocket  # noqa: F401
    except ImportError:
        return False
    return True


def can_subscribe(spec: dict[str, Any] | None) -> bool:
    """True when we can name the signer, the relays, and a filter."""
    return bool(spec and spec.get("operator_pubkey") and spec.get("relays")
                and spec.get("filter") and libraries_available())


def _has_agent_tag(tags: object, agent_id: str, tag: str = WAKE_TAG) -> bool:
    if not isinstance(tags, list):
        return False
    for item in tags:
        if (isinstance(item, (list, tuple)) and len(item) >= 2
                and item[0] == tag and item[1] == agent_id):
            return True
    return False


def verify_wake(event: object, *, agent_id: str, operator_pubkey: str,
                now: float | None = None, kind: int = WAKE_KIND,
                tag: str = WAKE_TAG) -> bool:
    """Whether ``event`` is an authentic wake for this agent from this operator.

    Kind, author, ``#d``, recomputed id, Schnorr signature, and a created_at
    that is neither stale nor far in the future. Content is ignored.
    """
    if not isinstance(event, dict) or not operator_pubkey:
        return False
    if event.get("kind") != kind or event.get("pubkey") != operator_pubkey:
        return False
    if not _has_agent_tag(event.get("tags"), agent_id, tag):
        return False
    claimed_id = event.get("id")
    if not isinstance(claimed_id, str) or len(claimed_id) != 64:
        return False
    try:
        created = int(event.get("created_at") or 0)
        clock = time.time() if now is None else now
        if created > clock + MAX_FUTURE_SECONDS or clock - created > MAX_AGE_SECONDS:
            return False
        from pynostr.event import Event
        parsed = Event.from_dict(event)
        parsed.compute_id()
        if parsed.id != claimed_id:
            return False
        return bool(parsed.verify())
    except Exception:  # noqa: BLE001 — a malformed event is not a wake
        return False


def _ws_connect(url: str):
    import websocket
    return websocket.create_connection(url, timeout=CONNECT_TIMEOUT)


class WakeSubscriber:
    """Persistent REQ subscriptions to the operator's wake relays.

    One daemon thread per relay. Drops reconnect with exponential backoff.
    The same event arriving on two relays wakes the waiter once.
    """

    def __init__(self, agent_id: str, *,
                 connect: Callable[[str], Any] | None = None,
                 verify: Callable[..., bool] | None = None):
        self.agent_id = agent_id
        self._connect = connect or _ws_connect
        self._verify = verify or verify_wake
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._reconnect = threading.Event()
        self._spec: dict[str, Any] | None = None
        self._threads: dict[str, threading.Thread] = {}
        self._sockets: dict[str, Any] = {}
        self._live: set[str] = set()
        self._seen_live: set[str] = set()
        self._seen_ids: OrderedDict[str, None] = OrderedDict()
        self._drop_logs: dict[str, tuple[float, str]] = {}
        self._generation = 0

    def configure(self, spec: dict[str, Any] | None) -> None:
        """Start, refresh, or stop subscriptions to match ``spec``."""
        with self._lock:
            same = (self._spec is not None and spec is not None
                    and self._spec.get("operator_pubkey") == spec.get("operator_pubkey")
                    and self._spec.get("relays") == spec.get("relays")
                    and self._spec.get("filter") == spec.get("filter"))
            if same:
                self._spec = spec
                return
            self._spec = spec
            self._generation += 1
            generation = self._generation
            urls = list(spec["relays"]) if can_subscribe(spec) else []
        self._drop_all()
        if self._stop.is_set():
            return
        for url in urls:
            thread = threading.Thread(target=self._run_relay, args=(url, generation),
                                      name=f"wake:{url}", daemon=True)
            with self._lock:
                self._threads[url] = thread
            thread.start()

    def connected(self) -> bool:
        with self._lock:
            return bool(self._live)

    def wait(self, timeout: float) -> str:
        """Block until a verified wake, a reconnect, or ``timeout``.

        Returns ``"wake"``, ``"reconnect"``, or ``"timeout"``.
        """
        deadline = time.monotonic() + max(timeout, 0.0)
        while True:
            if self._wake.is_set():
                self._wake.clear()
                return "wake"
            if self._reconnect.is_set():
                self._reconnect.clear()
                return "reconnect"
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return "timeout"
            # Wake up promptly when either event fires; a short slice also
            # lets a stop() during tests unwind without waiting the fallback.
            self._wake.wait(timeout=min(remaining, 0.2))

    def close(self) -> None:
        self._stop.set()
        self._drop_all()
        self._wake.set()
        self._reconnect.set()

    def _drop_all(self) -> None:
        with self._lock:
            sockets = list(self._sockets.values())
            self._sockets.clear()
            self._live.clear()
            threads = list(self._threads.values())
            self._threads.clear()
        for sock in sockets:
            with suppress(OSError, Exception):
                sock.close()
        for thread in threads:
            if thread is not threading.current_thread():
                thread.join(timeout=1.0)

    def _mark_live(self, url: str, live: bool, generation: int) -> None:
        with self._lock:
            if generation != self._generation:
                return
            previously_seen = url in self._seen_live
            if live:
                self._live.add(url)
                self._seen_live.add(url)
            else:
                self._live.discard(url)
        # First connect after start is not a reconnect: the loop just polled.
        # A relay that had been up before, coming back, is a reconnect.
        if live and previously_seen:
            self._reconnect.set()

    def _remember(self, event_id: str) -> bool:
        """True if this id is new."""
        with self._lock:
            if event_id in self._seen_ids:
                return False
            self._seen_ids[event_id] = None
            while len(self._seen_ids) > DEDUP_LIMIT:
                self._seen_ids.popitem(last=False)
            return True

    def _handle_message(self, raw: object, spec: dict[str, Any]) -> None:
        try:
            message = json.loads(raw) if isinstance(raw, (str, bytes)) else raw
        except (TypeError, ValueError, json.JSONDecodeError):
            return
        if not (isinstance(message, list) and len(message) >= 3 and message[0] == "EVENT"):
            return
        event = message[2]
        if not self._verify(event, agent_id=self.agent_id,
                            operator_pubkey=spec["operator_pubkey"],
                            kind=spec.get("kind") or WAKE_KIND,
                            tag=spec.get("tag") or WAKE_TAG):
            return
        event_id = event.get("id") if isinstance(event, dict) else None
        if not isinstance(event_id, str) or not self._remember(event_id):
            return
        self._wake.set()

    def _log_disconnect(self, url: str, exc: BaseException) -> None:
        """Log a drop once, then at most every ``DISCONNECT_LOG_SECONDS``.

        A changed reason (503 becoming a timeout) still logs at once.
        """
        detail = format_relay_error(exc)
        now = time.monotonic()
        with self._lock:
            last = self._drop_logs.get(url)
            if last is not None:
                last_at, last_detail = last
                if last_detail == detail and now - last_at < DISCONNECT_LOG_SECONDS:
                    return
            self._drop_logs[url] = (now, detail)
        _log(f"{url} disconnected ({detail})")

    def _run_relay(self, url: str, generation: int) -> None:
        backoff = RECONNECT_BACKOFF_START
        while not self._stop.is_set():
            with self._lock:
                if generation != self._generation or self._spec is None:
                    return
                spec = dict(self._spec)
            sock = None
            try:
                sock = self._connect(url)
                with self._lock:
                    if generation != self._generation:
                        sock.close()
                        return
                    self._sockets[url] = sock
                req = json.dumps(["REQ", SUBSCRIPTION_ID, spec["filter"]])
                sock.send(req)
                self._mark_live(url, True, generation)
                backoff = RECONNECT_BACKOFF_START
                with self._lock:
                    self._drop_logs.pop(url, None)
                _log(f"subscribed {url}")
                sock.settimeout(RECV_TIMEOUT)
                while not self._stop.is_set():
                    with self._lock:
                        if generation != self._generation:
                            return
                    try:
                        raw = sock.recv()
                    except TimeoutError:
                        continue
                    except Exception as exc:
                        if type(exc).__name__ == "WebSocketTimeoutException":
                            continue
                        raise
                    if raw is None or raw == "":
                        raise ConnectionError("relay closed")
                    self._handle_message(raw, spec)
            except Exception as exc:  # noqa: BLE001 — a drop is retried, never fatal
                if not self._stop.is_set():
                    self._log_disconnect(url, exc)
            finally:
                self._mark_live(url, False, generation)
                with self._lock:
                    if self._sockets.get(url) is sock:
                        self._sockets.pop(url, None)
                if sock is not None:
                    with suppress(OSError, Exception):
                        sock.close()
            if self._stop.is_set():
                return
            with self._lock:
                if generation != self._generation:
                    return
            time.sleep(backoff)
            backoff = min(backoff * 2, RECONNECT_BACKOFF_MAX)

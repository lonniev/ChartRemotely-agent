"""Talk to the operator, so a display can be driven from anywhere.

The agent dials OUT. Nothing here ever listens on a public port and the
operator never connects to this machine: no Funnel, no port forwarding, no
firewall rules, and nothing on the patron's network becomes reachable.
That single choice is why pairing is safe to offer to someone who is not a
network engineer.

Idle, the agent does not hold ``POST /agent/poll`` open. Once the operator
returns a ``wake`` object, this loop keeps a Nostr subscription open and
polls when a verified ping arrives, on relay reconnect, or on the slow
fallback. An older operator that still holds the poll, or that omits
``wake``, keeps working: a fast empty answer is paused, a held one is not.

The HTTP wire is stdlib. Wake verification and the relay sockets reuse the
Nostr libraries ``setup`` already installs (``pynostr``, ``websocket-client``).
"""

from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.request

from . import config, requestlog, wake
from .answer import Answer

#: Poll window. An older operator holds a request open for slightly less
#: than this, so a timeout here means the network dropped it, not that the
#: operator is idle. A wake-capable operator answers at once.
POLL_TIMEOUT = 35.0
CLAIM_INTERVAL = 3.0
BACKOFF_MAX = 60.0
#: A poll that returns this fast with no command and no ``wake`` is an
#: immediate empty answer, not the old 25-second hold.
HOLD_SECONDS = 2.0
#: Pause after a fast empty poll when the server sent no ``wake`` object.
QUICK_EMPTY_PAUSE = 3.0
#: Poll interval while a wake-capable agent has no live relay.
RELAY_DOWN_POLL = 18.0
#: How long to wait for the first relay socket after learning ``wake``.
CONNECT_WAIT = 2.0


class PairingError(RuntimeError):
    """Pairing could not be completed."""


def execute(command: str) -> Answer:
    """Hand a relayed command to the agent's own vocabulary.

    Imported lazily and wrapped here for one reason: the wire logic in this
    module is pure, and importing vocab at module scope would drag the macOS
    drivers in with it - making the whole file unimportable anywhere the
    drivers are not installed, CI included.
    """
    from .vocab import answer
    return answer(command)


def _post(url: str, payload: dict, timeout: float) -> dict:
    body = json.dumps(payload).encode()
    request = urllib.request.Request(
        url, data=body, method="POST",
        headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        raw = response.read().decode("utf-8", "replace")
    return json.loads(raw) if raw.strip() else {}


def open_code(base: str) -> tuple[str, float]:
    """Ask the operator for a pairing code. Returns the code and its lifetime in seconds."""
    opened = _post(f"{base}/agent/open", {}, timeout=20)
    code = opened.get("code")
    if not code:
        raise PairingError("the operator did not issue a pairing code")
    return code, float(opened.get("expires_in") or 900)


def collect(base: str, code: str, expires_in: float) -> dict:
    """Wait until someone adopts the code, then keep the identity it earns."""
    deadline = time.time() + expires_in
    while time.time() < deadline:
        time.sleep(CLAIM_INTERVAL)
        try:
            claimed = _post(f"{base}/agent/collect", {"code": code}, timeout=45)
        except (urllib.error.URLError, TimeoutError, OSError):
            # A read timeout is TimeoutError, not URLError - catching only
            # the latter turned a slow first response into a hard failure.
            # The code stays valid, and collect is idempotent, so retrying
            # is always safe.
            continue
        if claimed.get("paired"):
            return config.update(operator_url=base,
                                 agent_id=claimed["agent_id"],
                                 agent_secret=claimed["secret"])
    raise PairingError("the pairing code expired before anyone claimed it")


def operator_base(operator_url: str | None) -> str:
    base = (operator_url or config.load().get("operator_url") or "").rstrip("/")
    if not base:
        raise PairingError("no operator URL; pass one or set operator_url in config")
    return base


def pair(operator_url: str | None = None, on_code=print) -> dict:
    """Ask the operator for a code, show it, and wait to be adopted.

    The patron reads the code to their MCP client, which calls
    ``pair_agent``. ``setup`` takes the same path and adopts the code itself.
    This machine hands out nothing: it proves it is theirs and receives an
    identity in return.
    """
    base = operator_base(operator_url)
    code, expires_in = open_code(base)
    on_code(code)
    return collect(base, code, expires_in)


def idle_wait(*, spec: dict | None, poll_elapsed: float,
              relays_connected: bool) -> tuple[str, float]:
    """How the loop waits after an empty poll.

    Returns ``("listen", fallback)`` when a live relay subscription should
    carry the idle, or ``("sleep", seconds)`` otherwise.
    """
    if spec is not None:
        fallback = float(spec.get("fallback_poll_seconds") or wake.DEFAULT_FALLBACK_POLL_SECONDS)
        if relays_connected and wake.can_subscribe(spec):
            return "listen", fallback
        return "sleep", RELAY_DOWN_POLL
    if poll_elapsed < HOLD_SECONDS:
        return "sleep", QUICK_EMPTY_PAUSE
    return "sleep", 0.0


def _handle_command(base: str, credentials: dict, envelope: dict) -> None:
    command = str(envelope["command"])
    result = execute(command)
    reply = result.reply
    try:
        _post(f"{base}/agent/result",
              {**credentials, "id": envelope.get("id"), "reply": reply},
              timeout=20)
    except (urllib.error.URLError, TimeoutError, OSError):
        pass          # the caller has already timed out and refunded
    requestlog.request("relay", command, "", reply)
    # After the reply, never before: the picture of a changed chart.
    from . import push
    push.after_reply(command, reply, result.symbol, result.scale)


def run(operator_url: str | None = None, once: bool = False,
        stop: threading.Event | None = None) -> None:
    """Poll for work, execute what arrives, report the result.

    Commands are handed straight to the agent's own vocabulary. The
    operator relays; this machine decides what is permitted, which is what
    keeps a compromised operator from widening the surface.

    ``once`` returns after a single poll (pairing tests, one-shot checks).
    ``stop`` ends the loop; the launchd service leaves it unset.
    """
    cfg = config.load()
    base = (operator_url or cfg.get("operator_url") or "").rstrip("/")
    agent_id, secret = cfg.get("agent_id"), cfg.get("agent_secret")
    if not (base and agent_id and secret):
        raise PairingError("this agent is not paired; run: chartremotely pair")

    credentials = {"agent_id": agent_id, "secret": secret}
    backoff = 1.0
    spec: dict | None = None
    subscriber = wake.WakeSubscriber(agent_id)
    primed = False
    halt = stop or threading.Event()
    try:
        while not halt.is_set():
            started = time.monotonic()
            try:
                envelope = _post(f"{base}/agent/poll", credentials, timeout=POLL_TIMEOUT)
                backoff = 1.0
            except (urllib.error.URLError, TimeoutError, OSError):
                # The operator being unreachable is not fatal: this machine
                # still works locally, and the display should reconnect by
                # itself when the operator returns.
                time.sleep(backoff)
                backoff = min(backoff * 2, BACKOFF_MAX)
                if once:
                    return
                continue

            elapsed = time.monotonic() - started
            incoming = wake.parse_wake(envelope.get("wake"), agent_id)
            if incoming is not None:
                spec = incoming
                subscriber.configure(spec if wake.can_subscribe(spec) else None)
                # Give the sockets a moment to come up so the first idle
                # wait can listen, rather than treating a still-connecting
                # relay as down and polling again in 18 seconds.
                if wake.can_subscribe(spec) and not primed:
                    ready = time.monotonic() + CONNECT_WAIT
                    while not subscriber.connected() and time.monotonic() < ready:
                        time.sleep(0.05)
                    primed = True

            if envelope.get("command"):
                _handle_command(base, credentials, envelope)
                if once:
                    return
                # Drain anything else queued before going quiet again.
                continue

            if once:
                return

            mode, seconds = idle_wait(spec=spec, poll_elapsed=elapsed,
                                      relays_connected=subscriber.connected())
            if mode == "listen":
                reason = subscriber.wait(seconds)
                if reason == "timeout":
                    continue          # fallback poll
                # wake or reconnect: poll immediately
                continue
            if seconds > 0:
                # Relay-down: a reconnect during the pause should poll at once.
                if spec is not None:
                    reason = subscriber.wait(seconds)
                    if reason in ("wake", "reconnect"):
                        continue
                else:
                    halt.wait(seconds)
    finally:
        subscriber.close()

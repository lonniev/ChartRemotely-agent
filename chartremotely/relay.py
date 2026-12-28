"""Talk to the operator, so a display can be driven from anywhere.

The agent dials OUT. Nothing here ever listens on a public port and the
operator never connects to this machine: no Funnel, no port forwarding, no
firewall rules, and nothing on the patron's network becomes reachable.
That single choice is why pairing is safe to offer to someone who is not a
network engineer.

Idle, the agent does not call ``POST /agent/poll``. It keeps a
``WakeListener`` subscription open and polls only when a verified
kind-30078 wake arrives, then drains every queued command and returns to
the WebSocket. There is no fallback poll and no reconnect poll: the
listener already re-reads the stored event on reconnect and fires only
for a new, unexpired wake.

The HTTP wire is stdlib. The wake subscription is ``tollbooth.wake``.
"""

from __future__ import annotations

import asyncio
import json
import threading
import time
import urllib.error
import urllib.request

from . import config, requestlog, wake
from .answer import Answer

#: Poll window. A wake-capable operator answers at once; this is the
#: network timeout, not an idle hold.
POLL_TIMEOUT = 35.0
CLAIM_INTERVAL = 3.0
BACKOFF_MAX = 60.0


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


def _identity_from_claim(base: str, claimed: dict) -> dict:
    """Keep the identity collect earned, plus any wake hint it carried."""
    changes: dict = {
        "operator_url": base,
        "agent_id": claimed["agent_id"],
        "agent_secret": claimed["secret"],
    }
    spec = wake.parse_wake(claimed.get("wake"), claimed["agent_id"])
    if spec and spec.get("operator_pubkey"):
        changes["operator_pubkey"] = spec["operator_pubkey"]
        if spec.get("relays"):
            changes["wake_relays"] = list(spec["relays"])
    return config.update(**changes)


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
            return _identity_from_claim(base, claimed)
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


def _poll(base: str, credentials: dict) -> dict:
    return _post(f"{base}/agent/poll", credentials, timeout=POLL_TIMEOUT)


def _apply_wake(envelope: dict, agent_id: str) -> dict | None:
    incoming = wake.parse_wake(envelope.get("wake"), agent_id)
    if incoming is not None:
        wake.remember(incoming)
    return incoming


def _drain(base: str, credentials: dict, agent_id: str,
           halt: threading.Event, first: dict | None = None) -> dict | None:
    """Poll until the queue is empty. Returns the last wake hint, if any."""
    spec = None
    envelope = first
    backoff = 1.0
    while not halt.is_set():
        if envelope is None:
            try:
                envelope = _poll(base, credentials)
                backoff = 1.0
            except (urllib.error.URLError, TimeoutError, OSError):
                halt.wait(backoff)
                backoff = min(backoff * 2, BACKOFF_MAX)
                continue
        incoming = _apply_wake(envelope, agent_id)
        if incoming is not None:
            spec = incoming
        if envelope.get("command"):
            _handle_command(base, credentials, envelope)
            envelope = None
            continue
        return spec
    return spec


def _paired() -> tuple[str, str, str]:
    cfg = config.load()
    base = (cfg.get("operator_url") or "").rstrip("/")
    agent_id, secret = cfg.get("agent_id"), cfg.get("agent_secret")
    if not (base and agent_id and secret):
        raise PairingError("this agent is not paired; run: chartremotely pair")
    return base, agent_id, secret


def _run_once(base: str, credentials: dict, agent_id: str) -> None:
    try:
        envelope = _poll(base, credentials)
    except (urllib.error.URLError, TimeoutError, OSError):
        return
    _apply_wake(envelope, agent_id)
    if envelope.get("command"):
        _handle_command(base, credentials, envelope)


async def _until_stop(halt: threading.Event) -> None:
    while not halt.is_set():
        await asyncio.sleep(0.05)


async def _learn_operator(base: str, credentials: dict, agent_id: str,
                          halt: threading.Event) -> dict | None:
    """Subscribe identity from config, or from polls until the operator names its key.

    A paired agent that already stored the key starts listening without
    calling the operator. An older pairing learns the key once, drains
    anything that poll returned, and then sleeps on the WebSocket.
    """
    spec = wake.stored_spec()
    if wake.can_subscribe(spec):
        return spec
    backoff = 1.0
    while not halt.is_set():
        try:
            envelope = await asyncio.to_thread(_poll, base, credentials)
            backoff = 1.0
        except (urllib.error.URLError, TimeoutError, OSError):
            await asyncio.to_thread(halt.wait, backoff)
            backoff = min(backoff * 2, BACKOFF_MAX)
            continue
        spec = await asyncio.to_thread(_drain, base, credentials, agent_id, halt, envelope)
        if wake.can_subscribe(spec) or wake.can_subscribe(wake.stored_spec()):
            return wake.stored_spec() or spec
        # The operator answered and named no key. Without a signer there is
        # nothing to subscribe to, and idle polling is gone, so wait.
        await _until_stop(halt)
        return None
    return None


async def _listen(base: str, credentials: dict, agent_id: str,
                  halt: threading.Event) -> None:
    spec = await _learn_operator(base, credentials, agent_id, halt)
    if halt.is_set() or not wake.can_subscribe(spec):
        return
    assert spec is not None

    loop = asyncio.get_running_loop()
    woke = asyncio.Event()

    def on_wake(_signal) -> None:
        loop.call_soon_threadsafe(woke.set)

    listener = wake.make_listener(
        agent_id, spec["operator_pubkey"], on_wake, spec.get("relays"))
    await listener.start()
    stopper = asyncio.create_task(_until_stop(halt))
    try:
        while not halt.is_set():
            waiter = asyncio.create_task(woke.wait())
            done, pending = await asyncio.wait(
                {waiter, stopper}, return_when=asyncio.FIRST_COMPLETED)
            if waiter in pending:
                waiter.cancel()
            if halt.is_set() or stopper in done:
                break
            if woke.is_set():
                woke.clear()
                await asyncio.to_thread(_drain, base, credentials, agent_id, halt)
    finally:
        stopper.cancel()
        await listener.stop()


def run(operator_url: str | None = None, once: bool = False,
        stop: threading.Event | None = None) -> None:
    """Wait for a wake, poll for work, execute what arrives, report the result.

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
    if once:
        _run_once(base, credentials, agent_id)
        return

    halt = stop or threading.Event()
    asyncio.run(_listen(base, credentials, agent_id, halt))

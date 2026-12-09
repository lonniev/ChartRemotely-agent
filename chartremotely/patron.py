"""The listener as an ordinary patron: a voice command becomes a priced tool call.

The Mac plays by the operator's rules like any other MCP client. A chart
change heard by voice is a call to the operator's own ``chart_show_chart``
(and "read" to ``chart_read_chart``), made as the display owner's ``npub`` over
this Mac's holder connection, into which the owner proved that npub by
answering a Nostr DM. The operator prices it, relays it to the named
display (blank "Where?": this Mac, by its agent_id), and that display's relay
changes the chart and takes its picture. Nothing here drives the chart.

Siri should not wait for the chart. The call starts in the background; a
refusal that comes back within :data:`HANDOFF_SECONDS` (sign-in expired, not
enough balance, no such display) is spoken, and otherwise the hand-off is
spoken at once - "Chart PLTR at half scale sent to Mac-mini. Good luck." -
while the call finishes on its own and its outcome is logged.

When the sign-in has expired the owner hears so, and one renewal runs in the
background: a fresh ``chart_request_npub_proof`` DM, then
``chart_receive_npub_proof`` on a bounded, slowing schedule until they answer,
which proves the npub into this Mac's connection again. The nsec is never asked for.

Stdlib only (the Keychain behind a lazy import), like the relay.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable

from . import config, courierlink, holder, keystore, mcpclient, recent, requestlog

ERR = "ERR "
#: How long a spoken reply waits for an early refusal before handing off.
HANDOFF_SECONDS = 3.0
#: "read" is answered with what the chart shows, so it may wait longer.
READ_SECONDS = 25.0
#: Bounds a cold operator plus the relay's own wait; the reply never waits on it.
CALL_TIMEOUT = 60.0
AS_IS = {"", "as is", "asis"}

#: What the SDK answers when the connection does not (or no longer) prove the npub.
PROOF_CODES = frozenset({"proof_missing", "proof_required", "proof_refresh_needed", "proof_invalid"})
EXPIRED = ERR + "Your ChartRemotely sign-in expired. Answer the DM on your phone to renew."
REASON = "Your Mac's ChartRemotely voice control needs you to sign in again."
#: Seconds between looks for the owner's reply: quick at first, then patient;
#: an hour in all (it was about half an hour), matching the hour a courier
#: request and its link stay answerable, then the renewal gives up until the
#: next command. A link that expires sooner is replaced by a fresh request.
RENEW_DELAYS = (15.0,) * 4 + (30.0,) * 6 + (60.0,) * 56
#: Fresh requests one renewal may open when the link it holds has expired.
MAX_REISSUES = 3
#: The one receive answer that means "not yet" rather than "stop".
NOT_YET = "courier_not_found"


# -- what a spoken command asks of the operator ----------------------------------

def tool_for(command: str) -> tuple[str, dict] | str:
    """The priced tool and its arguments for one command, or an ERR sentence.

    ``set TICKER | scale`` -> chart_show_chart; ``read`` -> chart_read_chart;
    a bare name -> chart_show_chart with that name. ``snapshot`` has a
    priced tool, but a picture cannot be spoken: it is refused here.
    """
    verb, _, rest = command.partition(" ")
    verb = verb.lower()
    if verb == "set":
        ticker, _, scale = rest.partition("|")
        scale = scale.strip()
        return "chart_show_chart", {"security": ticker.strip(),
                                    "scale": "" if scale.lower() in AS_IS else scale}
    if verb == "read":
        return "chart_read_chart", {}
    if verb == "snapshot":
        return ERR + "A picture cannot be spoken. See your screens at chartremotely.tollbooth-dpyc.com."
    return "chart_show_chart", {"security": command, "scale": ""}


def handoff(args: dict, where: str) -> str:
    """What to say once a chart change is on its way: what, and where to."""
    at = f" at {args['scale']} scale" if args.get("scale") else ""
    return f"Chart {args['security']}{at} sent to {where or 'this Mac'}. Good luck."


def refusal(payload: dict) -> str | None:
    """The operator's reason for refusing, when it refused; else None."""
    if payload.get("success") is False or payload.get("ok") is False or payload.get("error"):
        return str(payload.get("error") or payload.get("result") or "the operator refused")
    return None


# -- the call -----------------------------------------------------------------------

def _call(base: str, npub: str, tool: str, args: dict) -> dict:
    """One tool call over this Mac's connection for ``npub``. Never raises: an
    unreachable operator is an ``error`` payload."""
    try:
        return mcpclient.Client(base, timeout=CALL_TIMEOUT, bearer=holder.bearer(base, npub)).call(tool, args)
    except holder.HolderError as exc:
        return {"success": False, "error": str(exc)}
    except keystore.KeystoreError:
        return {"success": False, "error": "The Keychain would not give me your ChartRemotely sign-in."}
    except mcpclient.McpError as exc:
        return {"success": False, "error": str(exc)}
    except Exception as exc:  # noqa: BLE001 - a background call must never kill the listener
        return {"success": False, "error": f"the call failed: {type(exc).__name__}"}


def send(command: str, where: str, cfg: dict | None = None) -> str:
    """Ask the operator's priced tool for one command, for the display named ``where``.

    Returns the sentence to speak. Never raises.
    """
    cfg = cfg or config.load()
    base = (cfg.get("operator_url") or "").rstrip("/")
    agent_id, npub = cfg.get("agent_id"), cfg.get("owner_npub")
    if not (base and agent_id):
        return ERR + "This Mac is not paired, so it cannot change a chart. Run chartremotely setup."
    if not npub:
        return ERR + "This Mac does not know whose display it is. Run chartremotely setup."
    # The Shortcut splices this Mac's own replies ("PLTR\n") into the command.
    wanted = " ".join((where or "").split())
    command = " ".join((command or "").split())
    mapped = tool_for(command)
    if isinstance(mapped, str):
        return mapped
    tool, args = mapped
    envelope = {**args, "display": wanted or agent_id, "npub": npub}
    box: dict = {}
    done = threading.Event()

    def work() -> None:
        payload = _call(base, npub, tool, envelope)
        box["payload"] = payload
        settle(base, npub, tool, wanted, payload)
        if tool == "chart_show_chart" and refusal(payload) is None \
                and payload.get("error_code") not in PROOF_CODES:
            recent.remember(args["security"])
        done.set()

    threading.Thread(target=work, name=f"call-{tool}", daemon=True).start()
    if not done.wait(READ_SECONDS if tool == "chart_read_chart" else HANDOFF_SECONDS):
        return handoff(args, wanted) if tool == "chart_show_chart" else \
            f"Reading {wanted or 'this Mac'}; the answer is taking a while."
    payload = box["payload"]
    if payload.get("error_code") in PROOF_CODES:
        return EXPIRED
    if (why := refusal(payload)) is not None:
        return ERR + why.removeprefix(ERR)
    if tool == "chart_read_chart":
        return str(payload.get("result") or "")
    return handoff(args, wanted)


def settle(base: str, npub: str, tool: str, where: str, payload: dict) -> None:
    """Log how a call ended (no arguments) and renew an expired sign-in."""
    if payload.get("error_code") in PROOF_CODES:
        renew(base, npub)
    requestlog.outcome("serve", tool, where, refusal(payload))


# -- renewing an expired sign-in ------------------------------------------------------

_renewing = threading.Lock()


def renew(base: str, npub: str, sleep: Callable[[float], None] = time.sleep) -> bool:
    """Start one background renewal; False when one is already under way."""
    if not _renewing.acquire(blocking=False):
        return False
    threading.Thread(target=_renew, args=(base, npub, sleep), name="renew-sign-in", daemon=True).start()
    return True


def _request_proof(base: str, npub: str) -> tuple[str, float | None] | None:
    """Open a proof request and show its courier link. ``(phrase, link expiry)``,
    or None when no request was sent."""
    sent = _call(base, npub, "chart_request_npub_proof", {"patron_npub": npub, "reason": REASON})
    phrase = sent.get("nonce")
    if not phrase:
        requestlog.outcome("serve", "renew", "", refusal(sent) or "no proof request was sent")
        return None
    url = sent.get("courier_url")
    if not url:
        return phrase, None
    courierlink.announce(url)
    return phrase, courierlink.expires_at(url)


def _renew(
    base: str, npub: str, sleep: Callable[[float], None],
    now: Callable[[], float] = time.time,
) -> None:
    try:
        sent = _request_proof(base, npub)
        if sent is None:
            return
        phrase, expires = sent
        reissues = 0
        delays = iter(RENEW_DELAYS)
        while True:
            delay = next(delays, None)
            if delay is None:
                requestlog.outcome("serve", "renew", "", "the DM was not answered in time")
                return
            sleep(delay)
            if expires is not None and now() >= expires and reissues < MAX_REISSUES:
                # The link (and the request DM behind it) has expired: polling it
                # again cannot succeed. Open a fresh request instead.
                sent = _request_proof(base, npub)
                if sent is None:
                    return
                phrase, expires = sent
                reissues += 1
                continue
            got = _call(base, npub, "chart_receive_npub_proof", {"patron_npub": npub, "nonce": phrase})
            if got.get("success") is not False and not got.get("error"):
                # Proven into this Mac's connection; nothing to keep here.
                requestlog.outcome("serve", "renew", "", None)
                return
            if got.get("error_code") not in (NOT_YET, None):
                requestlog.outcome("serve", "renew", "", refusal(got))
                return
    except Exception as exc:  # noqa: BLE001 - renewal must never take the listener down
        requestlog.outcome("serve", "renew", "", f"renewal failed: {type(exc).__name__}")
    finally:
        _renewing.release()

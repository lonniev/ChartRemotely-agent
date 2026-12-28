"""Wait on the operator's stored Nostr wake, then poll.

The operator no longer holds ``POST /agent/poll`` open. When a command is
queued it publishes a signed, replaceable kind-30078 event whose only
meaning is "poll now". This module names the topic and the relays, then
hands the subscription to ``tollbooth.wake.WakeListener``.

The ping carries no command and no secret. Verification, reconnect
re-reads, duplicate suppression, and expiry all live in the shared
listener. There is no fallback poll: if the relays cannot carry the
signal, the wake did not happen.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Any

from . import config

#: NIP-78 application-specific data; parameterized-replaceable (NIP-33).
WAKE_KIND = 30078
WAKE_TOPIC_PREFIX = "chartremotely"


def topic_for(agent_id: str) -> str:
    """The ``d`` tag one agent listens for: ``chartremotely:<agent_id>``."""
    return f"{WAKE_TOPIC_PREFIX}:{agent_id}"


def parse_wake(raw: object, agent_id: str) -> dict[str, Any] | None:
    """Normalise a ``wake`` object from collect or poll. None if unusable as a hint.

    A dict is still returned when the operator omitted its public key: the
    caller can see that this is a wake-capable server, but must not treat
    any ping as authentic.
    """
    del agent_id  # the topic is derived from the paired id, not from the hint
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
    return {
        "operator_pubkey": pubkey,
        "relays": relays,
    }


def can_subscribe(spec: dict[str, Any] | None) -> bool:
    """True when we can name the operator key the listener will verify."""
    return bool(spec and spec.get("operator_pubkey"))


def listen_relays(relays: Sequence[str] | None) -> list[str] | None:
    """Relays for ``WakeListener``.

    ``None`` means the listener's own default set, which already skips
    ``relay.snort.social``. A bootstrap or config list is filtered the
    same way so a short-idle relay cannot sneak onto the subscription.
    An empty result after filtering falls back to those defaults.
    """
    if not relays:
        return None
    from tollbooth.wake import subscription_relays

    chosen = subscription_relays(list(relays))
    return chosen or None


def remember(spec: dict[str, Any] | None) -> None:
    """Persist the operator key and relays so a restart can subscribe at once."""
    if not can_subscribe(spec):
        return
    assert spec is not None
    changes: dict[str, Any] = {"operator_pubkey": spec["operator_pubkey"]}
    if spec.get("relays"):
        changes["wake_relays"] = list(spec["relays"])
    config.update(**changes)


def stored_spec() -> dict[str, Any] | None:
    """The wake identity saved from the last collect or poll, if any."""
    cfg = config.load()
    pubkey = cfg.get("operator_pubkey") or ""
    if not isinstance(pubkey, str) or not pubkey:
        return None
    relays = cfg.get("wake_relays") or []
    if not isinstance(relays, list):
        relays = []
    return {
        "operator_pubkey": pubkey,
        "relays": [url for url in relays if isinstance(url, str)],
    }


def make_listener(agent_id: str, operator_pubkey: str, on_wake: Callable[..., Any],
                  relays: Sequence[str] | None = None):
    """A ``WakeListener`` for this agent. Caller starts and stops it."""
    from tollbooth.wake import WakeListener

    kwargs: dict[str, Any] = {}
    chosen = listen_relays(relays)
    if chosen is not None:
        kwargs["relays"] = chosen
    return WakeListener(
        operator_pubkey,
        topic_for(agent_id),
        on_wake,
        **kwargs,
    )

"""Put the Secure Courier link for a sign-in request where the owner can reach it.

A renewal used to say only "Answer the DM on your phone". When the DM does not
arrive, or arrives on a relay that loses it, the owner has no way to answer. The
operator's request already carries a ``courier_url``: a page that shows the
request and lets the owner answer it in a browser. This module shows that link
three ways, each best effort and none of them able to break a renewal:

* a line in the log (launchd sends stderr to the ChartRemotely log),
* a macOS notification,
* the clipboard.
"""

from __future__ import annotations

import subprocess
import sys
import time
from collections.abc import Callable
from urllib.parse import parse_qs, urlsplit

TITLE = "ChartRemotely sign-in"
TEXT = "Open this link to renew your ChartRemotely sign-in:"

Run = Callable[..., subprocess.CompletedProcess]


def expires_at(url: str) -> float | None:
    """The link's own expiry (Unix seconds), from its ``exp`` hint; None if it has none."""
    try:
        values = parse_qs(urlsplit(url).fragment).get("exp")
        return float(values[0]) if values else None
    except (ValueError, AttributeError):
        return None


def _log(message: str) -> None:
    try:
        print(f"{time.strftime('%Y-%m-%dT%H:%M:%S%z')} courier-link {message}",
              file=sys.stderr, flush=True)
    except (OSError, ValueError):
        pass


def _applescript_text(text: str) -> str:
    return text.replace("\\", "\\\\").replace('"', '\\"')


def notify(message: str, run: Run = subprocess.run) -> bool:
    """A macOS notification. False when osascript is missing or fails."""
    script = (f'display notification "{_applescript_text(message)}" '
              f'with title "{_applescript_text(TITLE)}"')
    try:
        return run(["osascript", "-e", script], capture_output=True, check=False).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def copy(text: str, run: Run = subprocess.run) -> bool:
    """Put ``text`` on the clipboard over a pipe, never on a command line."""
    try:
        run(["pbcopy"], input=text.encode(), check=True)
        return True
    except (OSError, subprocess.SubprocessError):
        return False


def announce(url: str, run: Run = subprocess.run) -> None:
    """Log the link, notify the owner and copy it. Never raises."""
    _log(f"courier_url={url}")
    notify(f"{TEXT} {url}", run)
    copy(url, run)

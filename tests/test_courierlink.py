"""The courier link of a sign-in request reaches the owner: log, notification, clipboard."""

import subprocess

from chartremotely import courierlink

URL = "https://courier.tollbooth-dpyc.com/#v=1&relay=wss%3A%2F%2Frelay.example&nonce=amber-door-7&exp=1800003600"


class FakeRun:
    def __init__(self, fail=()):
        self.calls = []
        self.fail = set(fail)

    def __call__(self, argv, **kwargs):
        self.calls.append((list(argv), kwargs.get("input")))
        if argv[0] in self.fail:
            raise FileNotFoundError(argv[0])
        return subprocess.CompletedProcess(argv, 0, b"", b"")

    def argv(self, program):
        return [a for a, _ in self.calls if a[0] == program]


def test_the_links_expiry_is_read_from_its_fragment():
    assert courierlink.expires_at(URL) == 1800003600.0


def test_a_link_without_an_expiry_or_a_broken_one_has_none():
    assert courierlink.expires_at("https://courier.example/#v=1&nonce=x") is None
    assert courierlink.expires_at("https://courier.example/#exp=soon") is None


def test_announce_logs_notifies_and_copies(capsys):
    run = FakeRun()
    courierlink.announce(URL, run)
    assert f"courier_url={URL}" in capsys.readouterr().err
    (osa,) = run.argv("osascript")
    assert osa[1] == "-e" and "display notification" in osa[2] and URL in osa[2]
    assert "ChartRemotely sign-in" in osa[2]
    assert (["pbcopy"], URL.encode()) in run.calls


def test_a_quote_in_the_link_cannot_break_the_applescript():
    run = FakeRun()
    courierlink.notify('say "hi" \\ bye', run)
    script = run.argv("osascript")[0][2]
    assert '\\"hi\\"' in script and "\\\\ bye" in script


def test_missing_tools_never_raise(capsys):
    run = FakeRun(fail={"osascript", "pbcopy"})
    courierlink.announce(URL, run)  # Linux, or a Mac without them
    assert URL in capsys.readouterr().err


def test_the_clipboard_goes_over_a_pipe_not_the_command_line():
    run = FakeRun()
    courierlink.copy(URL, run)
    (argv, stdin) = run.calls[0]
    assert argv == ["pbcopy"] and stdin == URL.encode()

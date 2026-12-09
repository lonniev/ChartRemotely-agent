"""A background renewal shows the courier link, and replaces it when it expires."""


import pytest
from test_patron import NPUB, FakeOperator

from chartremotely import config, courierlink, holder, mcpclient, patron

BASE = "https://op.test"


def link(exp):
    return f"https://courier.tollbooth-dpyc.com/#v=1&nonce=n&exp={exp}"


@pytest.fixture
def operator(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(config, "CONFIG_PATH", tmp_path / "config.json")
    fake = FakeOperator()
    monkeypatch.setattr(mcpclient, "Client", fake.client)
    monkeypatch.setattr(holder, "bearer", lambda base, npub: "b")
    shown = []
    monkeypatch.setattr(courierlink, "announce", lambda url, run=None: shown.append(url))
    fake.shown = shown
    return fake


def renew(sleep=lambda _s: None, now=lambda: 0.0):
    patron._renewing.acquire()
    patron._renew(BASE, NPUB, sleep, now)


NOT_YET = {"success": False, "error_code": "courier_not_found", "error": "No reply found"}


def test_the_renewal_schedule_covers_an_hour():
    assert sum(patron.RENEW_DELAYS) == 3600.0


def test_the_link_is_shown_once_when_the_request_is_sent(operator):
    operator.answers["chart_request_npub_proof"] = {"success": True, "nonce": "n", "courier_url": link(10**10)}
    operator.answers["chart_receive_npub_proof"] = [{"success": True}]
    renew()
    assert operator.shown == [link(10**10)]


def test_a_request_without_a_link_shows_nothing(operator):
    operator.answers["chart_receive_npub_proof"] = [{"success": True}]
    renew()
    assert operator.shown == []
    assert operator.tools().count("chart_request_npub_proof") == 1


def test_an_expired_link_is_replaced_by_a_fresh_request(operator, monkeypatch):
    monkeypatch.setattr(patron, "RENEW_DELAYS", (0.0,) * 3)
    clock = {"t": 100.0}
    operator.answers["chart_request_npub_proof"] = [
        {"success": True, "nonce": "old", "courier_url": link(150)},
        {"success": True, "nonce": "new", "courier_url": link(10**10)},
    ]
    operator.answers["chart_receive_npub_proof"] = [NOT_YET, {"success": True}]

    def sleep(_s):
        clock["t"] += 100.0  # the first wait carries us past the old link's expiry (150)

    renew(sleep, lambda: clock["t"])
    requests = [a for t, a in operator.calls if t == "chart_request_npub_proof"]
    receives = [a["nonce"] for t, a in operator.calls if t == "chart_receive_npub_proof"]
    assert len(requests) == 2, "one fresh request once the link expired"
    assert receives == ["new", "new"], "the expired request is never polled again"
    assert operator.shown == [link(150), link(10**10)]


def test_reissues_are_capped(operator, monkeypatch):
    monkeypatch.setattr(patron, "RENEW_DELAYS", (0.0,) * 12)
    operator.answers["chart_request_npub_proof"] = {"success": True, "nonce": "n", "courier_url": link(1)}
    operator.answers["chart_receive_npub_proof"] = [NOT_YET]
    renew(now=lambda: 10**9)  # every link is already expired
    assert operator.tools().count("chart_request_npub_proof") == 1 + patron.MAX_REISSUES


def test_a_link_that_has_not_expired_is_not_replaced(operator, monkeypatch):
    monkeypatch.setattr(patron, "RENEW_DELAYS", (0.0,) * 4)
    operator.answers["chart_request_npub_proof"] = {"success": True, "nonce": "n", "courier_url": link(10**10)}
    operator.answers["chart_receive_npub_proof"] = [NOT_YET]
    renew(now=lambda: 0.0)
    assert operator.tools().count("chart_request_npub_proof") == 1
    assert operator.tools().count("chart_receive_npub_proof") == 4

"""D-ATIS: parsing, requests and limits, and that it can't disturb a check."""
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
import requests

from pretrip import alert_format, atis_parse, checks, datis, significant
from test_alert_format import rep  # noqa: F401  (a full sample report)
from test_app import add, client  # noqa: F401

ATL = "ATL ARR INFO K 1852Z. 27010KT 10SM SCT040. ARR EXPECT VIS OR ILS APCH RY 8L, 9R, 10. RWY 9L PAPI OTS."
BOS = "BOS ATIS INFO B 1654Z. 04012KT 10SM A3021. ARRIVALS EXPECT ILS RWY 27L. DEPARTING RWY 4R, 09. RWY 33L CLSD."


class Reply:
    def __init__(self, data=None, status=200, headers=None):
        self.data, self.status_code, self.headers = data, status, headers or {}

    def json(self):
        return json.loads(json.dumps(self.data))


def item(text, kind="combined", code="B", time="0754", updated="2027-01-15T07:55:00.1234567Z"):
    return {"airport": "KBOS", "type": kind, "code": code, "datis": text, "time": time, "updatedAt": updated}


@pytest.fixture
def api(monkeypatch):
    """Fake atis.info: api.reply is an answer or an exception; api.calls the requests."""
    a = SimpleNamespace(reply=Reply([item(BOS)]), calls=[], now=1_800_000_000.0)  # 2027-01-15 0800Z

    def get(url, headers, timeout):
        a.calls.append((url, headers))
        if isinstance(a.reply, Exception):
            raise a.reply
        return a.reply

    monkeypatch.setattr(datis, "_get", get)
    monkeypatch.setattr(datis.time, "time", lambda: a.now)
    return a


@pytest.mark.parametrize("text, arr, dep", [
    (BOS, ["27L"], ["4R", "9"]),
    (ATL, ["8L", "9R", "10"], []),
    ("ARR RWY 26R, DEP RWY 26L", ["26R"], ["26L"]),
    ("LANDING AND DEPARTING RWY 30L, 30R", ["30L", "30R"], ["30L", "30R"]),
    ("LNDG RWY 26R 27L 28 DEPG RWY 26L 27R", ["26R", "27L", "28"], ["26L", "27R"]),
    ("SIMUL VISUAL APCHS RWY 28L AND R IN USE. DEPARTING RWYS 1L, 1R", ["28L", "28R"], ["1L", "1R"]),
    ("RWYS 1L AND 1R FOR DEPARTURE", [], ["1L", "1R"]),
    ("DEPS RNAV OFF THE GROUND RWY 26L", [], ["26L"]),
    ("LNDG 36L/C/R", ["36L", "36C", "36R"], []),
    ("RWY 27 IN USE", ["27"], ["27"]),
    ("RWY 8L/26R OPEN FOR ARRIVALS", [], []),
    ("ARRIVALS HOLD SHORT RWY 4. DEP RWY 9 CLSD", [], []),
    ("RWY 9. 27010KT 10SM", [], []),
    ("", [], []),
    # Wording seen on atis.info, 2026-12-22.
    ("SIMULTANEOUS APCHS IN USE VIS 8L, VIS 9R, VIS 10", ["8L", "9R", "10"], []),
    ("ILS 33L, VA 33R, DEP 27", ["33L", "33R"], ["27"]),
    ("DEPG RUNWAY 3 4 LEFT", [], ["34L"]),
    ("LANDING AND DEPARTING RY 8 AND R Y 14", ["8", "14"], ["8", "14"]),
    ("SIMUL VISUAL APCHS IN USE, LNDG RWYS 35L AND RIGHT", ["35L", "35R"], []),
    ("EXPECT ILS TO RWYS, 13R, 18R", ["13R", "18R"], []),
    ("ARVNG AND DEPG RWY 26 AND RWY 33", ["26", "33"], ["26", "33"]),
    ("LNDG/DEPG RWYS 4/8 EXP ILS OR VISUAL APCH", ["4", "8"], ["4", "8"]),
    ("LANDING AND DEPARTING 34, 29", ["34", "29"], ["34", "29"]),
    ("RMK SFC VIS 1 1/2 SLP087", [], []),
    ("NO CAT 3 RUNWAY 30", [], []),
    ("RWY 35L CONDITION CODE 5 5 5 AT 1300Z", [], []),
    ("LDA RWY 12 TO HOLD SHORT OF RWY 9 IS 8100FT", [], []),
    # ORD, 2026-12-22: 28C was closed.
    ("ARR EXP ILS RWY 27C APCH, ILS RWY 27R APCH. RWY 28C ARR PLAN TO H/S OF TWY Z, 9 THSD FT AVBL", ["27C", "27R"], []),
])
def test_runways(text, arr, dep):
    out = atis_parse.parse(text)
    assert (out["arrivals"], out["departures"]) == (arr, dep)


def test_approaches():
    out = atis_parse.parse("APCH IN USE ILS RWY 22L, RNAV Z RWY 22R, DEPTG RWY 31L")
    assert out["approaches"] == [{"runway": "22L", "types": ["ILS"]}, {"runway": "22R", "types": ["RNAV"]}]
    assert out["departures"] == ["31L"]
    assert atis_parse.parse(ATL)["approaches"][0] == {"runway": "8L", "types": ["VISUAL", "ILS"]}


def test_patterns_from_config():
    text = "INBOUNDS PRM RWY 9"
    assert atis_parse.parse(text)["arrivals"] == []
    p = {"arrival": r"\bINBOUNDS\b", "approaches": {"PRM": r"\bPRM\b"}}
    assert atis_parse.parse(text, p) == {"arrivals": ["9"], "departures": [],
                                         "approaches": [{"runway": "9", "types": ["PRM"]}]}
    # A broken pattern falls back to the default.
    assert atis_parse.parse("LNDG RWY 9", {"arrival": "("})["arrivals"] == ["9"]


def test_report_request_and_cache(api):
    r = datis.report("KBOS", "arrival", {})
    assert (r["status"], r["letter"], r["time"], r["text"], r["freshness"]) == ("ok", "B", "0754Z", BOS, "Current")
    assert r["runways"]["arrivals"] == ["27L"]
    url, headers = api.calls[0]
    assert url == "https://atis.info/api/KBOS" and "@" not in headers["User-Agent"]
    datis.report("KBOS", "departure", {})
    assert len(api.calls) == 1            # both roles share one answer
    api.now += 11 * 60
    datis.report("KBOS", "arrival", {})
    assert len(api.calls) == 2


def test_separate_arrival_and_departure(api):
    dep = item("ATL DEP INFO M 1850Z. DEPG RWY 8R", "dep", "M")
    api.reply = Reply([item(ATL, "arr", "K"), dep])
    assert datis.report("KATL", "arrival", {})["letter"] == "K"
    d = datis.report("KATL", "departure", {})
    assert (d["letter"], d["runways"]["departures"]) == ("M", ["8R"])
    datis.clear()
    api.reply = Reply([dep])
    assert datis.report("KATL", "arrival", {})["note"] == "only the departure ATIS is available"


def z(text):
    return datetime.strptime(f"2027-01-{text}+0000", "%Y-%m-%d %H%M%z").timestamp()


@pytest.mark.parametrize("atis, now, status", [
    ("1254", "15 1300", "Current"),
    ("1254", "15 1349", "Current"),
    ("1250", "15 1349", "Current"),
    ("1254", "15 1350", "Update pending"),
    ("1254", "15 1359", "Update pending"),
    ("1254", "15 1400", "Expired"),
    ("1354", "15 1354", "Current"),
    ("1351", "15 1350", "Current"),          # their clock slightly ahead
    ("1325", "15 1349", "Current"),          # mid-hour update
    ("1325", "15 1355", "Update pending"),
    ("1345", "15 1405", "Update pending"),   # past :00 but only 20 min old
    ("1345", "15 1445", "Update pending"),
    ("1345", "15 1446", "Expired"),
    ("1154", "15 1355", "Expired"),          # two hours back, inside :50-:00
    ("2354", "16 0010", "Current"),          # Zulu day rollover
    ("2354", "16 0055", "Update pending"),
    ("2354", "16 0100", "Expired"),
    ("2254", "15 2355", "Update pending"),
    ("2254", "16 0000", "Expired"),
    ("0551", "15 1310", "Expired"),
    ("2561", "15 1310", None), ("", "15 1310", None), (None, "15 1310", None),
])
def test_freshness(atis, now, status):
    assert datis.freshness(datis.issued_at(atis, None, z(now)), z(now), datis.DEFAULTS) == status


def test_freshness_more_than_a_day_old():
    at = datis.issued_at("1254", "2027-01-13T12:56:00Z", z("15 1300"))
    assert at == z("13 1254")
    assert datis.freshness(at, z("15 1300"), datis.DEFAULTS) == "Expired"


def test_freshness_cutoffs_from_config():
    s = dict(datis.DEFAULTS, new_hour_minute=45, expired_minute=10)
    at = datis.issued_at("1247", None, z("15 1344"))
    assert [datis.freshness(at, z(f"15 {t}"), s) for t in ("1344", "1345", "1409", "1410")] == \
        ["Current", "Update pending", "Update pending", "Expired"]
    s = dict(datis.DEFAULTS, new_hour_minute="x")   # nonsense: the default is used
    assert datis.freshness(z("15 1254"), z("15 1350"), s) == "Update pending"


def test_asked_again_soon_while_not_current(api):
    api.reply = Reply([item(BOS, time="0654")])     # it is 0800Z: expired
    assert datis.report("KBOS", "arrival", {})["age"] == "1h 06m"
    api.now += 60
    datis.report("KBOS", "arrival", {})
    assert len(api.calls) == 1
    api.reply = Reply([item(BOS, time="0758")])
    api.now += 61
    assert datis.report("KBOS", "arrival", {})["freshness"] == "Current"
    api.now += 5 * 60
    datis.report("KBOS", "arrival", {})
    assert len(api.calls) == 2


def test_status_moves_on_while_cached(api):
    api.now = z("15 0849")
    assert datis.report("KBOS", "arrival", {})["freshness"] == "Current"
    api.now = z("15 0850")
    assert datis.report("KBOS", "arrival", {})["freshness"] == "Update pending"
    assert len(api.calls) == 1


def test_no_datis_is_remembered(api):
    for reply in (Reply({"error": "No results found"}, status=404), Reply([])):
        datis.clear()
        api.calls.clear()
        api.reply = reply
        assert datis.report("KXYZ", "arrival", {})["status"] == "none"
        assert datis.report("KXYZ", "arrival", {})["note"] == "no D-ATIS available"
        assert len(api.calls) == 1


def test_unknown_provider(api):
    r = datis.report("KBOS", "arrival", {"atis": {"provider": "nope"}})
    assert r["status"] == "unavailable" and "nope" in r["note"] and not api.calls


def test_retry_after_is_honored(api):
    api.reply = Reply(status=429, headers={"Retry-After": "300"})
    assert datis.report("KBOS", "arrival", {})["status"] == "unavailable"
    api.reply = Reply([item(BOS)])
    api.now += 299
    assert "rate limit" in datis.report("KATL", "arrival", {})["note"]
    assert len(api.calls) == 1
    api.now += 2
    assert datis.report("KATL", "arrival", {})["status"] == "ok"
    assert datis._retry_after("Fri, 15 Jan 2027 08:01:00 GMT", 1_800_000_000) == 60


def test_outage_costs_one_request_and_shows_last_copy(api):
    datis.report("KBOS", "arrival", {})
    api.now += 11 * 60
    api.reply = requests.ConnectTimeout("x")
    r = datis.report("KBOS", "arrival", {})
    assert r["status"] == "ok" and r["note"].startswith("last copy")
    assert datis.report("KATL", "arrival", {})["status"] == "unavailable"
    assert len(api.calls) == 2
    api.now += 90 * 60
    assert datis.report("KBOS", "arrival", {})["status"] == "unavailable"


def test_own_limits_and_24_hours(api):
    for i in range(30):
        datis.report(f"KA{i:02d}", "arrival", {})
    assert len(api.calls) == datis.PER_MINUTE
    for i in range(1100):
        api.now += 60
        datis.report(f"K{i:04d}", "arrival", {})
    assert len(api.calls) == datis.PER_DAY
    api.now += datis.MAX_KEEP
    datis.purge()
    assert not datis._cache


@pytest.mark.parametrize("bad", [Reply([1]), Reply(["text"]), Reply({"a": 1}), Reply(status=500), Reply(status=403),
                                 Reply(status=302), requests.ReadTimeout("x"), RuntimeError("x")])
def test_bad_answers_never_raise(api, bad):
    api.reply = bad
    r = datis.report("KBOS", "arrival", {})
    assert r["status"] in ("none", "unavailable")


def leg(hours):
    return SimpleNamespace(origin="ATL", dest="BOS", key="k",
                           dep=datetime.now(timezone.utc) + timedelta(hours=hours))


def test_only_asked_when_wanted(monkeypatch):
    calls = []
    monkeypatch.setattr(datis, "report", lambda *a: calls.append(a[:2]) or {})
    assert checks.atis(leg(13), {}) is None
    assert checks.atis(leg(1), {"atis": {"enabled": False}}) is None
    assert not calls
    checks.atis(leg(1), {})
    assert calls == [("KATL", "departure"), ("KBOS", "arrival")]


def test_alert_line_and_nothing_else_changes(rep, api):  # noqa: F811
    before, sig = alert_format.body(rep), significant.signature(rep)
    rep["atis"] = {"destination": datis.report("KRSW", "arrival", {}),
                   "departure": datis.report("KATL", "departure", {})}
    lines = alert_format.body(rep).split("\n")
    # The whole broadcast at both airports.
    head = " ATIS B 0754Z, Current at 0800Z (supplemental):"
    new = [head, " " + rep["atis"]["destination"]["text"]]
    assert [x for x in lines if "ATIS" in x] == new * 2
    assert lines.index(new[0]) > lines.index("RSW Weather:")
    assert "\n".join(x for x in lines if x not in new) == before
    assert {**significant.signature(rep), "atis": {}} == sig
    assert alert_format.title(rep) and not rep["errors"]
    rep["atis"]["destination"]["freshness"] = datis.EXPIRED
    assert " ATIS B 0754Z, EXPIRED at 0800Z (supplemental):\n" in alert_format.body(rep)
    rep["atis_in_alert"] = False
    assert alert_format.body(rep) == before
    rep["atis_in_alert"] = True
    rep["atis"]["destination"].update(status="unavailable", note="x")
    assert alert_format.body(rep).count(head) == 1


def test_page(client, monkeypatch):  # noqa: F811
    from zoneinfo import ZoneInfo
    monkeypatch.setattr(datis, "_get", lambda url, *a:
                        Reply([item(BOS + " <b>", time=f"{datetime.now(timezone.utc):%H%M}")]) if url.endswith("/KDEN") else Reply(status=404))
    soon = datetime.now(ZoneInfo("America/New_York")) + timedelta(hours=1)
    add(client, soon, arr=(soon + timedelta(hours=1)).strftime("%H:%M"))
    page = client.get("/?all=1").get_data(as_text=True)
    assert "D-ATIS DEN (destination)" in page and '<span class="badge OK">Current</span>' in page and "<b>27L</b> (ILS)" in page
    assert "&lt;b&gt;" in page and 'href="https://atis.info"' in page
    assert "no D-ATIS available" in page and "Check failed" not in page

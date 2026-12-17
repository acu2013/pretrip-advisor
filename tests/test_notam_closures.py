"""NOTAMs for a runway (or airport) that is closed anyway are hidden from
the flagged list and the alert, closures stand out, and the approach
checks are unchanged."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import yaml

from pretrip import checks, notams, rules

CFG = yaml.safe_load(open("config.yaml"))["notams"]
ETA = datetime(2026, 12, 23, 22, 30, tzinfo=timezone.utc)
START, END = ETA - timedelta(hours=1), ETA + timedelta(hours=1)
DAY = ("2026-12-23T00:00:00.000Z", "2026-12-24T00:00:00.000Z")


def feature(text, number, start=DAY[0], end=DAY[1]):
    return {"type": "Feature", "properties": {"coreNOTAMData": {"notam": {
        "number": number, "text": text, "effectiveStart": start, "effectiveEnd": end}}}}


def raw(*items):
    out = []
    for i, it in enumerate(items):
        text, *times = it if isinstance(it, tuple) else (it,)
        out.append(notams.normalize(feature(text, f"12/{i:03}", *times)))
    return out


def split(*items):
    shown, hidden = notams.hide_under_closures(notams.classify(raw(*items), ETA, CFG), START, END)
    return [h["text"] for h in shown], {h["text"]: h["hidden_by"] for h in hidden}


HNL = ["RWY 08L/26R CLSD", "NAV ILS RWY 08L U/S", "RWY 08L ALSF2 U/S",
       "RWY 26R RVR U/S", "RWY 08L TDZ LGT U/S", "RWY 26R THR DSPLCD 1000FT",
       "NAV ILS RWY 04R U/S", "RWY 08R ALSF2 U/S", "SVC FUEL JET A NOT AVBL"]


def test_hnl_closed_runway_items_hidden():
    shown, hidden = split(*HNL)
    assert set(shown) == {"RWY 08L/26R CLSD", "RWY 08R ALSF2 U/S", "NAV ILS RWY 04R U/S",
                          "SVC FUEL JET A NOT AVBL"}
    assert set(hidden) == {"NAV ILS RWY 08L U/S", "RWY 08L ALSF2 U/S", "RWY 26R RVR U/S",
                           "RWY 08L TDZ LGT U/S", "RWY 26R THR DSPLCD 1000FT"}
    assert set(hidden.values()) == {"RWY 8L/26R closed"}


def test_one_end_named_covers_reciprocal():
    shown, hidden = split("RWY 8L CLSD", "NAV ILS RWY 26R U/S", "NAV ILS RWY 26L U/S",
                          "NAV ILS RWY 8R U/S", "NAV ILS RWY 8 U/S")
    assert set(hidden) == {"NAV ILS RWY 26R U/S"}
    assert "NAV ILS RWY 8 U/S" in shown and "NAV ILS RWY 26L U/S" in shown


def test_notam_naming_an_open_runway_too_stays():
    shown, hidden = split("RWY 08L/26R CLSD", "RWY 08L/26R AND RWY 08R/26L RVR U/S")
    assert not hidden


def test_no_runway_named_stays():
    shown, hidden = split("RWY 08L/26R CLSD", "NAV ILS U/S")
    assert not hidden


def test_partial_closures_hide_nothing():
    for closure in ["RWY 08L FIRST 1000FT CLSD", "RWY 08L/26R CLSD 0200-0400 DLY",
                    "RWY 08L/26R CLSD TO ACFT WINGSPAN MORE THAN 118FT",
                    "RWY 08L/26R CLSD EXC PPR", "RWY 08L/26R CLSD FOR ARR",
                    "RWY 08L/26R CLSD MON-FRI"]:
        shown, hidden = split(closure, "NAV ILS RWY 08L U/S")
        assert not hidden, closure
        assert "NAV ILS RWY 08L U/S" in shown


def test_closure_except_crossing_still_closed():
    _, hidden = split("RWY 08L/26R CLSD EXC XNG", "NAV ILS RWY 08L U/S")
    assert hidden == {"NAV ILS RWY 08L U/S": "RWY 8L/26R closed"}


def test_closure_not_covering_whole_window_hides_nothing():
    # Runway reopens 30 min before ETA (window runs to ETA+60).
    reopens = (ETA + timedelta(minutes=30)).isoformat()
    shown, hidden = split(("RWY 08L/26R CLSD", DAY[0], reopens), "NAV ILS RWY 08L U/S")
    assert not hidden and len(shown) == 2


def test_airport_closed_hides_everything_else():
    shown, hidden = split("AD AP CLSD", "RWY 08L/26R CLSD", "NAV ILS RWY 04R U/S",
                          "SVC FUEL JET A NOT AVBL", "SVC TWR OPS HR CHANGED")
    assert shown == ["AD AP CLSD"]
    assert set(hidden.values()) == {"airport closed"} and len(hidden) == 4


def test_partial_airport_closure_hides_nothing():
    for text in ["AD AP CLSD EXC PPR", "AD AP CLSD 0800-1400 DLY", "AD AP CLSD TO F-35 OPS"]:
        shown, hidden = split(text, "NAV ILS RWY 04R U/S")
        assert not hidden, text


def test_closure_flag():
    hits = {h["text"]: h for h in notams.classify(raw(
        "AD AP CLSD", "RWY 9 CLSD", "RWY 9 FIRST 1000FT CLSD", "NAV ILS RWY 9 U/S"), ETA, CFG)}
    assert hits["AD AP CLSD"]["closure"] and hits["RWY 9 CLSD"]["closure"]
    assert not hits["RWY 9 FIRST 1000FT CLSD"]["closure"]
    assert not hits["NAV ILS RWY 9 U/S"]["closure"]


def test_approach_checks_unchanged():
    # The ILS outage on the closed runway still knocks the approach out,
    # and ILS 04R is still out too.
    ns = raw(*HNL)
    aff, _ = rules.approach_outages({"runway": "8L"}, ns, START, END, CFG)
    assert set(aff) == {"RWY 08L/26R CLSD", "NAV ILS RWY 08L U/S"}
    aff, _ = rules.approach_outages({"runway": "4R"}, ns, START, END, CFG)
    assert aff == ["NAV ILS RWY 04R U/S"]
    warn = rules.approach_warnings({"runway": "8L"}, ns, START, END, CFG)
    assert any("ALSF2" in w for w in warn)


def test_alert_text():
    leg = SimpleNamespace(flight="DL1", origin="LAX", dest="HNL", dep=ETA, arr=ETA,
                          dep_local=lambda: ETA, arr_local=lambda: ETA)
    shown, hidden = notams.hide_under_closures(notams.classify(raw(*HNL), ETA, CFG), START, END)
    rep = {"leg": leg, "weather": None, "metar": None, "takeoff": None, "atc": {},
           "errors": [], "notam_status": "ok", "notams": shown,
           "notams_hidden": {h["text"]: h["hidden_by"] for h in hidden}}
    text = checks.alert_text(rep)
    assert "\u26d4 CLOSED [runway closure] RWY 08L/26R CLSD" in text
    assert "ILS RWY 08L" not in text and "ALSF2 U/S" in text   # 08R ALS stays
    assert "5 NOTAMs for closed runways/airport not listed" in text
    assert "1. " not in text and "2. " not in text

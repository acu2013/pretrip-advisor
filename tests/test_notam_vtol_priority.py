"""VTOL-only NOTAMs / airport status items are ignored, and flagged NOTAMs
are listed in priority order."""
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
import yaml

from pretrip import atc, checks, notams

CFG = yaml.safe_load(open("config.yaml"))["notams"]
ETA = datetime(2026, 12, 23, 22, 30, tzinfo=timezone.utc)


def feature(text, number="12/001"):
    return {"type": "Feature", "properties": {"coreNOTAMData": {"notam": {
        "number": number, "text": text, "effectiveStart": "2026-12-23T00:00:00.000Z",
        "effectiveEnd": "2026-12-24T00:00:00.000Z"}}}}


def run(*texts, cfg=CFG):
    return notams.classify([notams.normalize(feature(t, f"12/{i:03}"))
                            for i, t in enumerate(texts)], ETA, cfg)


VTOL = [
    "AD AP CLSD TO V-22 VTOL",          # exact strings from KLAX / PHNL
    "AD AP CLSD TO F-35 VTOL",
    "AD AP CLSD TO MV-22",
    "AD AP CLSD TO F-35B STOVL OPS",
    "AD AP CLSD TO AV-8B",
    "AP CLSD TO VERTICAL TAKEOFF AND LANDING ACFT",
]


@pytest.mark.parametrize("text", VTOL)
def test_vtol_not_flagged(text):
    assert run(text) == []


def test_vtol_still_in_full_list():
    n = notams.normalize(feature("AD AP CLSD TO V-22 VTOL"))
    assert notams.active([n], ETA, ETA) == [n]


def test_vtol_ignored_with_older_config():
    cfg = {k: v for k, v in CFG.items() if k != "ignore"}
    assert run("AD AP CLSD TO F-35 VTOL", cfg=cfg) == []


@pytest.mark.parametrize("text", ["AD AP CLSD", "AD AP CLSD TO F-35 OPS", "RWY 4L/22R CLSD"])
def test_non_vtol_still_flagged(text):
    assert run(text)


def test_empty_ignore_turns_it_off():
    assert run("AD AP CLSD TO V-22 VTOL", cfg={**CFG, "ignore": []})


def test_vtol_ignored_in_airport_status():
    events = [{"airport": "HNL", "type": "Airport Closure", "details": "Reason: AD AP CLSD TO V-22 VTOL"},
              {"airport": "HNL", "type": "Ground Stop", "details": "Reason: WX"}]
    ignore = [p.pattern for p in notams.ignore_patterns(CFG)]
    assert [e["type"] for e in atc.for_airport(events, "HNL", ignore)] == ["Ground Stop"]


def test_priority_order():
    hits = run("STAR ANJLL FOUR ARRIVAL NA",               # SID/STAR
               "NAV ILS RWY 8L GP U/S",                    # approach
               "SVC FUEL JET A NOT AVBL",                  # other
               "RWY 8R THR DSPLCD 1000FT",                 # runway length
               "RWY 4L/22R CLSD",                          # runway closure
               "AD AP CLSD")                               # airport closure
    assert [h["priority"] for h in hits] == [1, 2, 3, 4, 5, 6]
    assert [h["group"] for h in hits] == ["Airport closures", "Runway closures",
                                          "Runway length changes", "Approach restrictions",
                                          "SID/STAR restrictions", "Other"]


def test_info_after_alerts_and_order_kept_within_group():
    hits = run("SVC TWR OPS HR CHANGED", "RWY 9 CLSD", "RWY 27 CLSD", "AD AP CLSD")
    assert [h["text"] for h in hits] == ["AD AP CLSD", "RWY 9 CLSD", "RWY 27 CLSD",
                                         "SVC TWR OPS HR CHANGED"]


def test_multi_category_takes_highest_group():
    h = run("RWY 9 FIRST 1000FT CLSD")[0]
    assert set(h["categories"]) >= {"runway_closure", "runway_length"}
    assert h["group"] == "Runway closures"


def test_custom_priority_and_implicit_other():
    cfg = {**CFG, "priority": [{"label": "Fuel", "categories": ["fuel"]}, "airport_closed"]}
    hits = run("AD AP CLSD", "RWY 9 CLSD", "SVC FUEL JET A NOT AVBL", cfg=cfg)
    assert [(h["priority"], h["group"]) for h in hits] == [
        (1, "Fuel"), (2, "Airport closed"), (3, "Other")]


def test_alert_text_grouped():
    leg = SimpleNamespace(flight="DL1", origin="LAX", dest="HNL", dep=ETA, arr=ETA,
                          dep_local=lambda: ETA, arr_local=lambda: ETA)
    rep = {"leg": leg, "weather": None, "metar": None, "takeoff": None, "atc": {},
           "errors": [], "notam_status": "ok",
           "notams": run("RWY 4L/22R CLSD", "AD AP CLSD TO V-22 VTOL", "NAV ILS RWY 8L GP U/S")}
    text = checks.alert_text(rep)
    assert "VTOL" not in text
    assert text.index(" Runway closures") < text.index("RWY 4L/22R CLSD") \
        < text.index(" Approach restrictions") < text.index("ILS RWY 8L")
    assert "2. " not in text and "4. " not in text

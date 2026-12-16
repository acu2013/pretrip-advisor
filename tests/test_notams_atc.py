from datetime import datetime, timezone
from pathlib import Path

import yaml

from pretrip import atc, notams

CFG = yaml.safe_load(open("config.yaml"))["notams"]
ETA = datetime(2026, 12, 23, 22, 30, tzinfo=timezone.utc)


def feature(text, start="2026-12-23T00:00:00.000Z", end="2026-12-24T00:00:00.000Z"):
    # Shape of a FAA GeoJSON NOTAM feature (properties.coreNOTAMData.notam).
    return {"type": "Feature", "properties": {"coreNOTAMData": {"notam": {
        "number": "12/001", "text": text, "effectiveStart": start, "effectiveEnd": end}}}}


def run(*feats):
    return notams.classify([notams.normalize(f) for f in feats], ETA, CFG)


def test_runway_closure():
    hits = run(feature("RWY 16L/34R CLSD"))
    assert hits[0]["categories"] == ["runway_closure"]


def test_taxiway_closure_not_flagged():
    assert run(feature("TWY B CLSD")) == []


def test_ils_and_glideslope():
    assert run(feature("NAV ILS RWY 35L GP U/S"))[0]["categories"] == ["ils_out"]
    assert run(feature("NAV ILS RWY 16R OTS"))[0]["categories"] == ["ils_out"]


def test_rwycc_threshold():
    assert run(feature("RWY 16L FICON 3/3/3 100 PCT 1/8IN DRY SN"))
    assert run(feature("RWY 16L FICON 5/5/5 100 PCT WET")) == []


def test_inactive_notam_skipped():
    assert run(feature("RWY 16L/34R CLSD", "2026-12-25T00:00:00.000Z", "2026-12-26T00:00:00.000Z")) == []


def test_perm_notam_kept():
    assert run(feature("RWY 16L/34R CLSD", end="PERM"))


def test_nas_status_parse():
    evs = atc.parse((Path(__file__).parent / "fixtures" / "nas_status.xml").read_text())
    den = atc.for_airport(evs, "DEN")
    assert den[0]["type"] == "Ground Delay Programs" and "snow" in den[0]["details"]
    atl = atc.for_airport(evs, "atl")[0]
    assert "Departure" in atl["details"] and "30 minutes" in atl["details"]
    assert atc.for_airport(evs, "SFO")[0]["type"] == "Ground Stops"
    assert atc.for_airport(evs, "MSP") == []


def test_ga_only_closure_ignored():
    evs = atc.parse((Path(__file__).parent / "fixtures" / "nas_status.xml").read_text())
    assert atc.for_airport(evs, "BOS")[0]["type"] == "Airport Closures"
    ignore = yaml.safe_load(open("config.yaml"))["atc"]["ignore_patterns"]
    assert atc.for_airport(evs, "BOS", ignore) == []
    assert atc.for_airport(evs, "DEN", ignore)  # real GDP still shown

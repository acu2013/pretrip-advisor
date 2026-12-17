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


def test_dme_and_marker_outages_are_not_ils_out():
    assert run(feature("NAV ILS RWY 09L DME U/S")) == []
    assert run(feature("NAV ILS RWY 28 IM U/S")) == []
    assert run(feature("NAV ILS RWY 9L U/S"))[0]["categories"] == ["ils_out"]
    assert run(feature("NAV ILS RWY 9L LOC/GP/DME OTS"))[0]["categories"] == ["ils_out"]
    assert run(feature("NAV ILS RWY 27L GLIDESLOPE UNUSABLE"))[0]["categories"] == ["ils_out"]


def test_chart_amendments_not_flagged():
    iap = ("IAP HARTSFIELD/JACKSON ATLANTA INTL, ATLANTA, GA.\n"
           "ILS PRM RWY 10 (CAT II-III), AMDT 5 ...\n"
           "ILS RWY 10 (SA CAT I) ... GLIDESLOPE UNUSABLE BLW 1200")
    assert run(feature(iap)) == []
    assert run(feature("IAP ATLANTA INTL\nILS OR LOC RWY 10, AMDT 5C ...\nRWY 10 CLSD TO LDG")) == []


def test_full_multiline_text_kept():
    text = "IAP ATLANTA INTL\nRNAV (GPS) Y RWY 08L, AMDT 4A...\nLNAV/VNAV DA 1516\n" + "X" * 400
    assert notams.normalize(feature(text))["text"] == text


def test_old_config_without_exclude_uses_defaults():
    old = {k: v for k, v in CFG.items() if k != "exclude"}
    old["categories"] = dict(CFG["categories"], ils_out=[
        r'\b(ILS|LOC|LOCALIZER|GS|GP|GLIDESLOPE|GLIDE PATH)\b[^.]*\b(U/S|OTS|UNUSABLE|UNSERVICEABLE|OUT OF SERVICE)\b'])
    n = [notams.normalize(feature("NAV ILS RWY 09L DME U/S")),
         notams.normalize(feature("IAP ATLANTA INTL\nILS OR LOC RWY 10, AMDT 5C ... GS UNUSABLE"))]
    assert notams.classify(n, ETA, old) == []
    assert notams.classify([notams.normalize(feature("NAV ILS RWY 9L GP U/S"))], ETA, old)

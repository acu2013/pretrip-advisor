"""NOTAM categories in config.yaml, checked against NOTAM text written the
way the FAA publishes it (domestic format, as the NMS-API returns it)."""
from datetime import datetime, timedelta, timezone

import pytest
import yaml

from pretrip import notams, rules

CFG = yaml.safe_load(open("config.yaml"))["notams"]
ETA = datetime(2026, 12, 23, 22, 30, tzinfo=timezone.utc)


def feature(text):
    return {"type": "Feature", "properties": {"coreNOTAMData": {"notam": {
        "number": "12/001", "text": text, "effectiveStart": "2026-12-23T00:00:00.000Z",
        "effectiveEnd": "2026-12-24T00:00:00.000Z"}}}}


def cats(text, cfg=CFG):
    hits = notams.classify([notams.normalize(feature(text))], ETA, cfg)
    return hits[0]["categories"] if hits else []


def severity(text):
    return notams.classify([notams.normalize(feature(text))], ETA, CFG)[0]["severity"]


@pytest.mark.parametrize("text,expected", [
    # Approach lights, TDZ / centerline lights, RVR
    ("RWY 26R ALSF2 U/S", ["approach_lighting"]),
    ("RWY 09L MALSR OTS", ["approach_lighting"]),
    ("RWY 27 SSALR UNUSABLE", ["approach_lighting"]),
    ("RWY 08L ALSF2 OPR AS SSALR", ["approach_lighting"]),
    ("RWY 18 ODALS U/S", ["approach_lighting"]),
    ("RWY 08L TDZ LGT U/S", ["runway_lighting"]),
    ("RWY 27R CL LGT OTS", ["runway_lighting"]),
    ("RWY 08L RVRT U/S", ["rvr_out"]),
    ("RWY 9 RVRR OTS", ["rvr_out"]),
    ("RWY 26L RVR MID U/S", ["rvr_out"]),
    # Runway length
    ("RWY 9 THR DSPLCD 1000FT", ["runway_length"]),
    ("RWY 27 DECLARED DIST: TORA 9000FT TODA 9000FT ASDA 8500FT LDA 8000FT", ["runway_length"]),
    ("RWY 10L LDA 8500FT", ["runway_length"]),
    ("RWY 16 FIRST 1000FT CLSD", ["runway_closure", "runway_length"]),
    ("RWY 4R/22L CHANGED TO 8000FT X 150FT", ["runway_length"]),
    # Services
    ("SVC FUEL JET A NOT AVBL", ["fuel"]),
    ("SVC FUEL ALL TYPES UNAVBL", ["fuel"]),
    ("SVC FUEL JET A AND 100LL NOT AVBL", ["fuel"]),
    ("SVC DEICE NOT AVBL", ["deicing"]),
    ("SVC DEICING PAD NORTH CLSD", ["deicing"]),
    ("SVC ARFF INDEX B", ["arff"]),
    ("AD AP ARFF NOT AVBL", ["arff"]),
    # Airport, tower, navaids, procedures
    ("AD AP CLSD", ["airport_closed"]),
    ("AD AP OPS HR 1100-0400", ["airport_hours"]),
    ("SVC TWR CLSD", ["tower_atis"]),
    ("SVC ATIS U/S", ["tower_atis"]),
    ("NAV ATL VORTAC U/S", ["navaid_approach"]),
    ("IAP HARTSFIELD - JACKSON ATLANTA INTL, ATLANTA, GA.\nRNAV (GPS) Y RWY 26R, AMDT 2...\n"
     "PROCEDURE NA.", ["approach_na"]),
    ("STAR HARTSFIELD-JACKSON ATLANTA INTL, ATLANTA, GA.\nCHPPR FOUR ARRIVAL (RNAV)...\n"
     "CROSS JJEDI AT OR ABOVE FL240. ALL OTHER DATA REMAINS AS PUBLISHED.", ["sid_star"]),
    ("NAV GPS (INCLUDING WAAS, GBAS) MAY NOT BE AVBL WI A 210NM RADIUS", ["gps"]),
    ("RWY 9 BA POOR", ["braking_action"]),
])
def test_category_matches(text, expected):
    assert cats(text) == expected


@pytest.mark.parametrize("text", [
    # Things that look close but aren't what the categories mean.
    "SVC FUEL 100LL NOT AVBL",                      # avgas only
    "AD AP CLSD TO NON SKED TRANSIENT GA ACFT EXC PPR",
    "OBST TOWER LGT (ASR 1234567) 335512N0842512W (2.1NM SW ATL) 1199FT (240FT AGL) U/S",
    "NAV VOR UNUSABLE 030-060 BYD 25NM BLW 3000FT",  # partial restriction
    "LDA RWY 19 AMDT 3",                              # LDA approach, not distance
    "IAP BOSTON LOGAN INTL, BOSTON, MA.\nILS RWY 4R, AMDT 12...\nS-ILS 4R VIS RVR 4000 ALL CATS. "
    "TEMPORARY ALS NOT AVBL NOTE.",                   # chart amendment
    "RWY 9 PAPI U/S",
    "RWY 9 REIL U/S",
    "TWY B CLSD",                                     # taxiways are off by default
    "TWY B BTN RWY 9 AND TWY C CLSD",                 # not a runway closure
    "OBST CRANE (ASN 2026-ASO-123) 334012N0842512W 1250FT (200FT AGL) FLAGGED AND LGTD",
])
def test_not_flagged(text):
    assert cats(text) == []


def test_severity_alert_and_info():
    assert severity("SVC FUEL JET A NOT AVBL") == "alert"
    assert severity("SVC TWR CLSD") == "info"
    # Both: the alert wins.
    hits = notams.classify([notams.normalize(feature("SVC TWR OPS HR CHANGED")),
                            notams.normalize(feature("SVC FUEL JET A NOT AVBL"))], ETA, CFG)
    assert [h["severity"] for h in hits] == ["alert", "info"]


def test_severity_off_and_yaml_false():
    cfg = yaml.safe_load(yaml.safe_dump(CFG))
    cfg["categories"]["tower_atis"]["severity"] = False  # bare `off` in YAML
    assert cats("SVC TWR CLSD", cfg) == []
    cfg["categories"]["taxiway_apron"]["severity"] = "info"
    assert cats("TWY B CLSD", cfg) == ["taxiway_apron"]


def test_old_list_style_category_still_works():
    cfg = {k: v for k, v in CFG.items()}
    cfg["categories"] = {"runway_closure": [r'\bRWY\b[^.]*\bCLSD\b']}
    hits = notams.classify([notams.normalize(feature("RWY 9/27 CLSD"))], ETA, cfg)
    assert hits[0]["categories"] == ["runway_closure"] and hits[0]["severity"] == "alert"


APP = {"name": "ILS RWY 9L", "runway": "9L", "type": "CAT I", "da_ft": 200, "rvr_ft": 1800}


def raw(*texts):
    return [notams.normalize(feature(t)) for t in texts]


def test_lighting_warns_but_keeps_approach():
    start, end = ETA - timedelta(hours=1), ETA + timedelta(hours=1)
    n = raw("RWY 09L ALSF2 U/S", "RWY 27R RVRT U/S")
    assert rules.approach_outages(APP, n, start, end, CFG) == ([], [])
    assert rules.approach_warnings(APP, n, start, end, CFG) == ["RWY 09L ALSF2 U/S"]


def test_approach_effect_out_takes_approach_out():
    cfg = yaml.safe_load(yaml.safe_dump(CFG))
    cfg["categories"]["approach_lighting"]["approach_effect"] = "out"
    start, end = ETA - timedelta(hours=1), ETA + timedelta(hours=1)
    affecting, _ = rules.approach_outages(APP, raw("RWY 09L ALSF2 U/S"), start, end, cfg)
    assert affecting == ["RWY 09L ALSF2 U/S"]


@pytest.mark.parametrize("text", [
    "IAP DENVER INTL, DENVER, CO.\nILS RWY 16R (SA CAT I), AMDT 2...\n"
    "PROCEDURE NA EXCEPT FOR ACFT EQUIPPED WITH RADIO ALITMETER.",
    "IAP DENVER INTL, DENVER, CO.\nILS RWY 16R (SA CAT I), AMDT 2...\n"
    "PROCEDURE NA EXCEPT FOR ACFT EQUIPPED WITH RADIO ALTIMETER.",
    "IAP HARTSFIELD - JACKSON ATLANTA INTL, ATLANTA, GA.\nVOR RWY 27L, AMDT 1...\n"
    "PROCEDURE NA EXCEPT FOR ACFT EQUIPPED WITH SUITABLE RNAV SYSTEM WITH GPS.",
    "STAR DENVER INTL. PROCEDURE NA EXCEPT FOR AIRCRAFT EQUIPPED WITH SUITABLE RNAV SYSTEM WITH GPS",
])
def test_na_except_equipped_ignored(text):
    assert "approach_na" not in cats(text)


@pytest.mark.parametrize("text", [
    "IAP ATLANTA INTL.\nNDB RWY 9, AMDT 1...\nPROCEDURE NA.",
    "IAP ATLANTA INTL.\nVOR RWY 9, AMDT 1...\nPROCEDURE NA EXCEPT FOR ACFT EQUIPPED WITH ADF.",
    # One phrase excepted, another line still NA: still flagged.
    "IAP ATLANTA INTL.\nPROCEDURE NA EXCEPT FOR ACFT EQUIPPED WITH RADIO ALTIMETER.\n"
    "CIRCLING PROCEDURE NA.",
])
def test_other_na_still_flagged(text):
    assert "approach_na" in cats(text)
    assert severity(text) == "alert"


def test_missing_equipped_list_uses_defaults():
    """An older config.yaml without notams.equipped still ignores RNAV/GPS
    and radio altimeter exceptions."""
    cfg = {k: v for k, v in CFG.items() if k != "equipped"}
    text = "IAP X.\nPROCEDURE NA EXCEPT FOR ACFT EQUIPPED WITH RADIO ALTIMETER."
    assert "approach_na" not in cats(text, cfg)


def test_empty_equipped_list_turns_it_off():
    cfg = dict(CFG, equipped=[])
    text = "IAP X.\nPROCEDURE NA EXCEPT FOR ACFT EQUIPPED WITH RADIO ALTIMETER."
    assert "approach_na" in cats(text, cfg)


def test_excepted_notam_still_in_full_list():
    n = notams.normalize(feature("PROCEDURE NA EXCEPT FOR ACFT EQUIPPED WITH RADIO ALTIMETER"))
    assert notams.active([n], ETA, ETA) == [n]


@pytest.mark.parametrize("text", [
    "STAR DENVER INTL, DENVER, CO.\nLARKS ONE ARRIVAL...\nPROCEDURE NA.",
    "SID DENVER INTL. YELLOW FOUR DEPARTURE: NOT AUTHORIZED.",
    "DP ATLANTA. PLMMR TWO DEPARTURE (RNAV): DO NOT EXCEED 250 KT UNTIL ZOMAN.",
    "STAR DENVER. BAYLR THREE ARRIVAL... EXPECT TO CROSS QUAIL AT 12000 AND 250 KT.",
    "DANDD ONE ARRIVAL: CROSS DANDD AT OR BELOW 17000.",
])
def test_sid_star_unusable_or_restriction_changed(text):
    assert "sid_star" in cats(text)
    assert severity(text) == "alert"


@pytest.mark.parametrize("text", [
    "STAR DENVER INTL, DENVER, CO.\nDANDD ONE ARRIVAL: INCREASE ALL MOCA VALUES TO 8300. "
    "ALL OTHER DATA REMAINS AS PUBLISHED.",
    "DANDD ONE ARRIVAL: INCREASE ALL MOCA VALUES TO 8300. ALL OTHER DATA REMAINS AS PUBLISHED.",
    "STAR DENVER. FOO THREE ARRIVAL: CHANGE MEA BTN A AND B TO 9000.",
    "DP ATLANTA INTL. TAKEOFF MINIMUMS AND (OBSTACLE) DEPARTURE PROCEDURES AMDT 5. "
    "RWY 9 TEMPORARY CRANE 1200 MSL.",
    "STAR DENVER. LARKS ONE ARRIVAL: PROCEDURE NA EXCEPT FOR ACFT EQUIPPED WITH SUITABLE RNAV "
    "SYSTEM WITH GPS.",
])
def test_sid_star_minor_changes_not_flagged(text):
    assert "sid_star" not in cats(text)


# Andy's DEN NOTAM (2026-12-17), exactly as shown on the page and as one line.
# The transitions are NA except for RNAV/GPS aircraft (we always are), and
# "ALS" is the Alamosa VORTAC, not approach lights.
DEN_PIKES = ("SID DENVER INTL, DENVER, CO.\nPIKES THREE DEPARTURE...\n"
             "ALAMOSA TRANSITION, BINKE TRANSITION NA EXCEPT FOR AIRCRAFT EQUIPPED WITH "
             "SUITABLE RNAV SYSTEM WITH GPS,\nALS VORTAC OUT OF SERVICE. 2608121801-2703241801EST")


@pytest.mark.parametrize("text", [DEN_PIKES, " ".join(DEN_PIKES.split())])
def test_den_pikes_sid_not_flagged(text):
    assert cats(text) == []


def test_den_pikes_not_flagged_with_config_missing_equipped():
    cfg = {k: v for k, v in CFG.items() if k != "equipped"}
    assert cats(DEN_PIKES, cfg) == []


# Andy's SAN NOTAM (2026-12-21): JULIAN transition NA except RNAV/GPS, and
# the VOR radial that's unusable is why. We always have RNAV with GPS.
SAN_BORDER = ("SID SAN DIEGO INTL, SAN DIEGO, CA.\nBORDER SEVEN DEPARTURE...\n"
              "JULIAN TRANSITION NA EXCEPT FOR ACFT EQUIPPED WITH SUITABLE RNAV SYSTEM WITH GPS.\n"
              "JLI VOR R-182 UNUSABLE. 2608201527-2808201526EST")


@pytest.mark.parametrize("text", [SAN_BORDER, " ".join(SAN_BORDER.split())])
def test_san_border_sid_not_flagged(text):
    assert cats(text) == []


def test_san_border_not_flagged_with_config_missing_equipped():
    cfg = {k: v for k, v in CFG.items() if k != "equipped"}
    assert cats(SAN_BORDER, cfg) == []


@pytest.mark.parametrize("text", [
    # No RNAV exception: an unusable VOR on a SID still counts.
    "SID SAN DIEGO INTL. BORDER SEVEN DEPARTURE... JLI VOR R-182 UNUSABLE.",
    # The exception covers one transition; another is NA outright.
    "SID SAN DIEGO INTL. BORDER SEVEN DEPARTURE... JULIAN TRANSITION NA EXCEPT FOR ACFT "
    "EQUIPPED WITH SUITABLE RNAV SYSTEM WITH GPS. IMPERIAL TRANSITION NA.",
])
def test_san_border_variants_still_flagged(text):
    assert "sid_star" in cats(text)


def test_navaid_out_kept_when_exception_is_other_equipment():
    text = ("SID SAN DIEGO INTL. BORDER SEVEN DEPARTURE... JULIAN TRANSITION NA EXCEPT FOR "
            "ACFT EQUIPPED WITH ADF. JLI VOR R-182 UNUSABLE.")
    assert "sid_star" in cats(text)


# Andy's ANC NOTAM (2026-12-21): DME required except RNAV/GPS, and the VOR
# sector that's unusable is why.
ANC_TURNAGAIN = ("SID TED STEVENS ANCHORAGE INTL, ANCHORAGE, AK.\nTURNAGAIN EIGHT DEPARTURE...\n"
                 "DEPARTURE PROCEDURE DME REQUIRED EXCEPT FOR ACFT EQUIPPED WITH SUITABLE RNAV "
                 "SYSTEM WITH GPS.\nENA VOR 348-015 BEYOND 20NM UNUSABLE ALL ALTITUDES.\n"
                 "2508061858-2708081857EST")


@pytest.mark.parametrize("text", [ANC_TURNAGAIN, " ".join(ANC_TURNAGAIN.split())])
def test_anc_turnagain_sid_not_flagged(text):
    assert cats(text) == []


def test_anc_turnagain_vor_out_without_exception_still_flagged():
    text = ("SID TED STEVENS ANCHORAGE INTL. TURNAGAIN EIGHT DEPARTURE... "
            "ENA VOR 348-015 BEYOND 20NM UNUSABLE ALL ALTITUDES.")
    assert "sid_star" in cats(text)


def test_equipped_exception_stops_at_comma():
    """Only the equipment list is dropped, so a non-excepted NA after a
    comma is still seen."""
    text = ("SID DENVER INTL. PIKES THREE DEPARTURE... BINKE TRANSITION NA EXCEPT FOR "
            "AIRCRAFT EQUIPPED WITH SUITABLE RNAV SYSTEM WITH GPS, ALAMOSA TRANSITION NA.")
    assert "sid_star" in cats(text)


@pytest.mark.parametrize("text", [
    "SID DENVER INTL. PIKES THREE DEPARTURE... ALS VORTAC OUT OF SERVICE.",
    "STAR DENVER INTL. LANDR TWO ARRIVAL... HBU VOR/DME U/S.",
    "SID ATLANTA. VOLNE TWO DEPARTURE... RWY 9 RVR NOT AVBL.",
    "STAR DENVER. FOO ONE ARRIVAL... MALSR TRANSITION OTS.",
    "DP ATLANTA INTL. TAKEOFF MINIMUMS... RWY 27R CL LGT OTS ALTERNATE MINIMUMS APPLY.",
    "IAP DENVER INTL. VOR RWY 34L, AMDT 2... ALS VORTAC OUT OF SERVICE, PROCEDURE NA.",
])
def test_procedure_notams_not_tagged_as_lighting_or_navaid(text):
    got = cats(text)
    for c in ("approach_lighting", "runway_lighting", "rvr_out"):
        assert c not in got
    if not text.startswith("IAP"):
        assert "navaid_approach" not in got


@pytest.mark.parametrize("text", [
    "ALS VORTAC OUT OF SERVICE",
    "NAV ALS VORTAC U/S",
])
def test_als_navaid_is_not_approach_lighting(text):
    assert "approach_lighting" not in cats(text)
    assert "navaid_approach" in cats(text)


@pytest.mark.parametrize("text", ["RWY 35 ALS U/S", "RWY 17R ALS OTS"])
def test_real_als_outage_still_flagged(text):
    assert "approach_lighting" in cats(text)


# Taxiway / apron items: never runway lighting or any runway/approach
# category, even when they mention a runway or centerline lights.
TAXIWAY_ITEMS = [
    "TWY F CL LGT BTN TWY L AND TWY N U/S",           # HOU-SFO test flight
    "TWY Q1 CL LGT BTN TWY A AND TWY B U/S",
    "TWY A BTN RWY 10R AND TWY B CLSD",
    "TWY A BTN RWY 10R AND TWY B CL LGT U/S",
    "TWY B EDGE LGT OTS",
    "TWY C TDZ LGT U/S",                              # nonsense, but still a taxiway
    "TWY D FICON WET",
    "TWYS E, F CL LGT U/S",
    "TAXIWAY G CENTERLINE LIGHTS OUT OF SERVICE",
    "APRON EDGE LGT U/S",
    "RAMP 3 CLSD",
    "!SFO 12/345 SFO TWY F CL LGT BTN TWY L AND TWY N U/S",
]


@pytest.mark.parametrize("text", TAXIWAY_ITEMS)
def test_taxiway_items_not_flagged(text):
    assert cats(text) == []


@pytest.mark.parametrize("text", TAXIWAY_ITEMS)
def test_taxiway_items_only_taxiway_apron(text):
    cfg = yaml.safe_load(yaml.safe_dump(CFG))
    cfg["categories"]["taxiway_apron"]["severity"] = "info"
    assert cats(text, cfg) in ([], ["taxiway_apron"])


@pytest.mark.parametrize("text", [
    "TWY F CL LGT BTN TWY L AND TWY N U/S",
    "TWY Q1 CL LGT BTN TWY A AND TWY B U/S",
    "TWY B EDGE LGT OTS",
    "APRON EDGE LGT U/S",
])
def test_taxiway_lights_go_to_taxiway_apron(text):
    cfg = yaml.safe_load(yaml.safe_dump(CFG))
    cfg["categories"]["taxiway_apron"]["severity"] = "info"
    assert cats(text, cfg) == ["taxiway_apron"]


@pytest.mark.parametrize("text,expected", [
    ("RWY 08L TDZ LGT U/S", ["runway_lighting"]),
    ("RWY 27R CL LGT OTS", ["runway_lighting"]),
    ("RWY 9 CL LGT BTN TWY A AND TWY B U/S", ["runway_lighting"]),
    ("RWY 28L TDZ/CL LGT U/S", ["runway_lighting"]),
    ("!SFO 12/345 SFO RWY 28L CL LGT U/S", ["runway_lighting"]),
    ("RWY 10R/28L CLSD", ["runway_closure"]),
])
def test_runway_lights_still_match(text, expected):
    assert cats(text) == expected


def test_taxiway_items_without_config_uses_defaults():
    # An older config.yaml with no notams.taxiway_items.
    cfg = {k: v for k, v in CFG.items() if k != "taxiway_items"}
    assert cats("TWY F CL LGT BTN TWY L AND TWY N U/S", cfg) == []
    assert cats("RWY 27R CL LGT OTS", cfg) == ["runway_lighting"]


def test_taxiway_items_can_be_turned_off():
    cfg = dict(CFG, taxiway_items={"patterns": []})
    assert cats("TWY F CL LGT BTN TWY L AND TWY N U/S", cfg) == ["runway_lighting"]

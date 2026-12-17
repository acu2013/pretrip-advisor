"""'PROCEDURE NA' approach NOTAMs: flagged as approach restrictions and
matched to the right approach in the approach table."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
import yaml

from pretrip import notams, rules, weather

C = yaml.safe_load(open("config.yaml"))
CFG = C["notams"]
ETA = datetime(2026, 12, 23, 22, 30, tzinfo=timezone.utc)
START, END = ETA - timedelta(hours=3), ETA + timedelta(hours=1)

# Andy's ORD NOTAM from the DFW-ORD test flight (2026-12-17), exactly.
ORD_10R = ("IAP CHICAGO OHARE INTL, CHICAGO, IL. ILS Z RWY 10R (SA CAT I), ORIG-C ... "
           "ILS Z RWY 10R (SA CAT II AND III), ORIG-C ... PROCEDURE NA. TEMPORARY CRANES, "
           "UP TO 869 MSL, BEGINNING 1808FT SE OF RWY 10R (2024-AGL-15026 THRU 15039-NRA).")


def raw(*texts):
    return [notams.normalize({"properties": {"coreNOTAMData": {"notam": {
        "number": "12/345", "text": t, "effectiveStart": "2026-12-20T00:00:00Z",
        "effectiveEnd": "2026-12-30T00:00:00Z"}}}}) for t in texts]


def hits(text, cfg=CFG):
    return notams.classify(raw(text), ETA, cfg)


def test_ord_notam_is_an_approach_restriction_alert():
    h = hits(ORD_10R)
    assert len(h) == 1
    assert "approach_na" in h[0]["categories"]
    assert h[0]["severity"] == "alert"
    assert h[0]["group"] == "Approach restrictions"


def test_ord_notam_flagged_with_older_config():
    """Andy's config.yaml on the server has no approach_na yet and still has
    PROCEDURE NA under navaid_approach (info): the built-in category makes
    it an alert anyway, in the approach group."""
    cfg = yaml.safe_load(yaml.safe_dump(CFG))
    del cfg["categories"]["approach_na"]
    cfg["categories"]["navaid_approach"]["patterns"].append(r"\bPROCEDURE\s+(NA|NOT AUTHORIZED)\b")
    for g in cfg["priority"]:
        if "approach_na" in g["categories"]:
            g["categories"].remove("approach_na")
    h = hits(ORD_10R, cfg)
    assert set(h[0]["categories"]) == {"approach_na", "navaid_approach"}
    assert h[0]["severity"] == "alert"
    assert h[0]["group"] == "Approach restrictions"


def test_builtin_can_be_turned_off():
    cfg = yaml.safe_load(yaml.safe_dump(CFG))
    cfg["categories"]["approach_na"]["severity"] = False
    assert hits(ORD_10R, cfg) == []


def test_procedures_parsed():
    assert notams.procedures(ORD_10R) == [
        {"family": "ILS", "letter": "Z", "runway": "10R", "variant": "SA1"},
        {"family": "ILS", "letter": "Z", "runway": "10R", "variant": "SA23"},
    ]


def app(name, typ="CAT I", rwy="10R"):
    return {"name": name, "runway": rwy, "type": typ, "da_ft": 200, "rvr_ft": 1800}


@pytest.mark.parametrize("approach,expected", [
    (app("ILS Z RWY 10R (SA CAT I)"), "out"),
    (app("ILS RWY 10R (SA CAT I)"), "out"),          # no letter in the table: assume it's this one
    (app("ILS Z RWY 10R (SA CAT II/III)", "CAT II/III"), "out"),
    (app("ILS Z RWY 10R (SA CAT II)", "CAT II/III"), "out"),
    (app("ILS Z RWY 10R"), None),                     # the normal CAT I chart is still usable
    (app("ILS Z RWY 10R (CAT II/III)", "CAT II/III"), None),
    (app("ILS Y RWY 10R (SA CAT I)"), None),
    (app("ILS Z RWY 10L (SA CAT I)", rwy="10L"), None),
    (app("RNAV (GPS) Z RWY 10R", "Other"), None),
])
def test_ord_notam_matches_only_named_approaches(approach, expected):
    assert notams.procedure_na_effect(ORD_10R, approach) == expected
    affecting, unclear = rules.approach_outages(approach, raw(ORD_10R), START, END, CFG)
    assert (affecting == [ORD_10R]) == (expected == "out")
    assert unclear == []


def test_plain_ils_na_takes_out_cat1_and_is_unclear_for_cat2():
    text = "IAP CHICAGO OHARE INTL. ILS RWY 27L, AMDT 3... PROCEDURE NA."
    cat1 = app("ILS RWY 27L", rwy="27L")
    cat2 = app("ILS RWY 27L (CAT II/III)", "CAT II/III", "27L")
    assert rules.approach_outages(cat1, raw(text), START, END, CFG) == ([text], [])
    assert rules.approach_outages(cat2, raw(text), START, END, CFG) == ([], [text])


def test_ils_or_loc_na_takes_out_ils():
    text = "IAP DALLAS-FORT WORTH INTL. ILS OR LOC RWY 17C, AMDT 4... PROCEDURE NA."
    a = app("ILS RWY 17C", rwy="17C")
    assert rules.approach_outages(a, raw(text), START, END, CFG) == ([text], [])


@pytest.mark.parametrize("text", [
    "IAP CHICAGO OHARE INTL. ILS Z RWY 10R, AMDT 2... CIRCLING PROCEDURE NA.",
    "IAP CHICAGO OHARE INTL. ILS Z RWY 10R, AMDT 2... PROCEDURE NA AT NIGHT.",
    "IAP CHICAGO OHARE INTL. ILS Z RWY 10R, AMDT 2... PROCEDURE NA EXCEPT FOR ACFT EQUIPPED WITH ADF.",
])
def test_qualified_na_is_a_warning_not_out(text):
    a = app("ILS Z RWY 10R")
    assert hits(text)[0]["severity"] == "alert"
    assert rules.approach_outages(a, raw(text), START, END, CFG) == ([], [])
    assert rules.approach_warnings(a, raw(text), START, END, CFG) == [text]


@pytest.mark.parametrize("text", [
    "IAP CHICAGO OHARE INTL, CHICAGO, IL. ILS Z RWY 10R (SA CAT I), AMDT 1... "
    "S-ILS 10R DA 880/HAT 200 ALL CATS. TEMPORARY CRANE 869 MSL 1808FT SE OF RWY 10R.",
    "IAP CHICAGO OHARE INTL, CHICAGO, IL. RNAV (GPS) Y RWY 10R, ORIG-C... "
    "LPV DA 880/HAT 200 ALL CATS. VDP NA.",
])
def test_amendment_only_iap_not_flagged(text):
    assert hits(text) == []


def test_na_without_named_procedure_is_unclear():
    text = "IAP CHICAGO OHARE INTL. PROCEDURE NA."
    a = app("ILS Z RWY 10R")
    assert rules.approach_outages(a, raw(text), START, END, CFG) == ([], [text])


def ts(dt):
    return int(dt.timestamp())


def test_exemption_uses_unaffected_approach():
    """Weather for Exemption 10332 CAT I only (ceiling 1200, vis 4). The SA
    CAT I approach is NA, but the normal CAT I is listed too, so the
    exemption still applies with that one."""
    wcfg, ncfg = C["weather"], C["notams"]
    leg = SimpleNamespace(dest="ORD", dep=ETA - timedelta(hours=2), arr=ETA)
    t = {"validTimeTo": ts(ETA + timedelta(hours=10)), "rawTAF": "TAF KORD",
         "fcsts": [{"fcstChange": None, "visib": 4, "wxString": None,
                    "clouds": [{"cover": "OVC", "base": 1200}],
                    "timeFrom": ts(ETA - timedelta(hours=10)), "timeTo": ts(ETA + timedelta(hours=10))}]}

    def run(apps):
        rep = {"weather": weather.evaluate_taf(t, ETA, wcfg), "metar": None}
        rules.apply(rep, leg, wcfg, {"ORD": apps}, raw(ORD_10R), ncfg)
        return rep["weather"]

    sa = dict(app("ILS Z RWY 10R (SA CAT I)"), da_ft=150, rvr_ft=1400)
    assert run([sa])["status"] == weather.ALT
    w = run([sa, app("ILS Z RWY 10R")])
    assert w["status"] == weather.EXEMPT

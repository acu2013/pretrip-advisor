"""The concise alert layout (alerts.message): a sample alert end to end."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from pretrip import alert_format, alerts, atc, checks, config, notams, weather

DEP = datetime.now(timezone.utc).replace(second=0, microsecond=0) + timedelta(hours=1)
ARR = DEP + timedelta(hours=2)


def ts(dt):
    return int(dt.timestamp())


def taf(icao, groups, raw):
    return {"rawTAF": raw, "validTimeTo": ts(DEP + timedelta(hours=24)), "fcsts": groups}


def grp(frm, to, vis, cover, base, change=None, wx=None):
    return {"fcstChange": change, "probability": None, "timeFrom": ts(frm), "timeTo": ts(to),
            "visib": vis, "wxString": wx, "clouds": [{"cover": cover, "base": base}]}


def z(dt):
    return f"{dt:%d%H}00"


# Destination: fine until a low FM group lands on the ETA (alternate required).
RSW_RAW = (f"TAF KRSW 171720Z 1718/1824 09008KT P6SM SCT040 "
           f"FM{z(ARR - timedelta(minutes=30))} 08005KT 2SM BR OVC006 "
           f"FM{z(ARR + timedelta(hours=3))} 09008KT P6SM SCT040")
RSW = taf("KRSW", [grp(DEP - timedelta(hours=4), ARR - timedelta(minutes=30), "6+", "SCT", 4000),
                   grp(ARR - timedelta(minutes=30), ARR + timedelta(hours=3), 2, "OVC", 600, "FM"),
                   grp(ARR + timedelta(hours=3), DEP + timedelta(hours=24), "6+", "SCT", 4000, "FM")],
          RSW_RAW)
ATL_RAW = "TAF KATL 171720Z 1718/1824 27010KT P6SM BKN050"
ATL = taf("KATL", [grp(DEP - timedelta(hours=4), DEP + timedelta(hours=24), "6+", "BKN", 5000)], ATL_RAW)
METARS = {"KRSW": {"rawOb": "METAR KRSW 172053Z 09008KT 10SM SCT040 24/18 A3001", "visib": "10+",
                   "clouds": [{"cover": "SCT", "base": 4000}]},
          "KATL": {"rawOb": "METAR KATL 172052Z 27010KT 10SM BKN050 12/02 A3010", "visib": "10+",
                   "clouds": [{"cover": "BKN", "base": 5000}]}}


def n(num, text):
    return {"number": num, "text": text, "start": None, "end": None, "cancelled": False,
            "type": "N", "classification": "DOM"}


NOTAMS = {"KRSW": [n("1", "!RSW 12/001 RSW RWY 06/24 CLSD"),
                   n("2", "!RSW 12/002 RSW NAV ILS RWY 06 GP U/S")],
          "KATL": []}


@pytest.fixture
def rep(monkeypatch):
    monkeypatch.setenv("NOTAM_PROVIDER", "nms")
    monkeypatch.setattr(notams, "get", lambda icao: NOTAMS[icao])
    monkeypatch.setattr(notams, "fetched_at", lambda icao: None)
    monkeypatch.setattr(weather, "fetch_taf", lambda icao: {"KRSW": RSW, "KATL": ATL}[icao])
    monkeypatch.setattr(weather, "fetch_metar", lambda icao: METARS[icao])
    monkeypatch.setattr(atc, "fetch", lambda: [
        {"airport": "ATL", "type": "Ground Delay", "details": "Reason: WX / low ceilings; Avg: 45 minutes"}])
    leg = SimpleNamespace(flight="DL1736", origin="ATL", dest="RSW", dep=DEP, arr=ARR,
                          deadhead=False, test_id=None,
                          dep_local=lambda: DEP.astimezone(timezone(timedelta(hours=-5))),
                          arr_local=lambda: ARR.astimezone(timezone(timedelta(hours=-5))))
    return checks.check_leg(leg, config.load())


def plain_cfg():
    cfg = config.load()["alerts"]
    return dict(cfg, message=dict(cfg.get("message") or {}, markdown=False))


def test_sample_alert_line_order(rep):
    cfg = plain_cfg()
    text = checks.alert_text(rep, cfg)
    print(alert_format.title(rep) + "\n" + text)  # pytest -s shows the sample
    # Groups separated by one empty line each (blank entries in config).
    groups = [g.splitlines() for g in text.split("\n\n")]
    assert len(groups) == 9 and all(g and all(ln.strip() for ln in g) for g in groups)
    assert [g[0].split(" ")[0] for g in groups[1:]] == [
        "Takeoff", "Takeoff", "Significant", "RSW", "RSW", "ATL", "ATL", "Planning"]
    lines = [ln for ln in text.splitlines() if ln]
    loc = lambda dt: dt.astimezone(timezone(timedelta(hours=-5)))
    assert lines[0] == (f"DL1736 ATL-RSW  Dep {loc(DEP):%H:%M}L/{DEP:%H%M}Z  "
                        f"Arr {loc(ARR):%H:%M}L/{ARR:%H%M}Z")
    assert lines[1] == "Takeoff Alternate Required: N"
    assert lines[2].startswith("Destination Alternate Required: Y (FM") and "(alternate required)" not in lines[2]
    assert lines[3].startswith("Takeoff ATC Delays: Ground Delay Reason: WX")
    assert lines[4] == "Destination ATC Delays: none"
    assert lines[5] == "Significant Departure NOTAMs: N"
    assert lines[6] == "Significant Destination NOTAMs: Y (1)"  # ILS one is under the closure
    assert lines[7] == "RSW Weather:"
    assert lines[8] == " " + METARS["KRSW"]["rawOb"]
    assert lines[9].startswith(" TAF (ETA window): TAF KRSW") and "OVC006" in lines[9]
    assert f"FM{z(ARR + timedelta(hours=3))}" not in lines[9]   # outside the window: left out
    i = lines.index("RSW NOTAMs:")
    assert lines[i + 1] == " \u26d4 CLOSED [runway closure] !RSW 12/001 RSW RWY 06/24 CLSD"
    assert "ILS" not in text  # ILS 06 NOTAM is under the closed runway: hidden
    assert "1 for closed rwy/airport not listed" in lines[i + 2]
    j = lines.index("ATL Weather:")
    assert j > i and lines[j + 2].startswith(" TAF (dep window): TAF KATL")
    assert lines[j + 3] == "ATL NOTAMs: none flagged"
    assert lines[-1].startswith("Planning aid only")
    title = alert_format.title(rep)
    assert title == "DL1736 ATL-RSW: DEST ALT REQ, NOTAMs RSW, ATC ATL"
    assert alert_format.ntfy_extras(rep, cfg) == ("high", None)


def test_layout_is_configurable(rep):
    cfg = {"message": {"lines": ["flight", "destination_alternate"], "footer": ""}}
    text = checks.alert_text(rep, cfg)
    assert len(text.splitlines()) == 2 and "Destination Alternate Required: Y" in text


def test_blank_lines_collapse(rep):
    cfg = {"message": {"lines": ["blank", "flight", "blank", "blank", "takeoff_alternate",
                                 "blank"], "footer": "F"}}
    text = checks.alert_text(rep, cfg)
    assert text.split("\n")[0].startswith("DL1736")
    assert text.endswith("Takeoff Alternate Required: N\n\nF")
    assert "\n\n\n" not in text
    # No blanks in the layout: compact, footer right under the last line.
    cfg = {"message": {"lines": ["flight", "takeoff_alternate"], "footer": "F"}}
    assert "\n\n" not in checks.alert_text(rep, cfg)


def test_default_layout_has_blanks(rep):
    assert "\n\n" in checks.alert_text(rep, {})


def test_long_notam_lists_trimmed_to_fit(rep):
    many = [{"severity": "alert", "categories": ["taxiway"], "closure": False,
             "text": f"TWY X{i} CLSD " + "LONG TEXT " * 30} for i in range(40)]
    rep = dict(rep, notams=many, notams_hidden={})
    text = checks.alert_text(rep, {"message": {"max_bytes": 1500}})
    assert len(text.encode()) <= 1500
    assert "RSW NOTAMs:" in text and "more, see page)" in text
    assert text.splitlines()[-1].startswith("Planning aid only")
    default = checks.alert_text(rep, {})
    assert "+34 more" in default  # 6 per airport by default


def test_rate_limited_and_unavailable_states(rep):
    r = dict(rep, notam_status="pending", notams=None,
             origin=dict(rep["origin"], status="unavailable", notams=None))
    text = checks.alert_text(r)
    assert "Significant Departure NOTAMs: ? (UNAVAILABLE)" in text
    assert "Significant Destination NOTAMs: ? (not pulled yet, rate limit)" in text
    assert "RSW NOTAMs: NOT PULLED YET (rate limit), see page" in text
    assert "ATL NOTAMs: UNAVAILABLE" in text


def test_ntfy_headers(monkeypatch):
    sent = {}

    class R:
        ok, status_code, text = True, 200, '{"id": "abc123"}'

        def json(self):
            return {"id": "abc123"}

    def post(url, data, headers, timeout):
        sent.update(headers)
        return R()

    monkeypatch.setenv("NTFY_TOPIC", "t")
    monkeypatch.setattr(alerts.requests, "post", post)
    alerts.send("DL1 ATL-RSW: no flags", "x", {"channel": "ntfy"}, priority="high", tags="warning")
    assert sent["Priority"] == "high" and sent["Tags"] == "warning"
    sent.clear()
    alerts.send("t", "x", {"channel": "ntfy"})
    assert "Priority" not in sent and "Tags" not in sent


def test_dest_y_reason_prefers_the_cause():
    leg = SimpleNamespace(flight="DL1", origin="ATL", dest="YYZ", dep=DEP, arr=ARR,
                          dep_local=lambda: DEP, arr_local=lambda: ARR)
    rep = {"leg": leg, "wx": {"status": weather.ALT, "source": "TAF for ETA window"},
           "weather": {"reasons": ["FM 1800Z-1900Z: ceiling 900 ft (near minimums)",
                                   "1-2-3 rule: near minimums", "Canadian rule: alternate required"]},
           "atc": {}, "errors": []}
    assert checks.alert_text(rep, {"message": {"lines": ["destination_alternate"], "footer": ""}}) == \
        "Destination Alternate Required: Y (Canadian rule: alternate required)"


def test_markdown_window_label(rep):
    """Markdown on (ntfy): bold italic TAF: label, rest shows as typed."""
    from markdown_it import MarkdownIt
    cfg = config.load()["alerts"]
    assert cfg["message"]["markdown"] is True and alert_format.is_markdown(cfg)
    text = checks.alert_text(rep, cfg)
    assert "window" not in text
    assert " ***TAF:*** TAF KRSW" in text and " ***TAF:*** TAF KATL" in text
    html = MarkdownIt("commonmark").render(text)
    assert "<em><strong>TAF:</strong></em> TAF KRSW" in html
    # One paragraph, every line kept (hard breaks), blank lines kept.
    assert html.count("<p>") == 1 and "<ul>" not in html and "<h1>" not in html
    plain = checks.alert_text(rep, plain_cfg())
    assert html.count("<br />") == plain.count("\n")
    # Emphasis only on the labels; NOTAM/METAR text shows as typed.
    assert html.count("<strong>") == 2
    assert "\u26d4 CLOSED [runway closure] !RSW 12/001 RSW RWY 06/24 CLSD" in html


def test_markdown_escapes_text(rep):
    from markdown_it import MarkdownIt
    rep = dict(rep, notams=[{"severity": "alert", "categories": ["runway"], "closure": False,
                             "text": "RWY 09 *TEST* __X__ <b>1</b> [a](b)"}], notams_hidden={})
    html = MarkdownIt("commonmark").render(checks.alert_text(rep, config.load()["alerts"]))
    assert "*TEST* __X__ &lt;b&gt;1&lt;/b&gt; [a](b)" in html


def test_markdown_off_for_telegram_and_switch():
    cfg = config.load()["alerts"]
    assert not alert_format.is_markdown(dict(cfg, channel="telegram"))
    assert not alert_format.is_markdown(dict(cfg, message={"markdown": False}))

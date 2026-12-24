"""The compact alert and the Show all button, on the simulated flight of
test_watch.py."""
import json
import logging

import pytest

from pretrip import alert_format, alerts, app, runways, show_all, tracker
from test_tracker import MIN, notam, run, w as base_world  # noqa: F401
from test_watch import LOW, STOP, w as watch_world  # noqa: F401

TOKEN = "t" * 40
ATL = "ATL ATIS INFO {} {}Z. 27010G20KT 10SM BKN050 12/02 A3010 (X). ARR EXPECT ILS RWY 26R. DEPG RWY 27R, 28."
RSW = "RSW ATIS INFO {} {}Z. 09008KT 10SM CLR 22/18 A3005 (X). ILS RWY 6 APCH IN USE. LNDG AND DEPG RWY 6."


@pytest.fixture
def w(watch_world, monkeypatch):  # noqa: F811
    w = watch_world
    w.cfg["alerts"]["compact"] = True
    w.cfg["alerts"]["message"]["markdown"] = False
    w.atis = {"KATL": ("A", 0, ATL), "KRSW": ("B", 0, RSW)}
    monkeypatch.setattr(runways, "for_airport", lambda icao: [])   # headings from the runway numbers
    monkeypatch.setenv("PUSH_TOKEN", TOKEN)
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://pretrip.example.com/")
    monkeypatch.setattr(app, "track", w.track)
    w.buttons = []
    real = alerts.send

    def send(title, body, cfg, **kw):
        real(title, body, cfg, **kw)
        w.buttons.append(kw.get("actions"))
    monkeypatch.setattr(alerts, "send", send)
    w.pushed = []
    w.push_app = show_all.create_app(app.full_message, w.pushed.append)
    w.client = w.push_app.test_client()
    return w


def tap(w, n=-1):
    url = w.buttons[n][0]["url"]
    assert url.startswith("https://pretrip.example.com/push/")
    return w.client.post(url[len("https://pretrip.example.com"):])


def test_nothing_significant(w):
    run(w, -60)
    (_, title, body), = w.sent
    print(body)
    lines = body.split("\n")
    assert title == "DL1736 ATL-RSW: no flags"
    assert lines[0].startswith("DL1736 ATL-RSW  Dep ")
    at = f"{w.dep0 - 90 * MIN:%H%MZ}"
    assert [x for x in lines[1:] if x and "ATIS" not in x] == [
        "Takeoff Alternate Required: N", "Destination Alternate Required: N",
        " Departing 27R, 28", " Wind 270/10G20, A3010, 12/02",
        " RWY 27R: headwind 10G20, crosswind 0", " RWY 28: headwind 10G20, crosswind 2G3 L",
        " Landing 6 (ILS)", " Wind 090/08, A3005, 22/18", " RWY 6: headwind 7, crosswind 4 R",
        "Nothing significant.", "Planning aid only. Verify with official sources."]
    assert f"ATL ATIS A {at}" in body and f"RSW ATIS B {at}" in body
    assert "TAF" not in body and "METAR" not in body


def test_significant_lines(w):
    w.metar = LOW
    w.atc = STOP
    w.notams["KRSW"] = [notam("RWY 06/24 CLSD"), notam("SVC ATIS U/S")] + [
        notam(f"ILS RWY {n} GP U/S") for n in range(10, 17)]
    w.atis["KATL"] = ("A", 0, ATL + " RWY 9L CLSD. RWY 27R CLSD.")
    w.tafs["KATL"] = dict(w.tafs["KATL"], rawTAF="TAF KATL VCTS")
    run(w, -60)
    body = w.sent[0][2]
    assert "Takeoff Alternate Required: Y" in body
    assert " RSW \u26d4 CLOSED [runway closure] RWY 06/24 CLSD" in body
    assert body.count("[ils out]") == 3 and " RSW +4 more NOTAMs, in Show all" in body
    assert "SVC ATIS" not in body
    assert " ATL ATIS: RWY 9L/27R closed" in body
    assert " RSW ATC: Ground Stop Reason: thunderstorms" in body
    assert "Nothing significant" not in body


def test_significant_order(w):
    """After both ATIS: departure items, an empty line, destination items,
    each led by its ATC delays."""
    w.atc = [dict(STOP[0], airport=a) for a in ("RSW", "ATL")]
    w.metar = {"rawOb": "METAR X VCTS", "visib": "10+", "clouds": []}
    w.notams = {"KRSW": [notam("RWY 06/24 CLSD")], "KATL": [notam("RWY 9L/27R CLSD")]}
    run(w, -60)
    groups = [g.split("\n") for g in w.sent[0][2].split("\n\n")]
    assert [g[0].split(" ")[:2] for g in groups[2:4]] == [["ATL", "ATIS"], ["RSW", "ATIS"]]
    assert groups[4:6] == [
        ["Significant:", " ATL ATC: Ground Stop Reason: thunderstorms",
         " ATL: thunderstorms around departure (VCTS)", " ATL \u26d4 CLOSED [runway closure] RWY 9L/27R CLSD"],
        [" RSW ATC: Ground Stop Reason: thunderstorms", " RSW \u26d4 CLOSED [runway closure] RWY 06/24 CLSD"]]


def test_only_destination_items(w):
    w.atc = STOP
    run(w, -60)
    assert "\n\nSignificant:\n RSW ATC: Ground Stop Reason: thunderstorms\n\nPlanning" in w.sent[0][2]


@pytest.mark.parametrize("markdown", [True, False])
def test_long_full_message_is_split_not_trimmed(w, monkeypatch, markdown):
    w.cfg["alerts"]["message"].update(markdown=markdown, max_bytes=700, notam_chars=300)
    long = " ".join(f"WORD{i}" for i in range(150))
    w.atis["KRSW"] = ("B", 0, RSW + " " + long)
    w.notams["KRSW"] = [notam(f"ILS RWY {n} GP U/S " + "X" * 150) for n in range(10, 15)]
    run(w, -60)
    tap(w)
    texts = w.pushed[0]["bodies"]
    assert len(texts) > 2 and all(0 < len(t.encode()) <= 700 for t in texts)
    words = " ".join(texts).replace("\\", "").split()
    assert [x for x in words if x.startswith("WORD")] == long.split()
    assert sum(x == "GP" for x in words) == 5 and "truncated" not in " ".join(texts)
    sent = []
    monkeypatch.setattr(alerts, "send", lambda title, body, cfg, **kw: sent.append((title, body)))
    app.send_full(w.pushed[0])
    n = len(texts)
    assert [t for t, _ in sent] == [f"DL1736 ATL-RSW: NOTAMs RSW ({i}/{n})" for i in range(1, n + 1)]


def test_full_message_has_the_whole_atis_and_one_part(w):
    run(w, -60)
    tap(w)
    text, = w.pushed[0]["bodies"]
    assert RSW.format("B", f"{w.dep0 - 90 * MIN:%H%M}") in text and ATL.format("A", f"{w.dep0 - 90 * MIN:%H%M}") in text


def test_long_single_message_shortens_the_atis_before_notams(w):
    w.cfg["alerts"]["compact"] = False
    w.atis["KRSW"] = ("B", 0, RSW + " WORD" * 800)
    w.notams["KRSW"] = [notam(f"ILS RWY {n} GP U/S") for n in range(10, 15)]
    run(w, -60)
    body = w.sent[0][2]
    assert "WORD" not in body and "landing 6 (ILS)" in body and body.count("GP U/S") == 5


def test_thunderstorm_at_departure_is_named(w):
    w.metar = {"rawOb": "METAR X VCTS", "visib": "10+", "clouds": []}
    run(w, -60)
    assert "ATL: thunderstorms around departure (VCTS)" in w.sent[0][2]


def test_missing_data_never_reads_as_nothing_significant(w, monkeypatch):
    w.atc = RuntimeError("down")
    run(w, -60)
    body = w.sent[0][2]
    assert "! ATC status unavailable" in body and "Nothing significant" not in body
    w.cfg["alerts"]["compact"] = True
    monkeypatch.setenv("NOTAM_PROVIDER", "none")
    w.atc = []
    from pretrip import checks
    body = alert_format.compact(checks.check_leg(w.legs[0], w.cfg), w.cfg["alerts"])
    assert "RSW NOTAMs: not checked" in body and "Nothing significant" not in body


def test_metar_where_there_is_no_atis(w):
    w.atis_down = True
    w.metar = {"rawOb": "METAR KXXX 221353Z 09007KT 10SM CLR 06/M01 A3013", "visib": "10+", "clouds": []}
    run(w, -60)
    assert "RSW METAR 1353Z (no ATIS)\n Wind 090/07 true, A3013, 06/M01" in w.sent[0][2]


def test_switches(w):
    a = w.cfg["alerts"]
    assert alert_format.is_compact(a) and alert_format.is_compact({"channel": "ntfy"})
    assert not alert_format.is_compact(dict(a, compact=False))
    assert not alert_format.is_compact(dict(a, channel="telegram"))


def test_broken_compact_sends_the_full_one(w, monkeypatch):
    monkeypatch.setattr(alert_format, "compact", lambda *a: 1 / 0)
    run(w, -60)
    assert "RSW Weather:" in w.sent[0][2]


def test_show_all_on_alert_update_and_recheck(w):
    run(w, -60)
    r = tap(w)
    assert (r.status_code, r.get_data(as_text=True)) == (200, "Sent\n")
    full = w.pushed[0]["bodies"][0]
    assert full.startswith(f"Full details, checked {w.dep0 - 70 * MIN:%H%M}Z\n") and "TAF KRSW NR1" in full
    assert tap(w).get_data(as_text=True) == "Already sent\n" and len(w.pushed) == 1

    run(w, -43)
    w.atc = STOP
    run(w, -38)
    assert len(w.sent) == 2 and "update" in w.sent[1][1]
    # Something new to show, so this tap is not a repeat. The first button gives the same.
    assert tap(w).status_code == 200 and "Ground Stop" in w.pushed[1]["bodies"][0]
    tap(w, 0)
    assert len(w.pushed) == 2

    w.move(40)
    run(w, -36)
    assert "no significant changes" in w.sent[2][1]
    tap(w)
    assert f"/{w.legs[0].dep:%H%M}Z" in w.pushed[2]["bodies"][0] and len({b[0]["url"] for b in w.buttons}) == 1


def test_button_works_after_a_restart(w, monkeypatch):
    run(w, -60)
    monkeypatch.setattr(app, "track", tracker.Tracker(w.dir))
    assert tap(w).status_code == 200


def test_state_of_an_older_version_gets_an_id(w):
    run(w, -58)
    for k in ("id", "full"):
        w.track.records[0].pop(k)
    w.track.save()
    w.track = tracker.Tracker(w.dir)
    w.atc = STOP
    run(w, -50)
    assert len(w.sent) == 2 and w.buttons[1]


def test_full_message_saved_by_0_21(w):
    run(w, -60)
    f = w.track.records[0]["full"]
    f["body"] = f.pop("bodies")[0]
    assert tap(w).status_code == 200 and w.pushed[0]["bodies"] == [f["body"]]


def test_only_the_push_route_and_only_with_the_key(w):
    run(w, -60)
    leg_id = w.track.records[0]["id"]
    good = f"/push/{show_all.key(leg_id)}/{leg_id}"
    for method, path in [("get", good), ("options", good), ("get", "/"), ("get", "/schedule"), ("post", "/refresh"),
                         ("post", "/approaches"), ("post", f"/push/{TOKEN}/{leg_id}"), ("post", "/push//" + leg_id),
                         ("post", f"/push/{show_all.key('test')}/{leg_id}"), ("post", good + "/"),
                         ("post", f"/push/\u00e9/{leg_id}")]:
        r = getattr(w.client, method)(path)
        assert (r.status_code, r.get_data(as_text=True)) == (404, "Not found\n"), (method, path)
    assert w.pushed == []
    assert w.client.post(f"/push/{show_all.key('gone')}/gone").status_code == 410
    assert w.client.post(f"/push/{show_all.key('test')}/test").status_code == 200
    # The page's own server doesn't have the route.
    assert app.app.test_client().post(good).status_code == 404


def test_limits(w, monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(show_all.time, "time", lambda: now[0])
    for _ in range(show_all.MAX_BAD):
        assert w.client.post("/push/x/y").status_code == 404
    assert w.client.post("/push/x/y").status_code == 429
    path = f"/push/{show_all.key('test')}/test"   # a real tap still works
    codes = []
    for _ in range(show_all.MAX_SENDS + 1):
        codes.append(w.client.post(path).status_code)
        now[0] += show_all.REPEAT_SECONDS - 1 + 1
    # One a minute: ten in the window, which by then has moved on.
    assert codes == [200] * 11
    now[0] += 1
    for i in range(show_all.MAX_SENDS + 1):
        monkeypatch.setitem(show_all.TEST_MESSAGE, "bodies", [str(i)])
        codes.append(w.client.post(path).status_code)
    assert codes[-1] == 429


def test_failed_push_can_be_retried_and_nothing_secret_is_logged(w, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    run(w, -60)

    def fail(m):
        raise RuntimeError("Alert send failed")
    client = show_all.create_app(app.full_message, fail).test_client()
    url = w.buttons[0][0]["url"].replace("https://pretrip.example.com", "")
    assert [client.post(url).status_code for _ in range(2)] == [502, 502]
    tap(w)
    client.post(url + "x")
    key = url.split("/")[2]
    assert key not in caplog.text and TOKEN not in caplog.text


@pytest.mark.parametrize("env, why", [
    ({"PUSH_TOKEN": ""}, "PUSH_TOKEN is not set"), ({"PUSH_TOKEN": "short"}, "shorter"),
    ({"PUBLIC_BASE_URL": ""}, "PUBLIC_BASE_URL is not set"), ({"PUBLIC_BASE_URL": "pretrip.example.com"}, "http"),
])
def test_no_button_without_setup(w, monkeypatch, env, why):
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    assert why in show_all.problem()
    run(w, -60)
    assert len(w.sent) == 1 and w.buttons == [None]
    if "PUSH_TOKEN" in env:
        assert show_all.start(None, None) is None
        assert w.client.post(f"/push/{show_all.key('test')}/test").status_code == 404


def test_actions_header(monkeypatch):
    sent = []

    class R:
        ok, status_code, text = True, 200, '{"id": "abc123"}'

        def json(self):
            return {"id": "abc123"}
    monkeypatch.setenv("NTFY_TOPIC", "t")
    monkeypatch.setenv("PUSH_TOKEN", TOKEN)
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://p.example.com")
    monkeypatch.setattr(alerts.requests, "post", lambda url, data, headers, timeout: sent.append(headers) or R())
    alerts.send("T", "b", {"channel": "ntfy"}, actions=show_all.button("abc"))
    a, = json.loads(sent[0]["Actions"])
    assert a == {"action": "http", "label": "Show all", "method": "POST",
                 "url": f"https://p.example.com/push/{show_all.key('abc')}/abc"}
    assert TOKEN not in sent[0]["Actions"]

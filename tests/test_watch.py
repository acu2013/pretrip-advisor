"""The watch between the alert and departure: silent unless something
significant changed, each change reported once, and never in the way."""
import time

import pytest

from pretrip import app, atis_parse, checks, datis, notam_store, notams, tracker
from test_datis import Reply
from test_tracker import MIN, leg, notam, run, w as base_world  # noqa: F401

REAL_GET = notams.get
# The first look comes with the tick after the alert.
LOOKS = [-59, *range(-55, -14, 5)]
ATIS = {"KATL": "ATL ATIS INFO {} {}Z. ARR EXPECT ILS RWY 26R. DEPG RWY 27R.",
        "KRSW": "RSW ATIS INFO {} {}Z. ILS RWY 6 APCH IN USE. LNDG AND DEPG RWY 6."}


@pytest.fixture
def w(base_world, monkeypatch):  # noqa: F811
    w = base_world
    w.cfg["alerts"].pop("watch")   # built-in defaults, as with an older config.yaml
    w.cfg["alerts"].pop("significant_changes")
    monkeypatch.setattr(time, "time", lambda: w.now.timestamp())
    w.atis = {k: ("A", 0, v) for k, v in ATIS.items()}   # letter, minutes from departure - 90, text
    w.atis_down = False

    def get(url, *a):
        if w.atis_down:
            raise datis.requests.ConnectionError("down")
        code, at, text = w.atis[url[-4:]]
        when = f"{w.dep0 + (at - 90) * MIN:%H%M}"
        return Reply([{"type": "combined", "code": code, "datis": text.format(code, when), "time": when,
                       "updatedAt": None}])
    monkeypatch.setattr(datis, "_get", get)
    w.looks = []
    real = checks.watch_leg

    def look(*a):
        w.looks.append(round((w.now - w.dep0) / MIN))
        return real(*a)
    monkeypatch.setattr(checks, "watch_leg", look)
    return w


def at(w):
    return [round((t - w.dep0) / MIN) for t, _, _ in w.sent]


def atis(w, icao, letter, text, minute=40):
    w.atis[icao] = (letter, minute, text)


def test_every_five_minutes_until_15_before_and_silent(w):
    run(w, 30)
    assert w.looks == LOOKS
    assert at(w) == [-60]
    assert "Last looked for changes" in w.track.describe(w.legs[0])


def test_interval_and_end_from_config(w):
    w.cfg["alerts"]["watch"] = {"every_minutes": 10, "stop_before_departure_minutes": 25}
    run(w, 0)
    assert w.looks == [-59, -50, -40, -30]


@pytest.mark.parametrize("off", [{"enabled": False}, False])
def test_off(w, off):
    w.cfg["alerts"]["watch"] = off
    run(w, 0)
    assert w.looks == [] and at(w) == [-60]


@pytest.mark.parametrize("bad", ["x", {"every_minutes": "often", "stop_before_departure_minutes": None}, [1]])
def test_unusable_settings_fall_back(w, bad):
    w.cfg["alerts"]["watch"] = bad
    w.cfg["alerts"]["significant_changes"] = "x"
    run(w, 0)
    assert w.looks == LOOKS and at(w) == [-60]


LOW = {"rawOb": "SPECI LOW", "visib": 0.25, "clouds": []}
STOP = [{"airport": "RSW", "type": "Ground Stop", "details": "Reason: thunderstorms"}]


@pytest.mark.parametrize("change, title, text", [
    (lambda w: w.tafs.update(KRSW=w.taf("KRSW", 2)), "TAF RSW", "TAF KRSW NR2"),
    (lambda w: w.tafs.update(KATL=w.taf("KATL", 2)), "TAF ATL", "TAF KATL NR2"),
    (lambda w: setattr(w, "metar", LOW), "T/O ALT REQ", "Takeoff Alternate Required: Y"),
    (lambda w: w.notams["KRSW"].append(notam("RWY 06/24 CLSD")), "NOTAMs RSW", "RWY 06/24 CLSD"),
    (lambda w: w.notams["KATL"].append(notam("RWY 9L/27R CLSD")), "NOTAMs ATL", "RWY 9L/27R CLSD"),
    (lambda w: setattr(w, "atc", STOP), "ATC RSW", "New ATC RSW: Ground Stop Reason: thunderstorms"),
    (lambda w: atis(w, "KRSW", "B", "RSW INFO {} {}Z. VISUAL APCH RWY 24 IN USE."), "RWYS RSW",
     "RSW landing 24 (VISUAL), was 6 (ILS) (ATIS B"),
    (lambda w: atis(w, "KRSW", "B", "RSW INFO {} {}Z. RNAV RWY 6 APCH IN USE."), "RWYS RSW",
     "RSW landing 6 (RNAV), was 6 (ILS)"),
    (lambda w: atis(w, "KATL", "B", "ATL INFO {} {}Z. ARR EXPECT ILS RWY 26R. DEPG RWY 26L."), "RWYS ATL",
     "ATL departing 26L, was 27R"),
    (lambda w: atis(w, "KRSW", "B", ATIS["KRSW"] + " RWY 14, 32 CLSD."), "RWY CLSD RSW",
     "RSW ATIS: RWY 14/32 closed"),
])
def test_one_short_message_per_change(w, change, title, text):
    run(w, -43)
    assert at(w) == [-60]
    change(w)
    run(w, 30)
    assert at(w) == [-60, -40]
    _, t, body = w.sent[1]
    body = body.replace("\\", "")
    assert t == "DL1736 ATL-RSW: update, " + title and text in body
    assert "40 min before departure" in body and len(body.splitlines()) < 12


@pytest.mark.parametrize("change", [
    lambda w: w.notams["KRSW"].append(notam("SVC ATIS U/S")),
    lambda w: setattr(w, "metar", {"rawOb": "SPECI FINE", "visib": "10+", "clouds": []}),
    lambda w: atis(w, "KRSW", "B", ATIS["KRSW"] + " BIRDS IN VICINITY."),
    lambda w: atis(w, "KATL", "B", "ATL INFO {} {}Z. ARR EXPECT ILS RWY 27L. DEPG RWY 27R."),   # not landing there
    lambda w: atis(w, "KRSW", "B", "RSW INFO {} {}Z. NOTHING RECOGNIZED."),
    lambda w: atis(w, "KRSW", "Z", "RSW INFO {} {}Z. VISUAL APCH RWY 24 IN USE.", minute=-30),   # older copy
])
def test_unflagged_changes_stay_silent(w, change):
    run(w, -43)
    change(w)
    run(w, 0)
    assert at(w) == [-60]


def test_optional_kinds_and_switching_off(w):
    w.cfg["alerts"]["significant_changes"] = {"new_atis": True, "new_metar": True, "new_taf": False}
    run(w, -43)
    w.tafs["KRSW"] = w.taf("KRSW", 2)
    run(w, -37)
    assert len(w.sent) == 1
    w.metar = {"rawOb": "SPECI FINE", "visib": "10+", "clouds": []}
    atis(w, "KRSW", "B", ATIS["KRSW"])
    run(w, 0)
    assert w.sent[1][1].endswith("update, ATIS RSW, METAR RSW, METAR ATL") and len(w.sent) == 2


def test_change_between_snapshot_and_alert_comes_right_after(w):
    run(w, -65)
    w.atc = STOP
    run(w, 0)
    assert at(w) == [-60, -59]


def test_sources_down_are_not_changes(w):
    w.metar = LOW
    w.atc = STOP
    w.notams["KRSW"] = [notam("RWY 06/24 CLSD")]
    run(w, -53)
    good, w.metar, w.atc, w.atis_down = (w.metar, w.atc), None, RuntimeError("down"), True
    tafs, w.tafs = w.tafs, {"KATL": None, "KRSW": None}
    run(w, -33)
    (w.metar, w.atc), w.atis_down, w.tafs = good, False, tafs
    run(w, 0)
    assert at(w) == [-60]


def test_failing_look_waits_its_turn_and_harms_nothing(w, monkeypatch):
    def boom(*a):
        w.looks.append(round((w.now - w.dep0) / MIN))
        raise RuntimeError("bug")
    monkeypatch.setattr(checks, "watch_leg", boom)
    run(w, 0)
    assert w.looks == LOOKS and at(w) == [-60]


def test_failed_send_is_retried(w):
    run(w, -43)
    w.atc, w.fail_sends = STOP, 2
    run(w, 0)
    assert at(w) == [-60, -38]


def test_ended_and_repeated_items(w):
    """An old TAF or NOTAM showing up again isn't news; a second ground stop is."""
    run(w, -58)
    w.tafs["KRSW"], old = w.taf("KRSW", 2), w.tafs["KRSW"]
    w.atc, w.notams["KRSW"] = STOP, [notam("RWY 06/24 CLSD")]
    run(w, -53)
    assert len(w.sent) == 2 and w.sent[1][1].endswith("update, TAF RSW, NOTAMs RSW, ATC RSW")
    w.tafs["KRSW"], w.atc, w.notams["KRSW"] = old, [], []
    run(w, -48)
    w.notams["KRSW"] = [notam("RWY 06/24 CLSD")]
    run(w, -43)
    assert len(w.sent) == 2
    w.atc = STOP
    run(w, 0)
    assert len(w.sent) == 3


def test_slow_atc_growth_adds_up(w):
    def delay(n):
        w.atc = [{"airport": "ATL", "type": "Ground Delay", "details": f"Avg: {n} minutes"}]
    delay(30)
    for i, until in enumerate(range(-58, -14, 5)):
        run(w, until)
        delay(30 + 6 * (i + 1))
    assert len(w.sent) == 3   # +18 twice, not every look
    assert w.sent[1][1].endswith("update, ATC ATL")


def test_closure_known_from_a_notam_not_repeated_by_atis(w):
    w.notams["KRSW"] = [notam("RWY 14/32 CLSD")]
    run(w, -43)
    atis(w, "KRSW", "B", ATIS["KRSW"] + " RWY 32 CLSD.")
    run(w, 0)
    assert at(w) == [-60]


def test_big_move_recheck_then_watch_for_the_new_time(w):
    run(w, -43)
    w.atc = STOP
    run(w, -38)
    w.move(40)
    run(w, 60)
    # The re-check compares with the update, so the ground stop isn't news.
    assert at(w) == [-60, -40, -37] and "no significant changes" in w.sent[2][1]
    assert [x for x in w.looks if x > -37] == list(range(-20, 26, 5))


def test_restart_goes_on_without_repeats(w):
    run(w, -43)
    w.atc = STOP
    run(w, -38)
    w.track = tracker.Tracker(w.dir)
    run(w, 0)
    assert at(w) == [-60, -40] and w.looks == LOOKS


def test_state_from_older_version(w):
    run(w, -58)
    r = w.track.records[0]
    for k in ("atis", "metar", "notams_ok", "closed"):
        r["signature"].pop(k)
    r.pop("watched")
    run(w, -43)
    assert at(w) == [-60]
    w.atc = STOP
    run(w, 0)
    assert at(w) == [-60, -40]


def test_due_alert_of_another_leg_goes_first(w, monkeypatch):
    w.legs = [leg(w.dep0), leg(w.dep0 + 20 * MIN, flight="DL9")]
    order, real = [], app._handle

    def handle(leg, p, *a):
        order.append((round((w.now - w.dep0) / MIN), leg.flight))
        return real(leg, p, *a)
    monkeypatch.setattr(app, "_handle", handle)
    run(w, 0)
    assert [f for t, f in order if t == -40] == ["DL9", "DL1736"]
    assert at(w) == [-60, -40]


def test_production_notam_limit(w, monkeypatch):
    """One pull per 3 minutes: the airports take turns, each about every 15
    minutes, and slots reserved for another leg's alert stay free."""
    monkeypatch.setenv("NOTAM_PROVIDER", "nms")
    monkeypatch.setenv("NMS_BASE_URL", "https://api-nms.aim.faa.gov/nmsapi/v1")
    monkeypatch.setattr(notams, "get", REAL_GET)
    notams.configure(w.cfg["notams"])
    pulls = []

    def pull(loc, sched):
        notam_store.limiter.acquire(scheduled=sched)
        pulls.append((round((w.now - w.dep0) / MIN), loc))
        return []
    monkeypatch.setattr(notams, "_nms_get", pull)
    for i in ("KATL", "KRSW"):
        notam_store.cache.update(i, ident="icao")
    w.legs = [leg(w.dep0), leg(w.dep0 + 40 * MIN, flight="DL9")]
    run(w, 30)
    times = [t for t, _ in pulls]
    assert all(b - a >= 3 for a, b in zip(times, times[1:]))
    for apt in ("KATL", "KRSW"):   # kept up to date, without using every slot
        mine = [t for t, loc in pulls if loc == apt]
        assert max(b - a for a, b in zip(mine, mine[1:])) <= 25
    assert len([t for t in times if -60 <= t <= 25]) <= 14
    assert at(w) == [-60, -20]   # the other leg's alert on time


@pytest.mark.parametrize("text, closed", [
    # Wording seen on atis.info, 2026-12-22.
    ("RWY 4L, 22R CLSD", ["4L/22R"]),
    ("RY 28R, 1R CLSD", ["1R/19L", "10L/28R"]),
    ("RWYS 4, 22 CLSD", ["4/22"]),
    ("RWY 27L, 9R CLSD, RWY 27R, 9L CLSD", ["9L/27R", "9R/27L"]),
    ("RWY 31 CLSD, RWY 20R CLSD", ["2L/20R", "13/31"]),
    ("TWY E CLSD BTN RWY, 16R AND TWY T", []),
    ("RUNWAY 9R HOLDING PAD CLSD", []),
    ("TWY S CLSD BTN RWY 27R AND RWY 35", []),
    ("NORTH PART RWY 30 HOLD BLOCK CLSD", []),
    ("TWY G BTN Y AND K CLSD, TWY K BTN RWY 31R AND E1 CLOSED", []),
    ("RUNWAY 9 IS CLOSED", ["9/27"]),
    ("RWY 9 IN USE. TWY B CLSD", []),
    ("", []),
    (None, []),
])
def test_closures_in_atis(text, closed):
    assert atis_parse.closures(text) == closed

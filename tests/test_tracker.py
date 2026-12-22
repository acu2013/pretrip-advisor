"""Snapshot, lock and re-check when the departure time moves. The app's
background tick runs against a simulated clock, schedule and weather."""
import json
import time
from datetime import datetime, timedelta, timezone

import pytest

from pretrip import alerts, app, atc, checks, config, notam_store, notams, tracker, weather
from pretrip.schedule import Leg

MIN = timedelta(minutes=1)


def ts(dt):
    return int(dt.timestamp())


def leg(dep, flight="DL1736", **kw):
    return Leg("T1", flight, "ATL", "RSW", dep, dep + timedelta(hours=2), **kw)


class World:
    """Everything the tick sees, changeable by the test."""

    def __init__(self, dep):
        self.dep0 = dep
        self.now = dep - 100 * MIN
        self.legs = [leg(dep)]
        self.tafs = {i: self.taf(i) for i in ("KATL", "KRSW")}
        self.metar = {"rawOb": "METAR CLEAR", "visib": "10+", "clouds": []}
        self.atc = []
        self.notams = {"KATL": [], "KRSW": []}
        self.sent = []       # (time, title, body)
        self.fail_sends = 0
        self.checks = 0

    def taf(self, icao, n=1, base=5000):
        return {"rawTAF": f"TAF {icao} NR{n}", "validTimeTo": ts(self.dep0 + timedelta(hours=24)),
                "fcsts": [{"timeFrom": ts(self.dep0 - timedelta(hours=6)),
                           "timeTo": ts(self.dep0 + timedelta(hours=24)),
                           "visib": "6+", "clouds": [{"cover": "BKN", "base": base}]}]}

    def move(self, minutes):
        self.legs = [leg(self.dep0 + minutes * MIN)]


@pytest.fixture
def w(tmp_path, monkeypatch):
    monkeypatch.setenv("NOTAM_PROVIDER", "legacy")
    w = World(datetime.now(timezone.utc).replace(second=0, microsecond=0) + 100 * MIN)
    w.cfg = config.load()
    w.cfg["alerts"]["watch"] = {"enabled": False}   # see test_watch.py
    w.cfg["alerts"]["compact"] = False   # see test_compact.py
    w.track = tracker.Tracker(str(tmp_path))
    w.dir = str(tmp_path)
    monkeypatch.setattr(app, "utcnow", lambda: w.now)
    monkeypatch.setattr(app, "upcoming", lambda c, now: list(w.legs))
    monkeypatch.setattr(weather, "fetch_taf", lambda icao: w.tafs[icao])
    monkeypatch.setattr(weather, "fetch_metar", lambda icao: w.metar)
    monkeypatch.setattr(notams, "get", lambda icao: w.notams[icao])

    def fetch_atc():
        if isinstance(w.atc, Exception):
            raise w.atc
        return w.atc
    monkeypatch.setattr(atc, "fetch", fetch_atc)

    def send(title, body, cfg, **kw):
        if w.fail_sends:
            w.fail_sends -= 1
            raise RuntimeError("Alert send failed")
        w.sent.append((w.now, title, body))
    monkeypatch.setattr(alerts, "send", send)
    real = checks.check_leg

    def check(leg, c):
        w.checks += 1
        return real(leg, c)
    monkeypatch.setattr(checks, "check_leg", check)
    return w


def run(w, until, step=1):
    """Tick every minute until `until` minutes from the original departure."""
    while w.now <= w.dep0 + until * MIN:
        app.alert_tick(w.cfg, w.track)
        w.now += step * MIN


def notam(text):
    return {"number": "1", "text": text, "start": None, "end": None, "cancelled": False,
            "type": "N", "classification": "DOM"}


SHORT = "Re-check complete, no significant changes."


def test_snapshot_locked_then_sent_once(w):
    run(w, -61)
    assert w.checks == 1 and w.sent == []
    assert "Alert locked" in w.track.describe(w.legs[0])
    w.tafs["KRSW"] = w.taf("KRSW", 2, base=600)   # after the snapshot: not in the alert
    run(w, 30)
    assert w.checks == 1 and len(w.sent) == 1
    when, title, body = w.sent[0]
    assert when == w.dep0 - 60 * MIN
    assert title == "DL1736 ATL-RSW: no flags" and "NR1" in body and "NR2" not in body


@pytest.mark.parametrize("shift", [-10, -5, 5, 10])
@pytest.mark.parametrize("at", [-75, -65, -61, -60, -59, -30])
def test_small_move_one_alert_whenever_it_comes(w, shift, at):
    run(w, at - 1)
    w.move(shift)
    run(w, 30)
    assert len(w.sent) == 1 and w.checks == 1
    if at in (-65, -61):
        assert w.sent[0][0] == w.dep0 - 60 * MIN   # still at the original time
        assert f"({shift:+d} min), checked for {w.dep0:%H%M}Z" in w.sent[0][2]


def test_small_moves_add_up_against_the_checked_time(w):
    run(w, -50)
    w.move(8)
    run(w, -40)
    assert len(w.sent) == 1
    w.move(16)
    run(w, -30)
    assert len(w.sent) == 2 and "moved +16 min" in w.sent[1][2]


def test_big_move_no_changes_short_message(w):
    run(w, -50)
    w.move(25)
    run(w, 60)
    assert len(w.sent) == 2 and w.checks == 2
    when, title, body = w.sent[1]
    assert when == w.dep0 - 49 * MIN
    assert title == "DL1736 ATL-RSW: re-check, no significant changes"
    assert body.startswith("Departure moved +25 min") and SHORT in body
    assert len(body.splitlines()) == 2


def test_earlier_departure_rechecked(w):
    run(w, -50)
    w.move(-15)
    run(w, 30)
    assert len(w.sent) == 2 and "moved -15 min" in w.sent[1][2]


@pytest.mark.parametrize("change, text", [
    (lambda w: w.tafs.update(KRSW=w.taf("KRSW", 2)), "new TAF RSW"),
    (lambda w: w.tafs.update(KATL=w.taf("KATL", 2)), "new TAF ATL"),
    (lambda w: w.notams["KRSW"].append(notam("RWY 06/24 CLSD")), "1 new flagged NOTAM RSW"),
    (lambda w: w.notams["KATL"].append(notam("RWY 9L/27R CLSD")), "1 new flagged NOTAM ATL"),
    (lambda w: setattr(w, "atc", [{"airport": "ATL", "type": "Ground Stop", "details": "x"}]),
     "new ATC ATL Ground Stop"),
    (lambda w: setattr(w, "metar", {"rawOb": "METAR LOW", "visib": 0.25, "clouds": []}),
     "takeoff alternate required N to Y"),
])
def test_big_move_with_changes_full_alert(w, change, text):
    run(w, -50)
    change(w)
    w.move(25)
    run(w, 60)
    assert len(w.sent) == 2
    _, title, body = w.sent[1]
    assert "(+25 min): " in title and "re-checked" in body and text in body
    assert "Takeoff Alternate Required:" in body and SHORT not in body


def test_insignificant_changes_stay_short(w):
    w.atc = [{"airport": "ATL", "type": "Ground Delay", "details": "Avg: 45 minutes"}]
    w.notams["KRSW"] = [notam("RWY 06/24 CLSD")]
    run(w, -50)
    w.atc = [{"airport": "ATL", "type": "Ground Delay", "details": "Avg: 52 minutes"}]
    w.notams["KRSW"] = [notam("SVC ATIS U/S")]                     # flagged gone, unflagged new
    w.metar = {"rawOb": "METAR OTHER", "visib": "10+", "clouds": []}   # still no alternate
    w.move(25)
    run(w, 0)
    assert len(w.sent) == 2 and SHORT in w.sent[1][2]


def test_longer_atc_delay_is_significant(w):
    w.atc = [{"airport": "ATL", "type": "Ground Delay", "details": "Avg: 45 minutes"}]
    run(w, -50)
    w.atc = [{"airport": "ATL", "type": "Ground Delay", "details": "Avg: 1 hour and 30 minutes"}]
    w.move(25)
    run(w, 0)
    assert "longer ATC ATL Ground Delay" in w.sent[1][2]


def test_failed_check_never_says_no_changes(w):
    run(w, -50)
    w.atc = RuntimeError("down")
    w.move(25)
    run(w, 0)
    assert len(w.sent) == 2
    assert SHORT not in w.sent[1][2] and "ATC status unavailable" in w.sent[1][2]


def test_moved_between_snapshot_and_alert_still_one_alert(w):
    run(w, -65)
    assert w.checks == 1
    w.move(25)
    run(w, 60)
    assert w.checks == 2 and len(w.sent) == 1
    when, _, body = w.sent[0]
    assert when == w.dep0 + 25 * MIN - 60 * MIN
    assert "Departure moved +25 min" in body and "Takeoff Alternate Required" in body


def test_long_delay_checked_again_before_new_departure(w):
    run(w, -50)
    w.move(180)
    run(w, 170)
    assert [round((t - w.dep0) / MIN) for t, _, _ in w.sent] == [-60, -49, 120]
    assert w.sent[2][2].startswith("Re-checked 60 min before the new departure")


def test_delay_posted_after_scheduled_departure(w):
    run(w, 5)
    w.move(40)
    run(w, 60)
    assert len(w.sent) == 2


def test_failed_send_retried_without_new_check(w):
    w.fail_sends = 3
    run(w, 0)
    assert w.checks == 1 and len(w.sent) == 1
    assert w.sent[0][0] == w.dep0 - 57 * MIN


def test_incomplete_snapshot_retried_until_alert_time(w):
    w.atc = RuntimeError("down")
    run(w, -67)
    assert w.checks > 1 and w.sent == []
    w.atc = []
    run(w, 0)
    assert len(w.sent) == 1 and "unavailable" not in w.sent[0][2]


def test_survives_restart(w):
    run(w, -65)
    w.track = tracker.Tracker(w.dir)
    run(w, -50)
    assert w.checks == 1 and len(w.sent) == 1
    w.track = tracker.Tracker(w.dir)
    w.move(5)
    run(w, -40)
    assert len(w.sent) == 1
    w.move(30)
    run(w, 0)
    assert len(w.sent) == 2 and SHORT in w.sent[1][2]


def test_alerts_sent_by_older_version_not_repeated(w):
    with open(w.dir + "/alerts_sent.json", "w") as f:
        json.dump([w.legs[0].key], f)
    w.track = tracker.Tracker(w.dir)
    run(w, -40)
    assert w.sent == []
    w.move(5)
    run(w, -30)
    assert w.sent == []
    w.move(30)
    run(w, 0)
    assert len(w.sent) == 1 and SHORT not in w.sent[0][2]


def test_same_flight_next_day_is_its_own_leg(w):
    w.legs = [leg(w.dep0), leg(w.dep0), leg(w.dep0 + timedelta(days=1))]   # one listed twice
    run(w, 0)
    assert len(w.sent) == 1
    run(w, 24 * 60, step=2)
    assert len(w.sent) == 2


def test_deadhead_skipped_unless_enabled(w):
    w.legs = [leg(w.dep0, deadhead=True)]
    run(w, -40)
    assert w.sent == []
    w.cfg["alerts"]["include_deadheads"] = True
    run(w, -30)
    assert len(w.sent) == 1


def test_issues_only_stays_quiet(w):
    w.cfg["alerts"]["send"] = "issues"
    run(w, -50)
    w.move(25)
    run(w, 0)
    assert w.checks == 2 and w.sent == []


def test_old_config_gets_defaults():
    s = tracker.settings({"lead_time_minutes": 60})
    assert (s["snapshot"], s["early"], s["late"]) == (70 * MIN, 10 * MIN, 10 * MIN)
    assert tracker.settings({"lead_time_minutes": 90})["snapshot"] == 90 * MIN


def test_schedule_read_more_often_near_departure(w, monkeypatch):
    monkeypatch.setitem(app.state, "refreshed", w.dep0 - 206 * MIN)
    assert not app.refresh_due(w.cfg, w.legs, w.dep0 - 200 * MIN)
    monkeypatch.setitem(app.state, "refreshed", w.dep0 - 71 * MIN)
    assert app.refresh_due(w.cfg, w.legs, w.dep0 - 65 * MIN)


def test_recheck_pulls_notams_again_within_rate_limit(w, monkeypatch):
    """Production NOTAM spacing: the re-check waits for fresh pulls of both
    airports instead of comparing the old answer with itself."""
    monkeypatch.setenv("NOTAM_PROVIDER", "nms")
    monkeypatch.setenv("NMS_BASE_URL", "https://api-nms.aim.faa.gov/nmsapi/v1")
    monkeypatch.setattr(time, "time", lambda: w.now.timestamp())
    notams.configure(w.cfg["notams"])
    pulls = []

    def prefetch(icao, serves_until):
        notam_store.limiter.acquire(scheduled=True)
        pulls.append((w.now, icao))
        notam_store.cache.put(icao, [], serves_until, ident="icao")
    monkeypatch.setattr(notams, "prefetch", prefetch)
    for i in ("KATL", "KRSW"):
        notam_store.cache.update(i, ident="icao")
    run(w, -58)
    assert len(w.sent) == 1 and len(pulls) == 2
    assert max(t for t, _ in pulls) <= w.dep0 - 70 * MIN   # in before the snapshot
    w.move(25)
    run(w, 0)
    again = pulls[2:]
    assert sorted(i for _, i in again) == ["KATL", "KRSW"]
    assert w.sent[1][0] >= max(t for t, _ in again) and SHORT in w.sent[1][2]
    assert len(w.sent) == 2

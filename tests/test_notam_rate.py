"""NMS-API rate limit: settings, the shared limiter, the per-airport cache
and the alert prefetch scheduler. No network; the clock is simulated."""
import time
from datetime import datetime, timedelta, timezone

import pytest

from pretrip import airports, notam_store, notams, prefetch
from pretrip.schedule import Leg

PROD = "https://api-nms.aim.faa.gov/nmsapi/v1"


class Resp:
    def __init__(self, status, body=None):
        self.status_code, self._body = status, body
        self.url = PROD
        self.ok = 200 <= status < 300
        self.content = b"" if body is None else b"x"

    def json(self):
        return self._body


def feature(number, text):
    return {"properties": {"coreNOTAMData": {"notam": {
        "number": number, "text": text, "effectiveStart": "2026-12-17T00:00:00Z",
        "effectiveEnd": "PERM", "classification": "DOM"}}}}


class Clock:
    def __init__(self, t):
        self.t = float(t)

    def __call__(self):
        return self.t


@pytest.fixture
def api(monkeypatch):
    """Production NMS settings, a fake clock and a fake API that records
    (time, location) for every data pull."""
    monkeypatch.setenv("NOTAM_PROVIDER", "nms")
    monkeypatch.setenv("FAA_CLIENT_ID", "id")
    monkeypatch.setenv("FAA_CLIENT_SECRET", "secret")
    monkeypatch.setenv("NMS_BASE_URL", PROD)
    clock = Clock(datetime(2026, 12, 20, 12, tzinfo=timezone.utc).timestamp())
    monkeypatch.setattr(time, "time", clock)
    notams._token.update(value=None, expires=0)
    notams.configure({})
    pulls, answers = [], []

    def get(url, params=None, headers=None, timeout=None):
        pulls.append((clock.t, params["location"]))
        if answers:
            return answers.pop(0)
        return Resp(200, {"data": {"geojson": [feature("1", f"{params['location']} RWY 9 CLSD")]}})

    monkeypatch.setattr(notams.requests, "get", get)
    monkeypatch.setattr(notams.requests, "post", lambda *a, **k: Resp(
        200, {"access_token": "tok", "expires_in": 1799}))
    return {"clock": clock, "pulls": pulls, "answers": answers}


def leg(flight, origin, dest, dep):
    return Leg("T1", flight, origin, dest, dep, dep + timedelta(hours=2))


CFG = {"alerts": {"lead_time_minutes": 60}, "takeoff_alternate": {"enabled": True}}


# --- settings ------------------------------------------------------------

def test_interval_auto_by_host():
    assert notam_store.configure(None, notams.NMS_STAGING)["interval"] == 1.1
    assert notam_store.configure({"min_seconds_between_pulls": "auto"}, PROD)["interval"] == 185


def test_production_floor_and_override(monkeypatch):
    assert notam_store.configure({"min_seconds_between_pulls": 60}, PROD)["interval"] == 180
    assert notam_store.configure({"min_seconds_between_pulls": 300}, PROD)["interval"] == 300
    assert notam_store.configure({"min_seconds_between_pulls": 60,
                                  "production_min_seconds": 30}, PROD)["interval"] == 60
    assert notam_store.configure({"min_seconds_between_pulls": 0}, notams.NMS_STAGING)["interval"] == 0
    # An old .env with the staging spacing can't break production.
    monkeypatch.setenv("NMS_MIN_INTERVAL_SECONDS", "1.1")
    assert notam_store.configure(None, PROD)["interval"] == 180
    assert notam_store.configure(None, notams.NMS_STAGING)["interval"] == 1.1


# --- limiter and cache ---------------------------------------------------

def test_one_pull_per_interval_and_cache_reuse(api):
    assert notams.get("KATL")
    assert notams.get("KATL")  # cached: no second pull
    assert len(api["pulls"]) == 1
    with pytest.raises(notams.RateLimited, match=r"one NOTAM pull every 3m 05s\), retry in 3m 05s"):
        notams.get("KRSW")
    api["clock"].t += 100
    with pytest.raises(notams.NotamError, match="retry in 1m 25s"):
        notams.get("KRSW")
    api["clock"].t += 85
    assert notams.get("KRSW")
    assert [p[1] for p in api["pulls"]] == ["KATL", "KRSW"]


def test_limit_shared_across_processes(api):
    """The limiter lives in DATA_DIR, so a second process (the console check)
    sees the app's last pull."""
    notams.get("KATL")
    other = notam_store.Limiter()
    with pytest.raises(notams.RateLimited):
        other.acquire()


def test_cache_survives_restart(api):
    notams.get("KATL")
    notam_store.cache.clear()  # memory gone, file in DATA_DIR stays
    api["clock"].t += 600
    assert notams.get("KATL")
    assert len(api["pulls"]) == 1


def test_429_backs_off_and_doubles(api):
    api["answers"] += [Resp(429), Resp(429)]
    with pytest.raises(notams.NotamError, match="HTTP 429.*6m 10s"):
        notams.get("KATL")
    api["clock"].t += 300
    with pytest.raises(notams.RateLimited):
        notams.get("KDEN")
    api["clock"].t += 71  # 6m 11s after the 429
    with pytest.raises(notams.NotamError, match="12m 20s"):
        notams.get("KDEN")
    api["clock"].t += 741
    assert notams.get("KDEN")
    assert notam_store.limiter.state()["strikes"] == 0


def test_failed_airport_not_retried_at_once(api):
    api["answers"].append(Resp(500))
    with pytest.raises(notams.NotamError, match="HTTP 500"):
        notams.get("KATL")
    api["clock"].t += 200  # limiter free again, but the failure pause isn't over
    notams.configure({"fetch": {"retry_after_failure_seconds": 300}})
    with pytest.raises(notams.NotamError, match="HTTP 500.*retry in"):
        notams.get("KATL")
    assert len(api["pulls"]) == 1


def test_faa_identifier_learned(api):
    """KATL empty, ATL has NOTAMs: two pulls (3 min apart in production), then
    only ATL from then on."""
    api["answers"].append(Resp(200, {"data": {"geojson": []}}))
    assert notams.pulls_needed("KATL") == 2
    with pytest.raises(notams.RateLimited):
        notams.get("KATL")
    assert notams.pulls_needed("KATL") == 1
    api["clock"].t += 185
    assert notams.get("KATL")
    assert [p[1] for p in api["pulls"]] == ["KATL", "ATL"]
    api["clock"].t += 3600
    notams.get("KATL")
    assert api["pulls"][-1][1] == "ATL"
    assert notams.pulls_needed("KATL") == 1
    assert notams.pulls_needed("CYYZ") == 1


def test_manual_pull_cannot_take_reserved_slot(api):
    now = api["clock"].t
    notam_store.limiter.reserve(now + 100, now + 500)
    with pytest.raises(notams.RateLimited, match="reserved for an upcoming alert.*retry in 8m 20s"):
        notams.get("KATL")
    with notams.scheduled():
        assert notams.get("KATL")
    # Well before a reservation, a manual pull is fine.
    api["clock"].t += 1000
    notam_store.limiter.reserve(api["clock"].t + 400, api["clock"].t + 800)
    assert notams.get("KRSW")


# --- planner -------------------------------------------------------------

def known(*icaos):
    for i in icaos:
        notam_store.cache.update(i, ident="icao")


def test_city_pair_starts_early_enough(api):
    known("KATL", "KRSW")
    now = api["clock"].t
    dep = datetime.fromtimestamp(now, timezone.utc) + timedelta(hours=2)
    jobs = prefetch.plan(prefetch.needs([leg("DL1", "ATL", "RSW", dep)], CFG, now=now), now)
    alert = (dep - timedelta(hours=1)).timestamp()
    assert len(jobs) == 2
    assert jobs[1].pull_at == alert - 120
    assert jobs[1].pull_at - jobs[0].pull_at == 185


def test_unknown_airports_get_two_slots(api):
    now = api["clock"].t
    dep = datetime.fromtimestamp(now, timezone.utc) + timedelta(hours=2)
    jobs = prefetch.plan(prefetch.needs([leg("DL1", "ATL", "RSW", dep)], CFG, now=now), now)
    alert = (dep - timedelta(hours=1)).timestamp()
    assert jobs[0].pull_at == alert - 120 - 3 * 185


def test_back_to_back_legs_share_pulls(api):
    known("KATL", "KRSW")
    now = api["clock"].t
    d = datetime.fromtimestamp(now, timezone.utc) + timedelta(hours=2)
    legs = [leg("DL1", "ATL", "RSW", d), leg("DL2", "RSW", "ATL", d + timedelta(minutes=10))]
    jobs = prefetch.plan(prefetch.needs(legs, CFG, now=now), now)
    assert sorted(j.icao for j in jobs) == ["KATL", "KRSW"]
    assert all(len(j.legs) == 2 for j in jobs)
    # Further apart, each alert gets its own fresh pulls.
    legs[1] = leg("DL2", "RSW", "ATL", d + timedelta(hours=3))
    jobs = prefetch.plan(prefetch.needs(legs, CFG, now=now), now)
    assert len(jobs) == 4
    gaps = [b.pull_at - a.pull_at for a, b in zip(jobs, jobs[1:])]
    assert min(gaps) >= 185


def test_deadheads_and_sent_legs_skipped(api):
    now = api["clock"].t
    d = datetime.fromtimestamp(now, timezone.utc) + timedelta(hours=2)
    dh = leg("DL1", "ATL", "RSW", d)
    dh.deadhead = True
    done = leg("DL2", "ATL", "DEN", d)
    assert prefetch.needs([dh, done], CFG, timing=lambda l: None if l is done else (now, 0), now=now) == []


def test_tick_end_to_end(api):
    """Three legs with alerts close together in production: every pull is at
    least 3 min after the one before, all are done before each alert, the
    alert check reuses them, and page views never steal a slot."""
    known("KATL", "KRSW", "KDEN", "KMSP")
    clock, pulls = api["clock"], api["pulls"]
    d = datetime.fromtimestamp(clock.t, timezone.utc) + timedelta(hours=1, minutes=40)
    legs = [leg("DL1", "ATL", "RSW", d), leg("DL2", "DEN", "MSP", d + timedelta(minutes=5)),
            leg("DL3", "RSW", "DEN", d + timedelta(minutes=30))]
    alerts_at = {l.key: (l.dep - timedelta(hours=1)).timestamp() for l in legs}
    page_errors = 0
    end = max(alerts_at.values())
    while clock.t <= end:
        nap, waiting = prefetch.tick(legs, CFG)
        for l in legs:  # alert due now: its NOTAMs must already be here
            if alerts_at[l.key] <= clock.t < alerts_at[l.key] + 30:
                assert l.key not in waiting
                n = len(pulls)
                with notams.scheduled():
                    notams.get(airports.icao(l.dest))
                    notams.get(airports.icao(l.origin))
                assert len(pulls) == n
        try:  # someone keeps pressing "check anyway" for other airports
            notams.get(["KBOS", "KLGA", "KORD", "KSEA"][int(clock.t) % 4])
        except notams.RateLimited:
            page_errors += 1
        clock.t += max(5, min(60, nap))  # as the app's loop sleeps
    times = [t for t, _ in pulls]
    assert min(b - a for a, b in zip(times, times[1:])) >= 185
    assert {p[1] for p in pulls} >= {"KATL", "KRSW", "KDEN", "KMSP"}
    assert page_errors > 0


def test_alert_held_until_pulls_done_after_restart(api):
    """App started with an alert already due: the leg is reported as waiting
    until both airports are in, about one interval later."""
    known("KATL", "KRSW")
    clock = api["clock"]
    l = leg("DL1", "ATL", "RSW", datetime.fromtimestamp(clock.t, timezone.utc) + timedelta(minutes=59))
    nap, waiting = prefetch.tick([l], CFG)
    assert l.key in waiting and 180 <= nap <= 186
    clock.t += nap
    nap, waiting = prefetch.tick([l], CFG)
    assert not waiting
    assert len(api["pulls"]) == 2


def test_page_shows_rate_limit_message(api):
    """A leg checked from the page while the limit is in use says when to retry."""
    from pretrip import checks
    notams.get("KDEN")
    l = leg("DL1", "ATL", "RSW", datetime.fromtimestamp(api["clock"].t, timezone.utc) + timedelta(hours=5))
    cfg = __import__("yaml").safe_load(open("config.yaml"))
    from unittest import mock
    with mock.patch.object(checks.weather, "fetch_taf", return_value=None), \
         mock.patch.object(checks.weather, "fetch_metar", return_value=None), \
         mock.patch.object(checks.atc, "fetch", return_value=[]):
        rep = checks.check_leg(l, cfg)
    assert rep["notam_status"] == "pending"
    assert rep["notam_retry_at"] > api["clock"].t
    assert not any("NOTAMs" in e for e in rep["errors"])
    assert "RSW NOTAMs: NOT PULLED YET" in checks.alert_text(rep)
    assert "ATL not pulled yet (rate limit)" in " ".join(rep["takeoff"]["notes"])


def test_wait_never_shown_as_zero():
    assert notam_store.fmt_wait(0.3) == "1s"
    assert notam_store.fmt_wait(0.0) == "0s"
    assert notam_store.fmt_wait(59.2) == "1m 00s"
    assert "retry in 1s" in str(notams.RateLimited(0.2))


# --- page pulls ----------------------------------------------------------

def page_round(api, wanted):
    """One page view: pull what's allowed, then read every airport from the
    cache the way the page does. Returns (pending, airports served)."""
    pending = notams.page_pull(wanted)
    served = []
    with notams.cached_only():
        for icao in wanted:
            try:
                notams.get(icao)
                served.append(icao)
            except notams.RateLimited:
                assert icao in pending
    return pending, served


def test_page_pulls_airports_in_order_none_lost(api):
    """Production: one airport per page view, in leg order (DEN, ATL for
    leg 1, then MSP, DEN for leg 2), and the page reloads when the next
    slot is free until all are in."""
    wanted = ["KDEN", "KATL", "KMSP", "KDEN"]
    known("KDEN", "KATL", "KMSP")
    rounds = []
    for _ in range(10):
        pending, served = page_round(api, wanted)
        rounds.append(list(pending))
        if not pending:
            break
        wait = min(pending.values()) - api["clock"].t
        assert wait >= 1  # never "retry in 0s"
        api["clock"].t += wait + 1
    assert [p[1] for p in api["pulls"]] == ["KDEN", "KATL", "KMSP"]
    assert rounds == [["KATL", "KMSP"], ["KMSP"], []]
    assert served == wanted


def test_page_waits_out_staging_spacing(api, monkeypatch):
    """Staging allows a pull every 1.1 s: the page waits for it instead of
    giving up on the second airport (the 'rate limited for ATL' case)."""
    notams.configure({"min_seconds_between_pulls": 1.1})
    monkeypatch.setenv("NMS_BASE_URL", notams.NMS_STAGING)
    notams.configure({})
    known("KDEN", "KATL")

    def sleep(sec):
        api["clock"].t += sec
    monkeypatch.setattr(notams, "_sleep", sleep)
    pending, served = page_round(api, ["KDEN", "KATL"])
    assert pending == {} and served == ["KDEN", "KATL"]
    assert [p[1] for p in api["pulls"]] == ["KDEN", "KATL"]


def test_page_pulls_missing_before_stale(api):
    """An airport with nothing yet goes before refreshing an old copy, so a
    long list can't starve the last airport."""
    known("KATL", "KDEN")
    notams.get("KATL")
    api["clock"].t += 3600  # ATL now out of date
    pending, served = page_round(api, ["KATL", "KDEN"])
    assert [p[1] for p in api["pulls"]] == ["KATL", "KDEN"]
    assert pending == {} and served == ["KATL", "KDEN"]
    api["clock"].t += 3600  # both out of date: oldest first, the other keeps its copy
    pending, served = page_round(api, ["KDEN", "KATL"])
    assert [p[1] for p in api["pulls"]][-1] == "KATL"
    assert pending == {} and served == ["KDEN", "KATL"]

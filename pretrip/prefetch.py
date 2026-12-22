"""Pull NOTAMs ahead of each alert, within the FAA's rate limit.

Each leg that will get an alert needs its destination NOTAMs (and its
departure NOTAMs, for the departure NOTAM list and the takeoff alternate) by
the time it is checked: the snapshot time, or at once for a re-check after a
departure change (see tracker.py). "Alert time" below means that time.
Those needs are grouped per airport (one pull serves every alert within
alert_max_age_minutes), then laid out backwards from the alert times, one
pull slot per `interval`, so the last pull lands prefetch_margin_minutes
before its alert. With production's 3-minute limit a city pair starts about
8 minutes early; a busy stretch with several legs starts earlier still.

The slots about to be used are reserved in the limiter so a page view or a
console check can't push an alert's pulls late.
"""
import logging
import time
from dataclasses import dataclass, field
from datetime import timedelta

from . import airports, notams
from . import notam_store as store

log = logging.getLogger(__name__)


@dataclass
class Job:
    icao: str
    first_need: float          # earliest alert time this pull serves (epoch s)
    last_need: float           # latest alert time this pull serves
    pulls: int = 1
    pull_at: float = 0.0       # when to start pulling
    legs: list = field(default_factory=list)
    fresh_after: float = 0.0   # a pull from before this doesn't count (re-checks)


# Shown on the status page.
last = {"jobs": [], "interval": None}


def needs(legs, cfg, timing=None, now=None):
    """(icao, time, leg, fresh_after) for every check coming up within
    plan_hours_ahead. timing(leg) gives (time the check is due, oldest pull
    it accepts), both epoch seconds, or None when the leg needs no check;
    without it every leg is due at the alert lead time."""
    now = now or time.time()
    a = cfg["alerts"]
    lead = timedelta(minutes=a["lead_time_minutes"])
    horizon = now + float(store.settings()["plan_hours_ahead"]) * 3600
    takeoff = notams.origin_needed(cfg)
    out = []
    for leg in legs:
        if leg.deadhead and not a.get("include_deadheads", False):
            continue
        if leg.dep.timestamp() <= now:
            continue
        when = timing(leg) if timing else ((leg.dep - lead).timestamp(), 0.0)
        if not when or when[0] > horizon:
            continue
        at, fresh = when
        try:
            out.append((airports.icao(leg.dest), at, leg, fresh))
            if takeoff:
                out.append((airports.icao(leg.origin), at, leg, fresh))
        except KeyError as e:  # unknown airport: the leg's own check reports it
            log.warning("no NOTAM prefetch for %s: %s", leg.key, e)
    return out


def plan(need_list, now=None):
    """Group needs into per-airport pull jobs and give each a start time."""
    now = now or time.time()
    s = store.settings()
    max_age = float(s["alert_max_age_minutes"]) * 60
    margin = float(s["prefetch_margin_minutes"]) * 60
    interval = s["interval"]

    jobs = []
    by_apt = {}
    for icao, at, leg, fresh in sorted(need_list, key=lambda n: n[1]):
        by_apt.setdefault(icao.upper(), []).append((at, leg, fresh))
    for icao, items in by_apt.items():
        job = None
        for at, leg, fresh in items:
            if job and at - job.first_need <= max_age:
                job.last_need = at
            else:
                job = Job(icao, at, at)
                jobs.append(job)
            job.fresh_after = max(job.fresh_after, fresh)
            if leg not in job.legs:
                job.legs.append(leg)

    pending = [j for j in jobs if not satisfied(j, now)]
    for j in pending:
        j.pulls = notams.pulls_needed(j.icao)
    # Backwards from the latest deadline: each job's last pull is at its
    # deadline or one interval before the next job's first pull.
    next_first = float("inf")
    for j in sorted(pending, key=lambda j: j.first_need, reverse=True):
        last_pull = min(j.first_need - margin, next_first - interval)
        j.pull_at = last_pull - (j.pulls - 1) * interval
        next_first = j.pull_at
    pending.sort(key=lambda j: j.pull_at)
    return pending


def satisfied(job, now=None):
    e = store.cache.get(job.icao)
    if not e or e.get("items") is None:
        return False
    if e["fetched"] < job.fresh_after:
        return False
    max_age = float(store.settings()["alert_max_age_minutes"]) * 60
    return e.get("serves_until", 0) >= job.last_need or e["fetched"] >= job.last_need - max_age


def _reserve(pending, interval):
    """Reserve the run of back-to-back slots starting with the first job."""
    if not pending:
        store.limiter.reserve(0, 0)
        return
    start = pending[0].pull_at
    end = start + pending[0].pulls * interval
    for j in pending[1:]:
        if j.pull_at > end + interval:
            break
        end = max(end, j.pull_at + j.pulls * interval)
    store.limiter.reserve(start, end)


def tick(legs, cfg, timing=None, now=None):
    """Make any pulls that are due. Returns (seconds until the next one,
    keys of legs still waiting for NOTAMs)."""
    now = now or time.time()
    s = store.settings()
    pending = plan(needs(legs, cfg, timing, now), now)
    _reserve(pending, s["interval"])
    for j in pending:
        if j.pull_at > now:
            break
        e = store.cache.get(j.icao) or {}
        if e.get("error") and now - e.get("error_at", 0) < s["retry_after_failure_seconds"]:
            continue
        try:
            notams.prefetch(j.icao, j.last_need)
            log.info("NOTAMs pulled for %s ahead of alert at %s", j.icao,
                     time.strftime("%H%MZ", time.gmtime(j.first_need)))
        except notams.RateLimited:
            break
        except Exception as e:  # recorded in the cache; retried after a pause
            log.warning("NOTAM prefetch failed for %s: %s", j.icao, e)
    still = [j for j in pending if not satisfied(j)]
    last.update(jobs=still, interval=s["interval"])
    waiting = {leg.key for j in still if j.first_need <= time.time() + 60 for leg in j.legs}
    if not still:
        return 60.0, waiting
    nap = max(still[0].pull_at - time.time(), store.limiter.wait_time(scheduled=True))
    return max(nap, 1.0), waiting

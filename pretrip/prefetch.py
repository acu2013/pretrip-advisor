"""Pull NOTAMs ahead of each alert, within the FAA's rate limit.

Each leg that will get an alert needs its destination NOTAMs (and its
departure NOTAMs when the takeoff alternate check is on) by the alert time.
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


# Shown on the status page.
last = {"jobs": [], "interval": None}


def needs(legs, cfg, sent=(), now=None):
    """(icao, alert time, leg) for every alert coming up within plan_hours_ahead."""
    now = now or time.time()
    a = cfg["alerts"]
    lead = timedelta(minutes=a["lead_time_minutes"])
    horizon = now + float(store.settings()["plan_hours_ahead"]) * 3600
    takeoff = (cfg.get("takeoff_alternate") or {}).get("enabled", False)
    out = []
    for leg in legs:
        if leg.deadhead and not a.get("include_deadheads", False):
            continue
        if leg.key in sent or leg.dep.timestamp() <= now:
            continue
        at = (leg.dep - lead).timestamp()
        if at > horizon:
            continue
        try:
            out.append((airports.icao(leg.dest), at, leg))
            if takeoff:
                out.append((airports.icao(leg.origin), at, leg))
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
    for icao, at, leg in sorted(need_list, key=lambda n: n[1]):
        by_apt.setdefault(icao.upper(), []).append((at, leg))
    for icao, items in by_apt.items():
        job = None
        for at, leg in items:
            if job and at - job.first_need <= max_age:
                job.last_need = at
            else:
                job = Job(icao, at, at)
                jobs.append(job)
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


def tick(legs, cfg, sent=(), now=None):
    """Make any pulls that are due. Returns (seconds until the next one,
    keys of legs still waiting for NOTAMs)."""
    now = now or time.time()
    s = store.settings()
    pending = plan(needs(legs, cfg, sent, now), now)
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

"""NMS-API rate limiting and the per-airport NOTAM cache.

The FAA's production NMS-API allows one data pull every 3 minutes, one
airport per pull (staging: one per second). Everything that pulls NOTAMs
(the alert scheduler, the status page, test flights, the console check)
goes through the one Limiter here. Its state is a small file in DATA_DIR,
so the limit holds across restarts and between the app and
`python -m pretrip.notams` run from the container console.

Settings come from `notams.fetch` in config.yaml (all optional):

  min_seconds_between_pulls  auto = 1.1 s on the staging host, 185 s on any
                             other host (production). A number overrides.
  production_min_seconds     floor for production hosts (default 180). Only
                             lower it if the FAA approves a faster rate.
  cache_minutes              reuse an airport's NOTAMs this long on the page
  alert_max_age_minutes      NOTAMs for an alert must be pulled at most this
                             long before the alert time
  prefetch_margin_minutes    finish the pulls for an alert this long early
  plan_hours_ahead           how far ahead the scheduler looks
  alert_wait_minutes         if an alert's NOTAMs are still coming (after a
                             restart or a failed pull), hold the alert up to
                             this long past its time, then send it anyway
  retry_after_failure_seconds   wait before retrying a failed airport
  backoff_max_seconds        longest wait after repeated HTTP 429s
"""
import contextlib
import fcntl
import json
import logging
import math
import os
import threading
import time
from urllib.parse import urlsplit

log = logging.getLogger(__name__)

DEFAULT_BASE = "https://api-staging.cgifederal-aim.com/nmsapi/v1"
STAGING_INTERVAL = 1.1
PRODUCTION_INTERVAL = 185  # FAA: one pull per 3 min, plus a 5 s safety margin

DEFAULTS = {
    "min_seconds_between_pulls": "auto",
    "production_min_seconds": 180,
    "cache_minutes": 30,
    "alert_max_age_minutes": 15,
    "prefetch_margin_minutes": 2,
    "plan_hours_ahead": 6,
    "alert_wait_minutes": 10,
    "retry_after_failure_seconds": 60,
    "backoff_max_seconds": 900,
}

_settings = dict(DEFAULTS)


def _data_dir():
    return os.environ.get("DATA_DIR", "data")


def is_staging(base_url):
    return "staging" in urlsplit(base_url).netloc.lower()


def configure(fetch_cfg, base_url):
    """Apply config.yaml's notams.fetch (may be None) for this base URL."""
    s = dict(DEFAULTS)
    s.update({k: v for k, v in (fetch_cfg or {}).items() if v is not None})
    # Older .env files: NMS_CACHE_SECONDS / NMS_MIN_INTERVAL_SECONDS still work.
    env_cache = os.environ.get("NMS_CACHE_SECONDS")
    if env_cache and "cache_minutes" not in (fetch_cfg or {}):
        try:
            s["cache_minutes"] = float(env_cache) / 60
        except ValueError:
            pass
    want = s["min_seconds_between_pulls"]
    env_iv = os.environ.get("NMS_MIN_INTERVAL_SECONDS")
    if env_iv and str(want).lower() == "auto":
        want = env_iv
    staging = is_staging(base_url)
    try:
        interval = float(want)
    except (TypeError, ValueError):
        interval = STAGING_INTERVAL if staging else PRODUCTION_INTERVAL
    if not staging:
        floor = float(s["production_min_seconds"])
        if interval < floor:
            log.warning("NOTAM pull interval %.0f s is below the production limit; using %.0f s",
                        interval, floor)
            interval = floor
    s["interval"] = interval
    s["staging"] = staging
    _settings.clear()
    _settings.update(s)
    return s


def settings():
    if "interval" not in _settings:
        configure(None, os.environ.get("NMS_BASE_URL") or DEFAULT_BASE)
    return _settings


def fmt_wait(seconds):
    """'45s' or '2m 05s'. Rounds up, so a wait that hasn't quite ended is
    never shown as 0s."""
    seconds = max(0, math.ceil(seconds - 1e-9))
    if seconds < 60:
        return f"{seconds}s"
    return f"{seconds // 60}m {seconds % 60:02d}s"


class NotamError(RuntimeError):
    """A NOTAM fetch failed; the message is safe to show on the page."""


class RateLimited(NotamError):
    """No pull allowed right now. retry_in is seconds."""

    def __init__(self, retry_in, why="rate limited"):
        self.retry_in = max(0.0, retry_in)
        self.retry_at = time.time() + self.retry_in
        iv = settings()["interval"]
        limit = (f"FAA allows one NOTAM pull every {fmt_wait(iv)}" if iv >= 60
                 else "NOTAM pull spacing")
        super().__init__(f"{why} ({limit}), retry in {fmt_wait(self.retry_in)}")


class Limiter:
    """One pull at a time, at least `interval` apart, with backoff after
    HTTP 429. Scheduled pulls (for alerts) can reserve upcoming slots so a
    page view can't push them late."""

    def __init__(self, path=None):
        self._path = path
        self._tlock = threading.Lock()

    @property
    def path(self):
        return self._path or os.path.join(_data_dir(), "nms_rate.json")

    @contextlib.contextmanager
    def _locked(self):
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        with self._tlock, open(self.path + ".lock", "a") as lf:
            fcntl.flock(lf, fcntl.LOCK_EX)
            try:
                try:
                    with open(self.path) as f:
                        st = json.load(f)
                except (FileNotFoundError, ValueError):
                    st = {}
                before = dict(st)
                yield st
                if st != before:
                    tmp = self.path + ".tmp"
                    with open(tmp, "w") as f:
                        json.dump(st, f)
                    os.replace(tmp, self.path)
            finally:
                fcntl.flock(lf, fcntl.LOCK_UN)

    @staticmethod
    def _next_ok(st):
        return max(st.get("last", 0) + settings()["interval"], st.get("backoff_until", 0))

    def wait_time(self, now=None, scheduled=False):
        now = now or time.time()
        with self._locked() as st:
            return self._wait(st, now, scheduled)

    def _wait(self, st, now, scheduled):
        wait = self._next_ok(st) - now
        if not scheduled:
            # Keep reserved slots free: a manual pull must finish (one interval)
            # before the reserved block starts, or wait until it's over.
            rs, re_ = st.get("reserved_from", 0), st.get("reserved_until", 0)
            if re_ > now and now + max(wait, 0) + settings()["interval"] > rs:
                wait = max(wait, re_ - now)
        return wait

    def acquire(self, scheduled=False, now=None):
        """Take the next pull slot or raise RateLimited."""
        now = now or time.time()
        with self._locked() as st:
            wait = self._wait(st, now, scheduled)
            if wait > 0:
                reserved = not scheduled and self._next_ok(st) <= now
                raise RateLimited(wait, "NOTAM pulls reserved for an upcoming alert"
                                  if reserved else "rate limited")
            st["last"] = now

    def success(self):
        with self._locked() as st:
            st["strikes"] = 0

    def too_many(self, now=None):
        """HTTP 429: back off, doubling each time up to backoff_max_seconds."""
        now = now or time.time()
        s = settings()
        with self._locked() as st:
            st["strikes"] = st.get("strikes", 0) + 1
            wait = min(float(s["backoff_max_seconds"]),
                       max(60.0, s["interval"]) * 2 ** st["strikes"])
            st["backoff_until"] = now + wait
            return wait

    def reserve(self, start, end):
        """Hold [start, end) for scheduled pulls (0, 0 clears)."""
        with self._locked() as st:
            st["reserved_from"], st["reserved_until"] = start, end

    def state(self):
        with self._locked() as st:
            return dict(st)


limiter = Limiter()


class Cache:
    """Per-airport NOTAMs, in memory and in DATA_DIR/notam_cache so the
    console check and a restarted app can reuse them."""

    def __init__(self):
        self._mem = {}
        self._lock = threading.Lock()

    def _file(self, icao):
        return os.path.join(_data_dir(), "notam_cache", f"{icao.upper()}.json")

    def get(self, icao):
        icao = icao.upper()
        with self._lock:
            e = self._mem.get(icao)
            if e is None:
                try:
                    with open(self._file(icao)) as f:
                        e = json.load(f)
                    self._mem[icao] = e
                except (FileNotFoundError, ValueError):
                    return None
            return e

    def put(self, icao, items, serves_until=0, ident=None, now=None):
        icao = icao.upper()
        e = {"fetched": now or time.time(), "items": items,
             "serves_until": max(serves_until or 0, 0), "ident": ident}
        self._write(icao, e)
        return e

    def update(self, icao, **fields):
        e = dict(self.get(icao) or {"fetched": 0, "items": None, "serves_until": 0})
        e.update(fields)
        self._write(icao.upper(), e)

    def _write(self, icao, e):
        with self._lock:
            self._mem[icao] = e
            path = self._file(icao)
            try:
                os.makedirs(os.path.dirname(path), exist_ok=True)
                tmp = path + ".tmp"
                with open(tmp, "w") as f:
                    json.dump(e, f)
                os.replace(tmp, path)
            except OSError as err:  # memory copy still works
                log.warning("could not save NOTAM cache for %s: %s", icao, err)

    def clear(self):
        with self._lock:
            self._mem.clear()


cache = Cache()

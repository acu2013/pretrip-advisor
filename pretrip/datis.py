"""D-ATIS from a third-party web service: supplemental information, never
the only source.

The service is chosen with atis: provider: in config.yaml (see PROVIDERS;
atis.info by default). A provider only turns its answer into broadcasts of
one common form, so parsing, page and alert don't depend on it.

Optional by design. Nothing here raises or waits its turn: a failure, a rate
limit or an airport without D-ATIS gives a report with a status and a note,
and the rest of the check goes on. After a network failure or a 429 every
request is skipped for a while, so an outage costs at most one timeout.

Answers are kept in memory only, and never longer than 24 hours.
"""
import logging
import re
import threading
import time
from collections import deque
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import quote

import requests

from . import atis_parse, http

log = logging.getLogger(__name__)

MAX_KEEP = 24 * 3600
# Our own limits. atis.info states none; this is far more than is needed.
PER_MINUTE, PER_DAY = 20, 1000


class AtisInfo:
    """https://atis.info/api: no key needed. GET /KATL answers with a list of
    {"airport", "type": "arr"|"dep"|"combined", "code": "J", "datis": text,
    "time": "1252", "updatedAt": ISO time}, or 404 without D-ATIS."""

    name = "atis.info"
    site = "https://atis.info"
    disclaimer = "Do not use for real world flight planning or navigation."
    TYPES = {"arr": "arrival", "dep": "departure", "combined": "combined"}

    @staticmethod
    def request(icao):
        """(URL, extra headers) for one airport."""
        return f"https://atis.info/api/{quote(icao, safe='')}", {}

    @classmethod
    def broadcasts(cls, data):
        """{"arrival" | "departure" | "combined": {"letter", "time", "text",
        "updated"}} from the decoded JSON."""
        if not isinstance(data, list):
            raise ValueError("not a list")
        out = {}
        for d in data:
            text = " ".join(str(d.get("datis") or "").split())
            kind = cls.TYPES.get(str(d.get("type") or "combined").lower())
            if text and kind:
                out[kind] = {"letter": d.get("code"), "time": d.get("time"), "text": text,
                             "updated": d.get("updatedAt")}
        return out


# Another service needs a class with the same members (a key, if it wants
# one, goes from an environment variable into the request() headers).
PROVIDERS = {"atisinfo": AtisInfo}

DEFAULTS = {
    "enabled": True,
    "provider": "atisinfo",
    "in_alert": True,
    "within_hours": 12,          # only for legs departing sooner than this
    "cache_minutes": 10,         # ask again for an airport after this long
    "no_datis_minutes": 60,      # ...and this long when it had no D-ATIS
    "keep_on_failure_minutes": 90,  # show the last copy this long if asking fails
    "old_after_minutes": 90,     # an ATIS issued longer ago than this is marked old
    "timeout_seconds": 5,
}
PAUSE_NETWORK, PAUSE_429 = 120, 60

_lock = threading.Lock()
_cache = {}      # icao -> {"at": epoch, "data": broadcasts, {} if none}
_calls = deque()  # epoch of each request in the last 24 h
_pause = {"until": 0.0, "why": ""}


class Unavailable(Exception):
    """No answer now; the text says why."""


def settings(cfg):
    s = dict(DEFAULTS)
    s.update({k: v for k, v in ((cfg or {}).get("atis") or {}).items() if v is not None})
    return s


def provider(s):
    p = PROVIDERS.get(str(s["provider"]).lower())
    if not p:
        raise Unavailable(f"unknown atis provider {s['provider']!r} in config.yaml")
    return p


def enabled(cfg):
    return bool(settings(cfg)["enabled"])


def source(cfg):
    """The service in use, for the attribution on the page (None if unknown)."""
    return PROVIDERS.get(str(settings(cfg)["provider"]).lower())


def clear():
    with _lock:
        _cache.clear()
        _calls.clear()
        _pause.update(until=0.0, why="")


def purge(now=None):
    """Drop answers older than 24 hours."""
    now = now or time.time()
    with _lock:
        for k in [k for k, e in _cache.items() if now - e["at"] >= MAX_KEEP]:
            del _cache[k]


def _retry_after(value, now):
    """Seconds from a Retry-After header (a number or an HTTP date)."""
    try:
        return max(1.0, float(value))
    except (TypeError, ValueError):
        pass
    try:
        when = parsedate_to_datetime(value)
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        return max(1.0, when.timestamp() - now)
    except (TypeError, ValueError):
        return PAUSE_429


def _pause_for(seconds, why):
    with _lock:
        _pause.update(until=time.time() + min(seconds, MAX_KEEP), why=why)


def _take_slot(now):
    """Count one request, or raise if one may not be made now."""
    with _lock:
        if now < _pause["until"]:
            raise Unavailable(_pause["why"])
        while _calls and now - _calls[0] >= 86400:
            _calls.popleft()
        if len(_calls) >= PER_DAY or sum(now - t < 60 for t in _calls) >= PER_MINUTE:
            raise Unavailable("rate limit reached, try again later")
        _calls.append(now)


def _get(url, headers, timeout):
    # No redirects: a key must never follow one to another host.
    return requests.get(url, headers=headers, timeout=timeout, allow_redirects=False)


def _request(p, icao, timeout):
    """One airport's broadcasts by kind, {} if it has no D-ATIS."""
    now = time.time()
    _take_slot(now)
    url, extra = p.request(icao)
    try:
        r = _get(url, {"User-Agent": http.USER_AGENT, "Accept": "application/json", **extra}, timeout)
    except requests.RequestException as e:
        _pause_for(PAUSE_NETWORK, f"{p.name} could not be reached")
        raise Unavailable(f"{p.name} could not be reached ({type(e).__name__})") from None
    code = r.status_code
    if code == 429:
        _pause_for(_retry_after(r.headers.get("Retry-After"), now), f"{p.name} rate limit reached")
        raise Unavailable(f"{p.name} rate limit reached")
    if code in (204, 404):
        return {}
    if code != 200:
        _pause_for(PAUSE_NETWORK, f"{p.name} error (HTTP {code})")
        raise Unavailable(f"{p.name} error (HTTP {code})")
    try:
        return p.broadcasts(r.json())
    except (ValueError, AttributeError, TypeError):
        raise Unavailable(f"{p.name} sent an unexpected answer") from None


def fetch(icao, s):
    """(broadcasts, epoch they were fetched, note). Raises Unavailable."""
    p = provider(s)
    now = time.time()
    purge(now)
    with _lock:
        hit = _cache.get((p.name, icao))
    if hit:
        keep = s["cache_minutes"] if hit["data"] else s["no_datis_minutes"]
        if now - hit["at"] < float(keep) * 60:
            return hit["data"], hit["at"], None
    try:
        data = _request(p, icao, float(s["timeout_seconds"]))
    except Unavailable as e:
        if hit and hit["data"] and now - hit["at"] < float(s["keep_on_failure_minutes"]) * 60:
            return hit["data"], hit["at"], f"last copy, {e}"
        raise
    with _lock:
        _cache[(p.name, icao)] = {"at": now, "data": data}
    return data, now, None


def pick(data, role):
    """The ATIS for "arrival" or "departure": that one where the airport has
    separate broadcasts, else the combined one, else the other one."""
    other = "departure" if role == "arrival" else "arrival"
    return next((k, data[k]) for k in (role, "combined", other) if k in data)


def _age_minutes(updated):
    """Minutes since the broadcast was issued, None if not known."""
    try:
        when = datetime.fromisoformat(str(updated).replace("Z", "+00:00"))
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        return max(0, round((time.time() - when.timestamp()) / 60))
    except ValueError:
        return None


def report(icao, role, cfg):
    """D-ATIS for one airport. Never raises.

    status    ok, none (no D-ATIS there) or unavailable
    note      why there is nothing, or a remark on what is shown
    letter, time ("1656Z" or None), text (as broadcast), fetched (epoch)
    kind      combined, arrival or departure
    old       None, or its age ("6h 30m") once past old_after_minutes
    runways   {"arrivals": ["27L"], "departures": ["4R"],
               "approaches": [{"runway": "27L", "types": ["ILS"]}]}
    """
    out = {"status": "unavailable", "note": None, "icao": icao, "letter": None, "time": None,
           "text": None, "fetched": None, "kind": None, "old": None, "runways": atis_parse.empty()}
    try:
        s = settings(cfg)
        data, at, note = fetch(icao, s)
        if not data:
            out.update(status="none", note="no D-ATIS available")
            return out
        kind, item = pick(data, role)
        letter = str(item["letter"] or "").strip().upper()
        t = re.fullmatch(r"(\d{4})Z?", str(item["time"] or "").strip().upper())
        age = _age_minutes(item["updated"])
        old = f"{age // 60}h {age % 60:02d}m" if age is not None and age > float(s["old_after_minutes"]) else None
        if kind not in ("combined", role):
            note = "; ".join(x for x in (note, f"only the {kind} ATIS is available") if x)
        out.update(status="ok", note=note, letter=letter if re.fullmatch("[A-Z]", letter) else None,
                   time=f"{t[1]}Z" if t else None, text=item["text"], fetched=at, kind=kind, old=old,
                   runways=atis_parse.parse(item["text"], s.get("patterns")))
    except Unavailable as e:
        out["note"] = str(e)
    except Exception as e:  # ATIS must never stop a check
        log.warning("D-ATIS failed for %s: %s", icao, type(e).__name__)
        out["note"] = f"could not be read ({type(e).__name__})"
    return out


def main(argv):
    """python -m pretrip.datis KATL: what the app gets and makes of it."""
    from . import config
    if len(argv) != 1:
        raise SystemExit("usage: python -m pretrip.datis KATL")
    cfg = config.load()
    for role in ("arrival", "departure"):
        r = report(argv[0].upper(), role, cfg)
        print(f"{role}: {r['status']} {r['note'] or ''}")
        if r["status"] == "ok":
            print(f"  information {r['letter']} {r['time']} ({r['kind']})")
            print(f"  runways: {r['runways']}")
            print(f"  {r['text']}")


if __name__ == "__main__":
    import sys
    main(sys.argv[1:])

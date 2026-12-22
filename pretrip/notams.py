"""Destination NOTAMs from the FAA, filtered to the categories in config.yaml.

Two FAA APIs are supported, picked with NOTAM_PROVIDER in .env:
  nms     - FAA NOTAM Management Service API (NMS-API), OAuth2 client
            credentials. NMS_BASE_URL picks staging or production, so
            switching is only an env change. Uses FAA_CLIENT_ID /
            FAA_CLIENT_SECRET (NMS_CLIENT_ID / NMS_CLIENT_SECRET also work).
  legacy  - FAA NOTAM API (external-api.faa.gov/notamapi), key from
            api.faa.gov; same two variables.
  none    - skip NOTAMs.

Check the connection from the container console with:
  python -m pretrip.notams KATL
"""
import base64
import contextlib
import logging
import os
import re
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

import requests

from . import http
from . import notam_store as store

log = logging.getLogger(__name__)

# The FAA's test environment, from the onboarding email. Production is
# https://api-nms.aim.faa.gov/nmsapi/v1 once access is granted.
NMS_STAGING = "https://api-staging.cgifederal-aim.com/nmsapi/v1"
LEGACY_API = "https://external-api.faa.gov/notamapi/v1/notams"

RWY_RE = re.compile(r"\bRWY\s*(\d{1,2}[LRC]?(?:\s*/\s*\d{1,2}[LRC]?)?)\b")
RWYCC_RE = re.compile(r"\b([0-6])/([0-6])/([0-6])\b")

# Rate limit and cache settings live in config.yaml (notams.fetch); see
# notam_store.py. Every pull goes through one shared limiter.
NotamError = store.NotamError
RateLimited = store.RateLimited
GRACE_SECONDS = 15 * 60  # a pull made for an alert is still used this long after it

_token = {"value": None, "expires": 0}
_ctx = threading.local()


@contextlib.contextmanager
def scheduled():
    """Pulls made inside this block are for an alert: they may use the
    slots reserved for alerts."""
    prev = getattr(_ctx, "scheduled", False)
    _ctx.scheduled = True
    try:
        yield
    finally:
        _ctx.scheduled = prev


@contextlib.contextmanager
def cached_only():
    """Inside this block NOTAMs come from the cache only (stale is fine).
    An airport with nothing cached raises RateLimited, with the time the
    next pull is allowed. The page uses this after page_pull()."""
    prev = getattr(_ctx, "cached_only", False)
    _ctx.cached_only = True
    try:
        yield
    finally:
        _ctx.cached_only = prev


def configure(ncfg):
    """Apply config.yaml's `notams` section (its `fetch` part) to the limiter."""
    return store.configure((ncfg or {}).get("fetch"), nms_base_url())


def provider():
    return os.environ.get("NOTAM_PROVIDER", "none").strip().lower()


def _env(*names):
    for n in names:
        v = (os.environ.get(n) or "").strip()
        if v:
            return v
    return None


def _creds():
    cid = _env("NMS_CLIENT_ID", "FAA_CLIENT_ID")
    secret = _env("NMS_CLIENT_SECRET", "FAA_CLIENT_SECRET")
    if not cid or not secret:
        raise NotamError("FAA_CLIENT_ID / FAA_CLIENT_SECRET not set")
    return cid, secret


def nms_base_url():
    return (_env("NMS_BASE_URL") or NMS_STAGING).rstrip("/")


def nms_token_url():
    """NMS_TOKEN_URL if set, else <scheme>://<host>/v1/auth/token (the token
    endpoint sits outside /nmsapi)."""
    explicit = _env("NMS_TOKEN_URL")
    if explicit:
        return explicit
    u = urlsplit(nms_base_url())
    return f"{u.scheme}://{u.netloc}/v1/auth/token"


def _short(r):
    return f"HTTP {r.status_code} from {urlsplit(r.url).netloc}"


def _nms_token(force=False):
    if not force and _token["value"] and time.time() < _token["expires"]:
        return _token["value"]
    cid, secret = _creds()
    url = nms_token_url()
    basic = base64.b64encode(f"{cid}:{secret}".encode()).decode()
    try:
        r = requests.post(url, data={"grant_type": "client_credentials"},
                          headers={"Authorization": f"Basic {basic}",
                                   "User-Agent": http.USER_AGENT}, timeout=20)
        if r.status_code in (400, 401):
            # Some OAuth servers want the client id/secret in the form body.
            r = requests.post(url, data={"grant_type": "client_credentials",
                                         "client_id": cid, "client_secret": secret},
                              headers={"User-Agent": http.USER_AGENT}, timeout=20)
    except requests.RequestException as e:
        raise NotamError(f"NOTAM login failed: {type(e).__name__}") from e
    if r.status_code in (400, 401, 403):
        raise NotamError(f"NOTAM login rejected ({_short(r)}): check FAA_CLIENT_ID / "
                         "FAA_CLIENT_SECRET and NMS_BASE_URL")
    if not r.ok:
        raise NotamError(f"NOTAM login failed ({_short(r)})")
    try:
        data = r.json()
        value = data["access_token"]
    except (ValueError, KeyError, TypeError) as e:
        raise NotamError("NOTAM login answer had no access_token") from e
    try:
        life = int(str(data.get("expires_in", 1799)).strip())
    except ValueError:
        life = 1799
    _token["value"] = value
    _token["expires"] = time.time() + max(life - 60, 30)
    return value


def _nms_get(location, sched=False):
    """One data pull. Takes a slot from the shared limiter first, so it
    raises RateLimited instead of ever going over the FAA's limit."""
    url = nms_base_url() + "/notams"
    for attempt in (0, 1):
        headers = {"Authorization": f"Bearer {_nms_token(force=attempt == 1)}",
                   "nmsResponseFormat": "GEOJSON", "Accept": "application/json",
                   "User-Agent": http.USER_AGENT}
        store.limiter.acquire(scheduled=sched)
        try:
            r = requests.get(url, params={"location": location}, headers=headers, timeout=30)
        except requests.RequestException as e:
            raise NotamError(f"NOTAM request failed: {type(e).__name__}") from e
        if r.status_code in (401, 403) and attempt == 0:
            continue  # token may have expired server-side: get a new one once
        if r.status_code in (401, 403):
            raise NotamError(f"NOTAM request refused ({_short(r)})")
        if r.status_code == 429:
            wait = store.limiter.too_many()
            raise NotamError("NOTAM API rate limit hit (HTTP 429), no pulls for "
                             f"{store.fmt_wait(wait)}")
        if r.status_code == 408:
            raise NotamError("NOTAM API timed out, will retry")
        if not r.ok:
            raise NotamError(f"NOTAM request failed ({_short(r)})")
        store.limiter.success()
        if r.status_code == 204 or not r.content.strip():
            return []
        try:
            body = r.json()
        except ValueError as e:
            raise NotamError("NOTAM answer was not JSON") from e
        if isinstance(body, dict) and str(body.get("status", "")).lower() == "failure":
            errs = body.get("errors") or []
            msg = "; ".join(str(e.get("message", e)) if isinstance(e, dict) else str(e)
                            for e in errs[:2]) or "no reason given"
            raise NotamError(f"NOTAM API reported failure: {msg[:200]}")
        return features(body)
    return []


def features(data):
    """The list of NOTAM records in an NMS answer. Tolerant of shape:
    data.geojson[], a GeoJSON FeatureCollection, or a bare list."""
    if isinstance(data, list):
        return data
    if not isinstance(data, dict):
        return []
    inner = data.get("data", data)
    if isinstance(inner, list):
        return inner
    if isinstance(inner, dict):
        for key in ("geojson", "features", "items", "notams"):
            v = inner.get(key)
            if isinstance(v, list):
                return v
            if isinstance(v, dict) and isinstance(v.get("features"), list):
                return v["features"]
    return []


def _faa_ident(icao):
    """KATL -> ATL, PANC -> ANC; None when there is no separate FAA identifier."""
    return icao[1:] if len(icao) == 4 and icao[0] in "KP" else None


def _idents(icao, entry):
    """Locations to ask for. US domestic NOTAMs may be keyed by the FAA
    identifier (ATL), so an airport we haven't seen yet may take two pulls;
    the one that worked is remembered."""
    faa = _faa_ident(icao)
    known = (entry or {}).get("ident")
    if not faa or known == "icao":
        return [icao]
    if known == "faa" or (entry or {}).get("probe") == "icao_empty":
        return [faa]
    return [icao, faa]


def pulls_needed(icao):
    """Data pulls a fresh fetch of this airport will take (1 or 2)."""
    icao = icao.upper()
    return len(_idents(icao, store.cache.get(icao)))


def fresh(entry, max_age, now=None):
    now = now or time.time()
    return bool(entry and entry.get("items") is not None and
                (now - entry["fetched"] < max_age or now <= entry.get("serves_until", 0) + GRACE_SECONDS))


def _nms_fetch(icao, sched=False, force=False, serves_until=0):
    icao = icao.upper()
    s = store.settings()
    now = time.time()
    entry = store.cache.get(icao)
    if not force and fresh(entry, s["cache_minutes"] * 60, now):
        return entry["items"]
    if getattr(_ctx, "cached_only", False) and not force:
        if entry and entry.get("items") is not None:
            return entry["items"]
        if entry and entry.get("error") and now - entry.get("error_at", 0) < s["retry_after_failure_seconds"]:
            wait = entry["error_at"] + s["retry_after_failure_seconds"] - now
            raise NotamError(f"{entry['error']}; retry in {store.fmt_wait(wait)}")
        raise RateLimited(max(store.limiter.wait_time(), 1.0), "waiting for the next pull")
    if entry and entry.get("error") and now - entry.get("error_at", 0) < s["retry_after_failure_seconds"]:
        wait = entry["error_at"] + s["retry_after_failure_seconds"] - now
        raise NotamError(f"{entry['error']}; retry in {store.fmt_wait(wait)}")
    idents = _idents(icao, entry)
    for i, loc in enumerate(idents):
        try:
            items = _nms_get(loc, sched)
        except RateLimited:
            raise
        except NotamError as e:
            store.cache.update(icao, error=str(e), error_at=time.time())
            raise
        last = i == len(idents) - 1
        if items or last:
            ident = "faa" if (loc != icao and items) else "icao"
            store.cache.put(icao, items, serves_until=serves_until, ident=ident)
            return items
        store.cache.update(icao, probe="icao_empty")  # FAA identifier next
    return []


# A page view waits this long for a pull slot instead of giving up (covers
# staging's ~1 s spacing; production's 3 minutes is far longer).
SHORT_WAIT_SECONDS = 5
_sleep = time.sleep  # tests replace this


def page_pull(icaos):
    """Pull what a page view needs, as far as the rate limit allows:
    airports with no NOTAMs yet first, in the order given (so the first
    leg's destination comes first), then out-of-date ones, oldest first.
    The others keep their old copy until a later view. Returns
    {icao: epoch seconds when the next pull is allowed} for airports that
    still have no NOTAMs, in order. Only for the NMS provider."""
    if provider() != "nms":
        return {}
    s = store.settings()
    order = list(dict.fromkeys(i.upper() for i in icaos if i))
    has = {i: (store.cache.get(i) or {}).get("items") is not None for i in order}
    missing = [i for i in order if not has[i]]
    stale = sorted((i for i in order if has[i] and
                    not fresh(store.cache.get(i), s["cache_minutes"] * 60)),
                   key=lambda i: store.cache.get(i)["fetched"])
    pending, blocked_until = {}, None
    for icao in missing + stale:
        if blocked_until is None:
            for _ in range(3):
                try:
                    _nms_fetch(icao)
                    break
                except RateLimited as e:
                    if e.retry_in <= SHORT_WAIT_SECONDS:
                        _sleep(e.retry_in + 0.05)
                        continue
                    blocked_until = e.retry_at
                    break
                except Exception as e:  # recorded in the cache, shown on the leg
                    log.warning("NOTAM pull failed for %s: %s", icao, e)
                    break
            else:
                blocked_until = time.time() + store.limiter.wait_time()
        e = store.cache.get(icao) or {}
        failed = e.get("error") and time.time() - e.get("error_at", 0) < s["retry_after_failure_seconds"]
        if e.get("items") is None and not failed:
            pending[icao] = blocked_until or time.time() + store.limiter.wait_time()
    return pending


def fetched_at(icao):
    """When this airport's cached NOTAMs were pulled (epoch seconds), or None."""
    e = store.cache.get(icao.upper())
    return e["fetched"] if e and e.get("items") is not None else None


def prefetch(icao, serves_until):
    """Pull now for an upcoming alert (used by the scheduler)."""
    return _nms_fetch(icao, sched=True, force=True, serves_until=serves_until)


def refresh(icaos, max_age):
    """Pull airports whose NOTAMs are older than max_age seconds, as far as
    the rate limit allows right now (slots reserved for alerts stay free).
    Never raises or waits long: the others keep their copy until a later
    call. Used while watching a leg. Only for the NMS provider."""
    if provider() != "nms":
        return
    retry = store.settings()["retry_after_failure_seconds"]
    entries = {i.upper(): store.cache.get(i) or {} for i in icaos}
    for icao, e in sorted(entries.items(), key=lambda x: x[1].get("fetched") or 0):
        now = time.time()
        if now - (e.get("fetched") or 0) < max_age or now - (e.get("error_at") or 0) < retry:
            continue
        try:
            wait = store.limiter.wait_time()
            if 0 < wait <= SHORT_WAIT_SECONDS:
                _sleep(wait + 0.05)
            _nms_fetch(icao, force=True, serves_until=e.get("serves_until") or 0)
        except RateLimited:
            return
        except Exception as err:  # recorded in the cache; the old copy stays
            log.warning("NOTAM refresh failed for %s: %s", icao, err)


def fetch(icao):
    """Return a list of raw NOTAM records (dicts) for an airport."""
    p = provider()
    if p == "nms":
        return _nms_fetch(icao, sched=getattr(_ctx, "scheduled", False))
    if p == "legacy":
        cid, secret = _creds()
        data = http.get_json(LEGACY_API, params={"icaoLocation": icao, "pageSize": 1000},
                             headers={"client_id": cid, "client_secret": secret})
        return data.get("items") or []
    return []


def get(icao):
    """Normalized, still-current NOTAMs for an airport. Raises NotamError
    (or another exception) when they can't be fetched."""
    out = []
    for raw in fetch(icao):
        n = normalize(raw)
        # Drop cancelled NOTAMs and the NOTAMC records that cancel them.
        if n["cancelled"] or n["type"] == "C":
            continue
        out.append(n)
    # For US airports every international-format NOTAM duplicates a domestic
    # one (FAA NMS FAQ), so show the domestic copy only.
    if any(n["classification"].startswith("DOM") for n in out):
        out = [n for n in out if not n["classification"].startswith("INT")]
    return out


def runways(text):
    """Runway ends named in a NOTAM: 'RWY 16L/34R CLSD' -> {'16L', '34R'}.
    Leading zeros dropped (RWY 09 -> '9')."""
    out = set()
    for m in RWY_RE.findall(text.upper()):
        for end in m.split("/"):
            end = end.strip().lstrip("0")
            if end:
                out.add(end)
    return out


def _find_notam(obj):
    """Dig the core NOTAM dict (the one with 'text') out of a GeoJSON feature."""
    if isinstance(obj, dict):
        core = (obj.get("properties") or {}).get("coreNOTAMData") or obj.get("coreNOTAMData")
        if isinstance(core, dict) and isinstance(core.get("notam"), dict):
            return core["notam"]
        if isinstance(obj.get("text"), str):
            return obj
        for v in obj.values():
            found = _find_notam(v)
            if found:
                return found
    elif isinstance(obj, list):
        for v in obj:
            found = _find_notam(v)
            if found:
                return found
    return None


def _parse_time(s):
    if not s or not isinstance(s, str) or s.upper().startswith("PERM"):
        return None
    s = s.strip()
    try:
        t = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        try:  # ICAO style YYMMDDHHMM, possibly with EST
            t = datetime.strptime(s[:10], "%y%m%d%H%M")
        except ValueError:
            return None
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def normalize(raw):
    n = _find_notam(raw) or {}
    text = n.get("text") or ""
    if not text:
        # Fall back to the ICAO-format message when there is no plain text.
        tr = (((raw.get("properties") or {}).get("coreNOTAMData") or {})
              .get("notamTranslation") or []) if isinstance(raw, dict) else []
        for t in tr if isinstance(tr, list) else []:
            if isinstance(t, dict) and (t.get("simpleText") or t.get("formattedText")):
                text = t.get("simpleText") or t.get("formattedText")
                break
    cancelled = _parse_time(n.get("cancelationDate") or n.get("cancellationDate"))
    return {
        "number": str(n.get("number") or n.get("id") or ""),
        "location": n.get("icaoLocation") or n.get("location") or "",
        "text": str(text).strip(),
        "start": _parse_time(n.get("effectiveStart")),
        "end": _parse_time(n.get("effectiveEnd")),
        "cancelled": bool(cancelled and cancelled <= datetime.now(timezone.utc)),
        "type": str(n.get("type") or "").upper(),
        "classification": str(n.get("classification") or "").upper(),
    }


# Used when config.yaml has no notams.exclude section (an older copy), so
# chart amendments and DME / marker outages still aren't flagged.
_NOT_OUTAGES = [r"^\W*IAP\b", r"\bAMDT\s*\d"]
DEFAULT_EXCLUDE = {
    "ils_out": _NOT_OUTAGES + [
        r"\bILS\s+RWY\s+\S+\s+(DME|IM|MM|OM|LOM)\s+"
        r"(U/S|OTS|UNUSABLE|UNSERVICEABLE|OUT OF SERVICE)\b"],
    "runway_closure": _NOT_OUTAGES,
}


# Built-in categories added when config.yaml doesn't list them (an older
# copy), so they work without editing config.yaml. Listing one in
# config.yaml (even with severity off) replaces the built-in.
BUILTIN_CATEGORIES = {
    # A whole instrument approach not authorized: "IAP ... ILS Z RWY 10R
    # (SA CAT I), ORIG-C ... PROCEDURE NA." Takes that approach out (only
    # the procedures the NOTAM names, see procedure_na_effect()).
    "approach_na": {
        "severity": "alert",
        "approach_effect": "out",
        "patterns": [r"\b(PROCEDURE|PROC|APCH|APPROACH)\s+(NA|N/A|NOT AUTHORIZED)\b"],
        "exclude": [r"^\W*(STAR|SID|DP|ODP)\b"],
    },
}

# NOTAMs about a taxiway, taxilane, apron or ramp ("TWY F CL LGT BTN TWY L
# AND TWY N U/S", "TWY A BTN RWY 10R AND TWY B CLSD") never count for the
# runway/approach categories below, even when they mention a runway or
# lights. They can still match taxiway_apron. Used when config.yaml has no
# notams.taxiway_items (an older copy); `patterns: []` there turns it off.
# The optional prefix covers raw "!SFO 12/345 SFO TWY ..." text.
_NOTAM_PREFIX = r"^\W*(?:!?[A-Z0-9]{3,4}\s+[A-Z]?\d{1,2}/\d{1,4}\s+[A-Z0-9]{3,4}\s+)?"
DEFAULT_TAXIWAY_ITEMS = {
    "patterns": [_NOTAM_PREFIX + r"(TWY|TWYS|TAXIWAY|TAXIWAYS|TAXILANE|TAXILANES|APRON|RAMP)\b"],
    "categories": ["runway_closure", "runway_length", "runway_condition", "braking_action",
                   "ils_out", "approach_lighting", "runway_lighting", "rvr_out", "approach_na"],
}


def taxiway_items(cfg):
    """(compiled patterns, category names) for taxiway/apron NOTAMs."""
    t = cfg.get("taxiway_items")
    t = DEFAULT_TAXIWAY_ITEMS if t is None else t
    pats = t.get("patterns", DEFAULT_TAXIWAY_ITEMS["patterns"])
    cats = t.get("categories", DEFAULT_TAXIWAY_ITEMS["categories"])
    return [re.compile(p) for p in pats or []], set(cats or [])


SEVERITIES = ("alert", "info", "off")
_RANK = {"alert": 0, "info": 1}


def categories(cfg):
    """The NOTAM categories in config.yaml, as dicts with name, severity,
    approach_effect, patterns and excludes (compiled). A category may be a
    plain list of patterns (older config.yaml): severity alert, and its
    excludes come from the top-level `exclude` section or DEFAULT_EXCLUDE."""
    top = cfg.get("exclude") or DEFAULT_EXCLUDE
    out = []
    twy_pats, twy_cats = taxiway_items(cfg)
    specs = dict(cfg.get("categories") or {})
    for name, spec in BUILTIN_CATEGORIES.items():
        specs.setdefault(name, spec)
    for name, spec in specs.items():
        if isinstance(spec, dict):
            pats = spec.get("patterns") or []
            excl = list(spec.get("exclude") or []) + list(top.get(name) or [])
            sev = spec.get("severity", "alert")
            # YAML reads a bare off as false.
            sev = "off" if sev is False else str(sev).lower()
            effect = str(spec.get("approach_effect") or "none").lower()
        else:
            pats, excl, sev, effect = spec or [], list(top.get(name) or []), "alert", "none"
        if sev not in SEVERITIES:
            sev = "alert"
        if sev == "off":
            continue
        out.append({"name": name, "severity": sev, "approach_effect": effect,
                    "patterns": [re.compile(p) for p in pats],
                    "excludes": [re.compile(p) for p in excl]
                    + (twy_pats if name in twy_cats else [])})
    return out


# "PROCEDURE NA EXCEPT FOR ACFT EQUIPPED WITH RADIO ALTIMETER" (or "DME
# REQUIRED EXCEPT FOR ACFT EQUIPPED WITH ..."): the part
# after WITH, up to the next comma, period or line end, is checked against
# notams.equipped in config.yaml. Stopping at a comma keeps a second item
# ("..., ALS VORTAC OUT OF SERVICE") in the text.
EXCEPT_EQUIPPED_RE = re.compile(
    r"\b(?:PROCEDURE|PROC|APCH|APPROACH)?\s*(?:NA|N/A|NOT AUTHORIZED|(?:[A-Z/]+\s+)?(?:REQUIRED|REQD|RQRD))"
    r"\s+EXCEPT\s+(?:FOR\s+)?"
    r"(?:ACFT|AIRCRAFT)\s+(?:EQUIPPED|EQPD|EQUIPED)\s+WITH\s+([^.,\n]*)")

# A SID/STAR NOTAM: starts with STAR/SID/DP/ODP or names
# "<NAME> <NUMBER> ARRIVAL/DEPARTURE" (same test as the sid_star category).
SID_STAR_RE = re.compile(
    r"(?m)^\W*(STAR|SID|DP|ODP)\b"
    r"|\b[A-Z0-9]+\s+(ONE|TWO|THREE|FOUR|FIVE|SIX|SEVEN|EIGHT|NINE|TEN)\s+"
    r"(\(RNAV\)\s+)?(ARRIVAL|DEPARTURE)\b")

# A ground navaid (optionally a radial or sector of it) out or unusable,
# up to the next comma, period or line end.
SID_STAR_NAVAID_OUT_RE = re.compile(
    r"\b(?:[A-Z0-9]{2,5}\s+)?(?:VOR/DME|VORTAC|VOR|DME|NDB|TACAN)\b[^.,\n]*?"
    r"\b(?:UNUSABLE|U/S|OTS|OUT OF SERVICE|UNSERVICEABLE|NOT AVBL|UNAVBL|DECOMMISSIONED)\b")

# Used when config.yaml has no notams.equipped (an older copy). The
# aircraft always have a radio altimeter and GPS/RNAV.
DEFAULT_EQUIPPED = [r"RADIO\s+AL\w*METER", r"RADAR\s+AL\w*METER", r"\bGPS\b",
                    r"\bGNSS\b", r"\bRNAV\b"]


def strip_equipped(text, equipped):
    """Remove 'NA EXCEPT FOR ACFT EQUIPPED WITH X' phrases where X is
    equipment we always have, so they don't match a category. Other
    exceptions, and NA with no exception, are left alone."""
    if not equipped:
        return text

    stripped = []

    def repl(m):
        if any(p.search(m.group(1)) for p in equipped):
            stripped.append(m)
            return " "
        return m.group(0)
    text = EXCEPT_EQUIPPED_RE.sub(repl, text)
    # In a SID/STAR NOTAM whose NA is waived for RNAV/GPS aircraft, the
    # navaid outages listed with it ("JLI VOR R-182 UNUSABLE", "ALS VORTAC
    # OUT OF SERVICE") are the reason for the NA: we fly it on RNAV, so
    # they don't make the procedure unusable either.
    if stripped and SID_STAR_RE.search(text):
        text = SID_STAR_NAVAID_OUT_RE.sub(" ", text)
    return text


# Used when config.yaml has no notams.ignore (an older copy): VTOL-only
# items (V-22 / F-35B / Harrier ops, "AD AP CLSD TO V-22 VTOL").
DEFAULT_IGNORE = [
    r"\bVTOL\b",
    r"\bSTOVL\b",
    r"\bVERTICAL\s+(TAKE\s*OFF|TKOF|LANDING|LDG)\b",
    r"\bTILT\s*ROTOR\b",
    r"\bCLSD\s+TO\s+([A-Z]{0,2}V-?22|F-?35B|AV-?8B?|HARRIER)\b",
]


def ignore_patterns(cfg):
    """notams.ignore from config.yaml, compiled. Missing = DEFAULT_IGNORE;
    [] turns it off."""
    pats = cfg.get("ignore", DEFAULT_IGNORE)
    return [re.compile(p) for p in (DEFAULT_IGNORE if pats is None else pats)]


# Order flagged NOTAMs are listed in, on the page and in the alert. Used
# when config.yaml has no notams.priority. A group with no categories
# takes every category not named in another group.
DEFAULT_PRIORITY = [
    {"label": "Airport closures", "categories": ["airport_closed"]},
    {"label": "Runway closures", "categories": ["runway_closure"]},
    {"label": "Runway length changes", "categories": ["runway_length"]},
    {"label": "Approach restrictions", "categories": [
        "approach_na", "ils_out", "approach_lighting", "runway_lighting", "rvr_out", "navaid_approach", "gps"]},
    {"label": "SID/STAR restrictions", "categories": ["sid_star"]},
    {"label": "Other", "categories": []},
]


# Instrument approaches named in a NOTAM: "ILS Z RWY 10R (SA CAT I)",
# "RNAV (GPS) Y RWY 26R", "ILS OR LOC/DME RWY 9".
PROC_RE = re.compile(
    r"\b(ILS(?:\s+OR\s+LOC(?:/DME)?)?|LOC(?:/DME)?(?:\s+BC)?|LDA(?:/DME)?|SDF|GLS"
    r"|RNAV\s*\((?:GPS|RNP)\)|RNAV|RNP|GPS|VOR(?:/DME)?|VORTAC|NDB(?:/DME)?|TACAN)"
    r"(?:\s+([W-Z]))?\s+RWY\s*(\d{1,2}[LRC]?)\b(?:\s*\(([^)]*)\))?")
_FAMILY = [(r"\b(ILS|LOC|LOCALIZER)\b", "ILS"), (r"\b(RNAV|RNP|GPS)\b", "RNAV"),
           (r"\bGLS\b", "GLS"), (r"\bLDA\b", "LDA"), (r"\bSDF\b", "SDF"),
           (r"\bVOR|\bVORTAC\b|\bTACAN\b", "VOR"), (r"\bNDB\b", "NDB")]

# "PROCEDURE NA" with a qualifier only takes away part of the approach
# (circling, at night, except for some aircraft, from one transition).
_NA_RE = re.compile(r"(?:\b([A-Z-]+)[ \t]+)?\b(?:PROCEDURE|PROC|APCH|APPROACH)[ \t]+"
                    r"(?:NA|N/A|NOT AUTHORIZED)\b(?:[ \t]+([A-Z]+))?")
_NA_PARTIAL_BEFORE = {"CIRCLING", "CIRCLE", "STRAIGHT-IN", "TURN", "MISSED"}
_NA_PARTIAL_AFTER = {"AT", "EXCEPT", "EXC", "FOR", "WHEN", "BTN", "BETWEEN", "DURING",
                     "WITHIN", "WI", "IN", "BELOW", "ABOVE", "TO", "FROM", "USING", "WITH",
                     "ON", "IF", "UNTIL", "AFTER", "BEFORE", "DLY", "DAILY"}


def _family(name):
    for pat, fam in _FAMILY:
        if re.search(pat, name):
            return fam
    return None


def _variant(text):
    """SA1 (SA CAT I), SA23 (SA CAT II/III), CAT23 (CAT II/III) or STD."""
    t = text.upper()
    if re.search(r"\bSA\s+CAT\s+II", t):
        return "SA23"
    if re.search(r"\bSA\s+CAT\s+I\b", t):
        return "SA1"
    if re.search(r"\bCAT\s*(II|III|2|3)\b", t):
        return "CAT23"
    return "STD"


def procedures(text):
    """Approaches a NOTAM names, as dicts: family (ILS, RNAV, VOR...),
    letter (Z, Y or None), runway ('10R'), variant (STD, SA1, SA23, CAT23)."""
    out = []
    for m in PROC_RE.finditer(text.upper()):
        out.append({"family": _family(m.group(1)), "letter": m.group(2),
                    "runway": m.group(3).lstrip("0"), "variant": _variant(m.group(4) or "")})
    return out


def procedure_na_partial(text):
    """True if every "PROCEDURE NA" in the text is qualified (circling only,
    at night, except for...), so the approach itself may still be usable."""
    found = list(_NA_RE.finditer(text.upper()))
    if not found:
        return True
    return all((m.group(1) in _NA_PARTIAL_BEFORE) or (m.group(2) in _NA_PARTIAL_AFTER)
               for m in found)


def procedure_na_effect(text, approach):
    """How a "PROCEDURE NA" NOTAM affects one approach from the approach
    table: "out", "partial" (qualified NA for this approach: a warning),
    "unclear" (can't tell, don't rely on it) or None (another approach).
    The approach's name gives its kind, Z/Y letter and SA CAT I / SA CAT
    II/III / CAT II/III variant (type CAT II/III counts as CAT II/III)."""
    rwy = str(approach.get("runway") or "").upper().lstrip("0")
    name = str(approach.get("name") or "").upper()
    typ = str(approach.get("type") or "").upper().replace(" ", "")
    fam = _family(name) or ("ILS" if typ in ("CATI", "CATII/III") else None)
    letter = (re.search(r"\b([W-Z])\s+RWY\b", name) or [None, None])[1]
    variant = _variant(name)
    if variant == "STD" and typ == "CATII/III":
        variant = "CAT23"
    procs = procedures(text)
    if not procs:
        rws = runways(text)
        if rwy and rws and rwy not in rws:
            return None
        return "unclear"
    if not rwy:
        return "unclear"
    result = None
    for p in procs:
        if p["runway"] != rwy:
            continue
        if fam and p["family"] and fam != p["family"]:
            continue
        if letter and p["letter"] and letter != p["letter"]:
            continue
        if p["variant"] == variant:
            result = "out"
            break
        if p["variant"] == "STD" and variant == "CAT23":
            # A plain "ILS RWY 10R ... PROCEDURE NA" may or may not cover the
            # separate CAT II/III chart.
            result = "unclear"
    if result and procedure_na_partial(text):
        return "partial"
    return result


def priority_groups(cfg):
    """[(rank, label, set of categories or None for 'the rest')], rank from 1."""
    groups = cfg.get("priority") or DEFAULT_PRIORITY
    out = []
    for i, g in enumerate(groups, 1):
        if isinstance(g, str):
            g = {"label": g.replace("_", " ").capitalize(), "categories": [g]}
        cats = g.get("categories") or []
        if isinstance(cats, str):
            cats = [cats]
        out.append((i, str(g.get("label") or f"Group {i}"), set(cats) or None))
    if not any(c is None for _, _, c in out):
        out.append((len(out) + 1, "Other", None))
    return out


def priority_of(categories, groups):
    """(rank, label) of the highest-priority group any of the categories is in."""
    rest = next((g for g in groups if g[2] is None), None)
    best = None
    for c in categories:
        g = next((g for g in groups if g[2] and c in g[2]), rest)
        if g and (best is None or g[0] < best[0]):
            best = g
    return (best[0], best[1]) if best else (len(groups) + 1, "Other")


def departure_settings(cfg):
    """notams.departure from config.yaml (the whole config), with defaults:
    flag departure-airport NOTAMs from departure to 60 min after."""
    d = ((cfg.get("notams") or {}).get("departure")) or {}
    return {"enabled": d.get("enabled", True) is not False,
            "before": float(d.get("window_before_departure_minutes", 0)),
            "after": float(d.get("window_after_departure_minutes", 60))}


def origin_needed(cfg):
    """Whether a leg's departure airport NOTAMs are needed (the departure
    NOTAM list or the takeoff alternate check)."""
    return departure_settings(cfg)["enabled"] or \
        bool((cfg.get("takeoff_alternate") or {}).get("enabled", False))


def active(notams, start, end):
    """NOTAMs in effect at any time between start and end (no end = PERM)."""
    return [n for n in notams if n["text"]
            and not (n["start"] and n["start"] > end) and not (n["end"] and n["end"] < start)]


def classify(notams, eta, cfg, start=None, end=None):
    """Keep NOTAMs that match a category and are active around ETA (or
    between start and end when given). Returns dicts: number, text,
    categories, severity ("alert" if any matching category is an alert,
    else "info")."""
    start = start or eta - timedelta(minutes=cfg["window_before_eta_minutes"])
    end = end or eta + timedelta(minutes=cfg["window_after_eta_minutes"])
    cats_cfg = categories(cfg)
    sev = {c["name"]: c["severity"] for c in cats_cfg}
    eq = cfg.get("equipped", DEFAULT_EQUIPPED)
    equipped = [re.compile(p) for p in (DEFAULT_EQUIPPED if eq is None else eq)]
    ignore = ignore_patterns(cfg)
    groups = priority_groups(cfg)
    hits = []
    for n in notams:
        if any(p.search(n["text"].upper()) for p in ignore):
            continue  # still in the full list (active())
        text = strip_equipped(n["text"].upper(), equipped)
        if not text:
            continue
        if n["start"] and n["start"] > end:
            continue
        if n["end"] and n["end"] < start:
            continue
        cats = [c["name"] for c in cats_cfg if any(p.search(text) for p in c["patterns"])
                and not any(x.search(text) for x in c["excludes"])]
        if "runway_condition" in cats:
            codes = [int(c) for trio in RWYCC_RE.findall(text) for c in trio]
            if codes and min(codes) > cfg["rwycc_flag_at_or_below"]:
                cats.remove("runway_condition")
            elif not codes and "DRY" in text:
                cats.remove("runway_condition")
        if cats:
            rank, label = priority_of(cats, groups)
            hits.append({"number": n["number"], "text": n["text"], "categories": cats,
                         "severity": min((sev[c] for c in cats), key=_RANK.get),
                         "priority": rank, "group": label, "closure": is_closure(cats),
                         "start": n["start"], "end": n["end"]})
    # Alerts before info; within each, by priority group (stable otherwise).
    hits.sort(key=lambda h: (_RANK[h["severity"]], h["priority"]))
    return hits


def is_closure(cats):
    """A runway or airport closure (shown bold red / with a marker). A
    closure of the first or last part of a runway is a length change,
    not a closure."""
    return "airport_closed" in cats or ("runway_closure" in cats and "runway_length" not in cats)


# Wording that makes a closure partial: only some aircraft or operations
# ("CLSD TO ...", "EXC PPR"), part of the runway, or only certain hours.
# Such a closure never hides other NOTAMs. Runway crossings and taxiing
# don't matter for landing, so "EXC XNG" still counts as closed.
PARTIAL_CLOSURE_RE = re.compile(
    r"\bCLSD\s+TO\b|\bCLOSED\s+TO\b"
    r"|\b(EXC|EXCEPT)\b(?!\s+(TO\s+)?(XNG|CROSSING|CROSS|TAX|TAXI|TAXIING|ACFT\s+XNG))"
    r"|\b(FIRST|LAST|BTN|BETWEEN|PPR|WINGSPAN|WGT|WEIGHT|WIDTH|DLY|DAILY|SR|SS|NGT|NIGHT"
    r"|MON|TUE|WED|THU|FRI|SAT|SUN|HR|HRS|HOURS)\b"
    r"|\bFOR\s+(ARR|DEP|LDG|TKOF|TAKEOFF|LANDING|ARRIVALS?|DEPARTURES?|ACFT|TFC|TRAINING)\b"
    r"|\b\d{4}\s*-\s*\d{4}\b")


def _reciprocal(end):
    """'8L' -> '26R', '36' -> '18', '9C' -> '27C'."""
    m = re.fullmatch(r"(\d{1,2})([LRC]?)", end)
    if not m:
        return None
    num = (int(m.group(1)) + 17) % 36 + 1
    return f"{num}{ {'L': 'R', 'R': 'L'}.get(m.group(2), m.group(2)) }"


def _covers(hit, start, end):
    s, e = hit.get("start"), hit.get("end")
    return (s is None or s <= start) and (e is None or e >= end)


def hide_under_closures(hits, start, end):
    """Hide flagged NOTAMs that don't matter because their runway, or the
    whole airport, is closed for the entire window (start to end). Only
    a plain closure counts ("RWY 08L/26R CLSD", "AD AP CLSD"): not one for
    part of the runway, some aircraft or operations, or certain hours.
    A NOTAM is hidden only if every runway it names is closed (either
    end), so items for other runways, or naming no runway, stay. Display
    only: the approach checks use classify() directly.
    Returns (shown, hidden); each hidden hit gets "hidden_by", e.g.
    "RWY 8L/26R closed"."""
    def full(h):
        return h.get("closure") and _covers(h, start, end) \
            and not PARTIAL_CLOSURE_RE.search(h["text"].upper())

    ad = next((h for h in hits if "airport_closed" in h["categories"] and full(h)), None)
    closed = {}  # runway end -> label of the closure
    for h in hits:
        if "runway_closure" in h["categories"] and full(h):
            ends = runways(h["text"])
            ends |= {r for r in map(_reciprocal, ends) if r}
            label = "RWY " + "/".join(sorted(ends, key=lambda e: (int(re.match(r"\d+", e).group()), e)))
            for e in ends:
                closed.setdefault(e, label + " closed")
    shown, hidden = [], []
    for h in hits:
        if ad is not None and h is not ad and "airport_closed" not in h["categories"]:
            hidden.append({**h, "hidden_by": "airport closed"})
            continue
        if h.get("closure") and full(h):
            shown.append(h)  # the closures themselves always stay
            continue
        rw = runways(h["text"])
        if rw and all(r in closed for r in rw):
            hidden.append({**h, "hidden_by": " / ".join(sorted({closed[r] for r in rw}))})
        else:
            shown.append(h)
    return shown, hidden


def _one_line(text, limit=160):
    """Console display only: the checks always use the full text."""
    t = " ".join(text.split())
    return t if len(t) <= limit else t[:limit - 3] + "..."


def main(argv):
    """Console check: python -m pretrip.notams KATL [KDFW ...]"""
    logging.basicConfig(level=logging.INFO)
    if provider() == "none":
        print("NOTAM_PROVIDER is none: set it to nms (or legacy) first")
        return 2
    try:
        from .config import load
        ncfg = load()["notams"]
    except Exception as e:  # config missing: defaults, and no flag preview
        print(f"(config.yaml not loaded, no flag preview: {e})")
        ncfg = None
    if provider() == "nms":
        s = configure(ncfg)
        print(f"NMS base {nms_base_url()}, token {nms_token_url()}")
        print(f"{'Staging' if s['staging'] else 'Production'}: at most one NOTAM pull every "
              f"{store.fmt_wait(s['interval'])}, shared with the running app; answers "
              f"reused for {s['cache_minutes']:g} min")
    for icao in argv or ["KATL"]:
        try:
            ns = get(icao)
        except Exception as e:
            print(f"{icao}: NOTAMs unavailable: {e}")
            return 1
        when = fetched_at(icao) if provider() == "nms" else None
        age = f" (pulled {store.fmt_wait(time.time() - when)} ago)" if when else ""
        print(f"{icao}: {len(ns)} NOTAMs{age}")
        for n in ns[:5]:
            print(f"  {n['number']} {_one_line(n['text'])}")
        if ncfg is None:
            continue
        now = datetime.now(timezone.utc)
        hits = classify(ns, None, ncfg, start=now, end=now + timedelta(hours=24))
        alerts = sum(h["severity"] == "alert" for h in hits)
        print(f"{icao}: {len(hits)} would be shown in the next 24 h ({alerts} alert, "
              f"{len(hits) - alerts} info)")
        for h in hits:
            print(f"  {h['severity'].upper():5} [{', '.join(h['categories'])}] {h['number']} "
                  f"{_one_line(h['text'])}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

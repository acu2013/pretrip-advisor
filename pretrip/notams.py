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

log = logging.getLogger(__name__)

# The FAA's test environment, from the onboarding email. Production is
# https://api-nms.aim.faa.gov/nmsapi/v1 once access is granted.
NMS_STAGING = "https://api-staging.cgifederal-aim.com/nmsapi/v1"
LEGACY_API = "https://external-api.faa.gov/notamapi/v1/notams"

RWY_RE = re.compile(r"\bRWY\s*(\d{1,2}[LRC]?(?:\s*/\s*\d{1,2}[LRC]?)?)\b")
RWYCC_RE = re.compile(r"\b([0-6])/([0-6])/([0-6])\b")

def _num_env(name, default):
    try:
        return float(os.environ.get(name) or default)
    except ValueError:
        return default


# Reuse an airport's NOTAMs this long, and space requests at least this far
# apart. Staging allows one request per second (FAA NMS FAQ).
NMS_CACHE_SECONDS = _num_env("NMS_CACHE_SECONDS", 600)
NMS_MIN_INTERVAL = _num_env("NMS_MIN_INTERVAL_SECONDS", 1.1)

_token = {"value": None, "expires": 0}
_cache = {}
_lock = threading.Lock()
_last_call = [0.0]


class NotamError(RuntimeError):
    """A NOTAM fetch failed; the message is safe to show on the page."""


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


def _throttle():
    wait = _last_call[0] + NMS_MIN_INTERVAL - time.time()
    if wait > 0:
        time.sleep(wait)
    _last_call[0] = time.time()


def _nms_get(location):
    url = nms_base_url() + "/notams"
    for attempt in (0, 1):
        headers = {"Authorization": f"Bearer {_nms_token(force=attempt == 1)}",
                   "nmsResponseFormat": "GEOJSON", "Accept": "application/json",
                   "User-Agent": http.USER_AGENT}
        _throttle()
        try:
            r = requests.get(url, params={"location": location}, headers=headers, timeout=30)
        except requests.RequestException as e:
            raise NotamError(f"NOTAM request failed: {type(e).__name__}") from e
        if r.status_code in (401, 403) and attempt == 0:
            continue  # token may have expired server-side: get a new one once
        if r.status_code in (401, 403):
            raise NotamError(f"NOTAM request refused ({_short(r)})")
        if r.status_code == 429:
            raise NotamError("NOTAM API rate limit hit, will retry on the next check")
        if r.status_code == 408:
            raise NotamError("NOTAM API timed out, will retry on the next check")
        if not r.ok:
            raise NotamError(f"NOTAM request failed ({_short(r)})")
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


def _nms_fetch(icao):
    """NOTAMs for an airport. US domestic NOTAMs are keyed by the FAA
    identifier (ATL), so try that too when the ICAO code (KATL) finds none."""
    icao = icao.upper()
    with _lock:
        hit = _cache.get(icao)
        if hit and time.time() - hit[0] < NMS_CACHE_SECONDS:
            return hit[1]
        items = _nms_get(icao)
        if not items and len(icao) == 4 and icao[0] in "KP":
            items = _nms_get(icao[1:])
        _cache[icao] = (time.time(), items)
        return items


def fetch(icao):
    """Return a list of raw NOTAM records (dicts) for an airport."""
    p = provider()
    if p == "nms":
        return _nms_fetch(icao)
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


SEVERITIES = ("alert", "info", "off")
_RANK = {"alert": 0, "info": 1}


def categories(cfg):
    """The NOTAM categories in config.yaml, as dicts with name, severity,
    approach_effect, patterns and excludes (compiled). A category may be a
    plain list of patterns (older config.yaml): severity alert, and its
    excludes come from the top-level `exclude` section or DEFAULT_EXCLUDE."""
    top = cfg.get("exclude") or DEFAULT_EXCLUDE
    out = []
    for name, spec in (cfg.get("categories") or {}).items():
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
                    "excludes": [re.compile(p) for p in excl]})
    return out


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
    hits = []
    for n in notams:
        text = n["text"].upper()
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
            hits.append({"number": n["number"], "text": n["text"], "categories": cats,
                         "severity": min((sev[c] for c in cats), key=_RANK.get)})
    hits.sort(key=lambda h: _RANK[h["severity"]])
    return hits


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
    if provider() == "nms":
        print(f"NMS base {nms_base_url()}, token {nms_token_url()}")
    for icao in argv or ["KATL"]:
        try:
            ns = get(icao)
        except Exception as e:
            print(f"{icao}: NOTAMs unavailable: {e}")
            return 1
        print(f"{icao}: {len(ns)} NOTAMs")
        for n in ns[:5]:
            print(f"  {n['number']} {_one_line(n['text'])}")
        try:
            from .config import load
            ncfg = load()["notams"]
        except Exception as e:  # config missing: skip the flag preview
            print(f"  (config.yaml not loaded, no flag preview: {e})")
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

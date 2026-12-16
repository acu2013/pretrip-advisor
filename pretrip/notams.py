"""Destination NOTAMs from the FAA, filtered to the categories in config.yaml.

Two FAA APIs are supported, picked with NOTAM_PROVIDER in .env:
  nms     - FAA NOTAM Management Service API (api-nms.aim.faa.gov). Access is
            requested from the FAA; uses FAA_CLIENT_ID / FAA_CLIENT_SECRET.
  legacy  - FAA NOTAM API (external-api.faa.gov/notamapi), key from
            api.faa.gov; same two variables.
  none    - skip NOTAMs.
"""
import base64
import os
import re
import time
from datetime import datetime, timedelta

import requests

from . import http

NMS_TOKEN_URL = "https://api-nms.aim.faa.gov/v1/auth/token"
NMS_API = "https://api-nms.aim.faa.gov/nmsapi/v1/notams"
LEGACY_API = "https://external-api.faa.gov/notamapi/v1/notams"

RWYCC_RE = re.compile(r"\b([0-6])/([0-6])/([0-6])\b")

_token = {"value": None, "expires": 0}


def provider():
    return os.environ.get("NOTAM_PROVIDER", "none").lower()


def _creds():
    cid, secret = os.environ.get("FAA_CLIENT_ID"), os.environ.get("FAA_CLIENT_SECRET")
    if not cid or not secret:
        raise RuntimeError("FAA_CLIENT_ID / FAA_CLIENT_SECRET not set")
    return cid, secret


def _nms_token():
    if _token["value"] and time.time() < _token["expires"]:
        return _token["value"]
    cid, secret = _creds()
    basic = base64.b64encode(f"{cid}:{secret}".encode()).decode()
    r = requests.post(NMS_TOKEN_URL, data={"grant_type": "client_credentials"},
                      headers={"Authorization": f"Basic {basic}"}, timeout=20)
    r.raise_for_status()
    data = r.json()
    _token["value"] = data["access_token"]
    _token["expires"] = time.time() + int(data.get("expires_in", 1800)) - 60
    return _token["value"]


def fetch(icao):
    """Return a list of raw NOTAM records (dicts) for an airport."""
    p = provider()
    if p == "nms":
        data = http.get_json(NMS_API, params={"location": icao}, headers={
            "Authorization": f"Bearer {_nms_token()}", "nmsResponseFormat": "GEOJSON"})
        return (data.get("data") or {}).get("geojson") or []
    if p == "legacy":
        cid, secret = _creds()
        data = http.get_json(LEGACY_API, params={"icaoLocation": icao, "pageSize": 1000},
                             headers={"client_id": cid, "client_secret": secret})
        return data.get("items") or []
    return []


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
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None


def normalize(raw):
    n = _find_notam(raw) or {}
    return {
        "number": n.get("number") or n.get("id") or "",
        "text": (n.get("text") or "").strip(),
        "start": _parse_time(n.get("effectiveStart")),
        "end": _parse_time(n.get("effectiveEnd")),
    }


def classify(notams, eta, cfg, start=None, end=None):
    """Keep NOTAMs that match a category and are active around ETA (or
    between start and end when given). Returns dicts: number, text, categories."""
    start = start or eta - timedelta(minutes=cfg["window_before_eta_minutes"])
    end = end or eta + timedelta(minutes=cfg["window_after_eta_minutes"])
    patterns = {name: [re.compile(p) for p in pats]
                for name, pats in cfg["categories"].items()}
    hits = []
    for n in notams:
        text = n["text"].upper()
        if not text:
            continue
        if n["start"] and n["start"] > end:
            continue
        if n["end"] and n["end"] < start:
            continue
        cats = [name for name, pats in patterns.items() if any(p.search(text) for p in pats)]
        if "runway_condition" in cats:
            codes = [int(c) for trio in RWYCC_RE.findall(text) for c in trio]
            if codes and min(codes) > cfg["rwycc_flag_at_or_below"]:
                cats.remove("runway_condition")
            elif not codes and "DRY" in text:
                cats.remove("runway_condition")
        if cats:
            hits.append({"number": n["number"], "text": n["text"], "categories": cats})
    return hits

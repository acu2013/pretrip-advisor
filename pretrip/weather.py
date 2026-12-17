"""Destination weather from aviationweather.gov, checked against the
alternate-required thresholds in config.yaml."""
import re
from datetime import datetime, timedelta, timezone

from . import http

API = "https://aviationweather.gov/api/data"

# TS, TSRA, +TSRA, VCTS, TSB15 ... but not TSNO (sensor not available).
TS_PATTERN = r"(?<![A-Z])[+-]?(?:VC)?TS(?!NO)"

OK, NEAR, ALT, UNKNOWN = "OK", "NEAR MINIMUMS", "ALTERNATE REQUIRED", "NO FORECAST"
EXEMPT = "NO ALTERNATE (EXEMPTION 10332)"
RANK = {OK: 0, EXEMPT: 1, UNKNOWN: 1, NEAR: 2, ALT: 3}


def fetch_taf(icao):
    data = http.get_json(f"{API}/taf", params={"ids": icao, "format": "json"})
    return data[0] if data else None


def fetch_metar(icao):
    data = http.get_json(f"{API}/metar", params={"ids": icao, "format": "json"})
    return data[0] if data else None


def _ts(v):
    """API times come as epoch seconds; accept ISO strings too."""
    if isinstance(v, (int, float)):
        return datetime.fromtimestamp(v, timezone.utc)
    return datetime.fromisoformat(str(v).replace("Z", "+00:00"))


def parse_visib(v):
    """Visibility in statute miles. Accepts 10, 0.5, "6+", "1/2", "1 1/2", "P6SM"."""
    if v is None or v == "":
        return None
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).upper().replace("SM", "").replace("+", "").replace("P", "").strip()
    total = 0.0
    for part in s.split():
        if "/" in part:
            n, d = part.split("/", 1)
            total += float(n) / float(d)
        else:
            total += float(part)
    return total


def ceiling_ft(group, covers):
    """Lowest BKN/OVC layer (or vertical visibility) in feet AGL, or None."""
    bases = [c.get("base") for c in group.get("clouds") or []
             if (c.get("cover") or "").upper() in covers and c.get("base") is not None]
    if group.get("vertVis") is not None:
        bases.append(group["vertVis"])
    for c in group.get("clouds") or []:
        if (c.get("cover") or "").upper() == "VV" and c.get("base") is not None:
            bases.append(c["base"])
    return min(bases) if bases else None


def _classify(ceil, vis, cfg):
    mins, buf = cfg["alternate_required"], cfg["near_minimums_buffer"]
    status, why = OK, []
    if ceil is not None:
        if ceil < mins["ceiling_ft"]:
            status = ALT
            why.append(f"ceiling {ceil} ft")
        elif ceil < mins["ceiling_ft"] + buf["ceiling_ft"]:
            status = NEAR
            why.append(f"ceiling {ceil} ft")
    if vis is not None:
        if vis < mins["visibility_sm"]:
            status = ALT
            why.append(f"vis {vis:g} SM")
        elif vis < mins["visibility_sm"] + buf["visibility_sm"]:
            status = max(status, NEAR, key=RANK.get)
            why.append(f"vis {vis:g} SM")
    return status, why


def thunderstorms(text, cfg):
    """Thunderstorm codes (TS, TSRA, VCTS, +TSRA...) found in a piece of text."""
    ts = cfg.get("thunderstorms") or {}
    if not text or not ts.get("require_alternate", True):
        return []
    return [m.group(0) for m in re.finditer(ts.get("pattern", TS_PATTERN), str(text).upper())]


def _label(g, change):
    label = change or "BASE"
    if g.get("probability"):
        label = f"PROB{g['probability']}" + (" TEMPO" if change == "TEMPO" else "")
    return label


def evaluate_taf(taf, eta, cfg):
    """Check every TAF group that overlaps the ETA window.

    Returns dict(status, reasons, window, beyond_taf, min_ceiling, min_vis, ts).
    Main groups (initial, FM, BECMG) carry their values forward; TEMPO and
    PROB groups are treated per the `tempo` / `prob` settings. min_ceiling /
    min_vis are the lowest values in the window (used by Exemption 10332);
    ts lists thunderstorms forecast in the window or in TAF remarks.
    """
    start = eta - timedelta(minutes=cfg["window_before_eta_minutes"])
    end = eta + timedelta(minutes=cfg["window_after_eta_minutes"])
    result = {"status": OK, "reasons": [], "window": (start, end), "beyond_taf": False,
              "min_ceiling": None, "min_vis": None, "ts": [], "periods": []}
    if not taf:
        result["status"] = UNKNOWN
        result["reasons"].append("No TAF for this airport")
        return result
    valid_to = _ts(taf["validTimeTo"])
    result["taf_valid_to"] = valid_to
    if valid_to < end:
        result["status"] = UNKNOWN
        result["beyond_taf"] = True
        result["reasons"].append(
            f"No forecast available yet for this ETA. The current TAF ends {valid_to:%d %b %H%MZ}; "
            "TAFs only cover about the next 24-30 hours.")
        return result

    covers = {c.upper() for c in cfg["ceiling_covers"]}
    carried_vis, carried_ceil = None, None
    ceils, viss = [], []
    for g in taf.get("fcsts") or []:
        change = (g.get("fcstChange") or "").upper()
        g_from, g_to = _ts(g["timeFrom"]), _ts(g["timeTo"])
        vis = parse_visib(g.get("visib"))
        ceil = ceiling_ft(g, covers)
        is_temp = change in ("TEMPO", "PROB") or g.get("probability")
        if not is_temp:
            # Main forecast: missing values (BECMG) carry over from before.
            if change == "BECMG":
                vis = carried_vis if vis is None else vis
                ceil = carried_ceil if ceil is None and not g.get("clouds") else ceil
            carried_vis, carried_ceil = vis, ceil
        label = _label(g, change)
        # One entry per TAF group, in order, for coloring the TAF text.
        period = {"label": label, "from": g_from, "to": g_to, "in_window": False,
                  "status": None, "why": [], "counted": True}
        result["periods"].append(period)
        if g_to <= start or g_from >= end:
            continue
        period["in_window"] = True
        ts_codes = thunderstorms(g.get("wxString"), cfg)
        for code in ts_codes:
            result["ts"].append(f"{label} {g_from:%d%H%MZ}-{g_to:%d%H%MZ}: {code}")
        mode = None
        if change == "TEMPO" and not g.get("probability"):
            mode = cfg.get("tempo", "count")
        elif is_temp:
            mode = cfg.get("prob", "count")
        status, why = _classify(ceil, vis, cfg)
        if mode == "near" and status == ALT:
            status = NEAR
        period.update(status=status, why=list(why), counted=mode != "ignore")
        if ts_codes:
            period["status"] = ALT
            period["why"].append("thunderstorms " + " ".join(ts_codes))
        if mode == "ignore":
            continue
        if ceil is not None:
            ceils.append(ceil)
        if vis is not None:
            viss.append(vis)
        if status == OK:
            continue
        result["reasons"].append(
            f"{label} {g_from:%d%H%MZ}-{g_to:%d%H%MZ}: {', '.join(why)} ({status.lower()})")
        result["status"] = max(result["status"], status, key=RANK.get)
    result["min_ceiling"] = min(ceils) if ceils else None
    result["min_vis"] = min(viss) if viss else None
    rmk = " ".join(str(x) for x in (taf.get("remarks"),) if x)
    raw = taf.get("rawTAF") or ""
    if " RMK " in raw:
        rmk += " " + raw.split(" RMK ", 1)[1]
    for code in thunderstorms(rmk, cfg):
        result["ts"].append(f"TAF remarks: {code}")
    return result


def evaluate_metar(m, cfg):
    """Current conditions against the same thresholds. Not a forecast."""
    if not m:
        return None
    covers = {c.upper() for c in cfg["ceiling_covers"]}
    ceil, vis = ceiling_ft(m, covers), parse_visib(m.get("visib"))
    status, why = _classify(ceil, vis, cfg)
    ts = (cfg.get("thunderstorms") or {}).get("check_metar", True) and \
        thunderstorms(m.get("rawOb"), cfg)
    if ts:
        status = ALT
        why.append("thunderstorms " + " ".join(ts))
    return {"status": status, "reasons": why, "ceiling": ceil, "vis": vis, "ts": ts or []}


def metar_summary(m):
    if not m:
        return None
    return m.get("rawOb")


# Start of each TAF change group in the raw text. A TEMPO right after
# PROB30/PROB40 belongs to that PROB group.
_GROUP_START = re.compile(r"(?<!\S)(?:FM\d{6}|BECMG(?=\s)|PROB\d{2}(?=\s)|(?<!PROB\d\d\s)TEMPO(?=\s))")


def taf_segments(raw, periods):
    """Split the raw TAF into its groups and pair each with the matching
    period from evaluate_taf() (same order). Returns a list of
    {"text", "period"} (period None for remarks), or None when the groups
    can't be matched up (then the TAF is shown plain)."""
    if not raw or not periods:
        return None
    body, rmk = raw, None
    i = raw.find(" RMK ")
    if i >= 0:
        body, rmk = raw[:i], raw[i + 1:]
    starts = [0] + [m.start() for m in _GROUP_START.finditer(body)]
    starts = sorted(set(starts))
    parts = [body[a:b].strip() for a, b in zip(starts, starts[1:] + [len(body)])]
    parts = [p for p in parts if p]
    if len(parts) != len(periods):
        return None
    out = [{"text": t, "period": p} for t, p in zip(parts, periods)]
    if rmk:
        out.append({"text": rmk.strip(), "period": None})
    return out

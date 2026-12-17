"""The approach and minimums table, edited on the web page.

Stored in DATA_DIR/approaches.json, so it lives in the persisted data folder
and survives image updates. config.yaml's `approaches:` section still works:
any approach there that the page hasn't seen yet is copied into the page's
table once (on first run, that is the whole section). After that the page's
copy wins, and an approach deleted on the page stays deleted even though
config.yaml still lists it. The app never writes config.yaml.

An approach is identified by airport + name (case-insensitive).

File layout:
  {"approaches": [{"airport": "BOS", "name": "ILS RWY 4R", ...}, ...],
   "imported": ["BOS|ILS RWY 4R", ...]}   # config.yaml keys already taken in
"""
import json
import logging
import os
import re
import tempfile
import threading

from . import airports

log = logging.getLogger("pretrip")

TYPES = ["CAT I", "CAT II/III", "Other"]
NUMBERS = {  # field -> (label, low, high, is_float)
    "da_ft": ("DA", 0, 2000, False),
    "rvr_ft": ("RVR", 0, 6000, False),
    "vis_sm": ("Visibility", 0, 10, True),
    "faf_ft": ("FAF altitude", 0, 20000, False),
    "mda_ft": ("MDA", 0, 20000, False),
}
_lock = threading.Lock()


def _path():
    return os.path.join(os.environ.get("DATA_DIR", "data"), "approaches.json")


def key(airport, name):
    return f"{str(airport).strip().upper()}|{' '.join(str(name).split()).upper()}"


def _read():
    try:
        with open(_path()) as f:
            data = json.load(f)
    except FileNotFoundError:
        return None
    if not isinstance(data, dict) or not isinstance(data.get("approaches"), list):
        raise ValueError(f"{_path()} is not a valid approach table")
    data.setdefault("imported", [])
    return data


def _write(data):
    """Write to a temp file in the same folder, then rename over the old file,
    so a crash or full disk never leaves a half-written table."""
    path = _path()
    folder = os.path.dirname(path) or "."
    os.makedirs(folder, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".approaches.", suffix=".tmp", dir=folder)
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(data, f, indent=1)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _from_config(config_approaches):
    """config.yaml's {APT: [ {...}, ...]} as a flat list with airport set."""
    out = []
    for apt, apps in (config_approaches or {}).items():
        for a in apps or []:
            if isinstance(a, dict) and a.get("name"):
                e = {k: v for k, v in a.items() if v is not None}
                e["airport"] = str(apt).strip().upper()
                out.append(e)
    return out


def _sync(config_approaches):
    """Load the page's table, taking in config.yaml approaches not seen before.
    Call with _lock held."""
    data = _read()
    first = data is None
    data = data or {"approaches": [], "imported": []}
    seen = set(data["imported"])
    have = {key(a["airport"], a["name"]) for a in data["approaches"]}
    added = changed = 0
    for a in _from_config(config_approaches):
        k = key(a["airport"], a["name"])
        if k in seen:
            continue
        seen.add(k)
        data["imported"].append(k)
        changed += 1
        if k not in have:
            data["approaches"].append(a)
            have.add(k)
            added += 1
    if first or changed:
        if added:
            log.info("approaches: copied %d from config.yaml into %s", added, _path())
        _write(data)
    return data


def entries(config_approaches=None):
    """All approaches, sorted by airport then name, each with its index in
    the stored list under "id"."""
    with _lock:
        data = _sync(config_approaches)
    out = [dict(a, id=i) for i, a in enumerate(data["approaches"])]
    out.sort(key=lambda a: (a["airport"], a["name"].upper()))
    return out


def table(config_approaches=None):
    """{APT: [approach, ...]} for the rules, in the same shape config.yaml uses.
    If the page's file can't be read, fall back to config.yaml so a broken
    file never silently drops every approach."""
    try:
        with _lock:
            data = _sync(config_approaches)
        rows = data["approaches"]
    except Exception as e:
        log.warning("approach table unreadable, using config.yaml only: %s", e)
        rows = _from_config(config_approaches)
    out = {}
    for a in rows:
        out.setdefault(a["airport"], []).append(
            {k: v for k, v in a.items() if k != "airport"})
    return out


def validate(form):
    """Check a submitted approach and return the cleaned dict.
    Raises ValueError with a message for the page."""
    g = lambda k: str(form.get(k) or "").strip()
    apt = g("airport").upper()
    if re.fullmatch(r"[A-Z]{4}", apt) and apt[0] in "KC":
        apt = apt[1:]  # KBOS -> BOS, CYYZ -> YYZ
    if not re.fullmatch(r"[A-Z]{3}", apt):
        raise ValueError("Airport must be a 3-letter code, e.g. BOS")
    try:
        airports.info(apt)
    except KeyError:
        raise ValueError(f"Unknown airport {apt}")
    name = " ".join(g("name").split())
    if not name or len(name) > 60:
        raise ValueError("Name is required (up to 60 characters), e.g. ILS RWY 4R")
    rwy = g("runway").upper().removeprefix("RWY").strip()
    if rwy and not re.fullmatch(r"(0?[1-9]|[12]\d|3[0-6])[LRC]?", rwy):
        raise ValueError("Runway must look like 4R, 22L or 9")
    typ = {t.upper().replace(" ", ""): t for t in TYPES}.get(g("type").upper().replace(" ", ""))
    if not typ:
        raise ValueError("Type must be CAT I, CAT II/III or Other")
    e = {"airport": apt, "name": name, "type": typ}
    if rwy:
        e["runway"] = rwy.lstrip("0")
    for k, (label, low, high, is_float) in NUMBERS.items():
        v = g(k)
        if not v:
            continue
        try:
            n = float(v) if is_float else int(v)
        except ValueError:
            raise ValueError(f"{label} must be a {'number' if is_float else 'whole number'}")
        if not low <= n <= high:
            raise ValueError(f"{label} must be between {low} and {high}")
        e[k] = n
    if typ == "CAT I" and ("da_ft" not in e or not ("rvr_ft" in e or "vis_sm" in e)):
        raise ValueError("CAT I needs a DA and an RVR or visibility")
    return e


def save(form, config_approaches=None, edit_id=None, edit_key=None):
    """Add (edit_id None) or replace an approach. edit_key is the airport|name
    the edit form was opened for, so a stale form can't overwrite the wrong row."""
    e = validate(form)
    k = key(e["airport"], e["name"])
    with _lock:
        data = _sync(config_approaches)
        rows = data["approaches"]
        if edit_id is not None:
            if not (0 <= edit_id < len(rows)) or key(rows[edit_id]["airport"], rows[edit_id]["name"]) != edit_key:
                raise ValueError("The table changed since you opened that form. Reload and try again.")
        for i, a in enumerate(rows):
            if i != edit_id and key(a["airport"], a["name"]) == k:
                raise ValueError(f"{e['airport']} already has an approach named {e['name']}")
        if edit_id is None:
            rows.append(e)
        else:
            rows[edit_id] = e
        _write(data)
    return e


def delete(index, expect_key, config_approaches=None):
    with _lock:
        data = _sync(config_approaches)
        rows = data["approaches"]
        if not (0 <= index < len(rows)) or key(rows[index]["airport"], rows[index]["name"]) != expect_key:
            raise ValueError("The table changed since the page loaded. Reload and try again.")
        rows.pop(index)
        _write(data)

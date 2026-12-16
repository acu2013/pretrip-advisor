"""Manually added test flights, kept apart from the schedule feed in
DATA_DIR/test_flights.json. They show on the page marked TEST and get
alerts like real legs."""
import json
import os
import re
from datetime import date

from . import airports, schedule

MONTHS = "JAN FEB MAR APR MAY JUN JUL AUG SEP OCT NOV DEC".split()


def _path():
    return os.path.join(os.environ.get("DATA_DIR", "data"), "test_flights.json")


def _load():
    try:
        with open(_path()) as f:
            return json.load(f)
    except (FileNotFoundError, ValueError):
        return []


def _save(entries):
    os.makedirs(os.path.dirname(_path()) or ".", exist_ok=True)
    with open(_path(), "w") as f:
        json.dump(entries, f, indent=1)


def to_leg(e):
    d = date.fromisoformat(e["date"])
    text = (f"Rpt- {e['dep'].replace(':', '')} {d.day:02d}{MONTHS[d.month - 1]}\n"
            f"{e['flight']} {e['origin']}-{e['dest']} {e['dep']}-{e['arr']}")
    legs = schedule.parse_description(text, "TEST", d, ())
    return legs[0] if legs else None


def legs():
    out = []
    for i, e in enumerate(_load()):
        leg = to_leg(e)
        if leg:
            leg.test_id = i
            out.append(leg)
    return out


def add(flight, origin, dest, day, dep, arr):
    """Validate and store a test flight. Times are local HH:MM at each airport."""
    flight, origin, dest = flight.strip().upper(), origin.strip().upper(), dest.strip().upper()
    if not re.fullmatch(r"[A-Z]{2}\d{1,4}", flight):
        raise ValueError("Flight must look like DL530")
    for apt in (origin, dest):
        if not re.fullmatch(r"[A-Z]{3}", apt):
            raise ValueError("Airports must be 3-letter codes, e.g. ATL")
        airports.info(apt)  # KeyError if unknown
    for t in (dep, arr):
        if not re.fullmatch(r"\d{1,2}:\d{2}", t.strip()):
            raise ValueError("Times must be HH:MM")
    date.fromisoformat(day)
    e = {"flight": flight, "origin": origin, "dest": dest, "date": day,
         "dep": dep.strip(), "arr": arr.strip()}
    if not to_leg(e):
        raise ValueError("Could not build that flight")
    _save(_load() + [e])


def remove(index):
    entries = _load()
    if 0 <= index < len(entries):
        entries.pop(index)
        _save(entries)

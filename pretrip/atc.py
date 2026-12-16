"""ATC delays, ground stops, ground delay programs and closures from the
FAA NAS Status feed (nasstatus.faa.gov). This is the current picture only;
it cannot forecast delays hours ahead."""
import re
import xml.etree.ElementTree as ET

from . import http

URL = "https://nasstatus.faa.gov/api/airport-status-information"


def fetch():
    return parse(http.get_text(URL))


def parse(xml_text):
    """Return a list of dicts: airport, type, details (one line of text)."""
    root = ET.fromstring(xml_text)
    out = []
    for dt in root.iter("Delay_type"):
        kind = (dt.findtext("Name") or "Delay").strip()
        for item in dt.iter():
            arpt = item.find("ARPT")
            if arpt is None or item.tag == "Delay_type":
                continue
            parts = []
            for child in item:
                if child.tag == "ARPT":
                    continue
                if len(child):
                    label = child.get("Type") or child.tag
                    sub = ", ".join(f"{g.tag} {(g.text or '').strip()}" for g in child
                                    if (g.text or "").strip())
                    parts.append(f"{label}: {sub}")
                elif (child.text or "").strip():
                    parts.append(f"{child.tag}: {child.text.strip()}")
            out.append({"airport": (arpt.text or "").strip().upper(),
                        "type": kind, "details": "; ".join(parts)})
    return out


def for_airport(events, iata, ignore_patterns=()):
    """Entries for one airport, minus those matching an ignore pattern."""
    pats = [re.compile(p) for p in ignore_patterns]
    return [e for e in events if e["airport"] == iata.upper()
            and not any(p.search(f"{e['type']} {e['details']}".upper()) for p in pats)]

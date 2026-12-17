"""The /schedule page: everything the app read from the schedule feed in its
last sync, so the imported legs can be checked against the source. The feed
URL is secret and is never shown here."""
from datetime import datetime, timedelta, timezone

from flask import render_template_string

from . import testflights, version

PAGE = """<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Synced schedule - Pre-trip advisor</title>
<style>
body{font-family:system-ui,sans-serif;margin:1rem;max-width:1100px;color:#222}
table{border-collapse:collapse;width:100%;font-size:.85rem;margin:.3rem 0 1rem}
td,th{border-bottom:1px solid #ddd;padding:.25rem .4rem;text-align:left;vertical-align:top}
th{background:#f3f3f3}
.ev{border:1px solid #ccc;border-radius:8px;padding:.5rem .75rem;margin:.75rem 0}
.ev.bad{border-color:#c00000;background:#fff6f6}
.dh{color:#777;font-style:italic}
.badge{display:inline-block;padding:.05rem .4rem;border-radius:4px;font-weight:600;font-size:.8rem}
.TEST{background:#e4e4e4}.DH{background:#eee;color:#555}.PROB{background:#f7c6c6;color:#700}
.warn{color:#a40000}.note{font-size:.85rem;color:#555}
pre{white-space:pre-wrap;background:#f6f6f6;padding:.4rem;font-size:.8rem;margin:0}
.ln{display:block}.ln-report{font-weight:700}.ln-leg{color:#1a4f1a}.ln-ignored{color:#999}
.ln-why{font-style:italic}
.ln-unknown,.ln-skipped{background:#fde0e0;color:#900;font-weight:700}
.z{color:#555}
</style></head><body>
<p><a href="/">&larr; Back to the advisor</a></p>
<h1>Synced schedule</h1>
<p class="note">What the app imported from your schedule feed in its last sync. Check it against
MiCrew. Leg times are local at each airport, as in the feed; the Z times are what the
app worked out and uses for alerts and weather windows.</p>
<p>Last synced: <b>{{ refreshed or "not yet" }}</b>{% if refreshed_ago %} ({{ refreshed_ago }} ago){% endif %}.
Re-read every {{ refresh_minutes }} min.
<form method="post" action="/refresh" style="display:inline"><input type="hidden" name="next" value="schedule"><button>Sync now</button></form></p>
{% if error %}<p class="warn">Last sync error{% if error_at %} ({{ error_at }}){% endif %}: {{ error }}</p>{% endif %}
<p>{{ n_events }} event{{ 's' if n_events != 1 }} and {{ n_legs }} leg{{ 's' if n_legs != 1 }} shown
({{ 'including past ones' if show_past else 'from yesterday on' }};
<a href="/schedule{{ '' if show_past else '?past=1' }}">{{ 'hide past' if show_past else 'show past too' }}</a>).
{% if n_problems %}<span class="warn"><b>{{ n_problems }} line{{ 's' if n_problems != 1 }} not understood or skipped</b>, highlighted in red below.</span>
{% else %}Every line was understood.{% endif %}</p>
{% if exported %}<p class="note">Exported from MiCrew: <b>{{ exported }}</b>{% if exported_ago %} ({{ exported_ago }} ago){% endif %}.</p>{% endif %}

{% if tests %}<h2>Test flights</h2>
<table><tr><th>Date</th><th>Flight</th><th>Route</th><th>Local</th><th>Zulu</th><th></th></tr>
{% for l in tests %}<tr><td>{{ l.dep_local().strftime('%a %d %b') }}</td><td>{{ l.flight }}</td>
<td>{{ l.origin }}-{{ l.dest }}</td><td>{{ l.dep_local().strftime('%H:%M') }}-{{ l.arr_local().strftime('%H:%M') }}</td>
<td class="z">{{ l.dep.strftime('%d %H%MZ') }}-{{ l.arr.strftime('%d %H%MZ') }}</td><td><span class="badge TEST">TEST</span></td></tr>{% endfor %}
</table>{% endif %}

<h2>Feed</h2>
{% if not events %}<p>No events{% if not refreshed %} yet: the feed has not been read{% endif %}.</p>{% endif %}
{% for e in events %}
<div class="ev{{ ' bad' if e.bad }}" id="ev{{ loop.index }}">
<b>{{ e.summary or '(no title)' }}</b>
{% if e.legs %}<span class="note">&middot; trip {{ e.trip }} &middot; {{ e.legs|length }} leg{{ 's' if e.legs|length != 1 }}</span>
{% else %}<span class="note">&middot; no legs{{ ' (not a trip)' if not e.trip_like }}</span>{% endif %}
{% if e.problems %}<span class="badge PROB">{{ e.problems }} not understood</span>{% endif %}
<div class="note">Report {{ e.start_txt }} &middot; Release {{ e.end_txt }}</div>
{% for w in e.warnings %}<div class="warn">{{ w }}</div>{% endfor %}
{% for w in e.notes %}<div class="note">{{ w }}</div>{% endfor %}
{% if e.legs %}<table><tr><th>Duty (Rpt)</th><th>Date</th><th>Flight</th><th>Route</th><th>Dep-Arr local</th><th>Dep-Arr Zulu</th><th>Equip</th><th></th></tr>
{% for l in e.legs %}<tr class="{{ 'dh' if l.deadhead }}">
<td>{{ l.duty }} {% if l.report %}<span class="z">{{ l.report.strftime('%H%MZ') }}</span>{% endif %}</td>
<td>{{ l.dep_local().strftime('%a %d %b') }}</td><td>{{ l.flight }}</td><td>{{ l.origin }}-{{ l.dest }}</td>
<td>{{ l.dep_local().strftime('%H:%M %Z') }} - {{ l.arr_local().strftime('%H:%M %Z') }}</td>
<td class="z">{{ l.dep.strftime('%d %H%MZ') }} - {{ l.arr.strftime('%d %H%MZ') }}{% if l.arr.date() != l.dep.date() %} <span class="note">(+1)</span>{% endif %}</td>
<td>{{ l.equipment }}</td><td>{% if l.deadhead %}<span class="badge DH">DH {{ l.prefix }}</span>{% elif l.prefix %}<span class="note">prefix {{ l.prefix }}</span>{% endif %}</td></tr>{% endfor %}
</table>{% endif %}
{% if e.description %}<details{% if e.bad %} open{% endif %}><summary class="note">Raw description from the feed</summary>
<pre>{% for text, kind, why in e.lines %}<span class="ln ln-{{ kind }}" title="{{ kind }}{{ ': ' ~ why if why }}">{{ text if text else ' ' }}{% if kind == 'ignored' and why in known_why %}<span class="ln-why">   &larr; {{ why }}</span>{% endif %}{% if kind in ('unknown', 'skipped') %}   &larr; {{ 'skipped' if kind == 'skipped' else 'not understood' }}{{ ': ' ~ why if why }}{% endif %}</span>{% endfor %}</pre>
<div class="note">Bold: report lines. Green: legs. Grey: ignored (layover, hotel, MiCrew export time, pay totals). Red: not understood or skipped.</div></details>{% endif %}
</div>{% endfor %}
<footer class="note" style="margin-top:2rem;border-top:1px solid #ddd;padding-top:.4rem">Pre-trip advisor version {{ version }}</footer>
</body></html>"""


def _fmt(v):
    """Event start/end: local time in the event's zone plus Zulu."""
    if v is None:
        return "-"
    if isinstance(v, datetime):
        if v.tzinfo is None:
            return v.strftime("%a %d %b %H:%M") + " (no time zone)"
        return f"{v.strftime('%a %d %b %H:%M %Z')} ({v.astimezone(timezone.utc).strftime('%d %H%MZ')})"
    return v.strftime("%a %d %b") + " (all day)"


def _end_utc(e):
    v = e.end if e.end is not None else e.start
    if isinstance(v, datetime):
        return v if v.tzinfo else v.replace(tzinfo=timezone.utc)
    return datetime.combine(v, datetime.min.time(), tzinfo=timezone.utc)


KNOWN_WHY = ("MiCrew export time", "pay totals header", "pay detail", "ignore_lines in config.yaml")


def _ago(now, t):
    mins = int((now - t).total_seconds() // 60)
    if mins < 0:
        return None
    if mins >= 48 * 60:
        return f"{mins // 1440} days"
    return f"{mins // 60} h {mins % 60} min" if mins >= 60 else f"{mins} min"


def _exported(events, now):
    """The latest MiCrew export time found in any event, as page text."""
    parsed = [e.exported for e in events if getattr(e, "exported", None)]
    if parsed:
        t = max(parsed)
        return t.strftime("%d %b %H:%MZ"), _ago(now, t)
    raw = [e.exported_text for e in events if getattr(e, "exported_text", "")]
    return (raw[0], None) if raw else (None, None)


def _view(e):
    warnings, notes = [], []
    if e.looks_like_trip and not e.legs:
        warnings.append("Looks like a trip (pairing number in the title) but no legs were found.")
    if e.legs and isinstance(e.start, datetime) and e.start.tzinfo and e.legs[0].report:
        diff = abs((e.legs[0].report - e.start).total_seconds())
        if diff > 60:
            notes.append(
                f"First Rpt- line ({e.legs[0].report.strftime('%d %H%MZ')}) differs from the calendar "
                f"event start ({e.start.astimezone(timezone.utc).strftime('%d %H%MZ')}). The app uses the "
                f"Rpt- line, read as local time at the first departure airport.")
    return {"summary": e.summary, "trip": e.trip, "legs": e.legs, "lines": e.lines,
            "description": e.description, "problems": len(e.problems), "trip_like": e.looks_like_trip,
            "start_txt": _fmt(e.start), "end_txt": _fmt(e.end), "warnings": warnings, "notes": notes,
            "bad": bool(e.problems or warnings)}


def render(c, state, lock, show_past=False, now=None):
    now = now or datetime.now(timezone.utc)
    with lock:
        events = list(state.get("events") or [])
        refreshed, error, error_at = state["refreshed"], state["error"], state.get("error_at")
    cutoff = now - timedelta(days=1)
    if not show_past:
        events = [e for e in events if _end_utc(e) >= cutoff]
    views = [_view(e) for e in events]
    exported, exported_ago = _exported(state.get("events") or [], now)
    try:
        tests = [l for l in testflights.legs() if show_past or l.arr >= cutoff]
    except Exception:
        tests = []
    ago = None
    if refreshed:
        mins = int((now - refreshed).total_seconds() // 60)
        ago = f"{mins // 60} h {mins % 60} min" if mins >= 60 else f"{mins} min"
    return render_template_string(
        PAGE, events=views, tests=tests, show_past=show_past,
        n_events=len(views), n_legs=sum(len(v["legs"]) for v in views),
        n_problems=sum(v["problems"] for v in views),
        refreshed=refreshed.strftime("%d %b %H:%MZ") if refreshed else None, refreshed_ago=ago,
        error=error, error_at=error_at.strftime("%d %b %H:%MZ") if error_at else None,
        refresh_minutes=c["schedule"]["refresh_minutes"], version=version.get(),
        exported=exported, exported_ago=exported_ago, known_why=KNOWN_WHY)

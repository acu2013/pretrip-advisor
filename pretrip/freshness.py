"""How fresh the schedule is: when the app last read the feed, and how old
the MiCrew data in it is. Shown on the advisor and /schedule pages.

The two differ. The app can read the feed fine every few minutes while the
calendar behind it still holds what MiCrew exported days ago."""
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from flask import render_template_string

CENTRAL = ZoneInfo("America/Chicago")

HTML = """<p class="note" id="freshness">
{% if ok %}Last successful schedule fetch: <b>{{ ok }}</b>{% if ok_ago %} ({{ ok_ago }} ago){% endif %}.
{% else %}No successful schedule fetch yet since the app started.{% endif %}
{% if as_of %}MiCrew data as of <b>{{ as_of }}</b>{% if as_of_ago %} ({{ as_of_ago }} ago){% endif %}, from {{ as_of_from }}.
{% elif ok %}MiCrew data time: not given in the feed.{% endif %}
{% if failed %}<br><span class="warn">The latest fetch failed at {{ failed }}: {{ error }}.
{% if ok %}Showing the schedule from the last successful fetch.{% endif %}</span>{% endif %}</p>"""


def central(t):
    return t.astimezone(CENTRAL).strftime("%a %d %b %H:%M %Z")


def ago(now, t):
    mins = int((now - t).total_seconds() // 60)
    if mins < 0:
        return None
    if mins >= 48 * 60:
        return f"{mins // 1440} days"
    return f"{mins // 60} h {mins % 60} min" if mins >= 60 else f"{mins} min"


def _not_future(t, now):
    """The import line has no year, so one is guessed from the trip date. An
    import can't be in the future: step a wrong guess back a year."""
    if t <= now + timedelta(days=1):
        return t
    try:
        return t.replace(year=t.year - 1)
    except ValueError:  # 29 Feb
        return None


def data_as_of(events, now):
    """(UTC datetime or raw text, where it came from) for the newest data in
    the feed, or (None, None). MiCrew's own import line is best. The calendar
    fields only say when the calendar entry was written."""
    times = [t for e in events if e.exported and (t := _not_future(e.exported, now))]
    if times:
        return max(times), 'MiCrew\'s "This data imported on" line'
    raw = [e.exported_text for e in events if e.exported_text]
    if raw:
        return raw[0], 'MiCrew\'s "This data imported on" line, as written'
    for attr, label in (("modified", "the calendar's last-modified time (no MiCrew import line found)"),
                        ("stamped", "the calendar's entry timestamp (no MiCrew import line found)")):
        times = [t for e in events if (t := getattr(e, attr))]
        if times:
            return max(times), label
    return None, None


def html(state, lock, now=None):
    """The freshness lines, as safe HTML."""
    now = now or datetime.now(timezone.utc)
    with lock:
        events = list(state.get("events") or [])
        ok, error, failed_at = state["refreshed"], state.get("fetch_error"), state.get("fetch_failed_at")
    as_of, source = data_as_of(events, now)
    parsed = isinstance(as_of, datetime)
    return render_template_string(
        HTML, ok=central(ok) if ok else None, ok_ago=ago(now, ok) if ok else None,
        as_of=central(as_of) if parsed else as_of, as_of_ago=ago(now, as_of) if parsed else None,
        as_of_from=source, failed=central(failed_at) if failed_at else None, error=error)

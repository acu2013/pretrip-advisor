"""Known harmless MiCrew description lines: export time, TOTALS, pay detail."""
from datetime import date, datetime, timezone
from pathlib import Path

import pytest

from pretrip import app as A
from pretrip import schedule

FIX = Path(__file__).parent / "fixtures"

EXPORT = "This data imported on 16Dec at 13:58 (GMT -06:00)"
TOTALS = "TOTALS"
PAY = "21:11TL\t16:49BL\t04:22CR00:00M/U"


def lines(text, ignore=()):
    out = []
    schedule.parse_description(text, "4444", date(2026, 12, 23), lines=out,
                               ignore=schedule.compile_ignore(ignore))
    return {t.strip(): (k, why) for t, k, why in out}


def test_andys_exact_lines_are_ignored_not_red():
    k = lines("\n".join([EXPORT, " ", "Rpt- 1308 23DEC", "DL530  ATL-DEN  14:08-15:29  75D", TOTALS, PAY]))
    assert k[EXPORT] == ("ignored", "MiCrew export time")
    assert k[TOTALS] == ("ignored", "pay totals header")
    assert k[PAY.strip()] == ("ignored", "pay detail")
    assert k["DL530  ATL-DEN  14:08-15:29  75D"][0] == "leg"


@pytest.mark.parametrize("line", [
    "This data imported on 3Jan at 07:05 (GMT -05:00)",
    "  This data imported on 16 Dec 2026 at 1358 (GMT-06:00)",
    "this data was imported on 16DEC at 13:58",
    "This data exported on 16Dec26 at 13:58 (UTC +01:00)",
])
def test_export_line_variants(line):
    assert schedule.known_ignorable(line) == "MiCrew export time"


@pytest.mark.parametrize("line", ["TOTALS", "  Totals:", "TRIP TOTALS", "TOTAL"])
def test_totals_variants(line):
    assert schedule.known_ignorable(line) == "pay totals header"


@pytest.mark.parametrize("line", [
    "21:11TL 16:49BL 04:22CR00:00M/U",
    "21:11 TL    16:49 BL    04:22 CR    00:00 M/U",
    "121:11TL\t16:49BL\t04:22CR\t00:00M/U\t02:15DH\t01:00SIT",
    "05:30BL",
    "\t21:11tl\t16:49bl",
])
def test_pay_line_variants(line):
    assert schedule.known_ignorable(line) == "pay detail"


@pytest.mark.parametrize("line", [
    "SOMETHING NEW",
    "DL531 DEN - ATL 16:30 to 21:00",
    "TOTALS 12 legs and more text",
    "21:11 is when the van leaves",
    "This data looks odd",
])
def test_genuinely_unknown_lines_stay_unknown(line):
    assert schedule.known_ignorable(line) is None
    assert lines(line)[line.strip()][0] == "unknown"


def test_export_time_parsed():
    assert schedule.parse_export_time("16Dec at 13:58 (GMT -06:00)", date(2026, 12, 23)) == \
        datetime(2026, 12, 16, 19, 58, tzinfo=timezone.utc)
    # December export for a January trip: previous year.
    assert schedule.parse_export_time("30Dec at 23:30 (GMT -06:00)", date(2027, 1, 2)) == \
        datetime(2026, 12, 31, 5, 30, tzinfo=timezone.utc)
    assert schedule.parse_export_time("16 Dec 2026 at 1358", None) == \
        datetime(2026, 12, 16, 13, 58, tzinfo=timezone.utc)
    assert schedule.parse_export_time("sometime last week", date(2026, 12, 23)) is None


def test_config_ignore_lines():
    k = lines("CREW: SMITH JONES\nSOMETHING NEW", ignore=[r"^\s*CREW\s*:"])
    assert k["CREW: SMITH JONES"] == ("ignored", "ignore_lines in config.yaml")
    assert k["SOMETHING NEW"][0] == "unknown"


def test_feed_and_page(monkeypatch):
    legs, events = schedule.parse_feed((FIX / "micrew_extras.ics").read_bytes())
    (ev,) = events
    assert [l.flight for l in legs] == ["DL530"]
    assert ev.exported == datetime(2026, 12, 16, 19, 58, tzinfo=timezone.utc)
    assert [t for t, *_ in ev.problems] == ["SOMETHING NEW"]   # only the genuinely unknown line is red
    texts = [t for t, *_ in ev.lines]
    assert EXPORT in texts and TOTALS in texts and PAY in texts  # still shown in the raw text

    monkeypatch.setenv("FEED_URL", "https://example.test/secret")
    A.state.update(legs=legs, events=events, refreshed=datetime.now(timezone.utc), error=None, error_at=None)
    page = A.app.test_client().get("/schedule?past=1").get_data(as_text=True)
    assert "MiCrew data as of <b>Wed 16 Dec 13:58 CST</b>" in page
    assert "1 line not understood or skipped" in page
    assert "pay detail" in page and "MiCrew export time" in page and "pay totals header" in page
    assert "21:11TL" in page and "This data imported on 16Dec" in page

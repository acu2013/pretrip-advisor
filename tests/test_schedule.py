from datetime import datetime, timezone
from pathlib import Path

from pretrip import schedule

FIX = Path(__file__).parent / "fixtures"


def utc(*a):
    return datetime(*a, tzinfo=timezone.utc)


def legs():
    return schedule.parse_ical((FIX / "sample.ics").read_bytes())


def test_non_trip_events_skipped_and_all_legs_found():
    assert [l.flight for l in legs()] == ["DL530", "DL1001", "DL2002", "DL1736", "DL1737", "DL900"]


def test_local_times_converted_to_utc():
    l = legs()[0]  # DL530 ATL-DEN 14:08 EST - 15:29 MST
    assert (l.origin, l.dest) == ("ATL", "DEN")
    assert l.dep == utc(2026, 12, 23, 19, 8)
    assert l.arr == utc(2026, 12, 23, 22, 29)
    assert l.equipment == "75D" and not l.deadhead


def test_second_duty_day_and_deadhead_prefix():
    dh, nxt = legs()[1], legs()[2]
    assert dh.prefix == "DD" and dh.deadhead
    assert dh.dep == utc(2026, 12, 24, 17, 15)   # 10:15 MST
    assert nxt.dep == utc(2026, 12, 24, 20, 30)  # 14:30 CST


def test_past_midnight_rolls_to_next_day():
    out, back = legs()[3], legs()[4]
    assert out.dep == utc(2027, 1, 1, 2, 47)     # 21:47 EST on 31 Dec
    assert back.dep == utc(2027, 1, 1, 4, 59)    # 23:59 EST on 31 Dec
    assert back.arr == utc(2027, 1, 1, 6, 28)    # 01:28 EST on 1 Jan


def test_year_rolls_over_for_january_report():
    l = legs()[5]  # trip starts 30 Dec 2026, report 01JAN
    assert l.dep == utc(2027, 1, 1, 16, 0)       # 08:00 PST
    assert l.prefix == "D" and l.deadhead

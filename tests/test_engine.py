"""Unit tests for the pure interval/monthly-statistics engine."""

from datetime import datetime, timezone

import pytest

from app import engine


def epoch(y: int, mo: int, d: int, h: int = 0, mi: int = 0) -> int:
    return int(datetime(y, mo, d, h, mi, tzinfo=timezone.utc).timestamp() // 60)


def test_merge_adjacent_and_overlapping_counts_as_one_window():
    merged = engine.merge_intervals([(10, 20), (20, 30), (15, 25), (100, 110)])
    assert merged == [(10, 30), (100, 110)]


def test_merge_drops_invalid_pieces():
    assert engine.merge_intervals([(5, 5), (10, 8)]) == []


def test_intersection_requires_every_feeder():
    f1 = [(0, 100)]
    f2 = [(50, 150)]
    f3 = [(60, 70)]
    assert engine.intersect_interval_lists([f1, f2]) == [(50, 100)]
    assert engine.intersect_interval_lists([f1, f2, f3]) == [(60, 70)]
    assert engine.intersect_interval_lists([f1, []]) == []


def test_intersection_with_multiple_segments_and_pointer_advance():
    f1 = [(0, 10), (20, 30), (40, 50)]
    f2 = [(5, 25), (28, 42)]
    # f1∩f2: [5,10), [20,25), [28,30), [40,42) -> merged [5,10),[20,25),[28,30),[40,42)
    assert engine.intersect_interval_lists([f1, f2]) == [
        (5, 10),
        (20, 25),
        (28, 30),
        (40, 42),
    ]


def test_customer_powered_if_any_feeder_up():
    # Two feeders, outage windows that never overlap -> zero customer outage.
    f1 = [(0, 100)]
    f2 = [(100, 200)]  # adjacent, not overlapping: at minute 100 f1 is back
    assert engine.customer_outage_intervals([f1, f2]) == []


def test_continuous_outage_counts_once_even_with_adjacent_orders():
    # Two adjacent feeder intervals merge to one window -> a single outage.
    rows = engine.monthly_report(
        "C",
        [[(epoch(2026, 5, 1, 0), epoch(2026, 5, 1, 0, 5)),
          (epoch(2026, 5, 1, 0, 5), epoch(2026, 5, 1, 0, 10))]] * 2,
    )
    assert rows == [
        {
            "customer_id": "C",
            "month": "2026-05",
            "outage_minutes": 10,
            "outage_count": 1,
        }
    ]


def test_split_by_month_at_utc_boundary():
    start = epoch(2026, 11, 30, 23, 40)
    end = epoch(2026, 12, 1, 0, 30)
    pieces = engine.split_by_month([(start, end)])
    assert pieces == {
        "2026-11": [(start, epoch(2026, 12, 1))],
        "2026-12": [(epoch(2026, 12, 1), end)],
    }


def test_cross_month_minutes_split_count_goes_to_start_month():
    start = epoch(2026, 11, 30, 23, 40)
    end = epoch(2026, 12, 1, 0, 30)
    rows = engine.monthly_report("C", [[(start, end)], [(start, end)]])
    assert rows == [
        {"customer_id": "C", "month": "2026-11", "outage_minutes": 20, "outage_count": 1},
        {"customer_id": "C", "month": "2026-12", "outage_minutes": 30, "outage_count": 0},
    ]


def test_count_attribution_when_window_starts_and_ends_in_different_month():
    # A window crossing a full month: minutes in all three months, one count.
    start = epoch(2026, 1, 31, 23, 50)
    end = epoch(2026, 2, 1, 0, 10)
    rows = engine.monthly_report("C", [[(start, end)], [(start, end)]])
    assert {(r["month"], r["outage_minutes"]) for r in rows} == {
        ("2026-01", 10),
        ("2026-02", 10),
    }
    jan = next(r for r in rows if r["month"] == "2026-01")
    feb = next(r for r in rows if r["month"] == "2026-02")
    assert jan["outage_count"] == 1
    assert feb["outage_count"] == 0


def test_two_separate_windows_same_month_count_twice():
    w1 = (epoch(2026, 3, 1, 10), epoch(2026, 3, 1, 10, 1))
    w2 = (epoch(2026, 3, 2, 10), epoch(2026, 3, 2, 10, 1))
    rows = engine.monthly_report("C", [[w1, w2], [w1, w2]])
    assert rows == [
        {"customer_id": "C", "month": "2026-03", "outage_minutes": 2, "outage_count": 2}
    ]


def test_calendar_algorithms_match_utc_datetime():
    for minute in [0, 1440, 1440 * 366, epoch(2026, 12, 31, 23, 59), epoch(1999, 12, 31)]:
        dt = datetime.fromtimestamp(minute * 60, tz=timezone.utc)
        y, mo, d, h, mi = engine._utc_parts(minute)
        assert (y, mo, d, h, mi) == (dt.year, dt.month, dt.day, dt.hour, dt.minute)
        assert engine._epoch_minute(y, mo, d, h, mi) == minute


def test_intersection_touching_edges_do_not_overlap():
    # [0,10) and [10,20) share no minute.
    assert engine.intersect_interval_lists([[(0, 10)], [(10, 20)]]) == []


def test_revoked_then_empty_intervals():
    assert engine.monthly_report("C", [[], []]) == []

"""Unit tests for the evidence/reconciliation engine helpers."""

from datetime import datetime, timezone

from app import engine


def epoch(y: int, mo: int, d: int, h: int = 0, mi: int = 0) -> int:
    return int(datetime(y, mo, d, h, mi, tzinfo=timezone.utc).timestamp() // 60)


def test_month_bounds_utc_boundaries_and_leap_february():
    start, end = engine.month_bounds("2026-02")
    assert start == epoch(2026, 2, 1)
    assert end == epoch(2026, 3, 1)
    assert (end - start) == 28 * 1440
    leap_start, leap_end = engine.month_bounds("2024-02")
    assert leap_end - leap_start == 29 * 1440
    # December rolls into the next calendar year.
    dec_start, dec_end = engine.month_bounds("2026-12")
    assert dec_start == epoch(2026, 12, 1)
    assert dec_end == epoch(2027, 1, 1)


def test_intervals_within_bounds_touches_edges_are_allowed():
    s, e = engine.month_bounds("2026-03")
    assert engine.intervals_within([(s, e)], (s, e)) is True
    assert engine.intervals_within([(s, s + 10), (e - 5, e)], (s, e)) is True
    assert engine.intervals_within([(s - 1, s + 10)], (s, e)) is False
    assert engine.intervals_within([(s, e + 1)], (s, e)) is False
    assert engine.intervals_within([], (s, e)) is True


def test_reconcile_ticket_outage_vs_measured_supply_conflict():
    # Ticket says outage [100,200); meter verified power [120,150).
    result = engine.reconcile([(100, 200)], [(120, 150)], [])
    assert result["ticket_outage_measured_supply"] == [(120, 150)]
    assert result["measured_outage_ticket_supply"] == []
    # The remaining ticket-outage minutes have no evidence -> gaps.
    assert result["evidence_gaps"] == [(100, 120), (150, 200)]


def test_reconcile_measured_outage_outside_ticket_window():
    # Evidence outage [220,240) while the orders keep the customer powered.
    result = engine.reconcile([(100, 200)], [], [(220, 240)])
    assert result["measured_outage_ticket_supply"] == [(220, 240)]
    assert result["ticket_outage_measured_supply"] == []
    # Ticket window itself is fully unevidenced.
    assert result["evidence_gaps"] == [(100, 200)]


def test_reconcile_agreement_produces_no_conflicts_or_gaps():
    # Both sides agree the outage is [100,200); fully evidenced.
    result = engine.reconcile([(100, 200)], [], [(100, 200)])
    assert result["ticket_outage_measured_supply"] == []
    assert result["measured_outage_ticket_supply"] == []
    assert result["evidence_gaps"] == []


def test_reconcile_partial_evidence_splits_gap_and_conflicts():
    # Ticket outage [0,100); evidence: powered [10,20), outage [30,40),
    # powered [60,80). Minutes 0-10, 20-30, 40-60, 80-100 are unevidenced.
    result = engine.reconcile(
        [(0, 100)], [(10, 20), (60, 80)], [(30, 40)]
    )
    assert result["ticket_outage_measured_supply"] == [(10, 20), (60, 80)]
    assert result["measured_outage_ticket_supply"] == []
    assert result["evidence_gaps"] == [(0, 10), (20, 30), (40, 60), (80, 100)]


def test_reconcile_adjacent_evidence_pieces_merge_without_gap():
    result = engine.reconcile([(0, 60)], [(0, 30)], [(30, 60)])
    assert result["evidence_gaps"] == []
    assert result["ticket_outage_measured_supply"] == [(0, 30)]


def test_reconcile_no_ticket_no_evidence_is_empty():
    result = engine.reconcile([], [], [])
    assert all(value == [] for value in result.values())


def test_reconcile_measured_outage_partially_overlapping_ticket():
    # Evidence outage [180,220); ticket outage [100,200).
    # [180,200) agrees (outage on both sides); [200,220) is a conflict
    # judged by measurement.
    result = engine.reconcile([(100, 200)], [], [(180, 220)])
    assert result["measured_outage_ticket_supply"] == [(200, 220)]
    assert result["ticket_outage_measured_supply"] == []
    assert result["evidence_gaps"] == [(100, 180)]


def test_reconcile_inputs_are_merged_first():
    result = engine.reconcile(
        [(0, 50), (50, 100)],  # adjacent -> one window
        [(10, 20), (15, 25)],  # overlapping -> [10,25)
        [],
    )
    assert result["ticket_outage_measured_supply"] == [(10, 25)]
    assert result["evidence_gaps"] == [(0, 10), (25, 100)]

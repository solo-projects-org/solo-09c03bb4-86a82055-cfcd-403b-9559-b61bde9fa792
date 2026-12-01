"""End-to-end tests for evidence replacement and reconciliation.

Roster (app/seed.py):
    C1001 -> F1, F2
    C1002 -> F2, F3
    C1003 -> F3        (single feeder)

All tests use unique order/evidence prefixes so they share the module-scoped
client/database with the existing suite without cross-talk.
"""

from datetime import datetime, timezone

import pytest

from app.db import Database
from app.seed import ROSTER


def E(y, mo, d, h=0, mi=0) -> int:
    return int(datetime(y, mo, d, h, mi, tzinfo=timezone.utc).timestamp() // 60)


def post_order(client, **payload):
    return client.post("/orders", json=payload)


def put_evidence(client, **payload):
    return client.post("/evidence", json=payload)


def reconcile(client, customer_id, month):
    return client.get(
        "/reconciliation", params={"customer_id": customer_id, "month": month}
    )


# ------------------------------------------------------------- input validation
def test_evidence_rejects_reversed_interval(client):
    resp = put_evidence(
        client,
        customer_id="C1001",
        month="2026-01",
        powered_intervals=[{"start_minute": 100, "end_minute": 100}],
        outage_intervals=[],
    )
    assert resp.status_code == 422


def test_evidence_rejects_overlap_between_power_and_outage_lists(client):
    base = E(2026, 1, 5)
    resp = put_evidence(
        client,
        customer_id="C1001",
        month="2026-01",
        powered_intervals=[{"start_minute": base + 10, "end_minute": base + 30}],
        outage_intervals=[{"start_minute": base + 20, "end_minute": base + 40}],
    )
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "intervals_overlap"


def test_evidence_rejects_overlap_within_one_list(client):
    base = E(2026, 1, 6)
    resp = put_evidence(
        client,
        customer_id="C1001",
        month="2026-01",
        powered_intervals=[
            {"start_minute": base, "end_minute": base + 10},
            {"start_minute": base + 5, "end_minute": base + 15},
        ],
        outage_intervals=[],
    )
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "intervals_overlap"


def test_evidence_adjacent_intervals_are_allowed(client):
    resp = put_evidence(
        client,
        customer_id="C1003",
        month="2026-01",
        powered_intervals=[
            {"start_minute": E(2026, 1, 1), "end_minute": E(2026, 1, 1, 0, 10)},
            {"start_minute": E(2026, 1, 1, 0, 10), "end_minute": E(2026, 1, 1, 0, 20)},
        ],
        outage_intervals=[],
    )
    assert resp.status_code == 201
    assert resp.json()["status"] == "accepted"


def test_evidence_rejects_unknown_customer(client):
    resp = put_evidence(
        client,
        customer_id="C9999",
        month="2026-01",
        powered_intervals=[],
        outage_intervals=[],
    )
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "unknown_customer"


def test_evidence_rejects_interval_outside_target_month(client):
    resp = put_evidence(
        client,
        customer_id="C1001",
        month="2026-02",
        powered_intervals=[
            # January 31 23:59 -> February 1 00:01 crosses the month boundary.
            {"start_minute": E(2026, 1, 31, 23, 59), "end_minute": E(2026, 2, 1, 0, 1)}
        ],
        outage_intervals=[],
    )
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "interval_outside_month"


def test_evidence_bad_month_format_is_422(client):
    resp = client.get(
        "/reconciliation", params={"customer_id": "C1001", "month": "2026-13"}
    )
    assert resp.status_code == 422


# ------------------------------------------------------- replacement & idempotency
def test_evidence_full_replacement_keeps_only_latest_filing(client):
    payload_v1 = dict(
        customer_id="C1003",
        month="2026-02",
        powered_intervals=[
            {"start_minute": E(2026, 2, 1), "end_minute": E(2026, 2, 1, 1)}
        ],
        outage_intervals=[],
    )
    r1 = put_evidence(client, **payload_v1)
    assert r1.status_code == 201 and r1.json()["evidence_version"] == 1

    payload_v2 = dict(payload_v1, powered_intervals=[], outage_intervals=[])
    r2 = put_evidence(client, **payload_v2)
    assert r2.status_code == 201 and r2.json()["evidence_version"] == 2

    current = client.get(
        "/evidence", params={"customer_id": "C1003", "month": "2026-02"}
    ).json()
    assert current["evidence_version"] == 2
    assert current["powered_intervals"] == []
    assert current["outage_intervals"] == []

    # An identical re-filing is a no-op that keeps the version.
    r3 = put_evidence(client, **payload_v2)
    assert r3.status_code == 201
    assert r3.json()["status"] == "unchanged"
    assert r3.json()["evidence_version"] == 2


def test_evidence_missing_returns_404_and_reconciliation_shows_null_version(client):
    assert client.get(
        "/evidence", params={"customer_id": "C1002", "month": "2020-06"}
    ).status_code == 404
    resp = reconcile(client, "C1002", "2020-06")
    assert resp.status_code == 200
    body = resp.json()
    assert body["evidence_version"] is None
    assert body["evidence_submitted_at"] is None
    assert body["evidence_gaps"] == []


def test_failed_evidence_write_keeps_previous_filing(tmp_path):
    db_path = tmp_path / "evidence-rollback.db"
    db = Database(db_path)
    db.seed_roster(ROSTER)

    from app.models import EvidenceIn

    first = EvidenceIn(
        customer_id="C1003",
        month="2026-03",
        powered_intervals=[],
        outage_intervals=[
            {"start_minute": E(2026, 3, 1), "end_minute": E(2026, 3, 1, 0, 30)}
        ],
    )
    assert db.submit_evidence(first)["status"] == "accepted"
    before = db.get_evidence("C1003", "2026-03")
    assert before is not None

    class FailingConnection:
        """Wrap a write connection and make interval inserts fail."""

        def __init__(self, inner):
            self._inner = inner

        def executemany(self, sql, parameters):
            if sql.lstrip().startswith("INSERT INTO evidence_intervals"):
                raise RuntimeError("simulated evidence write failure")
            return self._inner.executemany(sql, parameters)

        def __getattr__(self, name):
            return getattr(self._inner, name)

    original_connect = Database._connect

    def patched_connect(self, *, readonly=False):
        conn = original_connect(self, readonly=readonly)
        return conn if readonly else FailingConnection(conn)

    Database._connect = patched_connect
    try:
        with pytest.raises(RuntimeError):
            db.submit_evidence(
                EvidenceIn(
                    customer_id="C1003",
                    month="2026-03",
                    powered_intervals=[
                        {"start_minute": E(2026, 3, 2), "end_minute": E(2026, 3, 2, 1)}
                    ],
                    outage_intervals=[],
                )
            )
    finally:
        Database._connect = original_connect

    # The previous filing stays in effect; no orphan version was stored.
    after = db.get_evidence("C1003", "2026-03")
    assert after["evidence_version"] == before["evidence_version"] == 1
    assert after["outage_intervals"] == before["outage_intervals"]


# ------------------------------------------------------------- reconciliation API
def test_reconciliation_flags_opposite_conclusions_and_gaps(client):
    """Headline review scenario on C1003 (single feeder F3)."""
    s, e = E(2026, 4, 10, 8), E(2026, 4, 10, 9)  # 60-min ticket outage
    assert post_order(
        client,
        feeder_id="F3",
        order_no="RC-F3-1",
        revision=1,
        action="active",
        start_minute=s,
        end_minute=e,
    ).status_code == 201

    # Field evidence: powered 8:10-8:20 (contradiction, ticket judges outage),
    # outage 8:30-8:40 (agrees), rest has no evidence.
    resp = put_evidence(
        client,
        customer_id="C1003",
        month="2026-04",
        powered_intervals=[
            {"start_minute": E(2026, 4, 10, 8, 10), "end_minute": E(2026, 4, 10, 8, 20)}
        ],
        outage_intervals=[
            {"start_minute": E(2026, 4, 10, 8, 30), "end_minute": E(2026, 4, 10, 8, 40)}
        ],
    )
    assert resp.status_code == 201

    body = reconcile(client, "C1003", "2026-04").json()
    assert body["evidence_version"] == 1
    assert body["ticket_outage_minutes"] == 60
    assert body["measured_powered_minutes"] == 10
    assert body["measured_outage_minutes"] == 10

    conflicts = body["ticket_outage_measured_supply"]
    assert len(conflicts) == 1
    assert conflicts[0] == {
        "start_minute": E(2026, 4, 10, 8, 10),
        "end_minute": E(2026, 4, 10, 8, 20),
        "minutes": 10,
        "judged_outage_by": "ticket",
    }
    assert body["measured_outage_ticket_supply"] == []
    gap_minutes = sum(g["minutes"] for g in body["evidence_gaps"])
    assert gap_minutes == 40  # 60 ticket minutes minus 20 evidenced minutes


def test_reconciliation_measurement_side_conflict_when_ticket_says_supply(client):
    # No order on F3 in May 2026 -> ticket says fully powered.
    resp = put_evidence(
        client,
        customer_id="C1003",
        month="2026-05",
        powered_intervals=[],
        outage_intervals=[
            {"start_minute": E(2026, 5, 5, 9), "end_minute": E(2026, 5, 5, 9, 15)}
        ],
    )
    assert resp.status_code == 201
    body = reconcile(client, "C1003", "2026-05").json()
    assert body["ticket_outage_minutes"] == 0
    assert len(body["measured_outage_ticket_supply"]) == 1
    row = body["measured_outage_ticket_supply"][0]
    assert row["minutes"] == 15
    assert row["judged_outage_by"] == "measurement"
    assert body["ticket_outage_measured_supply"] == []
    assert body["evidence_gaps"] == []


def test_reconciliation_uses_roster_wiring_both_feeders_required(client):
    """Only F1 down: C1001 stays powered via F2, so ticket side reports no
    outage even though evidence covering the same minutes says outage."""
    s, e = E(2026, 6, 6, 10), E(2026, 6, 6, 11)
    assert post_order(
        client,
        feeder_id="F1",
        order_no="RC-WIRE-F1",
        revision=1,
        action="active",
        start_minute=s,
        end_minute=e,
    ).status_code == 201
    put_evidence(
        client,
        customer_id="C1001",
        month="2026-06",
        powered_intervals=[],
        outage_intervals=[{"start_minute": s, "end_minute": e}],
    )
    body = reconcile(client, "C1001", "2026-06").json()
    # F2 has no order -> customer powered on paper; meter claims outage.
    assert body["ticket_outage_minutes"] == 0
    assert body["measured_outage_ticket_supply"] == [
        {
            "start_minute": s,
            "end_minute": e,
            "minutes": 60,
            "judged_outage_by": "measurement",
        }
    ]


def test_reconciliation_reflects_order_revision_without_scanning_history(client):
    """The same monthly totals before/after an amendment, yet the review
    result changes because reconciliation reads the *effective* orders.

    Two disjoint 30-minute slots A and B.  Before the amendment both feeders
    are down in A and only F2 in B; after moving F1's A-order onto B, the
    outage intersection moves from A to B.  The total stays 30 minutes and
    one outage count throughout.
    """
    s = E(2026, 7, 7, 12)
    slot_a = (s, s + 30)
    slot_b = (s + 60, s + 90)

    # F1: one order covering slot A.
    assert post_order(
        client,
        feeder_id="F1",
        order_no="RC-SAME-F1-A",
        revision=1,
        action="active",
        start_minute=slot_a[0],
        end_minute=slot_a[1],
    ).status_code == 201
    # F2: one order covering both slots.
    assert post_order(
        client,
        feeder_id="F2",
        order_no="RC-SAME-F2-AB",
        revision=1,
        action="active",
        start_minute=slot_a[0],
        end_minute=slot_b[1],
    ).status_code == 201

    def monthly_totals():
        rows = client.get(
            "/reports", params={"customer_id": "C1001", "month": "2026-07"}
        ).json()
        assert len(rows) == 1
        return rows[0]["outage_minutes"], rows[0]["outage_count"]

    # Customer outage = F1 ∩ F2 = slot A only (30 min, one window).
    assert monthly_totals() == (30, 1)

    # Field evidence: verified power across slot A (contradicts the ticket),
    # nothing filed for slot B.
    put_evidence(
        client,
        customer_id="C1001",
        month="2026-07",
        powered_intervals=[{"start_minute": slot_a[0], "end_minute": slot_a[1]}],
        outage_intervals=[],
    )
    before = reconcile(client, "C1001", "2026-07").json()
    assert before["ticket_outage_measured_supply"] == [
        {"start_minute": slot_a[0], "end_minute": slot_a[1], "minutes": 30,
         "judged_outage_by": "ticket"}
    ]
    assert before["evidence_gaps"] == []

    # Amend the F1 order: move it from slot A to slot B.  F1 ∩ F2 is now
    # slot B — still 30 minutes, still one outage window: identical totals.
    assert post_order(
        client,
        feeder_id="F1",
        order_no="RC-SAME-F1-A",
        revision=2,
        action="active",
        start_minute=slot_b[0],
        end_minute=slot_b[1],
    ).status_code == 201
    assert monthly_totals() == (30, 1)

    after = reconcile(client, "C1001", "2026-07").json()
    # Slot A is now powered on paper (only F2 down): no contradiction there.
    assert after["ticket_outage_measured_supply"] == []
    # Slot B is now the ticket outage, and no evidence covers it -> gap.
    assert after["evidence_gaps"] == [
        {"start_minute": slot_b[0], "end_minute": slot_b[1], "minutes": 30}
    ]
    # Monthly totals identical, review result different.
    assert before != after


def test_reconciliation_after_revoke_then_refile_uses_effective_state(client):
    # October 2026 is unused by the shared order tests, so no pre-existing
    # effective orders can influence the roster-derived ticket status.
    s, e = E(2026, 10, 10, 6), E(2026, 10, 10, 7)
    for feeder, order in (("F1", "RC-REV-F1"), ("F2", "RC-REV-F2")):
        assert post_order(
            client,
            feeder_id=feeder,
            order_no=order,
            revision=1,
            action="active",
            start_minute=s,
            end_minute=e,
        ).status_code == 201
    put_evidence(
        client,
        customer_id="C1001",
        month="2026-10",
        powered_intervals=[{"start_minute": s, "end_minute": e}],
        outage_intervals=[],
    )
    body = reconcile(client, "C1001", "2026-10").json()
    assert body["ticket_outage_measured_supply"][0]["judged_outage_by"] == "ticket"

    # Revoke F1 -> customer powered on paper; the same evidence now agrees.
    assert post_order(
        client,
        feeder_id="F1",
        order_no="RC-REV-F1",
        revision=2,
        action="revoke",
    ).status_code == 201
    body = reconcile(client, "C1001", "2026-10").json()
    assert body["ticket_outage_minutes"] == 0
    assert body["ticket_outage_measured_supply"] == []
    assert body["evidence_gaps"] == []


def test_reconciliation_ignores_superseded_order_revisions(client):
    """Historical revisions stay in the audit table but never influence the
    review: only the highest revision of each order is read."""
    s, e = E(2026, 11, 11, 20), E(2026, 11, 11, 21)
    # rev 1 on F3 would make C1003 an outage for this hour...
    assert post_order(
        client,
        feeder_id="F3",
        order_no="RC-HIST-F3",
        revision=1,
        action="active",
        start_minute=s,
        end_minute=e,
    ).status_code == 201
    # ...but rev 2 revokes it, so the effective ticket status is powered.
    assert post_order(
        client,
        feeder_id="F3",
        order_no="RC-HIST-F3",
        revision=2,
        action="revoke",
    ).status_code == 201
    put_evidence(
        client,
        customer_id="C1003",
        month="2026-11",
        powered_intervals=[{"start_minute": s, "end_minute": e}],
        outage_intervals=[],
    )
    body = reconcile(client, "C1003", "2026-11").json()
    # Both revisions remain in the audit trail...
    audit = [
        o for o in client.get("/orders").json()["orders"]
        if o["order_no"] == "RC-HIST-F3"
    ]
    assert [o["revision"] for o in audit] == [1, 2]
    # ...yet the review sees no ticket outage and therefore no conflict.
    assert body["ticket_outage_minutes"] == 0
    assert body["ticket_outage_measured_supply"] == []
    assert body["evidence_gaps"] == []


def test_reconciliation_reads_one_committed_snapshot(tmp_path):
    """While a writer holds an open transaction, the review endpoint's
    read-only connection still sees the previously committed state."""
    db_path = tmp_path / "snapshot.db"
    db = Database(db_path)
    db.seed_roster(ROSTER)

    from app.models import OrderIn

    db.submit_order(
        OrderIn(
            feeder_id="F3",
            order_no="RC-SNAP-1",
            revision=1,
            action="active",
            start_minute=E(2026, 9, 9),
            end_minute=E(2026, 9, 9, 0, 45),
        )
    )
    committed = db.get_reconciliation("C1003", "2026-09")
    assert committed["ticket_outage_minutes"] == 45

    conn = db._connect()
    conn.execute("BEGIN IMMEDIATE")
    conn.execute("DELETE FROM outage_orders")
    # Uncommitted deletion must not affect the review read.
    assert db.get_reconciliation("C1003", "2026-09") == committed
    conn.rollback()
    conn.close()
    assert db.get_reconciliation("C1003", "2026-09") == committed

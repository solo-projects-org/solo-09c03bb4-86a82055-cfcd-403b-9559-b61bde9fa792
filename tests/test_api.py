"""End-to-end API tests covering every rule in the specification.

Roster (see app/seed.py):
    C1001 -> F1, F2
    C1002 -> F2, F3
    C1003 -> F3        (single feeder)
"""

from datetime import datetime, timezone

import pytest

from app.db import Database
from app.seed import ROSTER


def E(y, mo, d, h=0, mi=0) -> int:
    """UTC epoch minute of a wall-clock time."""
    return int(datetime(y, mo, d, h, mi, tzinfo=timezone.utc).timestamp() // 60)


def report(client, customer_id, month):
    """Return just the numeric statistics (0/0 when no row was generated)."""
    rows = client.get(
        "/reports", params={"customer_id": customer_id, "month": month}
    ).json()
    if not rows:
        return {"outage_minutes": 0, "outage_count": 0}
    assert len(rows) == 1
    return {
        "outage_minutes": rows[0]["outage_minutes"],
        "outage_count": rows[0]["outage_count"],
    }


def post(client, **payload):
    return client.post("/orders", json=payload)


# --------------------------------------------------------------- basic rules
def test_roster_and_health(client):
    assert client.get("/health").json() == {"status": "ok"}
    assert client.get("/roster").json() == ROSTER


def test_validation_requires_interval_for_active(client):
    resp = post(
        client,
        feeder_id="F1",
        order_no="BAD-1",
        revision=1,
        action="active",
    )
    assert resp.status_code == 422


def test_validation_rejects_reversed_interval(client):
    resp = post(
        client,
        feeder_id="F1",
        order_no="BAD-2",
        revision=1,
        action="active",
        start_minute=100,
        end_minute=99,
    )
    assert resp.status_code == 422


def test_unknown_feeder_rejected(client):
    resp = post(
        client,
        feeder_id="FX",
        order_no="BAD-3",
        revision=1,
        action="active",
        start_minute=0,
        end_minute=10,
    )
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "unknown_feeder"


# --------------------------------------------------------- all-feeders logic
def test_single_feeder_outage_does_not_count_for_dual_feeder_customer(client):
    # F1 alone down: C1001 still supplied by F2 -> no minutes, no report row.
    resp = post(
        client,
        feeder_id="F1",
        order_no="SOLO-F1",
        revision=1,
        action="active",
        start_minute=E(2026, 1, 10, 1),
        end_minute=E(2026, 1, 10, 2),
    )
    assert resp.status_code == 201
    body = resp.json()
    assert body["recalculated_customers"] == ["C1001"]
    assert body["reports"] == []
    assert report(client, "C1001", "2026-01") == {"outage_minutes": 0, "outage_count": 0}


def test_single_feeder_customer_counts_immediately(client):
    # C1003 has only F3, so an F3 outage hits it at once.
    resp = post(
        client,
        feeder_id="F3",
        order_no="SOLO-F3",
        revision=1,
        action="active",
        start_minute=E(2026, 1, 10, 1),
        end_minute=E(2026, 1, 10, 2, 30),
    )
    assert resp.status_code == 201
    # F3 feeds C1002 (F2/F3) and C1003 (F3): only C1003 loses power.
    assert resp.json()["recalculated_customers"] == ["C1002", "C1003"]
    assert report(client, "C1003", "2026-01") == {
        "outage_minutes": 90,
        "outage_count": 1,
    }
    assert report(client, "C1002", "2026-01") == {"outage_minutes": 0, "outage_count": 0}


# ------------------------------------------------------------------ cross-month
def test_cross_month_outage_splits_minutes_count_in_start_month(client):
    start, end = E(2026, 2, 28, 23, 40), E(2026, 3, 1, 0, 30)  # 20 + 30 min
    for feeder, order in (("F1", "XM-F1"), ("F2", "XM-F2")):
        resp = post(
            client,
            feeder_id=feeder,
            order_no=order,
            revision=1,
            action="active",
            start_minute=start,
            end_minute=end,
        )
        assert resp.status_code == 201
    assert report(client, "C1001", "2026-02") == {
        "outage_minutes": 20,
        "outage_count": 1,
    }
    assert report(client, "C1001", "2026-03") == {
        "outage_minutes": 30,
        "outage_count": 0,
    }


# ------------------------------------------------------------- revision rules
def test_same_revision_same_text_is_idempotent_duplicate(client):
    payload = dict(
        feeder_id="F1",
        order_no="DUP-1",
        revision=1,
        action="active",
        start_minute=E(2026, 4, 1),
        end_minute=E(2026, 4, 1, 0, 15),
    )
    first = post(client, **payload)
    second = post(client, **payload)
    assert first.status_code == 201 and second.status_code == 201
    assert first.json()["status"] == "accepted"
    assert second.json()["status"] == "duplicate"
    # The audit trail holds the order only once.
    orders = [o for o in client.get("/orders").json()["orders"] if o["order_no"] == "DUP-1"]
    assert len(orders) == 1


def test_same_revision_different_text_is_rejected(client):
    base = dict(feeder_id="F1", order_no="CONF-1", revision=1, action="active")
    r1 = post(client, **base, start_minute=E(2026, 4, 2), end_minute=E(2026, 4, 2, 0, 10))
    r2 = post(client, **base, start_minute=E(2026, 4, 2), end_minute=E(2026, 4, 2, 0, 11))
    assert r1.status_code == 201
    assert r2.status_code == 409
    assert r2.json()["error"]["code"] == "same_revision_conflict"


def test_older_revision_rejected(client):
    base = dict(
        feeder_id="F2",
        order_no="STALE-1",
        action="active",
        start_minute=E(2026, 5, 1),
        end_minute=E(2026, 5, 1, 0, 10),
    )
    assert post(client, **base, revision=2).status_code == 201
    stale = post(client, **base, revision=1)
    assert stale.status_code == 409
    assert stale.json()["error"]["code"] == "stale_revision"


def test_revision_correction_changes_minutes_and_count(client):
    # rev 1: F2 & F3 down together for 30 min -> C1002 outage 30 min, 1 time.
    s, e = E(2026, 6, 1, 10), E(2026, 6, 1, 10, 30)
    for feeder, order in (("F2", "CORR-F2"), ("F3", "CORR-F3")):
        assert post(
            client,
            feeder_id=feeder,
            order_no=order,
            revision=1,
            action="active",
            start_minute=s,
            end_minute=e,
        ).status_code == 201
    assert report(client, "C1002", "2026-06") == {
        "outage_minutes": 30,
        "outage_count": 1,
    }
    # rev 2 on F2 only: shorten F2 window; overlap with F3 shrinks to 10 min.
    assert post(
        client,
        feeder_id="F2",
        order_no="CORR-F2",
        revision=2,
        action="active",
        start_minute=s,
        end_minute=E(2026, 6, 1, 10, 10),
    ).status_code == 201
    assert report(client, "C1002", "2026-06") == {
        "outage_minutes": 10,
        "outage_count": 1,
    }
    # rev 3 on F2: extend earlier so a gap appears vs F3 -> two outages.
    assert post(
        client,
        feeder_id="F2",
        order_no="CORR-F2",
        revision=3,
        action="active",
        start_minute=E(2026, 6, 1, 9),
        end_minute=E(2026, 6, 1, 9, 20),
    ).status_code == 201
    # F2 [9:00,9:20) ∩ F3 [10:00,10:30) -> no overlap -> C1002 powered throughout.
    assert report(client, "C1002", "2026-06") == {"outage_minutes": 0, "outage_count": 0}


def test_revoke_removes_order_and_restores_supply(client):
    s, e = E(2026, 7, 1, 8), E(2026, 7, 1, 9)
    assert post(
        client,
        feeder_id="F3",
        order_no="REV-1",
        revision=1,
        action="active",
        start_minute=s,
        end_minute=e,
    ).status_code == 201
    assert report(client, "C1003", "2026-07") == {"outage_minutes": 60, "outage_count": 1}
    assert post(
        client,
        feeder_id="F3",
        order_no="REV-1",
        revision=2,
        action="revoke",
    ).status_code == 201
    assert report(client, "C1003", "2026-07") == {"outage_minutes": 0, "outage_count": 0}
    # A revoke must reference a known order.
    bad = post(
        client,
        feeder_id="F3",
        order_no="GHOST",
        revision=1,
        action="revoke",
    )
    assert bad.status_code == 422
    assert bad.json()["error"]["code"] == "revoke_unknown_order"


# ----------------------------------------------- both feeders amended, one customer
def test_interleaved_amendments_on_both_feeders_both_reflected(client):
    """The headline scenario: two feeders feeding one customer, each amended
    (and revoked) in turn; every accepted change must appear in the report."""
    s, e = E(2026, 8, 15, 12), E(2026, 8, 15, 13)
    # Initial: both feeders down the same hour -> 60 min / 1 outage.
    for feeder, order in (("F1", "TWIN-A"), ("F2", "TWIN-B")):
        assert post(
            client,
            feeder_id=feeder,
            order_no=order,
            revision=1,
            action="active",
            start_minute=s,
            end_minute=e,
        ).status_code == 201
    assert report(client, "C1001", "2026-08") == {
        "outage_minutes": 60,
        "outage_count": 1,
    }
    # Amend F1 first: 12:20-13:00. Intersection -> 40 min.
    assert post(
        client,
        feeder_id="F1",
        order_no="TWIN-A",
        revision=2,
        action="active",
        start_minute=E(2026, 8, 15, 12, 20),
        end_minute=e,
    ).status_code == 201
    assert report(client, "C1001", "2026-08") == {
        "outage_minutes": 40,
        "outage_count": 1,
    }
    # Then amend F2: 12:40-13:10. Intersection 12:40-13:00 -> 20 min.
    assert post(
        client,
        feeder_id="F2",
        order_no="TWIN-B",
        revision=2,
        action="active",
        start_minute=E(2026, 8, 15, 12, 40),
        end_minute=E(2026, 8, 15, 13, 10),
    ).status_code == 201
    assert report(client, "C1001", "2026-08") == {
        "outage_minutes": 20,
        "outage_count": 1,
    }
    # Revoke F1's order: C1001 stays on F2 (still up until 13:10) -> no outage.
    assert post(
        client,
        feeder_id="F1",
        order_no="TWIN-A",
        revision=3,
        action="revoke",
    ).status_code == 201
    assert report(client, "C1001", "2026-08") == {
        "outage_minutes": 0,
        "outage_count": 0,
    }
    # Re-file F1 at rev 4 covering 12:50-13:05: intersection with F2 -> 15 min.
    assert post(
        client,
        feeder_id="F1",
        order_no="TWIN-A",
        revision=4,
        action="active",
        start_minute=E(2026, 8, 15, 12, 50),
        end_minute=E(2026, 8, 15, 13, 5),
    ).status_code == 201
    assert report(client, "C1001", "2026-08") == {
        "outage_minutes": 15,
        "outage_count": 1,
    }


# ------------------------------------------------------ recompute isolation / txn
def test_reads_always_see_committed_reports_during_recompute(tmp_path):
    """A read-only connection never observes a half-recomputed transaction."""
    db_path = tmp_path / "iso.db"
    db = Database(db_path)
    db.seed_roster(ROSTER)

    from app.models import OrderIn

    order = OrderIn(
        feeder_id="F3",
        order_no="ISO-1",
        revision=1,
        action="active",
        start_minute=E(2026, 9, 1),
        end_minute=E(2026, 9, 1, 0, 45),
    )
    db.submit_order(order)
    committed = db.query_reports(customer_id="C1003", month="2026-09")
    assert committed[0]["outage_minutes"] == 45

    # Open a writer transaction, mutate without committing: the RO view is unchanged.
    conn = db._connect()
    conn.execute("BEGIN IMMEDIATE")
    conn.execute("DELETE FROM monthly_reports")
    assert db.query_reports(customer_id="C1003", month="2026-09") == committed
    conn.rollback()
    conn.close()
    assert db.query_reports(customer_id="C1003", month="2026-09") == committed


def test_failed_write_keeps_original_data(tmp_path, monkeypatch):
    db_path = tmp_path / "atomic.db"
    db = Database(db_path)
    db.seed_roster(ROSTER)

    from app.models import OrderIn

    db.submit_order(
        OrderIn(
            feeder_id="F3",
            order_no="ATM-1",
            revision=1,
            action="active",
            start_minute=E(2026, 10, 1),
            end_minute=E(2026, 10, 1, 1),
        )
    )
    before_orders = db.list_orders()
    before_reports = db.query_reports()
    assert before_reports

    def boom(*_a, **_kw):
        raise RuntimeError("simulated recompute failure")

    monkeypatch.setattr(db, "_recompute", boom)
    with pytest.raises(RuntimeError):
        db.submit_order(
            OrderIn(
                feeder_id="F3",
                order_no="ATM-2",
                revision=1,
                action="active",
                start_minute=E(2026, 10, 2),
                end_minute=E(2026, 10, 2, 1),
            )
        )
    # Both the new order and any report change are rolled back together.
    assert db.list_orders() == before_orders
    assert db.query_reports() == before_reports


def test_month_filter_validation(client):
    resp = client.get("/reports", params={"month": "2026-13"})
    assert resp.status_code == 422


def test_full_report_listing_ordering(client):
    rows = client.get("/reports").json()
    keys = [(r["customer_id"], r["month"]) for r in rows]
    assert keys == sorted(keys)

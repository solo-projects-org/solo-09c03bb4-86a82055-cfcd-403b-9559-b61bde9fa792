#!/usr/bin/env python3
"""End-to-end API demonstration.

Runs the headline scenarios against a running service:

  Part 1  cross-UTC-month outage: minutes split per month, count to start month
  Part 2  two feeders feeding one customer, amended/revoked interleaved:
          every accepted change is reflected in the monthly report
  Part 3  revision control: duplicate accepted once, same-revision variant and
          older revision rejected, revocation restores supply
  Part 4  field evidence replacement and reconciliation: contradictions are
          listed with the side that judges outage, unevidenced ticket outages
          become evidence gaps; a failed/identical filing keeps the old one
  Part 5  headline review scenario: an order amendment keeps the monthly
          totals identical while the reconciliation result moves

Usage:  python demo/run_demo.py [BASE_URL]   (default http://127.0.0.1:8000)
The script uses only the Python standard library.
"""

from __future__ import annotations

import json
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone

BASE_URL = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000"


def minute(y, mo, d, h=0, mi=0) -> int:
    """UTC epoch minute of a wall-clock time."""
    return int(datetime(y, mo, d, h, mi, tzinfo=timezone.utc).timestamp() // 60)


def banner(title: str) -> None:
    print("\n" + "=" * 72)
    print(title)
    print("=" * 72)


def post_order(**payload) -> tuple[int, dict]:
    data = json.dumps(payload).encode()
    req = urllib.request.Request(
        f"{BASE_URL}/orders",
        data=data,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read())


def get_reports(customer_id: str, month: str) -> dict:
    url = f"{BASE_URL}/reports?customer_id={customer_id}&month={month}"
    with urllib.request.urlopen(url, timeout=10) as resp:
        rows = json.loads(resp.read())
    return rows[0] if rows else {"outage_minutes": 0, "outage_count": 0}


def post_evidence(**payload) -> tuple[int, dict]:
    data = json.dumps(payload).encode()
    req = urllib.request.Request(
        f"{BASE_URL}/evidence",
        data=data,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read())


def get_reconciliation(customer_id: str, month: str) -> dict:
    url = f"{BASE_URL}/reconciliation?customer_id={customer_id}&month={month}"
    with urllib.request.urlopen(url, timeout=10) as resp:
        return json.loads(resp.read())


def show_reconciliation(body: dict) -> None:
    print(f"  evidence version: {body['evidence_version']}")
    print(f"  ticket outage {body['ticket_outage_minutes']} min | "
          f"measured powered {body['measured_powered_minutes']} min | "
          f"measured outage {body['measured_outage_minutes']} min")
    for row in body["ticket_outage_measured_supply"]:
        print(f"  [contradiction] [{row['start_minute']}, {row['end_minute']}) "
              f"{row['minutes']} min -> judged outage by: {row['judged_outage_by']} "
              "(ticket says outage, meter says powered)")
    for row in body["measured_outage_ticket_supply"]:
        print(f"  [contradiction] [{row['start_minute']}, {row['end_minute']}) "
              f"{row['minutes']} min -> judged outage by: {row['judged_outage_by']} "
              "(meter says outage, ticket says powered)")
    for row in body["evidence_gaps"]:
        print(f"  [evidence gap]  [{row['start_minute']}, {row['end_minute']}) "
              f"{row['minutes']} min -> ticket outage without field evidence")
    if not (body["ticket_outage_measured_supply"]
            or body["measured_outage_ticket_supply"]
            or body["evidence_gaps"]):
        print("  no contradictions and no evidence gaps")


def show(label: str, customer_id: str, month: str) -> None:
    row = get_reports(customer_id, month)
    print(f"  -> {label}: {customer_id} {month} -> "
          f"{row['outage_minutes']} min / {row['outage_count']} outage(s)")


def main() -> None:
    print(f"Target API: {BASE_URL}")
    with urllib.request.urlopen(f"{BASE_URL}/health", timeout=10) as resp:
        print("health:", json.loads(resp.read()))
    with urllib.request.urlopen(f"{BASE_URL}/roster", timeout=10) as resp:
        print("roster:", json.loads(resp.read()))

    # ------------------------------------------------------------- Part 1
    banner("PART 1 - Cross-UTC-month outage on C1001 (feeders F1 & F2)")
    start = minute(2026, 11, 30, 23, 40)
    end = minute(2026, 12, 1, 0, 30)
    print(f"Interval [2026-11-30 23:40Z, 2026-12-01 00:30Z) "
          f"= epoch minutes [{start}, {end}), 50 minutes total")
    for feeder, order in (("F1", "DEMO-XM-F1"), ("F2", "DEMO-XM-F2")):
        status, body = post_order(
            feeder_id=feeder, order_no=order, revision=1, action="active",
            start_minute=start, end_minute=end,
        )
        print(f"  POST {order} on {feeder}: HTTP {status} status={body['status']}")
    show("minutes split, count stays with start month", "C1001", "2026-11")
    show("December portion carries no new count", "C1001", "2026-12")

    # ------------------------------------------------------------- Part 2
    banner("PART 2 - Interleaved amendments on both feeders of C1001")
    s, e = minute(2026, 8, 15, 12), minute(2026, 8, 15, 13)

    print("rev1: F1 and F2 both down 12:00-13:00 -> expect 60 min / 1 outage")
    for feeder, order in (("F1", "DEMO-TWIN-A"), ("F2", "DEMO-TWIN-B")):
        status, body = post_order(
            feeder_id=feeder, order_no=order, revision=1, action="active",
            start_minute=s, end_minute=e,
        )
        print(f"  POST {order} rev1 on {feeder}: HTTP {status}")
    show("after rev1 on both feeders", "C1001", "2026-08")

    print("rev2 of F1 order: move window to 12:20-13:00 -> expect 40 min")
    status, body = post_order(
        feeder_id="F1", order_no="DEMO-TWIN-A", revision=2, action="active",
        start_minute=minute(2026, 8, 15, 12, 20), end_minute=e,
    )
    print(f"  HTTP {status}, recomputed customers: {body['recalculated_customers']}")
    show("after amending F1 only", "C1001", "2026-08")

    print("rev2 of F2 order: move window to 12:40-13:10 -> expect 20 min")
    status, body = post_order(
        feeder_id="F2", order_no="DEMO-TWIN-B", revision=2, action="active",
        start_minute=minute(2026, 8, 15, 12, 40),
        end_minute=minute(2026, 8, 15, 13, 10),
    )
    print(f"  HTTP {status}, recomputed customers: {body['recalculated_customers']}")
    show("after amending F2 too", "C1001", "2026-08")

    print("rev3 of F1 order: REVOKE -> F2 alone still feeds C1001 -> 0 min")
    status, body = post_order(
        feeder_id="F1", order_no="DEMO-TWIN-A", revision=3, action="revoke",
    )
    print(f"  HTTP {status} action={body['action']}")
    show("after revoking F1 order", "C1001", "2026-08")

    print("rev4 of F1 order: re-file active 12:50-13:05 -> overlap 15 min")
    status, body = post_order(
        feeder_id="F1", order_no="DEMO-TWIN-A", revision=4, action="active",
        start_minute=minute(2026, 8, 15, 12, 50),
        end_minute=minute(2026, 8, 15, 13, 5),
    )
    print(f"  HTTP {status}")
    show("after re-filing F1", "C1001", "2026-08")

    # ------------------------------------------------------------- Part 3
    banner("PART 3 - Revision control and idempotency on C1003 (feeder F3)")
    payload = dict(
        feeder_id="F3", order_no="DEMO-REV-1", revision=1, action="active",
        start_minute=minute(2026, 7, 1, 8), end_minute=minute(2026, 7, 1, 9),
    )
    status, body = post_order(**payload)
    print(f"  first filing:  HTTP {status} status={body['status']}")
    show("C1003 has only F3", "C1003", "2026-07")
    status, body = post_order(**payload)
    print(f"  identical refile (same revision, same text): HTTP {status} "
          f"status={body['status']} (recorded once, no extra outage)")
    show("unchanged report", "C1003", "2026-07")

    status, body = post_order(
        feeder_id="F3", order_no="DEMO-REV-1", revision=1, action="active",
        start_minute=minute(2026, 7, 1, 8), end_minute=minute(2026, 7, 1, 9, 1),
    )
    print(f"  same revision different text: HTTP {status} error={body['error']['code']}")

    # An older revision must be refused (the order is already at revision 1).
    status, body = post_order(
        feeder_id="F3", order_no="DEMO-OLD-1", revision=2, action="active",
        start_minute=minute(2026, 9, 2, 8), end_minute=minute(2026, 9, 2, 9),
    )
    print(f"  seed order at revision 2 (September): HTTP {status}")
    status, body = post_order(
        feeder_id="F3", order_no="DEMO-OLD-1", revision=1, action="active",
        start_minute=minute(2026, 9, 2, 8), end_minute=minute(2026, 9, 2, 9),
    )
    print(f"  older revision 1 after rev 2: HTTP {status} error={body['error']['code']}")
    show("separate September order is unaffected", "C1003", "2026-09")

    status, body = post_order(
        feeder_id="F3", order_no="DEMO-REV-1", revision=2, action="revoke",
    )
    print(f"  revoke at new revision 2: HTTP {status} status={body['status']}")
    show("July supply restored after revocation", "C1003", "2026-07")

    # ------------------------------------------------------------- Part 4
    banner("PART 4 - Field evidence replacement and reconciliation on C1003 (F3)")
    s = minute(2026, 10, 10, 8)
    e = minute(2026, 10, 10, 9)
    print("File an F3 outage order for 08:00-09:00 (60 minutes).")
    status, body = post_order(
        feeder_id="F3", order_no="DEMO-EVID-F3", revision=1, action="active",
        start_minute=s, end_minute=e,
    )
    print(f"  POST order: HTTP {status}")
    show("C1003 monthly total before evidence", "C1003", "2026-10")

    print("\nFirst evidence filing (whole-document replace):")
    print("  measured powered 08:10-08:20 (contradicts the ticket)")
    print("  measured outage  08:30-08:40 (agrees); other minutes unevidenced")
    status, body = post_evidence(
        customer_id="C1003", month="2026-10",
        powered_intervals=[{"start_minute": s + 10, "end_minute": s + 20}],
        outage_intervals=[{"start_minute": s + 30, "end_minute": s + 40}],
    )
    print(f"  POST /evidence: HTTP {status} status={body['status']} version={body['evidence_version']}")
    show_reconciliation(get_reconciliation("C1003", "2026-10"))

    print("\nRe-file the identical document -> unchanged, no new version stored:")
    status, body = post_evidence(
        customer_id="C1003", month="2026-10",
        powered_intervals=[{"start_minute": s + 10, "end_minute": s + 20}],
        outage_intervals=[{"start_minute": s + 30, "end_minute": s + 40}],
    )
    print(f"  HTTP {status} status={body['status']} version={body['evidence_version']}")

    print("\nReject overlapping powered/outage evidence (422, old filing stays):")
    status, body = post_evidence(
        customer_id="C1003", month="2026-10",
        powered_intervals=[{"start_minute": s, "end_minute": s + 15}],
        outage_intervals=[{"start_minute": s + 10, "end_minute": s + 25}],
    )
    if "error" in body:
        print(f"  HTTP {status} error={body['error']['code']}: {body['error']['message']}")
    else:
        print(f"  HTTP {status} validation error: {body['detail'][0]['msg']}")
    print("  Reconciliation still reads the previously committed version 1:")
    show_reconciliation(get_reconciliation("C1003", "2026-10"))

    print("\nReplace the whole document: full verified outage for the hour.")
    status, body = post_evidence(
        customer_id="C1003", month="2026-10",
        powered_intervals=[],
        outage_intervals=[{"start_minute": s, "end_minute": e}],
    )
    print(f"  HTTP {status} status={body['status']} version={body['evidence_version']}")
    show_reconciliation(get_reconciliation("C1003", "2026-10"))

    # ------------------------------------------------------------- Part 5
    banner("PART 5 - Same monthly totals after an amendment, different review result")
    base = minute(2027, 5, 15, 12)
    slot_a = (base, base + 30)          # 12:00-12:30
    slot_b = (base + 60, base + 90)     # 13:00-13:30
    print("C1001 has two feeders F1 & F2; customer loses power only when BOTH are down.")
    print("F1 order covers slot A; F2 order covers both slots (one continuous interval).")
    status, _ = post_order(
        feeder_id="F1", order_no="DEMO-MOVE-F1", revision=1, action="active",
        start_minute=slot_a[0], end_minute=slot_a[1],
    )
    print(f"  F1 rev1 (slot A): HTTP {status}")
    status, _ = post_order(
        feeder_id="F2", order_no="DEMO-MOVE-F2", revision=1, action="active",
        start_minute=slot_a[0], end_minute=slot_b[1],
    )
    print(f"  F2 rev1 (slots A+B): HTTP {status}")
    show("F1 ∩ F2 = slot A only", "C1001", "2027-05")

    print("\nEvidence: verified POWER during slot A, nothing filed for slot B.")
    status, body = post_evidence(
        customer_id="C1001", month="2027-05",
        powered_intervals=[{"start_minute": slot_a[0], "end_minute": slot_a[1]}],
        outage_intervals=[],
    )
    print(f"  HTTP {status} version={body['evidence_version']}")
    print("Reconciliation BEFORE the amendment:")
    before = get_reconciliation("C1001", "2027-05")
    show_reconciliation(before)

    print("\nAmend F1 (rev 2): move its 30-minute window from slot A to slot B.")
    status, _ = post_order(
        feeder_id="F1", order_no="DEMO-MOVE-F1", revision=2, action="active",
        start_minute=slot_b[0], end_minute=slot_b[1],
    )
    print(f"  F1 rev2 (slot B): HTTP {status}")
    show("monthly total unchanged: still 30 min / 1 outage", "C1001", "2027-05")
    print("Reconciliation AFTER the amendment (same totals, different result):")
    after = get_reconciliation("C1001", "2027-05")
    show_reconciliation(after)
    assert before != after, "reconciliation result was expected to change"
    print("\nThe monthly report says 30 minutes in both cases, but the review")
    print("worklist changes: the contradiction disappears from slot A and a new")
    print("evidence gap appears on slot B.")

    banner("DEMO COMPLETE")
    print("Inspect the audit trail:  GET " + BASE_URL + "/orders")
    print("Inspect current evidence: GET " + BASE_URL
          + "/evidence?customer_id=C1001&month=2027-05")


if __name__ == "__main__":
    main()

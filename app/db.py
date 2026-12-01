"""SQLite persistence, order-version rules and transactional recomputation.

Concurrency/visibility model
----------------------------
* The database runs in WAL mode.  Writers are serialized with an
  application-level lock and take out ``BEGIN IMMEDIATE``; every report query
  opens a separate **read-only** connection and therefore always sees the
  last fully committed monthly report, even while a recomputation is running.
* Order acceptance and monthly-report replacement happen in one transaction:
  on any failure the transaction is rolled back and the previously committed
  orders/reports stay in effect ("write failure keeps the original data").
"""

from __future__ import annotations

import hashlib
import sqlite3
import threading
from pathlib import Path
from typing import Any

from . import engine
from .models import EvidenceIn, OrderIn

SCHEMA = """
CREATE TABLE IF NOT EXISTS customers(
    customer_id TEXT PRIMARY KEY
);
CREATE TABLE IF NOT EXISTS feeders(
    feeder_id TEXT PRIMARY KEY
);
CREATE TABLE IF NOT EXISTS customer_feeders(
    customer_id TEXT NOT NULL REFERENCES customers(customer_id),
    feeder_id   TEXT NOT NULL REFERENCES feeders(feeder_id),
    position    INTEGER NOT NULL,
    PRIMARY KEY (customer_id, feeder_id)
);
CREATE TABLE IF NOT EXISTS outage_orders(
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    order_no     TEXT NOT NULL,
    feeder_id    TEXT NOT NULL REFERENCES feeders(feeder_id),
    revision     INTEGER NOT NULL,
    action       TEXT NOT NULL CHECK (action IN ('active', 'revoke')),
    start_minute INTEGER,
    end_minute   INTEGER,
    content_hash TEXT NOT NULL,
    received_at  TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    UNIQUE (order_no, feeder_id, revision)
);
CREATE INDEX IF NOT EXISTS idx_orders_feeder ON outage_orders(feeder_id);
CREATE TABLE IF NOT EXISTS monthly_reports(
    customer_id    TEXT NOT NULL,
    month          TEXT NOT NULL,
    outage_minutes INTEGER NOT NULL,
    outage_count   INTEGER NOT NULL,
    updated_at     TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    PRIMARY KEY (customer_id, month)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS meta(
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS evidence_submissions(
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    customer_id   TEXT NOT NULL REFERENCES customers(customer_id),
    month         TEXT NOT NULL,
    version       INTEGER NOT NULL,
    submitted_at  TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    UNIQUE (customer_id, month, version)
);
CREATE INDEX IF NOT EXISTS idx_evidence_customer_month
    ON evidence_submissions(customer_id, month);
CREATE TABLE IF NOT EXISTS evidence_intervals(
    submission_id INTEGER NOT NULL REFERENCES evidence_submissions(id),
    kind          TEXT NOT NULL CHECK (kind IN ('powered', 'outage')),
    start_minute  INTEGER NOT NULL,
    end_minute    INTEGER NOT NULL,
    CHECK (end_minute > start_minute)
);
CREATE INDEX IF NOT EXISTS idx_evidence_intervals_submission
    ON evidence_intervals(submission_id);
"""


class OrderRejected(Exception):
    """A business-rule rejection (old revision / same-revision variant / ...)."""

    def __init__(self, status_code: int, code: str, message: str):
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message


# Evidence rejections share the envelope of order rejections.
class EvidenceRejected(OrderRejected):
    """A monthly evidence filing failed validation (unknown customer, ...)."""


def content_hash(order: OrderIn) -> str:
    return hashlib.sha256(order.canonical_text().encode("utf-8")).hexdigest()


class Database:
    def __init__(self, path: str | Path):
        self.path = str(path)
        self._write_lock = threading.Lock()
        self._init_schema()

    # ------------------------------------------------------------------ infra
    def _connect(self, *, readonly: bool = False) -> sqlite3.Connection:
        if readonly:
            conn = sqlite3.connect(
                f"file:{self.path}?mode=ro", uri=True, check_same_thread=False
            )
        else:
            conn = sqlite3.connect(self.path, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        return conn

    def _init_schema(self) -> None:
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        conn = self._connect()
        try:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA synchronous = NORMAL")
            conn.executescript(SCHEMA)
            conn.commit()
        finally:
            conn.close()

    def seed_roster(self, roster: dict[str, list[str]]) -> None:
        """Idempotently load the fixed customer/feeder roster."""
        with self._write_lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                for customer_id, feeders in roster.items():
                    if not feeders:
                        raise ValueError(f"customer {customer_id} has no feeder")
                    conn.execute(
                        "INSERT OR IGNORE INTO customers(customer_id) VALUES (?)",
                        (customer_id,),
                    )
                    for position, feeder_id in enumerate(feeders):
                        conn.execute(
                            "INSERT OR IGNORE INTO feeders(feeder_id) VALUES (?)",
                            (feeder_id,),
                        )
                        conn.execute(
                            "INSERT OR IGNORE INTO customer_feeders"
                            "(customer_id, feeder_id, position) VALUES (?, ?, ?)",
                            (customer_id, feeder_id, position),
                        )
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()

    # ------------------------------------------------------------------ reads
    def query_reports(
        self, customer_id: str | None = None, month: str | None = None
    ) -> list[dict[str, Any]]:
        """Read-only view of committed monthly reports."""
        sql = (
            "SELECT customer_id, month, outage_minutes, outage_count "
            "FROM monthly_reports WHERE 1=1"
        )
        params: list[Any] = []
        if customer_id is not None:
            sql += " AND customer_id = ?"
            params.append(customer_id)
        if month is not None:
            sql += " AND month = ?"
            params.append(month)
        sql += " ORDER BY customer_id, month"
        conn = self._connect(readonly=True)
        try:
            return [dict(row) for row in conn.execute(sql, params)]
        finally:
            conn.close()

    def list_orders(self) -> list[dict[str, Any]]:
        conn = self._connect(readonly=True)
        try:
            rows = conn.execute(
                "SELECT order_no, feeder_id, revision, action, start_minute, "
                "end_minute, content_hash, received_at FROM outage_orders "
                "ORDER BY id"
            )
            return [dict(row) for row in rows]
        finally:
            conn.close()

    # ------------------------------------------------- evidence / reconciliation
    def get_reconciliation(
        self, customer_id: str, month: str
    ) -> dict[str, Any]:
        """Build the review view for one customer/month from committed state.

        A single read-only connection supplies one consistent WAL snapshot:
        the ticket-derived status and the filed evidence always come from the
        same committed state, even while writes are in flight elsewhere.
        Only the *highest* revision of each order is read — the audit history
        of outage orders is never scanned.
        """
        conn = self._connect(readonly=True)
        try:
            customer = conn.execute(
                "SELECT 1 FROM customers WHERE customer_id = ?", (customer_id,)
            ).fetchone()
            if customer is None:
                raise EvidenceRejected(
                    422,
                    "unknown_customer",
                    f"customer {customer_id} is not part of the fixed roster",
                )

            month_start, month_end = engine.month_bounds(month)
            feeder_rows = conn.execute(
                "SELECT feeder_id FROM customer_feeders "
                "WHERE customer_id = ? ORDER BY position",
                (customer_id,),
            ).fetchall()
            per_feeder = [
                self._active_intervals(conn, row["feeder_id"]) for row in feeder_rows
            ]
            # Roster wiring: the customer loses power only while every feeder
            # has an effective outage interval at once. Clip to the month.
            ticket_outages = _clip_to_bounds(
                engine.customer_outage_intervals(per_feeder),
                (month_start, month_end),
            )

            latest = conn.execute(
                "SELECT id, version, submitted_at FROM evidence_submissions "
                "WHERE customer_id = ? AND month = ? "
                "ORDER BY version DESC LIMIT 1",
                (customer_id, month),
            ).fetchone()

            powered: list[engine.Interval] = []
            outages: list[engine.Interval] = []
            evidence_version: int | None = None
            evidence_submitted_at: str | None = None
            if latest is not None:
                evidence_version = latest["version"]
                evidence_submitted_at = latest["submitted_at"]
                ev_rows = conn.execute(
                    "SELECT kind, start_minute AS s, end_minute AS e "
                    "FROM evidence_intervals WHERE submission_id = ? "
                    "ORDER BY start_minute",
                    (latest["id"],),
                ).fetchall()
                for row in ev_rows:
                    bucket = powered if row["kind"] == "powered" else outages
                    bucket.append((row["s"], row["e"]))

            buckets = engine.reconcile(ticket_outages, powered, outages)
            return {
                "customer_id": customer_id,
                "month": month,
                "evidence_version": evidence_version,
                "evidence_submitted_at": evidence_submitted_at,
                "ticket_outage_minutes": sum(e - s for s, e in ticket_outages),
                "measured_powered_minutes": sum(e - s for s, e in powered),
                "measured_outage_minutes": sum(e - s for s, e in outages),
                "ticket_outage_measured_supply": [
                    {"start_minute": s, "end_minute": e, "minutes": e - s,
                     "judged_outage_by": "ticket"}
                    for s, e in buckets["ticket_outage_measured_supply"]
                ],
                "measured_outage_ticket_supply": [
                    {"start_minute": s, "end_minute": e, "minutes": e - s,
                     "judged_outage_by": "measurement"}
                    for s, e in buckets["measured_outage_ticket_supply"]
                ],
                "evidence_gaps": [
                    {"start_minute": s, "end_minute": e, "minutes": e - s}
                    for s, e in buckets["evidence_gaps"]
                ],
            }
        finally:
            conn.close()

    def get_evidence(self, customer_id: str, month: str) -> dict[str, Any] | None:
        """Return the currently effective evidence filing, if any."""
        conn = self._connect(readonly=True)
        try:
            latest = conn.execute(
                "SELECT id, version, submitted_at FROM evidence_submissions "
                "WHERE customer_id = ? AND month = ? "
                "ORDER BY version DESC LIMIT 1",
                (customer_id, month),
            ).fetchone()
            if latest is None:
                return None
            rows = conn.execute(
                "SELECT kind, start_minute, end_minute FROM evidence_intervals "
                "WHERE submission_id = ? ORDER BY kind, start_minute",
                (latest["id"],),
            ).fetchall()
            return {
                "customer_id": customer_id,
                "month": month,
                "evidence_version": latest["version"],
                "submitted_at": latest["submitted_at"],
                "powered_intervals": [
                    {"start_minute": r["start_minute"], "end_minute": r["end_minute"]}
                    for r in rows if r["kind"] == "powered"
                ],
                "outage_intervals": [
                    {"start_minute": r["start_minute"], "end_minute": r["end_minute"]}
                    for r in rows if r["kind"] == "outage"
                ],
            }
        finally:
            conn.close()

    # ----------------------------------------------------------------- writes
    def submit_order(self, order: OrderIn) -> dict[str, Any]:
        """Accept (or de-duplicate) one order and recompute affected customers.

        Returns a result envelope.  Raises :class:`OrderRejected` for stale or
        conflicting revisions; any other exception rolls the whole change back.
        """
        with self._write_lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                self._assert_known_feeder(conn, order.feeder_id)

                same_revision = conn.execute(
                    "SELECT content_hash FROM outage_orders "
                    "WHERE order_no = ? AND feeder_id = ? AND revision = ?",
                    (order.order_no, order.feeder_id, order.revision),
                ).fetchone()

                fingerprint = content_hash(order)
                if same_revision is not None:
                    if same_revision["content_hash"] == fingerprint:
                        # Same revision, same text: record only once, no recompute.
                        affected = self._customers_on_feeder(conn, order.feeder_id)
                        reports = self._load_reports(conn, affected)
                        conn.execute("COMMIT")
                        return {
                            "status": "duplicate",
                            "order": order,
                            "affected_customers": affected,
                            "reports": reports,
                        }
                    raise OrderRejected(
                        409,
                        "same_revision_conflict",
                        f"order {order.order_no} revision {order.revision} on "
                        f"feeder {order.feeder_id} already exists with different "
                        "content; submit a higher revision to correct it",
                    )

                max_rev_row = conn.execute(
                    "SELECT COALESCE(MAX(revision), 0) AS max_rev "
                    "FROM outage_orders WHERE order_no = ? AND feeder_id = ?",
                    (order.order_no, order.feeder_id),
                ).fetchone()
                if order.revision <= max_rev_row["max_rev"]:
                    raise OrderRejected(
                        409,
                        "stale_revision",
                        f"order {order.order_no} on feeder {order.feeder_id} is "
                        f"at revision {max_rev_row['max_rev']}; revision "
                        f"{order.revision} is older and cannot be applied",
                    )

                if order.action == "revoke" and max_rev_row["max_rev"] == 0:
                    raise OrderRejected(
                        422,
                        "revoke_unknown_order",
                        f"cannot revoke unknown order {order.order_no} on "
                        f"feeder {order.feeder_id}",
                    )

                conn.execute(
                    "INSERT INTO outage_orders"
                    "(order_no, feeder_id, revision, action, start_minute, "
                    "end_minute, content_hash) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (
                        order.order_no,
                        order.feeder_id,
                        order.revision,
                        order.action,
                        order.start_minute,
                        order.end_minute,
                        fingerprint,
                    ),
                )

                # Only customers attached to this feeder need recomputation.
                affected = self._customers_on_feeder(conn, order.feeder_id)
                self._recompute(conn, affected)
                reports = self._load_reports(conn, affected)
                conn.execute("COMMIT")
                return {
                    "status": "accepted",
                    "order": order,
                    "affected_customers": affected,
                    "reports": reports,
                }
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()

    # ----------------------------------------------------- evidence replacement
    def submit_evidence(self, evidence: EvidenceIn) -> dict[str, Any]:
        """Replace the whole monthly evidence document for one customer.

        The previous filing stays in effect whenever validation or any write
        fails: the new submission header, its intervals and the version bump
        all happen in one ``BEGIN IMMEDIATE`` transaction that rolls back as a
        unit.  An identical re-filing is reported as ``unchanged`` and stores
        nothing.  Writers share the order write lock, so evidence replacement
        and order corrections never interleave.
        """
        with self._write_lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                customer = conn.execute(
                    "SELECT 1 FROM customers WHERE customer_id = ?",
                    (evidence.customer_id,),
                ).fetchone()
                if customer is None:
                    raise EvidenceRejected(
                        422,
                        "unknown_customer",
                        f"customer {evidence.customer_id} is not part of the "
                        "fixed roster",
                    )

                bounds = engine.month_bounds(evidence.month)
                powered = evidence.powered_tuples()
                outages = evidence.outage_tuples()
                if not engine.intervals_within(powered, bounds) or not engine.intervals_within(
                    outages, bounds
                ):
                    raise EvidenceRejected(
                        422,
                        "interval_outside_month",
                        "every evidence interval must lie inside UTC month "
                        f"{evidence.month} [{bounds[0]}, {bounds[1]})",
                    )
                overlap = _first_overlap(powered, outages)
                if overlap is not None:
                    raise EvidenceRejected(
                        422,
                        "intervals_overlap",
                        "powered_intervals and outage_intervals must not overlap; "
                        f"conflicting intervals {overlap[0]} and {overlap[1]}",
                    )
                duplicated = (
                    _first_internal_overlap("powered_intervals", powered)
                    or _first_internal_overlap("outage_intervals", outages)
                )
                if duplicated is not None:
                    kind, pair = duplicated
                    raise EvidenceRejected(
                        422,
                        "intervals_overlap",
                        f"{kind} must not overlap internally; {pair[0]} vs {pair[1]}",
                    )

                previous = self.get_evidence(evidence.customer_id, evidence.month)
                if previous is not None and _same_evidence(previous, evidence):
                    conn.execute("COMMIT")
                    return {
                        "status": "unchanged",
                        "evidence_version": previous["evidence_version"],
                    }

                version_row = conn.execute(
                    "SELECT COALESCE(MAX(version), 0) AS max_version "
                    "FROM evidence_submissions WHERE customer_id = ? AND month = ?",
                    (evidence.customer_id, evidence.month),
                ).fetchone()
                next_version = version_row["max_version"] + 1
                cur = conn.execute(
                    "INSERT INTO evidence_submissions(customer_id, month, version) "
                    "VALUES (?, ?, ?)",
                    (evidence.customer_id, evidence.month, next_version),
                )
                submission_id = cur.lastrowid
                conn.executemany(
                    "INSERT INTO evidence_intervals"
                    "(submission_id, kind, start_minute, end_minute) "
                    "VALUES (?, ?, ?, ?)",
                    [
                        (submission_id, "powered", s, e) for s, e in powered
                    ]
                    + [
                        (submission_id, "outage", s, e) for s, e in outages
                    ],
                )
                conn.execute("COMMIT")
                return {"status": "accepted", "evidence_version": next_version}
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()

    # ------------------------------------------------------------- internals
    @staticmethod
    def _assert_known_feeder(conn: sqlite3.Connection, feeder_id: str) -> None:
        row = conn.execute(
            "SELECT 1 FROM feeders WHERE feeder_id = ?", (feeder_id,)
        ).fetchone()
        if row is None:
            raise OrderRejected(
                422,
                "unknown_feeder",
                f"feeder {feeder_id} is not part of the fixed roster",
            )

    @staticmethod
    def _customers_on_feeder(
        conn: sqlite3.Connection, feeder_id: str
    ) -> list[str]:
        rows = conn.execute(
            "SELECT customer_id FROM customer_feeders WHERE feeder_id = ? "
            "ORDER BY customer_id",
            (feeder_id,),
        )
        return [row["customer_id"] for row in rows]

    @staticmethod
    def _active_intervals(
        conn: sqlite3.Connection, feeder_id: str
    ) -> list[engine.Interval]:
        """Accepted, currently-effective outage intervals on one feeder.

        An order's effective state is its highest revision: ``active`` keeps
        its interval, ``revoke`` removes the whole order from consideration.
        """
        rows = conn.execute(
            """
            SELECT o.start_minute AS s, o.end_minute AS e
            FROM outage_orders o
            JOIN (
                SELECT order_no, feeder_id, MAX(revision) AS rev
                FROM outage_orders
                WHERE feeder_id = ?
                GROUP BY order_no, feeder_id
            ) latest
              ON latest.order_no = o.order_no
             AND latest.feeder_id = o.feeder_id
             AND latest.rev = o.revision
            WHERE o.action = 'active'
            """,
            (feeder_id,),
        ).fetchall()
        return [(row["s"], row["e"]) for row in rows]

    def _recompute(
        self, conn: sqlite3.Connection, customer_ids: list[str]
    ) -> None:
        for customer_id in customer_ids:
            feeder_rows = conn.execute(
                "SELECT feeder_id FROM customer_feeders "
                "WHERE customer_id = ? ORDER BY position",
                (customer_id,),
            ).fetchall()
            per_feeder = [
                self._active_intervals(conn, row["feeder_id"]) for row in feeder_rows
            ]
            new_rows = engine.monthly_report(customer_id, per_feeder)

            conn.execute(
                "DELETE FROM monthly_reports WHERE customer_id = ?", (customer_id,)
            )
            conn.executemany(
                "INSERT INTO monthly_reports"
                "(customer_id, month, outage_minutes, outage_count) "
                "VALUES (?, ?, ?, ?)",
                [
                    (
                        row["customer_id"],
                        row["month"],
                        row["outage_minutes"],
                        row["outage_count"],
                    )
                    for row in new_rows
                ],
            )

    @staticmethod
    def _load_reports(
        conn: sqlite3.Connection, customer_ids: list[str]
    ) -> list[dict[str, Any]]:
        if not customer_ids:
            return []
        placeholders = ",".join("?" for _ in customer_ids)
        rows = conn.execute(
            "SELECT customer_id, month, outage_minutes, outage_count "
            f"FROM monthly_reports WHERE customer_id IN ({placeholders}) "
            "ORDER BY customer_id, month",
            customer_ids,
        )
        return [dict(row) for row in rows]


def _clip_to_bounds(
    intervals: list[engine.Interval], bounds: engine.Interval
) -> list[engine.Interval]:
    """Clip merged intervals to ``[bound_start, bound_end)``."""
    bound_start, bound_end = bounds
    clipped: list[engine.Interval] = []
    for start, end in engine.merge_intervals(intervals):
        s, e = max(start, bound_start), min(end, bound_end)
        if e > s:
            clipped.append((s, e))
    return clipped


def _same_evidence(previous: dict[str, Any], evidence) -> bool:
    """Compare a stored filing with a new one on interval content only."""
    stored_powered = sorted(
        (row["start_minute"], row["end_minute"])
        for row in previous["powered_intervals"]
    )
    stored_outages = sorted(
        (row["start_minute"], row["end_minute"])
        for row in previous["outage_intervals"]
    )
    new_powered = sorted(evidence.powered_tuples())
    new_outages = sorted(evidence.outage_tuples())
    return stored_powered == new_powered and stored_outages == new_outages


def _first_overlap(
    left: list[engine.Interval], right: list[engine.Interval]
) -> tuple[engine.Interval, engine.Interval] | None:
    """First pair of half-open intervals sharing at least one minute."""
    for a in left:
        for b in right:
            if a[0] < b[1] and b[0] < a[1]:
                return a, b
    return None


def _first_internal_overlap(
    kind: str, intervals: list[engine.Interval]
) -> tuple[str, tuple[engine.Interval, engine.Interval]] | None:
    """First overlapping pair inside one (sorted) interval list."""
    ordered = sorted(intervals)
    for first, second in zip(ordered, ordered[1:]):
        if second[0] < first[1]:
            return (kind, (first, second))
    return None

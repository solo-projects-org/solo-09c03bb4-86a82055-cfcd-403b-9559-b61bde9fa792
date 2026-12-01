"""FastAPI application: outage-order submission and monthly-report queries."""

from __future__ import annotations

import os
from contextlib import asynccontextmanager

from fastapi import FastAPI, Query, Request
from fastapi.responses import JSONResponse

from .db import Database, OrderRejected
from .models import (
    EvidenceIn,
    EvidenceSubmitResult,
    MonthlyReportRow,
    OrderIn,
    ReconciliationResult,
    SubmitResult,
)
from .seed import ROSTER

DB_PATH = os.environ.get("OUTAGE_DB_PATH", "/data/outage.db")


@asynccontextmanager
async def lifespan(app: FastAPI):
    db = Database(DB_PATH)
    db.seed_roster(ROSTER)
    app.state.db = db
    yield


app = FastAPI(
    title="Distribution Outage Monthly Reporting API",
    version="1.0.0",
    description=(
        "Outage-order intake with revision control and per-customer UTC "
        "monthly outage statistics. All times are integer UTC epoch minutes; "
        "intervals are [start, end)."
    ),
    lifespan=lifespan,
)


@app.exception_handler(OrderRejected)
async def order_rejected_handler(_request: Request, exc: OrderRejected) -> JSONResponse:
    return JSONResponse(
        status_code=exc.status_code,
        content={"error": {"code": exc.code, "message": exc.message}},
    )


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/roster")
def roster() -> dict[str, list[str]]:
    """The fixed customer -> feeders register."""
    return {cid: list(feeders) for cid, feeders in ROSTER.items()}


@app.post("/orders", response_model=SubmitResult, status_code=201)
def submit_order(order: OrderIn, request: Request) -> SubmitResult:
    """File (or re-file) an outage order; affected reports are recomputed."""
    result = request.app.state.db.submit_order(order)
    return SubmitResult(
        status=result["status"],
        order_no=order.order_no,
        feeder_id=order.feeder_id,
        revision=order.revision,
        action=order.action,
        recalculated_customers=result["affected_customers"],
        reports=[MonthlyReportRow(**row) for row in result["reports"]],
    )


@app.get("/reports", response_model=list[MonthlyReportRow])
def get_reports(
    request: Request,
    customer_id: str | None = Query(default=None, description="Filter by customer"),
    month: str | None = Query(
        default=None,
        pattern=r"^\d{4}-(0[1-9]|1[0-2])$",
        description="UTC month filter, YYYY-MM",
    ),
) -> list[MonthlyReportRow]:
    """Read committed monthly reports; never sees an in-flight recomputation."""
    rows = request.app.state.db.query_reports(customer_id=customer_id, month=month)
    return [MonthlyReportRow(**row) for row in rows]


@app.get("/orders")
def list_orders(request: Request) -> dict[str, list[dict]]:
    """Audit trail of every accepted order revision (revocations included)."""
    return {"orders": request.app.state.db.list_orders()}


@app.post("/evidence", response_model=EvidenceSubmitResult, status_code=201)
def submit_evidence(evidence: EvidenceIn, request: Request) -> EvidenceSubmitResult:
    """Replace the whole monthly verified supply/outage evidence for a customer.

    Validation or write failure rolls the whole filing back, so the previous
    submission stays in effect. An identical re-filing returns
    ``status=unchanged`` without storing a new version.
    """
    result = request.app.state.db.submit_evidence(evidence)
    return EvidenceSubmitResult(
        status=result["status"],
        customer_id=evidence.customer_id,
        month=evidence.month,
        evidence_version=result["evidence_version"],
        powered_intervals=evidence.powered_intervals,
        outage_intervals=evidence.outage_intervals,
    )


@app.get("/reconciliation", response_model=ReconciliationResult)
def get_reconciliation(
    request: Request,
    customer_id: str = Query(min_length=1, description="Customer to review"),
    month: str = Query(
        pattern=r"^\d{4}-(0[1-9]|1[0-2])$",
        description="UTC month to review, YYYY-MM",
    ),
) -> ReconciliationResult:
    """Review view for one customer/month from a single committed snapshot.

    The ticket side is derived from the *currently effective* outage orders
    (highest revision per order; revisions are never scanned historically),
    applying the roster wiring rule. Field evidence comes from the latest
    whole-month evidence filing.
    """
    row = request.app.state.db.get_reconciliation(customer_id=customer_id, month=month)
    return ReconciliationResult(**row)


@app.get("/evidence")
def get_evidence(
    request: Request,
    customer_id: str = Query(min_length=1),
    month: str = Query(pattern=r"^\d{4}-(0[1-9]|1[0-2])$"),
) -> dict:
    """The currently effective evidence filing for one customer/month."""
    row = request.app.state.db.get_evidence(customer_id=customer_id, month=month)
    if row is None:
        return JSONResponse(
            status_code=404,
            content={
                "error": {
                    "code": "no_evidence",
                    "message": f"no evidence filed for {customer_id} in {month}",
                }
            },
        )
    return row

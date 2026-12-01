"""Pydantic request/response models.

Time is carried as integer **UTC epoch minutes** (e.g.
``2026-11-30T23:40:00Z`` -> ``29934700``).  Intervals are closed at the start
and open at the end: ``[start_minute, end_minute)``.
"""

from __future__ import annotations

import json
from typing import Literal

from pydantic import BaseModel, Field, model_validator


class OrderIn(BaseModel):
    feeder_id: str = Field(min_length=1, description="Feeder the outage order applies to")
    order_no: str = Field(min_length=1, description="Stable outage ticket number")
    revision: int = Field(ge=1, description="Revision number, starts at 1 and only grows")
    action: Literal["active", "revoke"] = Field(
        description="'active' carries an interval; 'revoke' cancels the whole order"
    )
    start_minute: int | None = Field(default=None, ge=0)
    end_minute: int | None = Field(default=None, ge=1)

    @model_validator(mode="after")
    def _check_interval(self) -> "OrderIn":
        if self.action == "active":
            if self.start_minute is None or self.end_minute is None:
                raise ValueError("active order requires start_minute and end_minute")
            if self.end_minute <= self.start_minute:
                raise ValueError("end_minute must be greater than start_minute")
        else:
            if self.start_minute is not None or self.end_minute is not None:
                raise ValueError("revoke action must not carry an interval")
        return self

    def canonical_text(self) -> str:
        """Canonical serialization used as the order-text fingerprint."""
        return json.dumps(
            self.model_dump(exclude_none=True), sort_keys=True, separators=(",", ":")
        )


class MonthlyReportRow(BaseModel):
    customer_id: str
    month: str
    outage_minutes: int
    outage_count: int


class SubmitResult(BaseModel):
    status: Literal["accepted", "duplicate"]
    order_no: str
    feeder_id: str
    revision: int
    action: Literal["active", "revoke"]
    recalculated_customers: list[str]
    reports: list[MonthlyReportRow]

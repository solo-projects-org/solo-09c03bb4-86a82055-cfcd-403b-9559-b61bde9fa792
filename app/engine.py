"""Outage statistics engine.

All time is expressed as integer *UTC minute* boundaries (epoch minutes).
An outage interval ``[start, end)`` contains the start minute and excludes the
end minute, so its length in minutes is simply ``end - start``.

A customer is powered when *at least one* of its feeders is up.  It loses
power only while **every** one of its feeders has an accepted, non-revoked
outage interval covering that minute.
"""

from __future__ import annotations

from collections import defaultdict
from typing import Iterable, Sequence

Interval = tuple[int, int]  # (start minute inclusive, end minute exclusive)


def merge_intervals(intervals: Iterable[Interval]) -> list[Interval]:
    """Merge overlapping or *adjacent* intervals.

    Adjacent intervals (``[a, b)`` and ``[b, c)``) describe one unbroken
    outage and must therefore be merged — a continuous outage counts once.
    Empty input yields an empty list; zero/negative-length pieces are dropped.
    """
    items = sorted((s, e) for s, e in intervals if e > s)
    merged: list[Interval] = []
    for start, end in items:
        if merged and start <= merged[-1][1]:
            if end > merged[-1][1]:
                merged[-1] = (merged[-1][0], end)
        else:
            merged.append((start, end))
    return merged


def intersect_interval_lists(lists: Sequence[Iterable[Interval]]) -> list[Interval]:
    """Minutes covered by an interval on **every** list (AND across feeders).

    Each list is merged first, then swept with a heap-free multi-pointer walk.
    A single empty list means the customer never loses power.
    """
    if not lists:
        return []
    merged_lists = [merge_intervals(lst) for lst in lists]
    if any(not lst for lst in merged_lists):
        return []

    pointers = [0] * len(merged_lists)
    result: list[Interval] = []
    while all(pt < len(lst) for pt, lst in zip(pointers, merged_lists)):
        current = [lst[pt] for pt, lst in zip(pointers, merged_lists)]
        start = max(iv[0] for iv in current)
        end = min(iv[1] for iv in current)
        if end > start:
            result.append((start, end))
        # Advance every list whose interval ends earliest at `end`.
        for i, iv in enumerate(current):
            if iv[1] == end:
                pointers[i] += 1
    return merge_intervals(result)


def customer_outage_intervals(
    feeder_intervals: Sequence[Iterable[Interval]],
) -> list[Interval]:
    """Continuous outage windows of one customer, merged."""
    return merge_intervals(intersect_interval_lists(feeder_intervals))


def split_by_month(intervals: Iterable[Interval]) -> dict[str, list[Interval]]:
    """Split UTC-minute intervals at UTC month boundaries.

    Returns a mapping ``"YYYY-MM" -> clipped intervals``.  Month boundaries
    are computed from the minute number, never from wall-clock arithmetic.
    """
    out: dict[str, list[Interval]] = defaultdict(list)
    for start, end in merge_intervals(intervals):
        cursor = start
        while cursor < end:
            year, month, day, hour, minute = _utc_parts(cursor)
            # Epoch minute of the first minute of the next UTC month.
            if month == 12:
                next_year, next_month = year + 1, 1
            else:
                next_year, next_month = year, month + 1
            boundary = _epoch_minute(next_year, next_month, 1)
            piece_end = min(end, boundary)
            if piece_end > cursor:
                out[f"{year:04d}-{month:02d}"].append((cursor, piece_end))
            cursor = piece_end
    return dict(out)


def monthly_report(
    customer_id: str, feeder_intervals: Sequence[Iterable[Interval]]
) -> list[dict[str, object]]:
    """Build monthly report rows for one customer.

    * minutes are split per UTC month at month boundaries;
    * the outage **count** is attributed to the month in which each
      continuous outage window *starts* (a cross-month outage counts once).
    """
    windows = customer_outage_intervals(feeder_intervals)
    by_month = split_by_month(windows)

    counts: dict[str, int] = defaultdict(int)
    for start, _end in windows:
        year, month, *_ = _utc_parts(start)
        counts[f"{year:04d}-{month:02d}"] += 1

    rows: list[dict[str, object]] = []
    for month in sorted(by_month):
        minutes = sum(e - s for s, e in by_month[month])
        rows.append(
            {
                "customer_id": customer_id,
                "month": month,
                "outage_minutes": minutes,
                "outage_count": counts.get(month, 0),
            }
        )
    return rows


def month_bounds(month: str) -> Interval:
    """Return ``[first_minute, first_minute_of_next_month)`` for ``"YYYY-MM"``."""
    year_str, month_str = month.split("-")
    year, month_num = int(year_str), int(month_str)
    start = _epoch_minute(year, month_num, 1)
    if month_num == 12:
        end = _epoch_minute(year + 1, 1, 1)
    else:
        end = _epoch_minute(year, month_num + 1, 1)
    return start, end


def intervals_within(intervals: Iterable[Interval], bounds: Interval) -> bool:
    """True when every (positive-length) interval lies fully inside ``bounds``."""
    bound_start, bound_end = bounds
    return all(bound_start <= s < e <= bound_end for s, e in intervals)


def reconcile(
    ticket_outages: Iterable[Interval],
    measured_powered: Iterable[Interval],
    measured_outages: Iterable[Interval],
) -> dict[str, list[Interval]]:
    """Reconcile field-measured evidence against the ticket-derived status.

    ``ticket_outages`` are the minutes the *orders* say the customer is
    de-energized (already derived through the roster wiring: every feeder
    covered at once).  The two measured lists are the verified powered and
    outage intervals submitted by the review engineer.

    Result buckets:

    * ``ticket_outage_measured_supply`` — ticket says outage, the meter says
      powered; each row carries ``judged_outage_by = "ticket"``.
    * ``measured_outage_ticket_supply`` — the meter says outage, the current
      orders keep the customer powered; each row carries
      ``judged_outage_by = "measurement"``.
    * ``evidence_gaps`` — ticket outage minutes with no field evidence at all.

    The two disagreement buckets are disjoint; evidence gaps only cover
    ticket-outage minutes lying outside every measured interval.
    """
    ticket = merge_intervals(ticket_outages)
    powered = merge_intervals(measured_powered)
    outages = merge_intervals(measured_outages)
    measured_union = merge_intervals([*powered, *outages])

    # Conflict one: orders say outage but field evidence says powered.
    ticket_says_outage_meter_says_power = intersect_interval_lists([ticket, powered])
    # Conflict two: evidence says outage while the effective orders keep every
    # customer feeder energized. Restricted to minutes with evidence.
    meter_says_outage_ticket_says_power = intersect_interval_lists(
        [outages, _invert(ticket, measured_union)]
    )
    # Evidence gap: ticket-outage minutes for which no evidence was filed.
    gaps = _subtract(ticket, measured_union)

    return {
        "ticket_outage_measured_supply": ticket_says_outage_meter_says_power,
        "measured_outage_ticket_supply": meter_says_outage_ticket_says_power,
        "evidence_gaps": gaps,
    }


def _invert(intervals: Iterable[Interval], universe: Iterable[Interval]) -> list[Interval]:
    """Minutes of ``universe`` not covered by ``intervals`` (both merged first)."""
    covered = merge_intervals(intervals)
    result: list[Interval] = []
    for uni_start, uni_end in merge_intervals(universe):
        cursor = uni_start
        for start, end in covered:
            if end <= cursor:
                continue
            if start >= uni_end:
                break
            if start > cursor:
                result.append((cursor, min(start, uni_end)))
            cursor = max(cursor, end)
            if cursor >= uni_end:
                break
        if cursor < uni_end:
            result.append((cursor, uni_end))
    return merge_intervals(result)


def _subtract(base: Iterable[Interval], covered: Iterable[Interval]) -> list[Interval]:
    """Portions of merged ``base`` not covered by merged ``covered``."""
    return _invert(covered, base)


def _epoch_minute(year: int, month: int, day: int, hour: int = 0, minute: int = 0) -> int:
    """UTC epoch minute of a calendar date (days before 1970 supported)."""
    days = _days_from_civil(year, month, day)
    return days * 1440 + hour * 60 + minute


def _utc_parts(epoch_minute: int) -> tuple[int, int, int, int, int]:
    """Inverse of :func:`_epoch_minute` -> (year, month, day, hour, minute)."""
    day, minute_of_day = divmod(epoch_minute, 1440)
    hour, minute = divmod(minute_of_day, 60)
    year, month, dom = _civil_from_days(day)
    return year, month, dom, hour, minute


# Howard Hinnant's civil-from-days / days-from-civil algorithms (public domain),
# so month math never depends on the host tz database.
def _civil_from_days(z: int) -> tuple[int, int, int]:
    z += 719468
    era = (z if z >= 0 else z - 146096) // 146097
    doe = z - era * 146097
    yoe = (doe - doe // 1460 + doe // 36524 - doe // 146096) // 365
    y = yoe + era * 400
    doy = doe - (365 * yoe + yoe // 4 - yoe // 100)
    mp = (5 * doy + 2) // 153
    d = doy - (153 * mp + 2) // 5 + 1
    m = mp + (3 if mp < 10 else -9)
    y += 1 if m <= 2 else 0
    return y, m, d


def _days_from_civil(y: int, m: int, d: int) -> int:
    y2 = y - (1 if m <= 2 else 0)
    era = (y2 if y2 >= 0 else y2 - 399) // 400
    yoe = y2 - era * 400
    doy = (153 * (m + (-3 if m > 2 else 9)) + 2) // 5 + d - 1
    doe = yoe * 365 + yoe // 4 - yoe // 100 + doy
    return era * 146097 + doe - 719468

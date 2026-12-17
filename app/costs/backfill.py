"""Rebuild ledger rows from a provider's own billing records (ADR 0020, ADR 0021).

Every row this writes is `source="reconstructed"`: a claim about what the provider says
it charged, made afterwards, and never to be confused with a row written by the run that
made the call. Each is hung on a `job`, because a billing record says a call happened and
what it cost and nothing about which shot it was for.

Three properties, each with a test:

- **Idempotent.** A request already in the ledger, recorded or reconstructed, is skipped.
- **Dated when the call happened, not when it was rebuilt.** The monthly ceiling reads
  `created_at`; a September charge stamped today would be counted against this month.
- **The provider's total wins.** `units * unit_price` is checked against the billed total
  and the billed total is what is stored.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.costs.ledger import RECONSTRUCTED
from app.models import CostLedger, Job

_CENT_FRACTION = Decimal("0.000001")


@dataclass(frozen=True)
class BackfillResult:
    written: int
    skipped: int
    total_usd: Decimal
    #: Requests where units x unit price did not equal the billed total.
    disagreements: tuple[str, ...]


def _when(stamp: str) -> dt.datetime:
    # fal prints nanoseconds; Python reads microseconds.
    head, _, frac = stamp.rstrip("Z").partition(".")
    return dt.datetime.fromisoformat(f"{head}.{(frac or '0')[:6]}+00:00")


def backfill(
    session: Session,
    events: Iterable[Mapping[str, Any]],
    *,
    provider: str,
    failed: frozenset[str] = frozenset(),
) -> BackfillResult:
    """Write one job and one ledger row per billing event not already in the ledger.

    `failed` names the requests the provider's history shows ended in an error, so the
    job says so. Flushed, not committed: the caller owns the transaction.
    """
    known = set(
        session.scalars(
            select(CostLedger.provider_request_id).where(
                CostLedger.provider == provider, CostLedger.provider_request_id.is_not(None)
            )
        )
    )
    written = skipped = 0
    total = Decimal(0)
    disagreements: list[str] = []
    for event in events:
        request_id = str(event["request_id"])
        if request_id in known:
            skipped += 1
            continue
        known.add(request_id)
        when = _when(str(event["timestamp"]))
        units = Decimal(str(event["quantity"]))
        unit_price = Decimal(str(event["unit_price"]))
        billed = Decimal(str(event["cost_total"])).quantize(_CENT_FRACTION)
        if (units * unit_price).quantize(_CENT_FRACTION) != billed:
            disagreements.append(request_id)
        job = Job(
            provider=provider,
            provider_job_id=request_id,
            status="failed" if request_id in failed else "succeeded",
            submitted_at=when,
            completed_at=when,
            cost_usd=billed,
            error=f"reconstructed from billing: {event['endpoint_id']} "
            f"({event['quantity']} {event.get('unit')})",
        )
        session.add(job)
        session.flush()
        session.add(
            CostLedger(
                ref_table="job",
                ref_id=job.id,
                provider=provider,
                units=units,
                unit_price=unit_price,
                total_usd=billed,
                price_verified_on=None,
                provider_request_id=request_id,
                source=RECONSTRUCTED,
                created_at=when,
            )
        )
        written += 1
        total += billed
    session.flush()
    return BackfillResult(written, skipped, total, tuple(disagreements))


@dataclass(frozen=True)
class Correction:
    request_id: str
    recorded_usd: Decimal
    billed_usd: Decimal


def reconcile(
    session: Session, events: Iterable[Mapping[str, Any]], *, provider: str
) -> tuple[Correction, ...]:
    """Bring recorded rows into line with what the provider billed.

    A recorded row holds the price the run expected to pay. Where the provider's billing
    event for the same request says otherwise, the provider is right: the row's units and
    total are set to the billed figures and the difference is returned, so the caller can
    print it and fix whatever made the estimate wrong. Flushed, not committed.
    """
    billed = {str(e["request_id"]): e for e in events}
    rows = session.scalars(
        select(CostLedger).where(
            CostLedger.provider == provider,
            CostLedger.provider_request_id.in_(billed.keys()),
        )
    ).all()
    corrections: list[Correction] = []
    for row in rows:
        event = billed[str(row.provider_request_id)]
        total = Decimal(str(event["cost_total"])).quantize(_CENT_FRACTION)
        if row.total_usd == total:
            continue
        corrections.append(Correction(str(row.provider_request_id), row.total_usd, total))
        row.total_usd = total
        # Units become the clip's own units at the price already on the row, so
        # units x unit_price still equals the total where the price allows it.
        if row.unit_price:
            row.units = (total / row.unit_price).quantize(_CENT_FRACTION)
    session.flush()
    return tuple(corrections)

"""Rebuilding the ledger from the provider's billing records."""

from __future__ import annotations

import datetime as dt
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.costs.backfill import backfill
from app.costs.ledger import spend_this_month
from app.models import CostLedger, Job

EVENTS = [
    {
        "request_id": "req-a",
        "endpoint_id": "some/video",
        "timestamp": "2026-09-24T05:11:53.090123456Z",
        "quantity": 6,
        "unit": "seconds",
        "unit_price": 0.1,
        "cost_total": 0.6,
    },
    {
        "request_id": "req-b",
        "endpoint_id": "some/trainer",
        "timestamp": "2026-09-28T10:00:00Z",
        "quantity": 1000,
        "unit": "steps",
        "unit_price": 0.0024,
        "cost_total": 0.024,
    },
]


def test_each_event_becomes_one_reconstructed_row_dated_when_it_happened(
    session: Session,
) -> None:
    result = backfill(session, EVENTS, provider="fal", failed=frozenset({"req-b"}))
    assert (result.written, result.skipped, result.total_usd) == (2, 0, Decimal("0.624"))
    rows = session.scalars(select(CostLedger).order_by(CostLedger.created_at)).all()
    assert {r.source for r in rows} == {"reconstructed"}
    assert rows[0].created_at.date() == dt.date(2026, 9, 24)
    jobs = {j.provider_job_id: j for j in session.scalars(select(Job))}
    assert jobs["req-a"].status == "succeeded"
    assert jobs["req-b"].status == "failed"


def test_an_old_charge_is_not_counted_against_this_month(session: Session) -> None:
    backfill(session, EVENTS, provider="fal")
    december = dt.datetime(2026, 12, 17, tzinfo=dt.UTC)
    assert spend_this_month(session, december) == Decimal(0)
    september = dt.datetime(2026, 9, 30, tzinfo=dt.UTC)
    assert spend_this_month(session, september) == Decimal("0.624")


def test_running_it_twice_writes_nothing_the_second_time(session: Session) -> None:
    backfill(session, EVENTS, provider="fal")
    again = backfill(session, EVENTS, provider="fal")
    assert (again.written, again.skipped) == (0, 2)
    assert len(session.scalars(select(CostLedger)).all()) == 2


def test_the_billed_total_is_stored_and_a_mismatch_is_reported(session: Session) -> None:
    result = backfill(session, EVENTS, provider="fal")
    assert result.disagreements == ("req-b",)
    row = session.scalars(select(CostLedger).where(CostLedger.provider_request_id == "req-b")).one()
    assert row.total_usd == Decimal("0.024")


def test_reconcile_corrects_a_recorded_row_to_what_was_billed(session: Session) -> None:
    from app.costs.backfill import reconcile
    from app.costs.ledger import record_call
    from app.models import Job

    job = Job(provider="fal", provider_job_id="req-sync", status="succeeded", cost_usd=0)
    session.add(job)
    session.flush()
    record_call(
        session,
        ref_table="job",
        ref_id=job.id,
        provider="fal",
        units=Decimal(5),
        unit_price=Decimal("0.10"),
        price_verified_on=None,
        provider_request_id="req-sync",
    )
    event = {"request_id": "req-sync", "cost_total": 0.6}
    corrections = reconcile(session, [event], provider="fal")
    assert [(c.recorded_usd, c.billed_usd) for c in corrections] == [
        (Decimal("0.500000"), Decimal("0.600000"))
    ]
    row = session.scalars(
        select(CostLedger).where(CostLedger.provider_request_id == "req-sync")
    ).one()
    assert (row.total_usd, row.units) == (Decimal("0.600000"), Decimal("6.000000"))
    assert reconcile(session, [event], provider="fal") == ()

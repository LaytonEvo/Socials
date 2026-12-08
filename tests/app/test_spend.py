"""The spend gateway — a paid call cannot happen without the guard and the ledger.

Each test here is a way the script-by-script version lost money or lost track of it,
written as the gateway refusing to do the same. The tests that matter most are the ones
about ORDER: what is in the ledger when something after the provider call fails.
"""

from __future__ import annotations

import datetime as dt
import uuid
from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import BudgetConfig, load_all
from app.config.schema import BudgetSettings
from app.costs.errors import BudgetExceeded, BudgetNotSet
from app.costs.guard import BudgetGuard
from app.costs.ledger import spend_this_month
from app.models import CostLedger, Generation, Job, Keyframe
from app.pipeline.recording import ShotSpec, open_run
from app.pipeline.spend import PaidCalls, Produced, Receipt, RunBudgetExceeded, SpendError
from app.providers.types import ProviderError, ProviderRefused
from app.storage.errors import StorageError
from app.storage.keys import key_for
from app.storage.memory import MemoryStorage

from .conftest import requires_db

pytestmark = requires_db

REAL = load_all()
#: Inside every price's 90-day window, so these tests do not start failing on a date.
TODAY = dt.date(2026, 10, 20)
PERSONA = uuid.UUID("00000000-0000-4000-8000-000000000001")

KEYFRAME = ("image", "keyframe")
VIDEO = ("video", "golf_1080")
VOICE = ("voice", "primary")

SHOTS = [ShotSpec(name="setup", description="talks to camera", duration_s=5.0, face_expected=True)]


def _guard(**budget: object) -> BudgetGuard:
    settings = BudgetSettings(**{"mode": "enforce", "monthly_usd": 100, **budget})  # type: ignore[arg-type]
    return BudgetGuard(BudgetConfig(budget=settings), REAL.providers)


def _paid(
    session: Session,
    *,
    budget: str | None = "5",
    storage: MemoryStorage | None = None,
    guard: BudgetGuard | None = None,
) -> tuple[PaidCalls, MemoryStorage]:
    recorder = open_run(
        session, persona_name="Spend Test", brief="spend", video_format="reaction", shots=SHOTS
    )
    storage = storage or MemoryStorage()
    paid = PaidCalls(
        session=session,
        guard=guard or _guard(),
        storage=storage,
        recorder=recorder,
        run_budget_usd=Decimal(budget) if budget is not None else None,
        today=TODAY,
    )
    return paid, storage


def _key(kind: str, name: str) -> str:
    return key_for(PERSONA, kind, name)


class Provider:
    """Counts how many times it was actually called."""

    def __init__(self, request_id: str = "req-1", fail: Exception | None = None) -> None:
        self.calls = 0
        self.request_id = request_id
        self.fail = fail

    def __call__(self) -> Produced:
        self.calls += 1
        if self.fail is not None:
            raise self.fail
        return Produced(data=b"bytes", content_type="image/png", request_id=self.request_id)


def _ledger_rows(session: Session) -> list[CostLedger]:
    return list(session.execute(select(CostLedger).order_by(CostLedger.created_at)).scalars())


def _take(
    paid: PaidCalls, provider: Provider, name: str = "take-0.mp4"
) -> tuple[Generation, Receipt]:
    return paid.take(
        "setup",
        slot=VIDEO,
        keyframe=None,
        prompt="she lines it up",
        params={},
        duration_s=5.0,
        units=Decimal(5),
        storage_key=_key("take", name),
        call=provider,
    )


# ------------------------------------------------------------ the happy path --
def test_a_paid_call_is_checked_recorded_and_stored(session: Session, tmp_path: Path) -> None:
    paid, storage = _paid(session)
    provider = Provider(request_id="fal-abc")
    local = tmp_path / "kf.png"
    row, receipt = paid.keyframe(
        "setup",
        slot=KEYFRAME,
        prompt="bunker",
        storage_key=_key("keyframe", "kf-1.png"),
        call=provider,
        local=local,
    )
    assert provider.calls == 1
    assert storage.get(receipt.storage_key) == b"bytes"
    assert local.read_bytes() == b"bytes"
    (ledger,) = _ledger_rows(session)
    assert (ledger.ref_table, ledger.ref_id) == ("keyframe", row.id)
    assert ledger.total_usd == receipt.total_usd == Decimal("0.08")
    assert ledger.provider_request_id == "fal-abc"
    assert ledger.source == "recorded"
    assert paid.spent_this_run == Decimal("0.08")


def test_a_receipt_cannot_be_made_by_hand() -> None:
    """Holding one is the evidence the guard ran; a public constructor proves nothing."""
    with pytest.raises(SpendError, match="cannot be constructed directly"):
        Receipt(
            kind="take",
            row_id=uuid.uuid4(),
            storage_key="k",
            total_usd=Decimal(1),
            request_id=None,
        )


# ------------------------------------------------- refusals that cost nothing --
def test_a_run_with_no_budget_cannot_be_opened(session: Session) -> None:
    with pytest.raises(BudgetNotSet):
        _paid(session, budget=None)


def test_the_run_budget_is_enforced_on_every_call_not_on_an_estimate(session: Session) -> None:
    """`--budget` used to bound the estimate printed at the top of a run and nothing else.

    Retries and redraws are not in an estimate. $1.00 covers two 5-second takes at
    $0.40 and not a third.
    """
    paid, _ = _paid(session, budget="1.00")
    provider = Provider()
    _take(paid, provider, "a.mp4")
    provider.request_id = "req-2"
    _take(paid, provider, "b.mp4")
    provider.request_id = "req-3"
    with pytest.raises(RunBudgetExceeded, match="Refused before the call was made"):
        _take(paid, provider, "c.mp4")
    assert provider.calls == 2
    assert len(_ledger_rows(session)) == 2


def test_the_monthly_ceiling_refuses_before_the_provider_is_called(session: Session) -> None:
    paid, _ = _paid(session, budget="5", guard=_guard(monthly_usd=Decimal("0.50")))
    provider = Provider()
    _take(paid, provider, "a.mp4")
    provider.request_id = "req-2"
    with pytest.raises(BudgetExceeded):
        _take(paid, provider, "b.mp4")
    assert provider.calls == 1


def test_a_used_storage_key_refuses_before_the_provider_is_called(session: Session) -> None:
    """Otherwise the choice after billing is to overwrite a paid artefact or drop this one."""
    paid, storage = _paid(session)
    storage.put(_key("take", "a.mp4"), b"earlier", content_type="video/mp4")
    provider = Provider()
    with pytest.raises(SpendError, match="already in use"):
        _take(paid, provider, "a.mp4")
    assert provider.calls == 0
    assert _ledger_rows(session) == []
    assert storage.get(_key("take", "a.mp4")) == b"earlier"


# ------------------------------------------------------ failures after billing --
def test_a_free_refusal_writes_nothing(session: Session) -> None:
    paid, _ = _paid(session)
    with pytest.raises(ProviderRefused):
        _take(paid, Provider(fail=ProviderRefused("422 at submission")))
    assert _ledger_rows(session) == []
    assert paid.spent_this_run == 0


def test_a_failure_after_submission_is_in_the_ledger(session: Session) -> None:
    """Amendment A2: a call that produced nothing still cost what it cost."""
    paid, _ = _paid(session)
    with pytest.raises(ProviderError):
        _take(paid, Provider(fail=ProviderError("timed out", billed=True, request_id="fal-x")))
    (ledger,) = _ledger_rows(session)
    assert ledger.ref_table == "job"
    assert ledger.total_usd == Decimal("0.40")
    assert ledger.provider_request_id == "fal-x"
    job = session.get(Job, ledger.ref_id)
    assert job is not None and job.status == "failed" and "timed out" in (job.error or "")
    # And the run budget has been charged for it, so a retry loop cannot run forever.
    assert paid.spent_this_run == Decimal("0.40")


def test_an_unexplained_failure_is_treated_as_billed(session: Session) -> None:
    """A dropped connection while polling leaves a job generating on the other side."""
    paid, _ = _paid(session)
    with pytest.raises(ConnectionError):
        _take(paid, Provider(fail=ConnectionError("reset by peer")))
    (ledger,) = _ledger_rows(session)
    assert ledger.ref_table == "job" and ledger.total_usd == Decimal("0.40")


class BrokenStorage(MemoryStorage):
    def put(self, key: str, data: bytes, *, content_type: str, overwrite: bool = False) -> str:
        raise StorageError("bucket unreachable")


def test_a_failed_upload_does_not_lose_the_charge(session: Session, tmp_path: Path) -> None:
    """The upload used to come first, so a storage error after billing recorded nothing.

    This is the order test. After the failure the charge is in the ledger, the monthly
    total sees it, and the bytes are on disk.
    """
    paid, _ = _paid(session, storage=BrokenStorage())
    local = tmp_path / "take.mp4"
    with pytest.raises(StorageError, match="IS in the ledger"):
        paid.take(
            "setup",
            slot=VIDEO,
            keyframe=None,
            prompt="p",
            params={},
            duration_s=5.0,
            units=Decimal(5),
            storage_key=_key("take", "a.mp4"),
            call=Provider(),
            local=local,
        )
    assert spend_this_month(session) == Decimal("0.40")
    assert local.read_bytes() == b"bytes"


def test_one_provider_request_cannot_be_recorded_twice(session: Session) -> None:
    """The unique index is what makes a backfill or a reconciliation safe to re-run."""
    from sqlalchemy.exc import IntegrityError

    from app.costs.ledger import record_call

    paid, _ = _paid(session)
    row, receipt = _take(paid, Provider(request_id="same"), "a.mp4")
    with pytest.raises(IntegrityError), session.begin_nested():
        record_call(
            session,
            ref_table="generation",
            ref_id=row.id,
            provider=row.provider,
            units=Decimal(5),
            unit_price=Decimal("0.08"),
            price_verified_on=None,
            provider_request_id=receipt.request_id,
        )
    assert len(_ledger_rows(session)) == 1


def test_voice_is_billed_on_the_text_it_was_given(session: Session) -> None:
    paid, _ = _paid(session)
    row, receipt = paid.voice(
        "setup",
        slot=VOICE,
        text="x" * 200,
        voice_id="v",
        storage_key=_key("voice", "line.mp3"),
        call=Provider(),
    )
    assert receipt.total_usd == Decimal("0.01")
    assert row.cost_usd == Decimal("0.01")


def test_a_keyframe_is_scored_after_it_is_recorded(session: Session) -> None:
    """Billed first, scored second: a crash in the screen must not lose the charge."""
    recorder = open_run(
        session, persona_name="Spend Test", brief="score", video_format="reaction", shots=SHOTS
    )
    paid = PaidCalls(
        session=session,
        guard=_guard(),
        storage=MemoryStorage(),
        recorder=recorder,
        run_budget_usd=Decimal(1),
        today=TODAY,
    )
    row, _ = paid.keyframe(
        "setup", slot=KEYFRAME, prompt="p", storage_key=_key("keyframe", "k.png"), call=Provider()
    )
    assert row.identity_score is None
    assert len(_ledger_rows(session)) == 1
    recorder.score_keyframe(row, identity_score=0.97, embedding_model="dlib")
    reread = session.get(Keyframe, row.id)
    assert reread is not None and reread.identity_score == pytest.approx(0.97)
    assert len(_ledger_rows(session)) == 1

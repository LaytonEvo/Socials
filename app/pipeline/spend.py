"""The spend gateway: the one way a run makes a paid call.

CLAUDE.md, non-negotiable: *"Every paid API call goes through the cost guard and writes a
`cost_ledger` row in the same transaction."* Until 2026-12-08 that rule was kept by each
script remembering to do four things in the right order around every provider call: ask
the guard, call the provider, upload the result, write the ledger row. ADR 0020 found the
ledger half had never been called at all, and closed with: *"The orchestrator should make
it impossible to call a provider without both halves."* This module is that.

A caller hands `PaidCalls` a function that makes **one** provider request and gets back a
`Receipt`. Everything around the request is done here, in an order chosen so that no
failure can lose a charge:

1. **Refuse for free.** The price must be current, the run budget must cover the call,
   the monthly and per-piece ceilings must allow it, and the storage key must be unused.
   All of that is checked before any money moves.
2. **Make the call.** Once.
3. **Keep the bytes locally**, if the caller gave a path, before anything else can fail.
4. **Write the ledger row and commit it.** This happens before the upload, not after: a
   charge that has been incurred is recorded even if the bucket is unreachable.
5. **Upload.** If this fails it fails loudly, with the charge already recorded and the
   bytes already on disk.

A call that fails after the provider accepted it is recorded too, as a `job`, at the full
estimate (amendment A2). Only a refusal the provider made before doing any work is free.

Three holes this closes that the script-by-script version had, all found by reading
`scripts/make_bunker.py` against it:

- **The run budget was checked once, against an estimate.** `--budget` bounded the
  estimate printed at the top of the run and nothing after it. Retries and redraws are
  not in an estimate. Here every call is counted against the run budget as it is made.
- **One check and one ledger row could cover three billed calls.** The keyframe edit
  helper redrew up to three times on a seam inside a single call, and the lip sync helper
  resubmitted on a fetch failure. `app.providers.fal.run_once` submits once; a redraw is
  a second trip through this gateway.
- **A failed upload lost the charge.** The upload came before the ledger write, so a
  storage error after billing left nothing in the ledger. The order is now reversed.

`Receipt` cannot be constructed outside this module, for the reason `FinalRender` cannot
be constructed outside `apply_disclosure`: holding one is the evidence that the guard ran
and the ledger row exists.
"""

from __future__ import annotations

import datetime as dt
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any, Final

from sqlalchemy.orm import Session

from app.config import ProviderSlot
from app.costs.errors import CostError
from app.costs.guard import BudgetGuard, Reservation
from app.costs.ledger import record_failed_call
from app.models import Generation, Job, Keyframe, VoiceLine
from app.pipeline.recording import RunRecorder
from app.providers.types import ProviderError
from app.storage.backend import StorageBackend
from app.storage.errors import StorageError

_SEAL: Final = object()


class RunBudgetExceeded(CostError):
    """A call would take this run past the budget it was started with."""


class SpendError(RuntimeError):
    """The gateway was used in a way that cannot be made safe."""


@dataclass(frozen=True)
class Produced:
    """What one provider request returned."""

    data: bytes
    content_type: str
    #: The provider's id for the request. The join key against the provider's own
    #: records, so every adapter that has one must pass it.
    request_id: str | None


@dataclass(frozen=True)
class Receipt:
    """Proof that one paid call was authorised, recorded and stored."""

    kind: str
    row_id: uuid.UUID
    storage_key: str
    total_usd: Decimal
    request_id: str | None
    _key: Any = None

    def __post_init__(self) -> None:
        if self._key is not _SEAL:
            raise SpendError(
                "Receipt cannot be constructed directly. It is issued by PaidCalls, and "
                "holding one is the evidence that the budget guard ran and the ledger "
                "row exists. A constructor anyone can call proves neither."
            )


@dataclass(frozen=True)
class _Authorised:
    slot: ProviderSlot
    unit_price: Decimal
    units: Decimal
    estimated: Decimal
    reservation: Reservation


Call = Callable[[], Produced]


class PaidCalls:
    """Every paid call of one run. Built once, after `open_run`."""

    def __init__(
        self,
        *,
        session: Session,
        guard: BudgetGuard,
        storage: StorageBackend,
        recorder: RunRecorder,
        run_budget_usd: Decimal | None,
        on_warning: Callable[[str], None] | None = None,
        today: dt.date | None = None,
    ) -> None:
        self._session = session
        self._guard = guard
        self._storage = storage
        self._recorder = recorder
        # Refuses a run with no budget (amendment A7) before the first call, not at it.
        self._run_budget = guard.require_run_budget(run_budget_usd)
        self._spent = Decimal(0)
        self._warn = on_warning or (lambda _message: None)
        #: The date prices are judged stale against. Only tests pass one.
        self._today = today

    # ------------------------------------------------------------- reading --
    @property
    def spent_this_run(self) -> Decimal:
        """What this run has been charged so far, by this gateway's own count."""
        return self._spent

    @property
    def remaining(self) -> Decimal:
        return self._run_budget - self._spent

    # ------------------------------------------------------- before the call --
    def _authorise(
        self, group: str, slot: str, units: Decimal, storage_key: str, what: str
    ) -> _Authorised:
        chosen, unit_price, _unit = self._guard.price(group, slot, today=self._today)
        estimated = (units * unit_price).quantize(Decimal("0.000001"))
        if self._spent + estimated > self._run_budget:
            raise RunBudgetExceeded(
                f"{what} would cost ${estimated} and this run has ${self.remaining} left "
                f"of its ${self._run_budget} budget (${self._spent} spent). Refused "
                f"before the call was made."
            )
        reservation = self._guard.check(
            self._session,
            estimated_usd=estimated,
            content_piece_id=self._recorder.piece.id,
        )
        if reservation.warning:
            self._warn(f"{reservation.warning} ({what})")
        if reservation.would_have_refused:
            self._warn(f"OBSERVED BREACH: {reservation.would_have_refused} ({what})")
        # Checked now because finding out after the call would mean choosing between
        # overwriting an artefact an earlier call paid for and discarding this one.
        if self._storage.exists(storage_key):
            raise SpendError(
                f"storage key {storage_key!r} is already in use, so {what} has nowhere "
                f"to put its result without overwriting something already paid for. "
                f"Refused before the call was made. Give each paid call its own key."
            )
        return _Authorised(chosen, unit_price, units, estimated, reservation)

    # ------------------------------------------------------------- the call --
    def _run(self, call: Call, auth: _Authorised, what: str, local: Path | None) -> Produced:
        try:
            produced = call()
        except ProviderError as exc:
            if exc.billed:
                self._record_failure(auth, what, str(exc), exc.request_id)
            raise
        except Exception as exc:
            # Not a provider's own refusal, so nothing says the request did not run: a
            # dropped connection during polling leaves a job generating on the other
            # side. Recorded as billed, which is the direction the ledger can afford to
            # be wrong in, and corrected by reconciliation against the provider.
            self._record_failure(auth, what, f"{type(exc).__name__}: {exc}", None)
            raise
        self._spent += auth.estimated
        if local is not None:
            local.parent.mkdir(parents=True, exist_ok=True)
            local.write_bytes(produced.data)
        return produced

    def _record_failure(
        self, auth: _Authorised, what: str, error: str, request_id: str | None
    ) -> None:
        self._spent += auth.estimated
        job = Job(
            provider=str(auth.slot.backend),
            provider_job_id=request_id,
            status="submitted",
            error=f"{what}: {error}"[:2000],
        )
        self._session.add(job)
        self._session.flush()
        record_failed_call(
            self._session,
            job,
            status="failed",
            units=auth.units,
            unit_price=auth.unit_price,
            price_verified_on=auth.slot.verified_on,
        )
        self._session.commit()

    def _store(self, key: str, produced: Produced, what: str) -> None:
        try:
            self._storage.put(key, produced.data, content_type=produced.content_type)
        except StorageError as exc:
            raise StorageError(
                f"{what} was billed and IS in the ledger, but its result could not be "
                f"uploaded to {key!r}: {exc}. The bytes are on local disk if the caller "
                f"passed a path. Upload them before this container goes away."
            ) from exc

    def _receipt(
        self, kind: str, row_id: uuid.UUID, key: str, auth: _Authorised, p: Produced
    ) -> Receipt:
        return Receipt(
            kind=kind,
            row_id=row_id,
            storage_key=key,
            total_usd=auth.estimated,
            request_id=p.request_id,
            _key=_SEAL,
        )

    # ----------------------------------------------------------- the kinds --
    def keyframe(
        self,
        shot: str,
        *,
        slot: tuple[str, str],
        prompt: str,
        storage_key: str,
        call: Call,
        local: Path | None = None,
        units: Decimal = Decimal(1),
    ) -> tuple[Keyframe, Receipt]:
        """One still. Scored afterwards with `RunRecorder.score_keyframe`."""
        what = f"{shot} keyframe"
        auth = self._authorise(slot[0], slot[1], units, storage_key, what)
        produced = self._run(call, auth, what, local)
        row = self._recorder.keyframe(
            shot,
            provider=str(auth.slot.backend),
            model=str(auth.slot.model),
            prompt=prompt,
            storage_key=storage_key,
            identity_score=None,
            units=auth.units,
            unit_price=auth.unit_price,
            price_verified_on=auth.slot.verified_on,
            request_id=produced.request_id,
        )
        self._store(storage_key, produced, what)
        return row, self._receipt("keyframe", row.id, storage_key, auth, produced)

    def take(
        self,
        shot: str,
        *,
        slot: tuple[str, str],
        keyframe: Keyframe | None,
        prompt: str,
        params: dict[str, object],
        duration_s: float,
        units: Decimal,
        storage_key: str,
        call: Call,
        local: Path | None = None,
    ) -> tuple[Generation, Receipt]:
        """One video, or one clip derived from one (a lip sync is recorded as a take).

        Recorded at status "generating" with no scores: the cost is known when the
        provider returns and the quality is not. `RunRecorder.rescore` fills in the rest.
        """
        what = f"{shot} {params.get('kind', 'take')}"
        auth = self._authorise(slot[0], slot[1], units, storage_key, what)
        produced = self._run(call, auth, what, local)
        row = self._recorder.take(
            shot,
            keyframe=keyframe,
            provider=str(auth.slot.backend),
            model=str(auth.slot.model),
            prompt=prompt,
            params=params,
            duration_s=duration_s,
            units=auth.units,
            unit_price=auth.unit_price,
            price_verified_on=auth.slot.verified_on,
            storage_key=storage_key,
            request_id=produced.request_id,
        )
        self._store(storage_key, produced, what)
        return row, self._receipt("take", row.id, storage_key, auth, produced)

    def voice(
        self,
        shot: str,
        *,
        slot: tuple[str, str],
        text: str,
        voice_id: str,
        storage_key: str,
        call: Call,
        local: Path | None = None,
    ) -> tuple[VoiceLine, Receipt]:
        """One spoken line, billed per thousand characters of `text`."""
        what = f"{shot} voice"
        units = Decimal(len(text)) / Decimal(1000)
        auth = self._authorise(slot[0], slot[1], units, storage_key, what)
        produced = self._run(call, auth, what, local)
        row = self._recorder.voice(
            shot,
            text=text,
            voice_id=voice_id,
            provider=str(auth.slot.backend),
            storage_key=storage_key,
            units=auth.units,
            unit_price=auth.unit_price,
            price_verified_on=auth.slot.verified_on,
            request_id=produced.request_id,
        )
        self._store(storage_key, produced, what)
        return row, self._receipt("voice", row.id, storage_key, auth, produced)

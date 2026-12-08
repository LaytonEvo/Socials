# ADR 0021 — One way to spend, and a gate that knows what it was measured on

**Date** 2026-12-08
**Status** accepted
**Amends** ADR 0012 (identity gate) and ADR 0020 (ledger). Implements the sentence ADR 0020
closed on: *"The orchestrator should make it impossible to call a provider without both
halves."*

## What was found

Reading `scripts/make_bunker.py` against the rules it was meant to keep, and the fal
request history (796 requests, 2026-09-24 to 2026-10-15) against the ledger:

1. **`--budget` bounded the estimate, not the run.** It was compared once with the figure
   printed at the top. Retries and redraws are not in an estimate.
2. **One guard check and one ledger row could cover several billed requests.** The
   keyframe edit helper redrew up to three times on a seam inside one call; the lip sync
   helper resubmitted on a fetch failure.
3. **A failed upload lost the charge.** The upload came before the ledger write.
4. **The ledger could not be joined to the provider's records.** No request id was kept.
5. **The acceptance gate could score the wrong clip.** Frames went to a fixed
   `/tmp/acceptance_<shot name>`; a shorter clip left frames from the previous one of the
   same name in place and they were scored as its own.
6. **The video identity threshold was applied to footage it was never measured on.**
   0.951 was calibrated on 768px talking-head clips sampled at 2 fps. The bunker run
   scored 1080p full-body takes against it and reported the result as a verdict.

Items 5 and 6 are the defect ADR 0020 named: a check reading something other than the
thing it claims to check.

## Decision

**Spending.** `app/pipeline/spend.py` `PaidCalls` is the one way a run makes a paid call.
The caller supplies a function that makes exactly one provider request
(`app.providers.fal.run_once`). The gateway refuses for free (stale price, run budget,
monthly and per-piece ceilings, storage key already used), makes the call once, keeps the
bytes locally, commits the ledger row, then uploads. A failure after the provider accepted
the request is recorded at the full estimate; only a provider's own pre-work refusal is
free. A redraw or retry is a second trip through the gateway. `Receipt` is sealed, as
`FinalRender` is.

**Ledger.** `cost_ledger` gains `provider_request_id` (unique per provider) and `source`
(`recorded` | `reconstructed`). Rows backfilled from the provider's billing history are
marked `reconstructed` and can never be mistaken for rows written at call time.

**Gate.** Frames are extracted into a fresh temporary directory per shot. The video
threshold travels with the population it was calibrated on (`threshold_video_population`
in `config/persona.yaml`: framing, short side, sample rate, model); config refuses a
threshold without one. A face shot whose declared framing differs, whose framing is
undeclared, or whose short side is more than 5% from the calibrated size gets a BLOCKING
finding, "unmeasured", instead of a score. ADR 0012's "unverifiable is not acceptable"
now covers the threshold itself.

**Pre-flight.** `make_bunker.py` checks the planned shots against the calibration before
spending and refuses to buy shots the gate cannot judge. `--dry-run` prints them.

## Consequences

- The bunker piece as written (1080P, one full-body shot) will not run until either the
  threshold is calibrated for that footage or the piece renders inside the calibrated
  population. That is the intended effect: the 2026-10-15 run spent $2.80 to learn this.
- Nine legacy scripts still call the provider queue directly. `tests/app/test_spend_fence.py`
  lists them; the list may only shrink, and no new file may join it.
- A wider calibration (1080p, full-body) is a paid experiment and an owner decision.

## Evidence

Each fix has a test that fails on the old behaviour: `tests/app/test_spend.py`,
`tests/app/test_fal_run_once.py`, and in `tests/app/test_pipeline_acceptance.py` the
real-ffmpeg test `test_the_gate_scores_only_the_clip_it_was_given` and the population
tests.

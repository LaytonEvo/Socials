# ADR 0023 — Prices re-verified, 2026-12-17

**Date** 2026-12-17
**Status** accepted

## What was checked

The four slots the single-shot piece uses, plus `video.golf_1080`, against two sources:
fal's Platform API `GET /v1/models/pricing` today, and what fal actually billed
(`docs/reports/data/fal-billing-events-2026-12-17.jsonl`).

| Slot | Endpoint | fal today | Config | Result |
|---|---|---|---|---|
| `image.keyframe` | `fal-ai/nano-banana-2/edit` | $0.08 / image | 0.08 | unchanged |
| `video.golf` (768P) | `minimax/h3-max-turbo/image-to-video` | $0.025 / billing unit | 0.04 / s | unchanged |
| `video.golf_1080` | same | $0.025 / billing unit | 0.08 / s | unchanged |
| `lipsync.primary` | `fal-ai/heygen/v3/lipsync/precision` | $0.10 / s | 0.10 | unchanged |
| `voice.primary` | `fal-ai/elevenlabs/tts/turbo-v2.5` | $0.05 / 1000 chars | 0.05 | unchanged |

## The video price is not per second of video

fal's "seconds" for this model are billing units, not clip seconds. The billing records
show a 5 s clip at 768P billed as 8 units and at 1080P as 16: a multiplier of 1.6 and 3.2.
So the per-clip-second price is 1.6 x $0.025 = $0.04 at 768P and 3.2 x $0.025 = $0.08 at
1080P, which is what the config holds and why `price_basis` binds each to a resolution.

The unit price itself has moved twice: $0.0125 (September, a launch discount), $0.015
(2026-10-15), $0.025 (today). The October runs were therefore billed below the config's
price; a run today is billed at it.

## Not re-verified

`video.face`, `video.recast`, `video.avatar`, `image.detail_pass`, `image.lora_inference`,
`lipsync.alternative`, `sfx.primary`. Their dates are left as they were, so the cost guard
will refuse them once they pass 90 days. That is the intended behaviour: verify a slot
when a run needs it.

## Addendum, same day: `video.recast` changed

Read from `fal.ai/models/minimax/h3-max/recast/llms.txt`. In October the model billed
$0.30/s at 768p and $0.45/s at 1080p. It now bills **$0.085/s (768p) or $0.17/s (1080p) of
output, 5 s minimum, plus $0.022 per 1,000 input video tokens after the first 4,096**, at
about 6,750 tokens per second of input. fal's example: a 10 s clip is about $3.10 at
1080p, where it was $4.50.

The config holds one per-second figure, so it now holds the 1080P upper bound,
0.17 + 6.75 x 0.022 = **$0.3185/s**, which ignores the free allowance and so overstates
slightly. The first real run is to be reconciled against fal's billing event; if the
two-part price turns out to matter, the slot needs a second price field, not a guess.

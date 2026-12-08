# Persona Studio

Production system for a recurring, **openly-AI** golf personality. It generates short
vertical videos, scores them automatically for identity drift before a human sees them,
stamps every finished render with an on-video AI disclosure and a C2PA manifest, and
refuses to publish anything without a named human approver.

> **Status: in development, nothing published.** Spike 0 is complete, Gate A passed
> (2026-09-30), Phase 0 is built and Phase 1 is in progress. One 5-second piece has been
> produced end to end and passed the gate; a 20-second piece has not. See
> [`docs/reports/handoff-2026-12-08.md`](docs/reports/handoff-2026-12-08.md) for the open
> blockers.

## The problem this solves

Generation is cheap. **Holding one face steady across hundreds of clips is the hard part**,
and catching drift automatically before a human watches is what most of this code does.

The flagship video models are closed and do not accept custom LoRAs, so identity is a
two-stage pipeline:

```
reference stills → in-house LoRA → keyframe (a still, face guaranteed)
                                 → image-to-video (the model animates it)
                                 → every take scored frame-by-frame against a reference
                                 → pick → voice → lip sync → assemble
                                 → disclosure overlay → captions → C2PA signature → gate
```

The LoRA guarantees the face in the first frame. Drift happens during animation, which is
why automated face scoring on the *output* is mandatory rather than optional.

## The rules that shape the code

These are enforced, not documented aspirations. See [`CLAUDE.md`](CLAUDE.md) for the full
list.

- **Disclosure cannot be disabled.** `FinalRender` can only be constructed by
  `apply_disclosure`, and `SignedRender` only by `sign`. "Disclosed before signed" is a
  property of the type system, not a convention someone has to remember.
- **No publishing without a human.** A publication record requires `ai_label_set=true`
  and a named approver. Nothing auto-posts.
- **No model names, endpoints or prices in code.** They live in
  [`config/providers.yaml`](config/providers.yaml) with a `verified_on` date, and a stale
  price refuses to bill rather than guessing.
- **No vendor SDK outside `app/providers/`.** Pipeline code sees adapter protocols only.
- **Every paid call goes through the cost guard** and writes a `cost_ledger` row in the
  same transaction. (This one was *not* true until 2026-10-15 — see ADR 0020 for how an
  empty ledger made the budget ceiling look like it was working.)
- **Model weights carry a licence** that must permit commercial use, recorded with the
  date the licence text was read.

## Layout

| path | what it is |
|---|---|
| `app/pipeline/` | the generation pipeline: keyframes, takes, swing measurement, seams, assembly, captions, disclosure |
| `app/identity/` | the LoRA, the embedder, dataset handling, threshold calibration |
| `app/providers/` | every vendor adapter — the only place an SDK may be imported |
| `app/costs/` | the budget guard and the cost ledger |
| `app/compliance/` | C2PA signing and the policy guard |
| `app/models/` | SQLAlchemy tables; the database stores keys, never blobs |
| `config/` | providers, persona, budget — the knobs, with verification dates |
| `scripts/` | one script per piece built, plus the Spike 0 harness under `scripts/spike/` |
| `docs/decisions/` | 20 ADRs. Read these before changing anything measured. |
| `docs/reports/` | 46 measurement reports. Findings live here, not in commit messages. |
| `spike/runs/` | generated output — **gitignored, and therefore not durable** |

## Getting started

Requires Python 3.11+, Postgres with `pgvector`, Redis, and ffmpeg.

```bash
make install                 # editable install with dev extras
cp .env.example .env         # then fill it in — see below
make migrate                 # apply migrations
make check                   # lint, types, tests
```

Optional extras are deliberately separate, because `make check` needs none of them:
`pip install -e ".[dlib,pose,c2pa]"` for the embedder, swing measurement and signing.
`make fetch-models` downloads the weights those need.

### Configuration

Secrets come from the environment only. `.env.example` is the list of record.

| variable | needed for |
|---|---|
| `DATABASE_URL` | everything. No default on purpose — a fallback to localhost is how a migration lands somewhere nobody intended. |
| `TEST_DATABASE_URL` | the test suite. Point it at a **throwaway** database; the fixtures refuse one that has data in it. |
| `FAL_KEY` | every paid generation call |
| `S3_BUCKET`, `AWS_*` | media storage. The literal value `memory` selects an in-memory backend for offline work. |
| `C2PA_SIGN_CERT`, `C2PA_SIGN_KEY` | signing. `scripts/make_signing_cert.py` makes a development pair; a *trusted* manifest needs a CA-issued chain. |
| `REDIS_URL` | the job queue |

### Commands

```bash
make check        # lint, types, tests — the one to run before committing
make migrate      # apply migrations
make serve        # API on :8000
make worker       # the arq worker
make demo         # Spike 0 harness, offline, no paid calls
```

Live-provider tests are opt-in and budget-capped: `pytest -m live`. Everything else runs
against `Fake*` providers and costs nothing.

## Working on this

Read [`CLAUDE.md`](CLAUDE.md) first, then [`BUILD_PLAN.md`](BUILD_PLAN.md) for the
architecture and [`docs/BUILD_ORDER.md`](docs/BUILD_ORDER.md) for the sequencing that
supersedes it. Stop at the phase gates and write the gate report.

Two habits this project learned expensively, both recorded in ADRs:

**Measure the render, not the prompt.** The model ignores prompt text about things it
does not model. A prompt asking for a waist-high backswing produced a full swing and the
gate passed it, because nothing measured swing length (ADR 0016). The same shape has now
been found four times. If a requirement matters, something has to measure the output.

**A threshold calibrated on one population does not transfer to another.** Head-and-
shoulders portraits and full-body action stills are different populations, and a bar
calibrated on the first produces false refusals on the second. This has caused four
retractions. Only anatomically anchored boundaries — the shoulder line read off the same
frame as the hands — have survived.

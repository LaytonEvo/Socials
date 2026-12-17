# Handoff — what the next session does first (written 2026-12-08)

Read with `research-2026-12-08.md` and ADR 0021. This session could not finish step 1
(durable state) because the credentials the owner added to the cloud environment only
reach a session started after they were added.

## State

- Branch `claude/beautiful-faraday-7vu7ox`: spend gateway, ledger request ids, gate fixes,
  threshold population binding. `make check`: 780 passed, 36 skipped.
- Managed Postgres (Railway, pgvector available, public TCP proxy) exists and is empty.
- Cloud environment now has a setup script (test database, dependencies) and the bucket's
  non-secret settings. Unproven until a fresh session starts on it.
- A five-variable patch for the `web` service has been staged on Railway since 2026-09-30.
  Not ours to commit; ask the owner.

## In order, and the first three are dated

fal keeps request history for 90 days. The earliest calls (2026-09-24) fall out of it on
**2026-12-23**.

0. The owner saved the database address as `DATABASE_PUBLIC_URL` (Railway's own name),
   not `DATABASE_URL`, and it may still start `postgresql://`. Do not print it. If
   `DATABASE_URL` is empty, derive it per command and never write it to a file:
   `export DATABASE_URL="${DATABASE_PUBLIC_URL/#postgres*:\/\//postgresql+psycopg://}"`
1. Check the environment: `DATABASE_URL`, `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`,
   `S3_BUCKET`, `FAL_BILLING_KEY` all non-empty; one `put`/`get`/`delete` round trip
   against the bucket; `make migrate` against `DATABASE_URL`.
2. Copy every fal output to the bucket. List requests with the fal Platform API
   (`/v1/models/requests/by-endpoint`, `expand=payloads`). Output URLs must not be
   committed: the repository is public and they include LoRA weights (ADR 0010).
3. Backfill `cost_ledger` from fal `/v1/models/billing-events` using `FAL_BILLING_KEY`,
   one row per request id, `source="reconstructed"`. Compare the total with the invoice.
   Of 101 portrait-trainer requests, 100 returned 422 and 66 ran over a minute: check
   whether they were billed.
4. Re-verify provider prices (`verified_on` goes stale at 90 days, from 2026-12-23).
5. Add a `pg_dump` to the bucket; the database plan has no automatic backups.
6. Step 3 of the plan: one finished piece inside the calibrated population (768P,
   talking head), through disclosure, signing and named human approval. The bunker's
   source keyframe must be recovered in item 2 first.

## Owner decisions still open

The nine in `research-2026-12-08.md`, and whether to pay for a 1080p/full-body identity
calibration (`make_bunker.py --dry-run` shows which shots are blocked without it).

## Update 2026-12-15

- **Item 2 is done.** All 796 requests' payloads and 646 output files (2.65 GB) are in the
  bucket under `persona/<id>/fal-archive/<request_id>/`. None had expired. Manifest with
  checksums and no URLs: `data/fal-archive-manifest-2026-12-15.jsonl`. The one LoRA
  weights file was not copied (ADR 0010; owner decision).
- **The managed Postgres cannot be reached from a cloud session** (HTTPS-only network).
  ADR 0022: the session database is local and snapshotted to the bucket. Item 0 above is
  void; `DATABASE_URL` is now set by the environment. Start with `make db-pull`.
- **Item 3 is blocked.** The session's proxy replaces the fal key on every request, so
  `FAL_BILLING_KEY` in the environment is never sent, and the injected key is refused by
  the billing endpoints. Needs the owner: either put a billing-scoped key in the "Fal.ai"
  network secret (if it can also run models), or export usage from the fal dashboard.

## Update 2026-12-17

- **Item 3 is done.** The "Fal.ai" network secret now holds a key with billing read
  access (prefix must be `Key`, not the form's default `Bearer`). 858 billing events for
  this project are in the ledger as `reconstructed`, dated when they happened:
  2026-09 $73.29 (467 calls), 2026-10 $29.20 (391 calls), **$102.49 in all**. Snapshot
  pushed. Source rows: `data/fal-billing-events-2026-12-17.jsonl`.
- Billing showed eight endpoints from 2026-09-23 to 09-25 that the first archive missed
  (63 requests, $24.30). Their outputs are archived too
  (`data/fal-archive-manifest-2026-12-17.jsonl`).
- Failed requests were free except the portrait trainer: 100 failed runs at $0.024, $2.40.
- One archived request has no billing event: a lip sync that returned 500.
- The fal account also carries about $40 of other work in the same window (product
  videos, parody sketches). It is not in this ledger and its outputs are not archived.
- `FAL_KEY` and `FAL_BILLING_KEY` in the environment variables are never sent and can
  be deleted.

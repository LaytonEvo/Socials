# ADR 0022 — The working database lives in the session; the bucket makes it durable

**Date** 2026-12-15
**Status** accepted, as a stop-gap. Deviates from BUILD_PLAN Section 3 (one managed
Postgres) for work done in cloud sessions.

## What was found

A managed Postgres was created on Railway on 2026-12-08 so that the ledger would stop
being lost with each container. On 2026-12-15 the first session holding its address could
not connect. The cloud session's network carries HTTPS only; a raw Postgres connection to
anything outside the container is refused, and the environment's own documentation lists
"raw-TCP databases" as not supported and not to be worked around.

So no session can reach that database, however it is configured. The bucket is HTTPS and
is reachable.

## Decision

- A session works against a Postgres inside its own container (`DATABASE_URL` points at
  `127.0.0.1`).
- `app/models/snapshot.py` snapshots it to the bucket under `system/db/` and restores it.
  `make db-pull` at the start of a session, `make db-push` at the end of any run that
  wrote rows. Each push keeps a dated copy and replaces `latest`.
- Restore refuses a database that already holds tables. Push refuses a database holding
  less ledger than the snapshot it would replace. Both can be forced.
- Storage keys gain one non-persona namespace, `system/`, limited to the kind `db`.
  Media cannot be written there.
- The Railway Postgres stays. It is the database for the deployed `web` service, which
  reaches it over Railway's private network. Nothing writes to it yet.

## What this does not fix

- A container that dies mid-run loses the rows written since the last push. The spend
  gateway's ledger rows carry the provider's request id, so they can be rebuilt from the
  provider's history, but only within its 90-day window.
- Two sessions running at once would each push over the other. One writer at a time.
- The real fix is to run paid work where the database is: a worker on Railway. That is
  Phase 3 work and an owner decision, because it is a new always-on service.

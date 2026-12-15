"""Database snapshots in the bucket (ADR 0022).

A cloud session cannot open a database connection to anything outside its own container:
its network carries HTTPS only. The bucket is HTTPS. So the database a session works
against is a Postgres inside the container, and what makes it durable is a snapshot of it
in the bucket: restored when a session starts, written when a run ends.

Two rules keep that from becoming a new way to lose data:

- **Restore refuses to overwrite a database that holds anything**, unless forced. The
  usual accident is restoring an old snapshot over newer local rows.
- **Push refuses to replace a newer snapshot with an older database.** Every push records
  the ledger's row count and latest timestamp beside the dump; a push that would lower
  either is refused, unless forced.
"""

from __future__ import annotations

import datetime as dt
import json
import subprocess
from dataclasses import asdict, dataclass

from sqlalchemy import Engine, inspect, text

from app.storage import ObjectNotFound, StorageBackend, system_key

LATEST = "latest.dump"
LATEST_META = "latest.json"


class SnapshotError(RuntimeError):
    """A snapshot was refused, or a dump or restore failed."""


@dataclass(frozen=True)
class Watermark:
    """How much the database held when it was dumped. Compared, never trusted alone."""

    taken_at: str
    alembic_revision: str | None
    ledger_rows: int
    ledger_latest: str | None

    def behind(self, other: Watermark) -> bool:
        """Does this database hold less ledger than `other` did?"""
        if self.ledger_rows < other.ledger_rows:
            return True
        return bool(other.ledger_latest and (self.ledger_latest or "") < other.ledger_latest)


def libpq_url(url: str) -> str:
    """The same database as SQLAlchemy `url`, in the form `pg_dump` accepts."""
    scheme, _, rest = url.partition("://")
    return f"{scheme.split('+')[0]}://{rest}"


def is_empty(engine: Engine) -> bool:
    return not inspect(engine).get_table_names()


def watermark(engine: Engine, *, now: dt.datetime | None = None) -> Watermark:
    taken = (now or dt.datetime.now(dt.UTC)).strftime("%Y-%m-%dT%H:%M:%SZ")
    tables = set(inspect(engine).get_table_names())
    revision: str | None = None
    rows, latest = 0, None
    with engine.connect() as conn:
        if "alembic_version" in tables:
            revision = conn.execute(text("select version_num from alembic_version")).scalar()
        if "cost_ledger" in tables:
            rows, newest = conn.execute(
                text("select count(*), max(created_at) from cost_ledger")
            ).one()
            latest = newest.isoformat() if newest else None
    return Watermark(taken, revision, int(rows), latest)


def remote_watermark(storage: StorageBackend) -> Watermark | None:
    try:
        raw = storage.get(system_key("db", LATEST_META))
    except ObjectNotFound:
        return None
    return Watermark(**json.loads(raw))


def push(
    engine: Engine, url: str, storage: StorageBackend, *, force: bool = False
) -> tuple[str, Watermark]:
    """Dump the database to the bucket. Returns the dated key and what it held."""
    if is_empty(engine):
        raise SnapshotError("the database has no tables. There is nothing to snapshot.")
    mark = watermark(engine)
    previous = remote_watermark(storage)
    if previous and mark.behind(previous) and not force:
        raise SnapshotError(
            f"this database holds less than the snapshot already in the bucket "
            f"({mark.ledger_rows} ledger rows, latest {mark.ledger_latest}; the bucket "
            f"has {previous.ledger_rows}, latest {previous.ledger_latest}, taken "
            f"{previous.taken_at}). Pushing would replace the newer record with an older "
            f"one. Restore first, or pass force if this is genuinely what you mean."
        )
    done = subprocess.run(
        ["pg_dump", "--format=custom", "--no-owner", "--no-acl", libpq_url(url)],
        capture_output=True,
        check=False,
    )
    if done.returncode != 0 or not done.stdout:
        raise SnapshotError(f"pg_dump failed: {done.stderr.decode(errors='replace')[-800:]}")
    stamp = mark.taken_at.replace(":", "").replace("-", "")
    dated = system_key("db", f"{stamp}.dump")
    kind = "application/octet-stream"
    storage.put(dated, done.stdout, content_type=kind)
    # The dated copy is written first and never overwritten, so a failure between these
    # lines leaves `latest` pointing at the previous good snapshot, not at nothing.
    storage.put(system_key("db", LATEST), done.stdout, content_type=kind, overwrite=True)
    storage.put(
        system_key("db", LATEST_META),
        json.dumps(asdict(mark)).encode(),
        content_type="application/json",
        overwrite=True,
    )
    return dated, mark


def pull(engine: Engine, url: str, storage: StorageBackend, *, force: bool = False) -> Watermark:
    """Restore the latest snapshot into an empty database."""
    if not is_empty(engine) and not force:
        raise SnapshotError(
            "the database already holds tables, so restoring would overwrite them. "
            "Push it first if it holds anything new, or pass force to replace it."
        )
    mark = remote_watermark(storage)
    if mark is None:
        raise SnapshotError("there is no snapshot in the bucket yet.")
    data = storage.get(system_key("db", LATEST))
    done = subprocess.run(
        [
            "pg_restore",
            "--clean",
            "--if-exists",
            "--no-owner",
            "--no-acl",
            "--single-transaction",
            "--dbname",
            libpq_url(url),
        ],
        input=data,
        capture_output=True,
        check=False,
    )
    if done.returncode != 0:
        raise SnapshotError(f"pg_restore failed: {done.stderr.decode(errors='replace')[-800:]}")
    return mark

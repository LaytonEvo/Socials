"""Database snapshots: the two refusals that stop a snapshot losing data (ADR 0022)."""

from __future__ import annotations

import json
from dataclasses import asdict

import pytest

from app.models import snapshot
from app.models.snapshot import SnapshotError, Watermark, libpq_url, pull, push
from app.storage import InvalidStorageKey, MemoryStorage, system_key

OLD = Watermark("2026-12-01T00:00:00Z", "abc", 10, "2026-11-30T10:00:00+00:00")
NEW = Watermark("2026-12-15T00:00:00Z", "abc", 12, "2026-12-14T10:00:00+00:00")
URL = "postgresql+psycopg://u:p@127.0.0.1:5432/d"


def _bucket_holding(mark: Watermark) -> MemoryStorage:
    storage = MemoryStorage()
    storage.put(system_key("db", "latest.dump"), b"dump", content_type="x")
    storage.put(
        system_key("db", "latest.json"), json.dumps(asdict(mark)).encode(), content_type="x"
    )
    return storage


def test_pg_dump_is_given_a_url_it_accepts() -> None:
    assert libpq_url(URL) == "postgresql://u:p@127.0.0.1:5432/d"
    assert libpq_url("postgresql://u@h/d") == "postgresql://u@h/d"


def test_fewer_rows_or_an_older_latest_row_is_behind() -> None:
    assert OLD.behind(NEW)
    assert not NEW.behind(OLD)
    assert not NEW.behind(NEW)
    same_count_older = Watermark("t", "abc", 12, "2026-12-01T00:00:00+00:00")
    assert same_count_older.behind(NEW)


def test_push_refuses_to_replace_a_newer_snapshot(monkeypatch: pytest.MonkeyPatch) -> None:
    storage = _bucket_holding(NEW)
    monkeypatch.setattr(snapshot, "is_empty", lambda _e: False)
    monkeypatch.setattr(snapshot, "watermark", lambda _e: OLD)
    with pytest.raises(SnapshotError, match="holds less than the snapshot"):
        push(object(), URL, storage)  # type: ignore[arg-type]
    assert storage.get(system_key("db", "latest.dump")) == b"dump"


def test_push_refuses_an_empty_database(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(snapshot, "is_empty", lambda _e: True)
    with pytest.raises(SnapshotError, match="no tables"):
        push(object(), URL, MemoryStorage())  # type: ignore[arg-type]


def test_pull_refuses_to_overwrite_a_database_that_holds_tables(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(snapshot, "is_empty", lambda _e: False)
    with pytest.raises(SnapshotError, match="already holds tables"):
        pull(object(), URL, _bucket_holding(NEW))  # type: ignore[arg-type]


def test_pull_says_so_when_there_is_no_snapshot(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(snapshot, "is_empty", lambda _e: True)
    with pytest.raises(SnapshotError, match="no snapshot"):
        pull(object(), URL, MemoryStorage())  # type: ignore[arg-type]


def test_the_system_namespace_takes_snapshots_and_nothing_else() -> None:
    storage = MemoryStorage()
    storage.put(system_key("db", "latest.dump"), b"x", content_type="x")
    for hostile in ("system/media/a.mp4", "system/db/../a", "system/db/a/b", "system/a"):
        with pytest.raises(InvalidStorageKey):
            storage.put(hostile, b"x", content_type="x")
    with pytest.raises(InvalidStorageKey):
        system_key("media", "a.mp4")

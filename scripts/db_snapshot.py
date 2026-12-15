"""Keep the working database durable: snapshot it to the bucket, restore it from there.

    python -m scripts.db_snapshot status
    python -m scripts.db_snapshot pull     # start of a session, into an empty database
    python -m scripts.db_snapshot push     # end of any run that wrote rows

See `app.models.snapshot` and ADR 0022 for why this exists.
"""

from __future__ import annotations

import argparse

from app.models.session import database_url, make_engine
from app.models.snapshot import SnapshotError, pull, push, remote_watermark, watermark
from app.storage import from_env


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["status", "push", "pull"])
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args()

    url = database_url()
    engine = make_engine(url)
    storage = from_env()
    try:
        if args.action == "status":
            print(f"local   {watermark(engine)}")
            print(f"bucket  {remote_watermark(storage)}")
        elif args.action == "push":
            key, mark = push(engine, url, storage, force=args.force)
            print(f"pushed {key}: {mark.ledger_rows} ledger rows, latest {mark.ledger_latest}")
        else:
            mark = pull(engine, url, storage, force=args.force)
            print(f"restored snapshot of {mark.taken_at}: {mark.ledger_rows} ledger rows")
    except SnapshotError as exc:
        raise SystemExit(f"refused: {exc}") from exc
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Rebuild the ledger from fal's billing events, for the requests this project made.

    python -m scripts.backfill_ledger EVENTS.json MANIFEST.jsonl [MANIFEST.jsonl ...]

EVENTS.json is the `billing_events` list from fal's Platform API. The manifests are the
archive manifests in `docs/reports/data/`: they say which requests were this project's
(the fal account is shared with other work) and which ended in an error.
Writes rows marked `reconstructed`. Safe to run twice. Push a snapshot afterwards.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from app.costs.backfill import backfill
from app.models.session import make_engine, make_session_factory


def main() -> int:
    if len(sys.argv) < 3:
        raise SystemExit(__doc__)
    events = json.loads(Path(sys.argv[1]).read_text())
    status: dict[str, int | None] = {}
    for manifest in sys.argv[2:]:
        for line in Path(manifest).read_text().splitlines():
            row = json.loads(line)
            status[row["request_id"]] = row.get("status_code")
    ours = [e for e in events if e["request_id"] in status]
    failed = frozenset(r for r, code in status.items() if code != 200)
    with make_session_factory(make_engine())() as session:
        result = backfill(session, ours, provider="fal", failed=failed)
        session.commit()
    print(
        f"{len(events)} events, {len(ours)} for this project: wrote {result.written}, "
        f"skipped {result.skipped}, ${result.total_usd}"
    )
    if result.disagreements:
        print(f"{len(result.disagreements)} where units x price != billed total (billed kept)")
    unbilled = sorted(set(status) - {e["request_id"] for e in events})
    print(f"{len(unbilled)} archived requests have no billing event")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

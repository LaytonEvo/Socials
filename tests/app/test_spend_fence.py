"""Nothing new may talk to the provider's queue except through the spend gateway.

ADR 0020 ended: "a new script that forgets will reopen exactly this hole." The hole
was a script calling a provider without the budget guard and the ledger. A convention
cannot close that; this test does, the same way `test_scaffold.py` keeps vendor SDKs in
one package: by reading the source.

Submitting a request needs the queue's address. `app/providers/fal.py` owns it, and
`run_once` there is what `app.pipeline.spend.PaidCalls` is built on. Any other file that
names the address can submit a request the gateway never sees.

Nine files did so before the gateway existed. They are the spike's experiment scripts
and they are listed below, by name, as a debt. The list may only shrink: a file that
stops naming the address must be removed from it, and no file may be added.
"""

from __future__ import annotations

import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]

#: The one place the queue address may be defined and used freely.
HOME = "app/providers/fal.py"

#: Written before the spend gateway and not yet moved onto it. Do not add to this.
#: `scripts/make_bunker.py` was on this list and was the first to come off it.
LEGACY = frozenset(
    {
        "app/identity/training.py",
        "scripts/avatar_test.py",
        "scripts/evaluate_lora.py",
        "scripts/make_broll.py",
        "scripts/make_piece.py",
        "scripts/make_single_shot.py",
        "scripts/recast_test.py",
        "scripts/spike/fal.py",
        "scripts/video_identity_test.py",
    }
)

_NAMES_THE_QUEUE = re.compile(r"\bQUEUE_ROOT\b|queue\.fal\.run")


def _files_naming_the_queue() -> set[str]:
    found = set()
    for top in ("app", "scripts", "workers"):
        for path in (REPO / top).rglob("*.py"):
            if _NAMES_THE_QUEUE.search(path.read_text(encoding="utf-8")):
                found.add(path.relative_to(REPO).as_posix())
    return found - {HOME}


def test_no_new_file_can_reach_the_provider_queue_directly() -> None:
    offenders = sorted(_files_naming_the_queue() - LEGACY)
    assert not offenders, (
        "these files name the provider queue directly, so they can make a paid call "
        "with no budget check and no ledger row:\n  "
        + "\n  ".join(offenders)
        + "\nMake the request with app.providers.fal.run_once, inside a function "
        "passed to app.pipeline.spend.PaidCalls."
    )


def test_the_legacy_list_only_shrinks() -> None:
    """A file that has been moved onto the gateway must come off the list.

    Otherwise the list quietly becomes permission for it to regress.
    """
    stale = sorted(LEGACY - _files_naming_the_queue())
    assert not stale, (
        "these files no longer name the provider queue; remove them from LEGACY:\n  "
        + "\n  ".join(stale)
    )


def test_the_production_run_is_not_on_the_legacy_list() -> None:
    assert "scripts/make_bunker.py" not in _files_naming_the_queue()

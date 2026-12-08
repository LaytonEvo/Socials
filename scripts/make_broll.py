"""The brief's shots 2-4: the pitch, and the ball finishing by the hole.

These are a different problem from shot 1, and the difference is the point.

**Nothing here shows her face.** Shot 2-3 is filmed down-the-line from behind her and
shot 4 is tight on the green with nobody in it. So identity cannot be verified, and
`ShotUnderTest.face_expected=False` tells the gate to judge them on the opposite question:
not "is this her" but "is someone here who should not be". A face that turns up in a
cutaway and scores below threshold is a stranger in the piece, which is worse than no face.

**Wardrobe is carried by the keyframe, not by the prompt.** The brief asks for wardrobe,
glove hand, club and lighting locked across all three generations. A clothing change
described in a prompt forces a re-rendered person
(`docs/reports/wardrobe-control-2026-09-28.md`), so each keyframe here is an EDIT of shot
1's keyframe rather than a fresh generation: the same woman in the same clothes, moved to a
new camera position. That is ADR 0015 applied to continuity rather than to identity.

**Take selection has no criterion here.** Swing and identity are both unmeasurable without
a face, so there is nothing to rank on and this does not pretend otherwise: every take is
kept and a human picks. The owner's eye has been the instrument of record all day.
"""

from __future__ import annotations

import argparse
import sys
import time
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx

from app.config import load_all
from app.costs.guard import BudgetGuard
from app.identity.dataset import NO_FACE_STILLS, collect, split
from app.identity.embedder import DlibEmbedder
from app.identity.evaluation import holdout_reference
from app.pipeline.acceptance import ShotUnderTest, assess
from app.pipeline.artefacts import scan as scan_for_seams
from app.pipeline.disclosure import apply_disclosure
from app.pipeline.golf import apply_house_style
from app.pipeline.golf import check as check_golf
from app.pipeline.spend import Produced
from app.providers.fal import QUEUE_ROOT, api_key, data_uri, run_once
from app.providers.pose import MediapipePose
from app.providers.types import ProviderError

# REFERENCE_ROOT comes from the single-shot script because that is where the spike's data
# layout is declared; the no-face exclusions come from the dataset module that owns them.
from scripts.make_single_shot import REFERENCE_ROOT as REFERENCE_ROOT
from scripts.video_identity_test import submit_clip

ROOT = Path(__file__).resolve().parents[1]

#: The brief's shot list, minus shot 1. Shots 2 and 3 are one clip because the brief says
#: so and is right: a cut between address and strike is a cut across the hardest moment to
#: render, and the model holds a continuous move better than two that must match.
SHOTS: dict[str, dict[str, Any]] = {
    # WITHDRAWN 2026-10-01. She is in this shot and her face is not, which the gate now
    # refuses outright — nothing in this pipeline can confirm a down-the-line shot is her,
    # and the render of it came back as a different woman. Kept here, unused, because the
    # shot is in the brief and someone will ask why it is missing.
    "_withdrawn_address_strike": {
        "seconds": 5,
        # Declared so that reviving this shot gets it measured. The prompt below says
        # "waist height" and the render came back as a full swing three times out of
        # three (peaks 1.68, 1.65, 1.61 against a shoulder line of 1.0, measured
        # 2026-10-13). The gate now refuses that, which is the only reason the shot
        # could be attempted again without the owner having to catch it by watching.
        "swing": "pitch",
        "edit": (
            "Keep the same woman, the same clothes, the same glove on her lead hand and "
            "the same late afternoon light. Move the camera behind her at hip height, "
            "looking down the line at her back as she stands over the ball with a sand "
            "wedge. The green with its flag sits in the top third of the frame. Her face "
            "is not visible."
        ),
        "motion": (
            "She takes a smooth pitching swing: the club goes back to about waist height, "
            "comes down and brushes the turf as it strikes the ball, and she holds a "
            "balanced finish. Weight stays on her lead side. The camera does not move."
        ),
    },
    "result": {
        "seconds": 5,
        "edit": (
            "Keep the same golf course, the same late afternoon light and the same green "
            "with its flag. Move the camera close to the green, looking across the "
            "putting surface toward the hole, with a single golf ball on the grass short "
            "of it. Nobody is in the frame."
        ),
        "motion": (
            "The ball rolls across the green, slows, and comes to rest close to the hole. "
            "The flag moves slightly in the breeze. The camera pushes in very slightly."
        ),
    },
}


def edit_arguments(slot: Any, source: Path, instruction: str) -> dict[str, Any]:
    """The request body for one keyframe edit. Refuses a golf taboo before any call."""
    prompt = apply_house_style(instruction)
    for problem in check_golf(prompt):
        raise SystemExit(f"edit prompt contains {problem.rule} — {problem.why}")
    shape = dict(slot.request or {})
    field = str(shape.get("image_field") or "")
    if not field:
        raise SystemExit("image.keyframe declares no request.image_field; a wrong name is a 422")
    payload = data_uri(source)
    return {
        "prompt": prompt,
        field: [payload] if shape.get("image_field_is_list") else payload,
        **dict(shape.get("base") or {}),
    }


def edit_once(client: httpx.Client, slot: Any, source: Path, instruction: str) -> Produced:
    """ONE keyframe edit: one request, one bill. For `PaidCalls.keyframe`.

    `edit_keyframe` below redraws up to three times on a seam inside a single call, so
    one budget check and one ledger row could cover three billed edits. This does not
    loop. The seam screen and the decision to redraw belong to the caller, where each
    redraw is its own trip through the spend gateway.
    """
    run = run_once(
        client, str(slot.model), edit_arguments(slot, source, instruction), poll_interval_s=3.0
    )
    images = run.result.get("images") or []
    url = (images[0].get("url") if images else None) or (run.result.get("image") or {}).get("url")
    if not url:
        raise ProviderError(
            f"edit COMPLETED with no image: {str(run.result)[:300]}",
            billed=True,
            request_id=run.request_id,
        )
    data = client.get(url, timeout=300.0).content
    return Produced(data=data, content_type="image/png", request_id=run.request_id)


def edit_keyframe(
    client: httpx.Client,
    slot: Any,
    source: Path,
    instruction: str,
    dest: Path,
    tries: int = 3,
) -> Path:
    """Move the camera by editing shot 1's keyframe, rather than generating a new scene.

    The source is the frame the finished shot 1 was built from, so wardrobe, light and
    club come along by construction. Describing them in a prompt instead is what produced
    a re-rendered person in `wardrobe-control-2026-09-28`.
    """
    prompt = apply_house_style(instruction)
    for problem in check_golf(prompt):
        raise SystemExit(f"edit prompt contains {problem.rule} — {problem.why}")
    shape = dict(slot.request or {})
    field = str(shape.get("image_field") or "")
    if not field:
        raise SystemExit("image.keyframe declares no request.image_field; a wrong name is a 422")
    payload = data_uri(source)
    arguments: dict[str, Any] = {
        "prompt": prompt,
        field: [payload] if shape.get("image_field_is_list") else payload,
        **dict(shape.get("base") or {}),
    }
    # Screened and redrawn on a seam, exactly as the single-shot path is (ADR 0018).
    # This matters more here than anywhere: these keyframes are EDITS OF shot 1's
    # keyframe, so a seam in the source is inherited — address_strike_keyframe.png
    # scored 13.74, the worst measured, because it was edited from a still that scored
    # 9.83.
    seams: list[str] = []
    for attempt in range(tries):
        response = client.post(f"{QUEUE_ROOT}/{slot.model}", json=arguments)
        if response.status_code >= 400:
            raise SystemExit(f"keyframe edit failed {response.status_code}: {response.text[:300]}")
        submitted = response.json()
        for _ in range(150):
            if client.get(submitted["status_url"]).json().get("status") in {
                "COMPLETED",
                "FAILED",
                "ERROR",
            }:
                break
            time.sleep(3)
        result = client.get(submitted["response_url"]).json()
        images = result.get("images") or []
        url = (images[0].get("url") if images else None) or (result.get("image") or {}).get("url")
        if not url:
            raise SystemExit(f"edit COMPLETED with no image: {str(result)[:300]}")
        dest.write_bytes(client.get(url, timeout=300.0).content)
        seam = scan_for_seams(dest)
        if not seam.seamed:
            return dest
        seams.append(f"attempt {attempt + 1} scored {seam.score:.1f}")
        print(f"    seam: {seam.explain()} — redrawing")
    raise SystemExit(
        f"every one of {tries} edits of {source.name} came back seamed "
        f"({'; '.join(seams)}). Check the SOURCE keyframe first: a seam in it is "
        f"inherited by every edit of it."
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=ROOT / "spike" / "runs" / "broll")
    parser.add_argument(
        "--from-shot1",
        type=Path,
        default=ROOT / "spike" / "runs" / "shot1-v2" / "keyframe.png",
        help="the keyframe shot 1 was built from; wardrobe and light come from here",
    )
    parser.add_argument("--takes", type=int, default=3)
    parser.add_argument("--budget", type=Decimal, default=None)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--skip-generate", action="store_true")
    args = parser.parse_args()

    config = load_all(ROOT / "config")
    guard = BudgetGuard(config.budget, config.providers)
    edit_slot, _, _ = guard.price("image", "keyframe")
    video_slot, _, _ = guard.price("video", "golf")

    live = {n: s for n, s in SHOTS.items() if not n.startswith("_")}
    seconds = sum(int(s["seconds"]) for s in live.values())
    estimate = guard.estimate("image", "keyframe", Decimal(len(live))) + guard.estimate(
        "video", "golf", Decimal(seconds * args.takes)
    )
    print(f"{len(live)} shots SHE IS NOT IN, {args.takes} takes each")
    print(f"  keyframe  {edit_slot.model} (editing shot 1's keyframe, so wardrobe carries)")
    print(f"  video     {video_slot.model}")
    print(f"ESTIMATE    ${estimate}")
    if args.dry_run:
        print("\n--dry-run: nothing billed.")
        return 0
    if not args.from_shot1.is_file():
        raise SystemExit(f"no shot 1 keyframe at {args.from_shot1}; run make_single_shot first")

    run_budget = guard.require_run_budget(args.budget)
    if estimate > run_budget:
        raise SystemExit(f"estimate ${estimate} exceeds run budget ${run_budget}; refusing")

    args.out.mkdir(parents=True, exist_ok=True)
    embedder = DlibEmbedder(config.providers)
    client = httpx.Client(
        timeout=600.0, headers={"Authorization": f"Key {api_key()}"} if api_key() else {}
    )
    dataset = split(
        collect(
            {k: REFERENCE_ROOT / k for k in ("master_v2", "outfit", "lighting", "body")},
            exclude=NO_FACE_STILLS,
        ),
        trigger_word="mollie",
    )
    reference, _ = holdout_reference(dataset, embedder)
    threshold = float(config.persona.persona.look.identity_threshold_video or 0.0)

    finished: list[ShotUnderTest] = []
    for name, shot in ((n, s) for n, s in SHOTS.items() if not n.startswith("_")):
        print(f"\n{name}")
        keyframe = args.out / f"{name}_keyframe.png"
        if not (args.skip_generate and keyframe.is_file()):
            edit_keyframe(client, edit_slot, args.from_shot1, str(shot["edit"]), keyframe)
        print(f"  keyframe  {keyframe.name}")

        assert video_slot.model is not None
        request = dict(video_slot.request or {})
        request["duration_s"] = int(shot["seconds"])
        takes = []
        for index in range(args.takes):
            take = args.out / f"{name}_take_{index}.mp4"
            if not (args.skip_generate and take.is_file()):
                # The last frame is NOT pinned here. Shot 2-3 is a swing: its end state is
                # a finish position, not its start, and forcing a return would undo the
                # shot. Shot 4's ball has to stop by the hole, not roll back.
                url = submit_clip(client, video_slot.model, str(shot["motion"]), keyframe, request)
                take.write_bytes(client.get(url, timeout=300.0).content)
            takes.append(take)
            print(f"  take {index + 1}/{args.takes}  {take.name}")

        # No face means nothing to rank on, so the first take is a placeholder for a human
        # choice rather than a judgement. Every take is kept.
        chosen = takes[0]
        disclosed = apply_disclosure(
            chosen,
            args.out / f"{name}_final.mp4",
            overlay=config.persona.persona.disclosure.overlay,
        )
        print(f"  disclosed {disclosed.path.name}  (take 1 of {len(takes)}; a human picks)")
        finished.append(
            ShotUnderTest(
                name=name,
                path=disclosed.path,
                speaks=False,
                audio_source="none",
                face_expected=False,
                swing=shot.get("swing"),
                # She is not in these. A shot containing her without a verifiable face is
                # refused by the gate, because nothing here can confirm it is her.
                persona_present=False,
            )
        )

    # Judged WITH shot 1, because a piece in which no shot expects a verifiable face is
    # refused — and on their own these two are exactly that piece.
    shot1 = ROOT / "spike" / "runs" / "shot1-final" / "final_captioned.mp4"
    shots = list(finished)
    if shot1.is_file():
        shots.insert(
            0, ShotUnderTest(name="explain", path=shot1, speaks=True, audio_source="voice")
        )
    # A shot that declares a swing and is handed no pose source BLOCKS, so this is not
    # optional decoration: it is what makes the golf dimension real rather than declared.
    verdict = assess(
        shots,
        reference=reference,
        embedder=embedder,
        threshold=threshold,
        disclosed=True,
        captioned=True,
        pose=MediapipePose(ROOT / str(config.providers.pose.pose_model)),
    )
    print("\n" + "=" * 70)
    print(verdict.report())
    print("=" * 70)
    return 0 if verdict.accepted else 1


if __name__ == "__main__":
    sys.exit(main())

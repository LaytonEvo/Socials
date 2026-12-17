"""One unbroken shot, gated before it is shown to anyone.

Every defect in the three-shot pieces was a MULTI-SHOT defect: wardrobe changing between
cuts, hair changing, her apparent height changing, identity holding in one scene and not
the next, a sound stage invented for b-roll putting a voice back in. None of those exist
in a single take.

So this makes one shot, end to end, and runs it past `acceptance.assess` before it is
called finished. A piece that fails is refused here rather than by the owner watching
it, which is the only reason any of the earlier ones were caught.

Takes are generated and chosen on measured head stability before anything is synced —
the sync costs eight times what a take does, so choosing first is the cheap order.
"""

from __future__ import annotations

import argparse
import math
import sys
from decimal import Decimal
from functools import partial
from pathlib import Path
from typing import Any

import httpx
from sqlalchemy.orm import Session

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.compliance.c2pa import credentials, sign
from app.config import load_all
from app.costs.guard import BudgetGuard
from app.identity.dataset import NO_FACE_STILLS, collect, split
from app.identity.embedder import DlibEmbedder, cosine
from app.identity.evaluation import holdout_reference
from app.identity.master_set import read_still
from app.models import Generation
from app.models.session import database_url, make_engine
from app.models.snapshot import SnapshotError
from app.models.snapshot import push as push_snapshot
from app.pipeline.acceptance import ShotUnderTest, VideoCalibration, assess, screen_still
from app.pipeline.artefacts import scan as scan_for_seams
from app.pipeline.assembler import duration_of
from app.pipeline.captions import burn_in, split_into_cues, write_srt
from app.pipeline.disclosure import apply_disclosure
from app.pipeline.golf import apply_house_style
from app.pipeline.lipsync import is_fetch_failure, lip_sync_once, should_lip_sync
from app.pipeline.recording import ShotSpec, open_run, resume_run
from app.pipeline.spend import PaidCalls
from app.pipeline.takes import best_take, measure
from app.pipeline.voice import pad_to, speak_once
from app.providers.fal import api_key
from app.providers.types import ProviderError
from app.storage.keys import key_for
from app.storage.s3 import S3Storage, bucket_from_env
from scripts.make_broll import edit_once
from scripts.train_lora import persona_storage_id
from scripts.video_identity_test import clip_once

ROOT = Path(__file__).resolve().parent.parent
REFERENCE_ROOT = ROOT / "spike" / "data"

#: The shot. One framing, one wardrobe, one thing said.
#:
#: Her line is golf, specific, and from her own round — ADR 0009 constrains register,
#: not subject: a 14 handicap, "not a coach, not a pro", never instructing.
SHOT = {
    "still": (
        "a photo of {w}, a young woman in a white golf polo and white visor, "
        "head and shoulders, standing on a golf course fairway, looking at the camera, "
        "warm late afternoon light, shallow depth of field"
    ),
    "motion": (
        "she looks into the lens and talks to camera. Her head stays completely still "
        "and upright throughout, no tilting, no turning, no nodding. Shoulders still. "
        "Only her lips and her hair move. Camera locked off."
    ),
    "line": (
        "Right, first tee, and there's water left the whole way down. "
        "Which is exactly where I'm going to hit it."
    ),
}


EDIT_PROMPT = (
    "Keep her face, hair and build exactly as they are. Put a sand wedge in her lead hand "
    "resting head-down on the turf, a golf ball sitting up on the fairway grass beside her, "
    "and a green with a flag in the middle of it on the horizon behind her shoulder. "
    "Late afternoon side light. She is looking at the camera."
)


def source_still(dataset: Any, embedder: Any, reference: Any, source_name: str | None) -> Path:
    """Which of her master stills to edit into the shot, rather than rendering her.

    This is what `config/providers.yaml` decided on 2026-09-28: *"Editing a master still
    rather than generating a new one, so the face the threshold was calibrated against
    survives by construction instead of by luck."*

    Measured 2026-10-01 against the generated path: a LoRA keyframe scores 0.97444 and
    produced 0 of 6 passing takes; a real still scores 0.99413, and the same still edited
    to carry the shot scores 0.98373 and produced 2 of 2.

    The source must come from the TRAIN split. Scoring a holdout still against a centroid
    built from the holdout is circular, and the number it produces means nothing.
    """
    holdout = {still.name for still in dataset.holdout}
    candidates = [
        still
        for still in dataset.train
        if still.path.parent.name == "master_v2" and still.name not in holdout
    ]
    if source_name:
        chosen = next((s for s in candidates if s.path.stem == source_name), None)
        if chosen is None:
            raise SystemExit(f"no train-split master still named {source_name!r}")
        return Path(chosen.path)
    scored = [
        (cosine(reading.embedding, reference), still.path)
        for still in candidates
        if (reading := read_still(still.path, embedder)).embedding is not None
    ]
    if not scored:
        raise SystemExit("no scorable still in the train split")
    return Path(max(scored)[1])


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=ROOT / "spike" / "runs" / "single")
    parser.add_argument("--budget", type=Decimal, default=None)
    # Six rather than four: ranking on swing only helps when there is more than one
    # identity-passing take to rank. The run that drew the owner's "weird head tilt" had
    # exactly one, so the swing ranking had nothing to choose between.
    parser.add_argument("--takes", type=int, default=6)
    parser.add_argument("--keyframe-tries", type=int, default=3)
    parser.add_argument(
        "--source-still",
        default=None,
        help="name a train-split master still to edit, e.g. b1_00; default picks on identity",
    )
    parser.add_argument(
        "--free-end",
        action="store_true",
        help="do not pin the last frame; steadier head, much worse identity",
    )
    parser.add_argument("--seconds", type=int, default=None, help="5-15; the brief's shot 1 is 6")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--skip-generate", action="store_true")
    args = parser.parse_args()

    config = load_all(ROOT / "config")
    look = config.persona.persona.look
    threshold = float(look.identity_threshold_video or look.identity_threshold or 0)
    guard = BudgetGuard(config.budget, config.providers)

    edit_slot, _, _ = guard.price("image", "keyframe")
    video_slot, _, _ = guard.price("video", "golf")
    voice_slot, _, _ = guard.price("voice", "primary")
    sync_slot, _, _ = guard.price("lipsync", "primary")
    # The brief's shot 1 is six seconds. The model takes 5 to 15 inclusive (ADR 0013
    # corrected a config note that read as "only 5"), so this is a real choice rather than
    # the one value available — and a longer shot is HARDER, because the gate's verdict
    # rests on the worst frame and a longer clip offers more frames to be worst.
    seconds = Decimal(str(args.seconds or (video_slot.request or {}).get("duration_s", 5)))
    video_request = dict(video_slot.request or {})
    video_request["duration_s"] = int(seconds)

    # One keyframe, not `--keyframe-tries` of them: a redraw is the exception, and the
    # run budget, not this figure, is what bounds it (ADR 0021).
    estimate = (
        guard.estimate("image", "keyframe", Decimal(1))
        + guard.estimate("video", "golf", seconds * args.takes)
        + guard.estimate("voice", "primary", Decimal(len(SHOT["line"])) / Decimal(1000))
        # One second over the take: the sync is billed on the clip rounded up, and a
        # take comes back a fraction longer than asked for.
        + guard.estimate("lipsync", "primary", seconds + 1)
    )
    print(f"one shot, {args.takes} takes, pick on swing, then sync the winner")
    print(f"  keyframe  {edit_slot.model}")
    print(f"  video     {video_slot.model}")
    print(f"  voice     {voice_slot.model}")
    print(f"  lip sync  {sync_slot.model}")
    print(f"ESTIMATE    ${estimate}")
    if args.dry_run:
        print("\n--dry-run: nothing billed.")
        return 0

    run_budget = guard.require_run_budget(args.budget)
    if estimate > run_budget:
        raise SystemExit(f"estimate ${estimate} exceeds run budget ${run_budget}; refusing")
    # Found before any money moves, not after: every finished piece is signed and there
    # is no flag to skip it, so a run that cannot sign cannot finish.
    signing = credentials()

    args.out.mkdir(parents=True, exist_ok=True)
    embedder = DlibEmbedder(config.providers)
    client = httpx.Client(
        timeout=900.0, headers={"Authorization": f"Key {api_key()}"} if api_key() else {}
    )

    # The reference is needed twice — once to screen the keyframe and once to judge the
    # finished shot — so it is built before either, from the same holdout both times.
    dataset = split(
        collect(
            {k: REFERENCE_ROOT / k for k in ("master_v2", "outfit", "lighting", "body")},
            exclude=NO_FACE_STILLS,
        ),
        trigger_word="mollie",
    )
    reference, _ = holdout_reference(dataset, embedder)

    storage = S3Storage(bucket=bucket_from_env())
    engine = make_engine()
    session = Session(bind=engine, expire_on_commit=False)
    spec = ShotSpec(
        name="single",
        description=SHOT["motion"],
        duration_s=float(seconds),
        face_expected=True,
        dialogue=SHOT["line"],
    )
    brief = "Single shot — first tee, water left"
    recorder = resume_run(session, brief=brief, shots=[spec]) if args.skip_generate else None
    if recorder is not None:
        print(f"resuming    piece {recorder.piece.id}")
    recorder = recorder or open_run(
        session,
        persona_name=str(config.persona.persona.name),
        brief=brief,
        video_format="talking_head",
        shots=[spec],
    )
    # Every paid call below goes through this. It asks the guard, counts the call
    # against --budget, writes the ledger row and uploads the result, in that order;
    # see `app/pipeline/spend.py` for why the order matters.
    paid = PaidCalls(
        session=session,
        guard=guard,
        storage=storage,
        recorder=recorder,
        run_budget_usd=args.budget,
        on_warning=lambda message: print(f"  BUDGET    {message}"),
    )
    tag = f"single-{str(recorder.piece.id)[:8]}"
    persona_id = persona_storage_id(config.persona.persona.id)

    try:
        return _produce(
            args,
            config,
            paid,
            recorder,
            storage,
            client,
            embedder,
            dataset,
            reference,
            signing,
            tag=tag,
            persona_id=persona_id,
            seconds=seconds,
            video_request=video_request,
            threshold=threshold,
            slots=(edit_slot, video_slot, voice_slot, sync_slot),
        )
    finally:
        # The database is in this container (ADR 0022). Whatever happened above, the
        # rows it wrote are pushed to the bucket before the process ends.
        print(f"\nspent this run: ${paid.spent_this_run} of ${run_budget}")
        try:
            key, mark = push_snapshot(engine, database_url(), storage)
            print(f"snapshot    {key} ({mark.ledger_rows} ledger rows)")
        except SnapshotError as exc:
            print(f"SNAPSHOT NOT PUSHED: {exc}. Run `make db-push` before this session ends.")


def _produce(
    args: argparse.Namespace,
    config: Any,
    paid: PaidCalls,
    recorder: Any,
    storage: S3Storage,
    client: httpx.Client,
    embedder: Any,
    dataset: Any,
    reference: Any,
    signing: Any,
    *,
    tag: str,
    persona_id: Any,
    seconds: Decimal,
    video_request: dict[str, Any],
    threshold: float,
    slots: tuple[Any, Any, Any, Any],
) -> int:
    edit_slot, video_slot, voice_slot, sync_slot = slots

    # ------------------------------------------------------------ keyframe --
    # Edit one of her real stills rather than render her. Redrawn until the edit comes
    # back without a composite seam (ADR 0018), and each redraw is its own paid call.
    keyframe = args.out / "keyframe.png"
    frame_row = None
    if args.skip_generate and keyframe.is_file():
        print(f"keyframe    {keyframe.name} (reused)")
    else:
        source = source_still(dataset, embedder, reference, args.source_still)
        source_score = screen_still(
            source, reference=reference, embedder=embedder, threshold=0.0
        ).score
        seams: list[str] = []
        for attempt in range(1, args.keyframe_tries + 1):
            frame_row, _ = paid.keyframe(
                "single",
                slot=("image", "keyframe"),
                prompt=EDIT_PROMPT,
                storage_key=key_for(persona_id, "keyframe", f"{tag}-{attempt}.png"),
                call=partial(edit_once, client, edit_slot, source, EDIT_PROMPT),
                local=keyframe,
            )
            edited = screen_still(keyframe, reference=reference, embedder=embedder, threshold=0.0)
            recorder.score_keyframe(
                frame_row,
                identity_score=edited.score if edited.score == edited.score else None,
                embedding_model=embedder.model,
            )
            seam = scan_for_seams(keyframe)
            if not seam.seamed:
                break
            seams.append(f"attempt {attempt} scored {seam.score:.1f}")
            print(f"  keyframe attempt {attempt}: {seam.explain()} — redrawing")
        else:
            raise SystemExit(
                f"every one of {args.keyframe_tries} keyframe edits came back seamed "
                f"({'; '.join(seams)}). This is the edit model pasting its content in as a "
                f"rectangle, not bad luck; change the edit prompt or the source still."
            )
        print(f"keyframe    edited from {source.name}: {source_score:.5f} -> {edited.score:.5f}")

    # --------------------------------------------------------------- takes --
    clip = args.out / "take.mp4"
    chosen_swing: float | None = None
    chosen_drift: float | None = None
    if not (args.skip_generate and clip.is_file()):
        motion = apply_house_style(SHOT["motion"])
        candidates: list[Path] = []
        rows: dict[Path, Generation | None] = {}
        for take in range(args.takes):
            candidate = args.out / f"take_{take}.mp4"
            take_key = key_for(persona_id, "take", f"{tag}-take-{take}.mp4")
            if args.skip_generate and candidate.is_file():
                rows[candidate] = recorder.find_take(take_key)
            else:
                # ADR 0007: the SAME still as both ends, so the model interpolates
                # between two known states instead of inventing the end. Recorded by the
                # gateway the moment the provider returns, before any scoring.
                rows[candidate], _ = paid.take(
                    "single",
                    slot=("video", "golf"),
                    keyframe=frame_row,
                    prompt=motion,
                    params=video_request,
                    duration_s=float(seconds),
                    units=seconds,
                    storage_key=take_key,
                    call=partial(
                        clip_once,
                        client,
                        str(video_slot.model),
                        motion,
                        keyframe,
                        video_request,
                        None if args.free_end else keyframe,
                    ),
                    local=candidate,
                )
            candidates.append(candidate)
            print(f"  take {take + 1}/{args.takes}")
        # Scored against the same reference and the same threshold the gate will use, at
        # the gate's own sampling rate, so take selection and the gate cannot disagree.
        measured = [
            measure(
                c,
                embedder._detector,
                embedder._predictor,
                embedder=embedder,
                reference=reference,
            )
            for c in candidates
        ]
        for m in measured:
            print(
                f"    {m.path.name}: swing {m.roll_swing_deg:5.1f} deg, ends "
                f"{m.roll_return_deg:+5.1f} from start, sd {m.head_roll_sd_deg:4.1f} | "
                f"{m.frames_with_face}/{m.frames_sampled} scorable ({m.coverage:.0%}), "
                f"{m.frames_below(threshold)} below (mean {m.identity_mean:.5f})"
            )
        try:
            best = best_take(measured, threshold=threshold)
        except ValueError as refusal:
            for m in measured:
                if (row := rows[m.path]) is not None:
                    recorder.rescore(
                        row,
                        identity_min=m.identity_min,
                        identity_mean=m.identity_mean,
                        status="auto_rejected",
                        embedding_model=embedder.model,
                    )
            # Refusing here is the point: the sync below costs more than a take and
            # cannot rescue one the gate will refuse on identity.
            raise SystemExit(f"no usable take — {refusal}") from refusal
        for m in measured:
            if (row := rows[m.path]) is not None:
                recorder.rescore(
                    row,
                    identity_min=m.identity_min,
                    identity_mean=m.identity_mean,
                    status="ready" if m.path == best.path else "auto_rejected",
                    embedding_model=embedder.model,
                )
        print(
            f"  picked {best.path.name} — swing {best.roll_swing_deg:.1f} deg, "
            f"drift {best.roll_drift_deg:+.1f}, ends {best.roll_return_deg:+.1f} from start"
        )
        if (
            len([m for m in measured if m.would_pass_gate(threshold=threshold, min_coverage=0.6)])
            == 1
        ):
            print("    (only one take passed identity, so swing was not actually chosen)")
        # Copied, not moved: the numbered file is what `--skip-generate` looks for.
        clip.write_bytes(best.path.read_bytes())
        chosen_swing, chosen_drift = best.roll_swing_deg, best.roll_drift_deg

    if chosen_swing is None:
        remeasured = measure(
            clip, embedder._detector, embedder._predictor, embedder=embedder, reference=reference
        )
        chosen_swing, chosen_drift = remeasured.roll_swing_deg, remeasured.roll_drift_deg

    # --------------------------------------------------------------- voice --
    line_audio = args.out / "line.mp3"
    if not (args.skip_generate and line_audio.is_file()):
        paid.voice(
            "single",
            slot=("voice", "primary"),
            text=SHOT["line"],
            voice_id=str(config.persona.persona.voice.voice_id),
            storage_key=key_for(persona_id, "voice", f"{tag}-line.mp3"),
            call=partial(
                speak_once, client, voice_slot, config.persona.persona.voice, SHOT["line"]
            ),
            local=line_audio,
        )
    print(f"voice       {line_audio.name}")

    # ------------------------------------------------------------ lip sync --
    synced = args.out / "synced.mp4"
    decision = should_lip_sync(face_forward=True, has_dialogue=True)
    print(f"lip sync    {decision.reason}")
    if not (args.skip_generate and synced.is_file()):
        padded = pad_to(line_audio, duration_of(clip), args.out / "line_padded.mp3")
        # Derived from artefacts already paid for and stored, so these two uploads are
        # not paid calls: the provider reads its inputs from them.
        video_key = key_for(persona_id, "take", f"{tag}-picked.mp4")
        audio_key = key_for(persona_id, "voice", f"{tag}-padded.mp3")
        storage.put(video_key, clip.read_bytes(), content_type="video/mp4", overwrite=True)
        storage.put(audio_key, padded.read_bytes(), content_type="audio/mpeg", overwrite=True)
        # A sync whose inputs the provider failed to fetch is worth one more attempt with
        # fresh URLs. Each attempt is its own paid call.
        for sync_attempt in (1, 2):
            try:
                synced_row, _ = paid.take(
                    "single",
                    slot=("lipsync", "primary"),
                    keyframe=frame_row,
                    prompt=SHOT["line"],
                    params={"kind": "lipsync", "source": video_key},
                    duration_s=float(seconds),
                    # Billed per second of the clip, rounded UP: a 5.2 s take is six
                    # seconds on the invoice (measured 2026-12-17, $0.60 against the
                    # $0.50 this recorded). Padding makes the audio as long as the clip.
                    units=Decimal(math.ceil(duration_of(clip))),
                    storage_key=key_for(persona_id, "take", f"{tag}-synced-{sync_attempt}.mp4"),
                    call=partial(
                        lip_sync_once,
                        client,
                        model=str(sync_slot.model),
                        video_url=storage.presign_get(video_key, expires_in=3600),
                        audio_url=storage.presign_get(audio_key, expires_in=3600),
                        base=dict((sync_slot.request or {}).get("base") or {}),
                    ),
                    local=synced,
                )
            except ProviderError as exc:
                if sync_attempt == 2 or not is_fetch_failure(exc):
                    raise
                print("  lip sync  provider could not fetch its inputs; one more attempt")
                continue
            recorder.rescore(synced_row, identity_min=None, identity_mean=None, status="ready")
            break

    # ---------------------------------------------------------- disclosure --
    final = apply_disclosure(
        synced, args.out / "final.mp4", overlay=config.persona.persona.disclosure.overlay
    )
    print(f"disclosed   {final.path.name}")

    # --------------------------------------------------------------- captions --
    # Shorts are watched muted, so an uncaptioned piece is one most viewers never hear.
    # Burned in AFTER the disclosure, and `burn_in` refuses if the caption band would sit
    # over the overlay: a caption painted across the disclosure leaves it in the file and
    # takes it away from the viewer.
    cues = split_into_cues(SHOT["line"], float(duration_of(final.path)))
    srt = write_srt(cues, args.out / "captions.srt")
    captioned = burn_in(
        final,
        cues,
        args.out / "final_captioned.mp4",
        overlay=config.persona.persona.disclosure.overlay,
    )
    print(f"captions    {captioned.path.name} ({len(cues)} cues) + {srt.name}")

    # ----------------------------------------------------------- signing --
    # Every finished piece, not only the approved ones (owner's decision,
    # 2026-10-15). The manifest records what made the file and when; it does not
    # claim anybody approved it, and publication still needs a named human. There
    # is no flag to skip this: a missing certificate is an error with a one-line
    # remedy, not a reason to ship something unsigned.
    signed = sign(
        captioned,
        args.out / "final_signed.mp4",
        creds=signing,
        title="Mollie — " + SHOT["line"][:40],
        persona_name=str(config.persona.persona.name),
        ingredients=[
            str(edit_slot.model),
            str(video_slot.model),
            str(voice_slot.model),
            str(sync_slot.model),
        ],
    )
    state = "self-signed" if not signed.trusted_chain else "trusted chain"
    print(f"signed      {signed.path.name}  ({state}; valid, not trusted — A9)")

    # ------------------------------------------------------------- the gate --
    verdict = assess(
        [
            ShotUnderTest(
                name="single",
                path=captioned.path,
                speaks=True,
                audio_source="voice",
                # This IS the shot the video threshold was calibrated on.
                framing="talking_head",
            )
        ],
        reference=reference,
        embedder=embedder,
        calibration=VideoCalibration.from_look(config.persona.persona.look),
        disclosed=True,
        captioned=True,
        roll_swing_deg=chosen_swing,
        roll_drift_deg=chosen_drift,
    )
    print("\n" + "=" * 70)
    print(verdict.report())
    print("=" * 70)
    recorder.finish(status="assembled" if verdict.accepted else "review")
    return 0 if verdict.accepted else 1


if __name__ == "__main__":
    sys.exit(main())

"""The gate that should have caught the regressions the owner caught instead.

Two real defects reached him because nothing between the render and his screen said no:
swapping the lip-sync model took identity from zero frames below threshold to nine of
ten, and the sound-effects model put an invented voice into a shot. Both are BLOCKING
rules here now.

The REVIEW findings matter as much. A gate that reports only what it happens to check
teaches people that a pass means "good", and the next defect lands in whatever it does
not look at — so it says out loud that it cannot judge continuity or lip sync.
"""

from __future__ import annotations

from functools import partial
from pathlib import Path
from typing import Any, cast

import numpy as np
import pytest

from app.pipeline.acceptance import (
    Finding,
    Severity,
    ShotUnderTest,
    StillScreen,
    Verdict,
    VideoCalibration,
    assess,
    best_still,
    screen_still,
    short_side_px,
)
from app.pipeline.artefacts import SeamReading
from scripts.spike.frames import FfmpegFrames

REAL_SHORT_SIDE = short_side_px

#: The population the gate tests judge against: the real one in config/persona.yaml.
CAL = VideoCalibration(threshold=0.951, framing="talking_head", short_side_px=768, sample_fps=2.0)

#: A face shot in that population. Most tests here are about something other than
#: framing, so they build shots through this and say nothing more about it.
Shot = partial(ShotUnderTest, framing="talking_head")


@pytest.fixture(autouse=True)
def _clips_are_the_calibrated_size(monkeypatch: pytest.MonkeyPatch) -> None:
    """The fake paths these tests pass have no frame to measure; say they are 768."""
    import app.pipeline.acceptance as module

    monkeypatch.setattr(module, "short_side_px", lambda _path: 768)


def _verdict(*findings: Finding) -> Verdict:
    return Verdict(findings=list(findings))


# --------------------------------------------------------------- verdicts --
def test_blocking_findings_refuse_the_piece() -> None:
    verdict = _verdict(Finding(Severity.BLOCKING, "identity", "not her"))
    assert verdict.accepted is False
    assert "REFUSED" in verdict.report()


def test_review_findings_do_not_refuse_but_are_reported() -> None:
    """A gate cannot judge continuity; it must not pretend the piece is finished."""
    verdict = _verdict(Finding(Severity.REVIEW, "continuity", "wardrobe unchecked"))
    assert verdict.accepted is True
    assert "ACCEPTED" in verdict.report()
    assert "continuity" in verdict.report()
    assert verdict.review


def test_the_report_names_every_finding() -> None:
    verdict = _verdict(
        Finding(Severity.BLOCKING, "a", "one"),
        Finding(Severity.REVIEW, "b", "two"),
    )
    report = verdict.report()
    assert "a" in report and "b" in report
    assert "1 blocking" in report and "1 for review" in report


# ------------------------------------------------------------ audio rules --
def test_sfx_on_a_shot_with_a_visible_face_is_blocking(monkeypatch: pytest.MonkeyPatch) -> None:
    """The regression that reached the owner.

    mmaudio is conditioned on the video and invents speech when it sees a person,
    whatever the prompt asked for. This is provenance rather than detection because
    finding a voice in a waveform is far less reliable than knowing which stage made it.
    """
    import app.pipeline.acceptance as module

    monkeypatch.setattr(module, "_has_audio", lambda _p: True)
    monkeypatch.setattr(
        FfmpegFrames, "extract", lambda self, clip, dest, fps: [Path("f1.png")] * 10
    )
    monkeypatch.setattr(
        module, "read_still", lambda path, embedder: type("R", (), {"embedding": np.ones(128)})()
    )
    monkeypatch.setattr(module, "cosine", lambda a, b: 0.99)

    verdict = assess(
        [Shot("broll", Path("b.mp4"), speaks=False, audio_source="sfx")],
        reference=cast(Any, np.ones(128)),
        embedder=cast(Any, object()),
        calibration=CAL,
        disclosed=True,
    )
    rules = [f.rule for f in verdict.blocking]
    assert any("audio provenance" in r for r in rules), verdict.report()


def test_a_speaking_shot_must_get_its_audio_from_the_voice_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import app.pipeline.acceptance as module

    monkeypatch.setattr(module, "_has_audio", lambda _p: True)
    monkeypatch.setattr(
        FfmpegFrames, "extract", lambda self, clip, dest, fps: [Path("f1.png")] * 10
    )
    monkeypatch.setattr(
        module, "read_still", lambda path, embedder: type("R", (), {"embedding": np.ones(128)})()
    )
    monkeypatch.setattr(module, "cosine", lambda a, b: 0.99)

    verdict = assess(
        [Shot("talk", Path("t.mp4"), speaks=True, audio_source="none")],
        reference=cast(Any, np.ones(128)),
        embedder=cast(Any, object()),
        calibration=CAL,
        disclosed=True,
    )
    assert not verdict.accepted


# --------------------------------------------------------------- identity --
def test_frames_below_threshold_are_blocking(monkeypatch: pytest.MonkeyPatch) -> None:
    """The lip-sync swap regression: nine of ten frames below, shipped anyway."""
    import app.pipeline.acceptance as module

    monkeypatch.setattr(module, "_has_audio", lambda _p: True)
    monkeypatch.setattr(FfmpegFrames, "extract", lambda self, clip, dest, fps: [Path("f.png")] * 10)
    monkeypatch.setattr(
        module, "read_still", lambda path, embedder: type("R", (), {"embedding": np.ones(128)})()
    )
    monkeypatch.setattr(module, "cosine", lambda a, b: 0.944)

    verdict = assess(
        [Shot("talk", Path("t.mp4"), speaks=True, audio_source="voice")],
        reference=cast(Any, np.ones(128)),
        embedder=cast(Any, object()),
        calibration=CAL,
        disclosed=True,
    )
    assert not verdict.accepted
    assert any("identity" in f.rule for f in verdict.blocking)


def test_thin_face_coverage_is_refused_not_merely_flagged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A golf swing scored 1 frame in 10 and read as "passes every frame".

    This assertion was inverted on 2026-10-01, deliberately. It originally required thin
    coverage to be REVIEW and the piece to be ACCEPTED, reasoning that "cannot say" is
    not "wrong". Five pass-rate runs showed where that leads: four ACCEPTED verdicts in
    which identity had never been measured — one with no detectable face in any frame —
    against one REFUSED, the only run that could be measured. The gate reported 80% for
    a pipeline whose verified rate was zero of one.

    So an unmeasurable identity now blocks. REVIEW is kept for what no measurement could
    settle, like lip sync; it is not a place to put the measurement that failed to
    happen.
    """
    import app.pipeline.acceptance as module

    calls = {"n": 0}

    def _read(path, embedder):
        calls["n"] += 1
        has_face = calls["n"] <= 1
        return type("R", (), {"embedding": np.ones(128) if has_face else None})()

    monkeypatch.setattr(module, "_has_audio", lambda _p: True)
    monkeypatch.setattr(FfmpegFrames, "extract", lambda self, clip, dest, fps: [Path("f.png")] * 10)
    monkeypatch.setattr(module, "read_still", _read)
    monkeypatch.setattr(module, "cosine", lambda a, b: 0.99)

    verdict = assess(
        [Shot("swing", Path("s.mp4"), speaks=False, audio_source="none")],
        reference=cast(Any, np.ones(128)),
        embedder=cast(Any, object()),
        calibration=CAL,
        disclosed=True,
    )
    assert not verdict.accepted, (
        "a shot whose identity could not be measured was accepted — this is the exact "
        "verdict that reported an 80% pass rate for an unverified pipeline"
    )
    identity = [f for f in verdict.blocking if "identity" in f.rule]
    assert identity, verdict.report()
    assert "cannot say" in identity[0].detail


def test_no_face_at_all_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    """Run 3 of the pass-rate battery was ACCEPTED with no detectable face in any frame.

    Zero coverage is the strongest case for refusing, not a special case for passing: the
    gate has seen nothing of the person it exists to verify.
    """
    import app.pipeline.acceptance as module

    monkeypatch.setattr(module, "_has_audio", lambda _p: True)
    monkeypatch.setattr(FfmpegFrames, "extract", lambda self, clip, dest, fps: [Path("f.png")] * 10)
    monkeypatch.setattr(
        module, "read_still", lambda path, embedder: type("R", (), {"embedding": None})()
    )

    verdict = assess(
        [Shot("blind", Path("b.mp4"), speaks=False, audio_source="none")],
        reference=cast(Any, np.ones(128)),
        embedder=cast(Any, object()),
        calibration=CAL,
        disclosed=True,
    )
    assert not verdict.accepted, verdict.report()
    assert any("cannot vouch" in f.detail for f in verdict.blocking), verdict.report()


# ------------------------------------------------------------- disclosure --
def test_an_undisclosed_piece_is_refused() -> None:
    verdict = assess(
        [],
        reference=cast(Any, np.ones(128)),
        embedder=cast(Any, object()),
        calibration=CAL,
        disclosed=False,
    )
    assert not verdict.accepted
    assert any("disclosure" in f.rule for f in verdict.blocking)


# -------------------------------------------- what it admits it cannot do --
def test_a_multi_shot_piece_always_raises_continuity_for_review() -> None:
    """Wardrobe, hair, height and time of day drifted in every multi-shot piece and
    none of it is measured here. Silence would imply it had been checked."""
    verdict = assess(
        [],
        reference=cast(Any, np.ones(128)),
        embedder=cast(Any, object()),
        calibration=CAL,
        disclosed=True,
    )
    assert not verdict.review, "a zero-shot piece has no continuity to review"


def _clean_seam() -> SeamReading:
    return SeamReading(axis="horizontal", index=0, coverage=0.0, isolation=0.0, score=0.0)


def test_a_seamed_keyframe_is_refused_however_well_it_scores_on_identity() -> None:
    """The keyframe that shipped: it scored 0.98756 on identity and had a pasted
    rectangle across its lower third. Identity cannot see a seam, so only this can."""
    import app.pipeline.acceptance as module

    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(
        module, "read_still", lambda path, embedder: type("R", (), {"embedding": np.ones(128)})()
    )
    monkeypatch.setattr(module, "cosine", lambda a, b: 0.98756)
    monkeypatch.setattr(
        module,
        "scan_for_seams",
        lambda path: SeamReading(
            axis="horizontal", index=961, coverage=0.197, isolation=201.0, score=9.83
        ),
    )
    screen = screen_still(
        Path("keyframe.png"),
        reference=cast(Any, np.ones(128)),
        embedder=cast(Any, object()),
        threshold=0.9619,
    )
    monkeypatch.undo()
    assert screen.score == pytest.approx(0.98756)
    assert screen.seamed
    assert not screen.passes, "identity passed, so only the seam can have refused it"


def test_a_still_that_cannot_be_scanned_does_not_pass() -> None:
    """ADR 0012 in a third place: if the seam cannot be checked, the keyframe cannot be
    vouched for."""
    screen = screen_still(
        Path("does-not-exist.png"),
        reference=cast(Any, np.ones(128)),
        embedder=cast(Any, object()),
        threshold=0.9619,
    )
    assert not screen.passes


def test_best_still_will_not_pick_a_seamed_candidate() -> None:
    """It scores higher on identity and is still the wrong one to build on."""
    seamed = StillScreen(
        path=Path("seamed.png"),
        score=0.99,
        passes=False,
        seam=SeamReading(axis="horizontal", index=961, coverage=0.2, isolation=200.0, score=9.8),
    )
    clean = StillScreen(path=Path("clean.png"), score=0.97, passes=True, seam=_clean_seam())
    assert best_still([seamed, clean]).path == clean.path


def test_an_off_identity_keyframe_is_caught_before_the_chain_below_it() -> None:
    """The finding from the first single-shot run, as a test.

    The keyframe scored 0.94753 against a 0.9619 still threshold and the piece was
    refused at the end for an identity failure that was already in its first frame.
    Screening here costs $0.07 a candidate where the chain underneath costs $0.83.
    """
    import app.pipeline.acceptance as module

    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(
        module, "read_still", lambda path, embedder: type("R", (), {"embedding": np.ones(128)})()
    )
    monkeypatch.setattr(module, "cosine", lambda a, b: 0.94753)
    # A stand-in path, so the seam scan is stubbed clean: this test is about identity,
    # and the seam has its own tests below.
    monkeypatch.setattr(module, "scan_for_seams", lambda path: _clean_seam())
    screen = screen_still(
        Path("keyframe.png"),
        reference=cast(Any, np.ones(128)),
        embedder=cast(Any, object()),
        threshold=0.9619,
    )
    monkeypatch.undo()

    assert not screen.passes
    assert screen.score == pytest.approx(0.94753)


def test_the_best_keyframe_is_returned_even_when_none_passed() -> None:
    """The spread is the finding.

    Four candidates all landing near 0.947 says the prompt is off-identity; one low
    draw among three passes says that draw was unlucky. A bare refusal says neither,
    so the caller gets the best one and reports the rest.
    """
    screens = [
        StillScreen(Path("a.png"), 0.9470, False),
        StillScreen(Path("b.png"), 0.9482, False),
        StillScreen(Path("c.png"), 0.9461, False),
    ]
    assert best_still(screens).path.name == "b.png"


def test_a_keyframe_with_no_detectable_face_cannot_be_chosen() -> None:
    """An unscorable candidate is not a low-scoring one, and must not win by default."""
    with pytest.raises(ValueError, match="detectable face"):
        best_still([StillScreen(Path("x.png"), float("nan"), False)])


# ------------------------------------------------------- per-shot expectations --
def _patch(monkeypatch: pytest.MonkeyPatch, *, score: float | None, frames: int = 10) -> None:
    import app.pipeline.acceptance as module

    monkeypatch.setattr(module, "_has_audio", lambda _p: True)
    monkeypatch.setattr(
        FfmpegFrames, "extract", lambda self, clip, dest, fps: [Path("f.png")] * frames
    )
    monkeypatch.setattr(
        module,
        "read_still",
        lambda path, embedder: type(
            "R", (), {"embedding": None if score is None else np.ones(128)}
        )(),
    )
    if score is not None:
        monkeypatch.setattr(module, "cosine", lambda a, b: score)


def _assess(shots: list[ShotUnderTest]) -> Verdict:
    return assess(
        shots,
        reference=cast(Any, np.ones(128)),
        embedder=cast(Any, object()),
        calibration=CAL,
        disclosed=True,
    )


def test_a_shot_with_no_face_by_design_is_not_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    """A cutaway she is not in has no identity to verify, and refusing it refuses b-roll.

    Narrowed 2026-10-01. This originally used a down-the-line shot OF HER as the example of
    a legitimate no-face shot, and that turned out to be the dangerous case rather than the
    safe one: the render came back as a different woman and nothing could tell. A shot she
    is not in is the safe case, and `persona_present=False` is what says so.
    """
    _patch(monkeypatch, score=None)
    verdict = _assess(
        [
            Shot("explain", Path("1.mp4"), speaks=True, audio_source="voice"),
            Shot(
                "ball_on_the_green",
                Path("4.mp4"),
                speaks=False,
                audio_source="none",
                face_expected=False,
                persona_present=False,
            ),
        ]
    )
    assert not any("ball_on_the_green" in f.rule for f in verdict.blocking), verdict.report()


def test_a_stranger_in_a_no_face_shot_still_blocks(monkeypatch: pytest.MonkeyPatch) -> None:
    """Not 'is this her' but 'is someone here who should not be'.

    A face that turns up in a cutaway and scores below threshold is a stranger in the
    piece, which is worse than no face at all.
    """
    _patch(monkeypatch, score=0.88)
    verdict = _assess(
        [
            Shot(
                "cutaway",
                Path("4.mp4"),
                speaks=False,
                audio_source="none",
                face_expected=False,
                persona_present=False,
            ),
            Shot("explain", Path("1.mp4"), speaks=True, audio_source="voice"),
        ]
    )
    assert any("not her is on screen" in f.detail for f in verdict.blocking), verdict.report()


def test_a_face_forward_shot_that_lost_her_face_still_blocks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`face_expected` is declared by the shot list, never inferred from the footage.

    Inferring it would let the generator choose what it is allowed to fail at: a
    face-forward take that drifted until no face was detectable would be reclassified as
    b-roll and pass.
    """
    _patch(monkeypatch, score=None)
    verdict = _assess([Shot("explain", Path("1.mp4"), speaks=True, audio_source="voice")])
    assert any("cannot vouch" in f.detail for f in verdict.blocking), verdict.report()


def test_a_piece_where_no_shot_verifies_identity_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Per-shot permissiveness must not let the whole piece escape verification."""
    _patch(monkeypatch, score=None)
    verdict = _assess(
        [
            Shot("a", Path("a.mp4"), speaks=False, audio_source="none", face_expected=False),
            Shot("b", Path("b.mp4"), speaks=False, audio_source="none", face_expected=False),
        ]
    )
    assert any("never checked anywhere" in f.detail for f in verdict.blocking), verdict.report()


def test_a_shot_containing_her_without_a_face_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    """The hole that shipped a different woman.

    A down-the-line swing shows her prominently — hair, build, posture, clothes — and no
    face. `face_expected=False` switched identity checking off on a shot entirely about
    her, and the render came back as someone else. The owner's verdict: "not her."

    The scorer reads faces. Nothing measures hair or build, so this combination cannot be
    vouched for by any means the pipeline has, and the honest answer is to refuse it.
    """
    _patch(monkeypatch, score=None)
    verdict = _assess(
        [
            Shot("explain", Path("1.mp4"), speaks=True, audio_source="voice"),
            Shot(
                "down_the_line",
                Path("2.mp4"),
                speaks=False,
                audio_source="none",
                face_expected=False,
                persona_present=True,
            ),
        ]
    )
    assert any("no verifiable face" in f.detail for f in verdict.blocking), verdict.report()


def test_a_shot_she_is_not_in_is_still_allowed(monkeypatch: pytest.MonkeyPatch) -> None:
    """A ball on a green has no identity to verify, and refusing it would refuse b-roll."""
    _patch(monkeypatch, score=None)
    verdict = _assess(
        [
            Shot("explain", Path("1.mp4"), speaks=True, audio_source="voice"),
            Shot(
                "ball",
                Path("4.mp4"),
                speaks=False,
                audio_source="none",
                face_expected=False,
                persona_present=False,
            ),
        ]
    )
    assert not any("ball" in f.rule for f in verdict.blocking), verdict.report()


# ------------------------------------------------------------------- golf --
# The owner's report: "we're generating videos where she is hitting a full swing golf
# shot from around 30 yards away from the green." The prompt said waist height. The gate
# said ACCEPTED, because swing length was measured nowhere.
class _Pose:
    """A pose source returning a fixed series, so the gate can be tested without weights."""

    def __init__(self, *heights: float, empty: int = 0) -> None:
        from tests.app.test_pipeline_swing import frame_with_hands_at

        self._frames = [frame_with_hands_at(h) for h in heights]
        if empty:
            from app.pipeline.swing import PoseFrame

            self._frames += [PoseFrame() for _ in range(empty)]

    def frames(self, video: Path) -> list[Any]:
        return list(self._frames)


def _golf_shot(**kwargs: Any) -> ShotUnderTest:
    return Shot("pitch", Path("p.mp4"), speaks=False, audio_source="none", **kwargs)


def _assess_golf(shot: ShotUnderTest, monkeypatch: pytest.MonkeyPatch, **kwargs: Any) -> Verdict:
    import app.pipeline.acceptance as module

    monkeypatch.setattr(module, "_has_audio", lambda _p: False)
    monkeypatch.setattr(FfmpegFrames, "extract", lambda self, clip, dest, fps: [Path("f.png")] * 10)
    monkeypatch.setattr(
        module, "read_still", lambda path, embedder: type("R", (), {"embedding": np.ones(128)})()
    )
    monkeypatch.setattr(module, "cosine", lambda a, b: 0.99)
    return assess(
        [shot],
        reference=cast(Any, np.ones(128)),
        embedder=cast(Any, object()),
        calibration=CAL,
        disclosed=True,
        **kwargs,
    )


def test_a_declared_swing_with_nothing_to_measure_it_is_blocking(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ADR 0012 in a second dimension: a swing nobody measured is not a pass."""
    verdict = _assess_golf(_golf_shot(swing="pitch"), monkeypatch)
    assert not verdict.accepted
    assert any("swing" in f.rule for f in verdict.blocking), verdict.report()


def test_a_full_swing_declared_as_a_pitch_is_blocking(monkeypatch: pytest.MonkeyPatch) -> None:
    """The exact defect: 1.68 measured on a shot whose prompt said waist height."""
    verdict = _assess_golf(
        _golf_shot(swing="pitch"), monkeypatch, pose=_Pose(0.1, 0.9, 1.68, 0.6, 0.1)
    )
    assert not verdict.accepted
    detail = " ".join(f.detail for f in verdict.blocking)
    assert "shoulder line" in detail, verdict.report()


def test_a_pitch_that_is_actually_a_pitch_passes(monkeypatch: pytest.MonkeyPatch) -> None:
    verdict = _assess_golf(
        _golf_shot(swing="pitch"), monkeypatch, pose=_Pose(0.0, 0.3, 0.5, 0.2, 0.0)
    )
    assert verdict.accepted, verdict.report()
    assert not any("swing" in f.rule for f in verdict.findings)


def test_a_shot_that_declares_no_swing_is_not_checked(monkeypatch: pytest.MonkeyPatch) -> None:
    """Talking to camera and cutaways have no backswing to be wrong about."""
    verdict = _assess_golf(_golf_shot(), monkeypatch)
    assert not any("swing" in f.rule for f in verdict.findings), verdict.report()


def test_a_swing_shot_with_no_detectable_pose_is_blocking(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    verdict = _assess_golf(_golf_shot(swing="pitch"), monkeypatch, pose=_Pose(empty=20))
    assert not verdict.accepted
    assert any("swing" in f.rule for f in verdict.blocking), verdict.report()


def test_thin_pose_coverage_is_blocking_rather_than_a_pass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two measured frames out of twenty is 'cannot say', and missing the top of the
    backswing understates it — the direction that lets a full swing through."""
    verdict = _assess_golf(_golf_shot(swing="pitch"), monkeypatch, pose=_Pose(0.2, 0.3, empty=18))
    assert not verdict.accepted
    assert any("swing" in f.rule for f in verdict.blocking), verdict.report()


def test_a_swing_longer_than_asked_but_below_the_shoulder_line_is_review(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only the shoulder line is anchored, so the band below it cannot refuse."""
    verdict = _assess_golf(_golf_shot(swing="pitch"), monkeypatch, pose=_Pose(0.1, 0.5, 0.85, 0.4))
    assert verdict.accepted, verdict.report()
    assert any("swing" in f.rule for f in verdict.review), verdict.report()


def test_a_full_swing_that_never_reaches_the_shoulders_is_review(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The mirror fault, read off the same anchor. REVIEW because a clip cut before the
    top of the backswing is a legitimate framing and this cannot tell them apart."""
    verdict = _assess_golf(_golf_shot(swing="full"), monkeypatch, pose=_Pose(0.1, 0.4, 0.7, 0.3))
    assert verdict.accepted, verdict.report()
    assert any("swing" in f.rule for f in verdict.review), verdict.report()


def test_every_piece_with_shots_admits_the_golf_is_unmeasured() -> None:
    """ACCEPTED has twice been read as "the golf is right" when nothing checked it.

    Swing length is measured (ADR 0016); bags on the green, flag count, hole position
    and whether the club strikes the ball before the ball moves are not. `golf.py` reads
    the PROMPT, so the cutaway whose prompt said only "nobody is in the frame" came back
    with a bag and a trolley parked on the putting surface and passed.
    """
    verdict = assess(
        [],
        reference=cast(Any, np.ones(128)),
        embedder=cast(Any, object()),
        calibration=CAL,
        disclosed=True,
    )
    assert not any("golf content" in f.rule for f in verdict.review)


# ------------------------------------------------- frames of the wrong clip --
def _encode(path: Path, seconds: int) -> Path:
    import subprocess

    subprocess.run(
        [
            "ffmpeg", "-nostdin", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", f"testsrc=size=64x64:rate=10:duration={seconds}",
            "-f", "lavfi", "-i", f"anullsrc=r=44100:cl=mono:d={seconds}",
            "-shortest", "-pix_fmt", "yuv420p", str(path),
        ],
        check=True,
    )  # fmt: skip
    return path


def test_the_gate_scores_only_the_clip_it_was_given(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Judging a short shot after a long one of the same name must not reuse frames.

    Found 2026-12-08. `assess` extracted to a fixed /tmp/acceptance_<shot name> and never
    cleared it, so frames past the end of the new clip were the previous clip's and were
    scored as this one's. Real ffmpeg, because the bug lived in what was left on disk and
    a stubbed extractor cannot leave anything.
    """
    import shutil

    import app.pipeline.acceptance as module

    if shutil.which("ffmpeg") is None:
        pytest.skip("ffmpeg not available")

    read: list[Path] = []

    def reading(path: Path, embedder: object) -> object:
        read.append(path)
        return type("R", (), {"embedding": np.ones(128)})()

    monkeypatch.setattr(module, "read_still", reading)
    monkeypatch.setattr(module, "cosine", lambda a, b: 0.99)

    def judge(clip: Path) -> int:
        read.clear()
        assess(
            [Shot("setup", clip, speaks=True, audio_source="voice")],
            reference=cast(Any, np.ones(128)),
            embedder=cast(Any, object()),
            calibration=CAL,
            disclosed=True,
        )
        return len(read)

    long_count = judge(_encode(tmp_path / "long.mp4", 5))
    short_count = judge(_encode(tmp_path / "short.mp4", 2))
    assert long_count >= 9
    assert short_count <= 5, (
        f"a 2-second clip at 2 fps has about 4 frames; the gate read {short_count}, so "
        f"it is scoring frames left behind by the 5-second clip judged before it"
    )
    # And nothing is left behind for the next piece to trip over.
    assert not any(path.exists() for path in read)


# ------------------------------------------ a threshold is for one population --
def _judge(
    monkeypatch: pytest.MonkeyPatch, shot: ShotUnderTest, *, size: int | None, score: float = 0.99
) -> Verdict:
    import app.pipeline.acceptance as module

    monkeypatch.setattr(module, "_has_audio", lambda _p: True)
    monkeypatch.setattr(FfmpegFrames, "extract", lambda self, clip, dest, fps: [Path("f.png")] * 10)
    monkeypatch.setattr(
        module, "read_still", lambda path, embedder: type("R", (), {"embedding": np.ones(128)})()
    )
    monkeypatch.setattr(module, "cosine", lambda a, b: score)
    monkeypatch.setattr(module, "short_side_px", lambda _path: size)
    return assess(
        [shot],
        reference=cast(Any, np.ones(128)),
        embedder=cast(Any, object()),
        calibration=CAL,
        disclosed=True,
        captioned=True,
    )


def _identity(verdict: Verdict) -> list[str]:
    return [f.detail for f in verdict.blocking if "identity" in f.rule]


def test_a_shot_inside_the_calibrated_population_is_judged_and_passes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The known-good case: without it, every test below could pass on a gate that
    refuses everything."""
    shot = ShotUnderTest(
        "talk", Path("t.mp4"), speaks=True, audio_source="voice", framing="talking_head"
    )
    assert _identity(_judge(monkeypatch, shot, size=768)) == []


def test_a_1080_shot_is_not_scored_against_a_768_threshold(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The bunker run, 2026-10-15. Six takes "failed" a bar never measured for them.

    Scores are set well ABOVE the threshold here on purpose: the refusal is not "she
    scored low", it is "this number does not apply", and it must hold in both
    directions. A wide shot that happens to clear a talking-head bar is not verified
    either.
    """
    shot = ShotUnderTest(
        "setup", Path("s.mp4"), speaks=True, audio_source="voice", framing="talking_head"
    )
    (detail,) = _identity(_judge(monkeypatch, shot, size=1078, score=0.99))
    assert "1078px" in detail and "calibrated on talking_head" in detail


def test_a_different_framing_is_not_scored_against_this_threshold(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    shot = ShotUnderTest(
        "address", Path("a.mp4"), speaks=True, audio_source="voice", framing="full_body"
    )
    (detail,) = _identity(_judge(monkeypatch, shot, size=768))
    assert "full_body shot" in detail


def test_a_face_shot_with_no_declared_framing_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Undeclared is not "the default". Nobody said, so nothing can be matched."""
    shot = ShotUnderTest("x", Path("x.mp4"), speaks=True, audio_source="voice")
    (detail,) = _identity(_judge(monkeypatch, shot, size=768))
    assert "does not declare this shot's framing" in detail


def test_a_clip_whose_size_cannot_be_read_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    shot = ShotUnderTest(
        "talk", Path("t.mp4"), speaks=True, audio_source="voice", framing="talking_head"
    )
    (detail,) = _identity(_judge(monkeypatch, shot, size=None))
    assert "could not be read" in detail


def test_the_calibration_accepts_its_own_clips_and_not_the_next_tier() -> None:
    """Measured 2026-12-08 from the clips themselves: the calibration-day takes have a
    768px short side and the bunker takes 1078px."""
    assert CAL.covers_size(768)
    assert CAL.covers_size(752)  # an encoder rounding to a multiple of 16
    assert not CAL.covers_size(1078)
    assert not CAL.covers_size(480)


def test_the_real_frame_size_is_read_from_the_file(tmp_path: Path) -> None:
    import shutil

    if shutil.which("ffprobe") is None:
        pytest.skip("ffprobe not available")
    # The real function, captured at import: the autouse fixture above replaces the
    # module attribute, and this is the one test that must not see the stand-in.
    assert REAL_SHORT_SIDE(_encode(tmp_path / "c.mp4", 1)) == 64
    assert REAL_SHORT_SIDE(tmp_path / "missing.mp4") is None


def test_a_video_threshold_without_its_population_does_not_load() -> None:
    from pydantic import ValidationError

    from app.config.schema import PersonaLook

    with pytest.raises(ValidationError, match="threshold_video_population"):
        PersonaLook(status="decided", identity_threshold_video=0.951)


def test_the_configured_calibration_is_the_one_that_was_measured() -> None:
    from app.config import load_all

    real = VideoCalibration.from_look(load_all().persona.persona.look)
    assert (real.threshold, real.framing, real.short_side_px, real.sample_fps) == (
        0.951,
        "talking_head",
        768,
        2.0,
    )

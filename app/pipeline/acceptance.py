"""Does this piece pass? One gate, run after every change.

Every regression in this pipeline so far reached the owner because nothing between the
render and him said no. Swapping the lip-sync model took identity from zero frames below
threshold to nine of ten, and the sound-effects model put an invented voice back into a
shot — both shipped, both found by a human watching. That is not a process; it is a
person doing a machine's job.

So this refuses a piece on what can be measured, and — just as importantly — **says out
loud what it cannot measure**, rather than passing in silence and implying the rest is
fine. A gate that only reports what it happens to check teaches people that a pass means
"good", and the next defect will be in whatever it does not look at.

Two severities, and the difference is real:

- `BLOCKING` — the piece does not go out. This covers two cases, not one: measured and
  wrong, **and** not measurable at all where the measurement is the point. Unverifiable
  identity blocks. A gate cannot vouch for a face it could not see.
- `REVIEW` — a human must judge this, and no measurement could have. Lip sync is the
  honest example: whether a mouth matches words is not recoverable from frames at any
  sampling rate. Not a warning to skim past; an unreviewed REVIEW is an unfinished check.

**The distinction was learned the hard way.** Identity coverage was first implemented as
REVIEW, on the reasoning that "cannot say" is not "wrong". Over five pass-rate runs on
2026-10-01 that reasoning produced four ACCEPTED verdicts in which identity had never
been measured — one with no detectable face in a single frame — against one REFUSED, the
only run where identity *could* be measured. The gate was reporting an 80% pass rate for
a pipeline whose verified pass rate was zero of one. "Cannot say" belongs with the
refusals whenever the thing unsaid is the thing the gate exists to check.
"""

from __future__ import annotations

import subprocess
import tempfile
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import ClassVar

from app.config.schema import PersonaLook
from app.identity.embedder import DlibEmbedder, Embedding, cosine
from app.identity.master_set import read_still
from app.pipeline.artefacts import SeamReading
from app.pipeline.artefacts import scan as scan_for_seams
from app.pipeline.swing import MIN_SWING_COVERAGE, PoseSource, SwingKind
from app.pipeline.swing import check as check_swing
from scripts.spike.frames import FfmpegFrames


class Severity(StrEnum):
    BLOCKING = "BLOCKING"
    REVIEW = "REVIEW"


@dataclass(frozen=True)
class Finding:
    severity: Severity
    rule: str
    detail: str


@dataclass(frozen=True)
class VideoCalibration:
    """A video identity threshold, together with the footage it was measured on.

    A threshold is a boundary between two distributions, and it is only a boundary for
    the population those distributions were drawn from. This project applied a threshold
    to a population it was not calibrated on five times (stills to video, a dense sample
    to a sparse-calibrated minimum, portraits to full-body stills, twice more in the
    lip-sync and seam work) and each time the result was a confident wrong answer. The
    sixth was already in progress on 2026-10-15: 0.951 was measured on a 768P
    talking-head shot and applied to 1080P bunker shots, where all six takes "failed".

    So the number does not travel alone. The gate is given this, and a shot outside the
    population is refused as unmeasured rather than scored against a boundary that was
    never drawn for it. That is ADR 0012 (unverifiable is not acceptable) applied to
    the threshold itself.
    """

    threshold: float
    #: What kind of shot the calibration clips were, as the shot list names it.
    framing: str
    #: The short side of the calibration clips, in pixels. "768P" is 768.
    short_side_px: int
    #: The rate the calibration frames were sampled at. The threshold sits just under
    #: the MINIMUM of that sample, and a minimum is an order statistic: sampling more
    #: densely reaches further into the tail (ADR 0012, third calibration error).
    sample_fps: float

    #: How far a clip's short side may sit from the calibrated one. Encoders round to
    #: even or to multiples of 16, so exact equality would refuse the calibration's own
    #: clips; the next resolution tier up (1080) is 40% away and nowhere near this.
    SIZE_TOLERANCE: ClassVar[float] = 0.05

    @classmethod
    def from_look(cls, look: PersonaLook) -> VideoCalibration:
        """The calibration recorded in `config/persona.yaml`. Refuses if there is none."""
        if look.identity_threshold_video is None or look.threshold_video_population is None:
            raise ValueError(
                "persona.look has no identity_threshold_video with its "
                "threshold_video_population, so there is nothing to judge video against"
            )
        population = look.threshold_video_population
        return cls(
            threshold=float(look.identity_threshold_video),
            framing=population.framing,
            short_side_px=population.short_side_px,
            sample_fps=population.sample_fps,
        )

    def covers_size(self, short_side_px: int) -> bool:
        return abs(short_side_px - self.short_side_px) <= self.short_side_px * self.SIZE_TOLERANCE


def short_side_px(video: Path) -> int | None:
    """The short side of a video's frame, read from the file. None if it cannot be read.

    Measured, not declared: the resolution a script asked for is a request, and this
    project has been billed for one resolution while believing it sent another (ADR 0013).
    """
    result = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=width,height",
            "-of",
            "csv=p=0",
            str(video),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    try:
        width, height = (int(part) for part in result.stdout.strip().split(",")[:2])
    except ValueError:
        return None
    return min(width, height)


@dataclass(frozen=True)
class ShotUnderTest:
    """One cut, and what it is supposed to be.

    `audio_source` is provenance, not description: which stage produced the sound. The
    rule below turns on it because detecting a voice in a waveform is unreliable and
    knowing where the audio came from is not.
    """

    name: str
    path: Path
    speaks: bool
    #: "voice" | "sfx" | "none"
    audio_source: str
    #: Whether SHE is in this shot at all, face or not.
    #:
    #: Separate from `face_expected` because the two together are what makes a shot
    #: verifiable, and the pair that is neither is the one that bit. A down-the-line swing
    #: shot shows her prominently — hair, build, posture, clothes — while showing no face,
    #: so `face_expected=False` switched identity checking off on a shot that was entirely
    #: about her. The owner's verdict on the result: "not her."
    #:
    #: The scorer is face-only. Nothing here measures hair, build or posture, so a shot
    #: containing her without a verifiable face cannot be vouched for by any means this
    #: pipeline has. It blocks.
    persona_present: bool = True
    #: Whether her face should be verifiable in this shot at all.
    #:
    #: Declared by the shot list, not inferred from the render, because the two failure
    #: modes are opposite. A face-forward shot with no detectable face is a broken shot and
    #: blocks. A down-the-line shot filmed from behind her, or a cutaway to the ball on the
    #: green, has no face *by design* — refusing it would refuse the brief.
    #:
    #: Inferring this from the footage would let the generator decide what it is allowed to
    #: fail at: a face-forward take that drifted until no face was detectable would be
    #: reclassified as b-roll and pass.
    face_expected: bool = True
    #: How long a backswing this shot is meant to have, or None when it is not a golf
    #: swing at all — talking to camera, a walk, a cutaway to the ball.
    #:
    #: Declared by the shot list for the same reason `face_expected` is: inferring it from
    #: the render would let the generator decide what it is allowed to fail at, and the
    #: whole failure this closes is a render that ignored what the prompt asked for.
    #:
    #: The prompt for the withdrawn shot said "the club goes back to about waist height".
    #: What came back was a full swing from 30 yards, and the gate called it ACCEPTED
    #: because swing length was measured nowhere. The owner caught it by watching.
    swing: SwingKind | None = None
    #: What kind of shot this is for the purpose of identity scoring: "talking_head",
    #: "wide", and so on. Declared by the shot list, like `face_expected`, and compared
    #: with the framing the threshold was calibrated on. None means nobody said, and a
    #: face shot whose framing nobody declared cannot be matched to a calibration.
    framing: str | None = None


@dataclass
class Verdict:
    findings: list[Finding] = field(default_factory=list)

    @property
    def blocking(self) -> list[Finding]:
        return [f for f in self.findings if f.severity is Severity.BLOCKING]

    @property
    def review(self) -> list[Finding]:
        return [f for f in self.findings if f.severity is Severity.REVIEW]

    @property
    def accepted(self) -> bool:
        """Measured faults only. A piece with REVIEW items is not finished, but this
        gate is not the thing that finishes it."""
        return not self.blocking

    def report(self) -> str:
        lines = [
            f"{'ACCEPTED' if self.accepted else 'REFUSED'}  "
            f"({len(self.blocking)} blocking, {len(self.review)} for review)"
        ]
        for finding in self.findings:
            lines.append(f"  [{finding.severity}] {finding.rule}: {finding.detail}")
        return "\n".join(lines)


#: Below this share of frames carrying a detectable face, an identity score describes
#: too little of the shot to stand for it. Set from the video identity test, where a
#: golf swing scored 1 frame in 10 and read as a pass.
MIN_COVERAGE = 0.6


def _has_audio(video: Path) -> bool:
    result = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "a",
            "-show_entries",
            "stream=index",
            "-of",
            "csv=p=0",
            str(video),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    return bool(result.stdout.strip())


def _outside_calibration(shot: ShotUnderTest, calibration: VideoCalibration) -> str | None:
    """Why this shot is not the kind of footage the threshold was measured on, or None."""
    if shot.framing is None:
        return (
            "The shot list does not declare this shot's framing, so it cannot be "
            "matched to the footage the threshold was calibrated on."
        )
    if shot.framing != calibration.framing:
        return f"This is a {shot.framing} shot."
    size = short_side_px(shot.path)
    if size is None:
        return "The size of this clip's frame could not be read from the file."
    if not calibration.covers_size(size):
        return f"This clip's short side is {size}px."
    return None


def assess(
    shots: list[ShotUnderTest],
    *,
    reference: Embedding,
    embedder: DlibEmbedder,
    calibration: VideoCalibration,
    disclosed: bool,
    captioned: bool = False,
    roll_swing_deg: float | None = None,
    roll_drift_deg: float | None = None,
    pose: PoseSource | None = None,
) -> Verdict:
    """Judge a finished piece shot by shot.

    There is no `threshold` argument and no `sample_fps` argument. Both come from the
    calibration, so a caller cannot pair the threshold with a sampling rate or a kind
    of footage it was not measured on.
    """
    verdict = Verdict()
    threshold = calibration.threshold
    sample_fps = calibration.sample_fps

    if not disclosed:
        verdict.findings.append(
            Finding(
                Severity.BLOCKING,
                "disclosure",
                "this piece did not come from the overlay pass. Nothing without the "
                "disclosure burned in may be treated as a render.",
            )
        )

    sampler = FfmpegFrames()
    for shot in shots:
        # -------------------------------------------------------- identity --
        # A fresh directory per shot, deleted afterwards. Until 2026-12-08 this wrote
        # to a fixed /tmp/acceptance_<shot name> and never cleared it. ffmpeg overwrites
        # frame 1..N of the new clip and leaves anything past N, so judging a 2-second
        # "setup" after a 5-second "setup" scored six frames of the EARLIER clip as
        # part of this one. The gate was reading a shot other than the one it named.
        scores = []
        with tempfile.TemporaryDirectory(prefix="acceptance_") as scratch:
            frames = sampler.extract(shot.path, Path(scratch), sample_fps)
            for frame in frames:
                reading = read_still(frame, embedder)
                if reading.embedding is not None:
                    scores.append(cosine(reading.embedding, reference))
        coverage = len(scores) / len(frames) if frames else 0.0

        if shot.persona_present and not shot.face_expected:
            # She is in it and her face is not. Nothing can check that it is her: the
            # scorer reads faces, and hair, build and posture are not measured anywhere.
            verdict.findings.append(
                Finding(
                    Severity.BLOCKING,
                    f"{shot.name}: identity",
                    "this shot contains her but shows no verifiable face, so nothing here "
                    "can confirm it is her. A down-the-line or over-the-shoulder shot of "
                    "her is as identity-critical as a close-up and this pipeline has no "
                    "way to judge it. Either frame the shot so her face is visible, or "
                    "keep her out of it.",
                )
            )
        elif not shot.face_expected:
            # A shot that is not supposed to show her face is judged on the opposite
            # question: not "is this her" but "is there someone here who should not be".
            # A face that appears in a down-the-line or cutaway shot and scores below
            # threshold is a stranger in the piece, which is worse than no face at all.
            if scores and min(scores) < threshold:
                verdict.findings.append(
                    Finding(
                        Severity.BLOCKING,
                        f"{shot.name}: identity",
                        f"this shot declares no face, but a face was found in "
                        f"{len(scores)} of {len(frames)} frames scoring as low as "
                        f"{min(scores):.5f}, below {threshold}. Someone who is not her is "
                        f"on screen.",
                    )
                )
        elif not scores:
            # BLOCKING, not REVIEW. Measured 2026-10-01: across five pass-rate runs, four
            # were ACCEPTED on exactly this branch and its thin-coverage sibling below —
            # one of them with no detectable face in a single frame. The only run where
            # identity could actually be measured is the one that failed. A gate that
            # passes the shots it cannot vouch for reports a pass rate for "cannot say",
            # which is the opposite of its purpose.
            verdict.findings.append(
                Finding(
                    Severity.BLOCKING,
                    f"{shot.name}: identity",
                    "no detectable face in any frame, so identity cannot be judged here. "
                    "Unverifiable is not acceptable: this gate cannot vouch for a shot it "
                    "could not measure.",
                )
            )
        elif coverage < MIN_COVERAGE:
            verdict.findings.append(
                Finding(
                    Severity.BLOCKING,
                    f"{shot.name}: identity",
                    f"a face was found in only {len(scores)} of {len(frames)} frames "
                    f"({coverage:.0%}), under the {MIN_COVERAGE:.0%} floor. The score "
                    f"describes too little of the shot to stand for it — min "
                    f"{min(scores):.5f} over {len(scores)} frames is not a pass, it is "
                    f"'cannot say', and this gate refuses rather than guesses.",
                )
            )
        elif (outside := _outside_calibration(shot, calibration)) is not None:
            # Scored, with enough coverage — and still not a measurement, because the
            # boundary it would be compared with was drawn for different footage.
            verdict.findings.append(
                Finding(
                    Severity.BLOCKING,
                    f"{shot.name}: identity",
                    f"{outside} The identity threshold {threshold} was calibrated on "
                    f"{calibration.framing} footage with a {calibration.short_side_px}px "
                    f"short side, and says nothing about this shot either way "
                    f"(its frames scored min {min(scores):.5f}, mean "
                    f"{sum(scores) / len(scores):.5f}, for the record). Calibrate a "
                    f"threshold on this kind of footage, like against like, before "
                    f"judging it.",
                )
            )
        elif min(scores) < threshold:
            below = sum(1 for s in scores if s < threshold)
            verdict.findings.append(
                Finding(
                    Severity.BLOCKING,
                    f"{shot.name}: identity",
                    f"{below} of {len(scores)} frames score below {threshold} "
                    f"(min {min(scores):.5f}, mean {sum(scores) / len(scores):.5f}). "
                    f"It is not reliably her.",
                )
            )

        # ------------------------------------------------------------ golf --
        # Swing length, for a shot that declares one. The prompt is not a control
        # surface here: the withdrawn shot asked for "about waist height" and the model
        # rendered a full swing twice, and the pinned-swing retest did it again. What
        # changes that is measuring the render, not rewriting the sentence.
        if shot.swing is not None:
            if pose is None:
                verdict.findings.append(
                    Finding(
                        Severity.BLOCKING,
                        f"{shot.name}: swing",
                        f"this shot declares a {shot.swing} and no pose source was given, "
                        f"so nothing measured what came back. Unverifiable is not "
                        f"acceptable (ADR 0012): a swing nobody measured is exactly how a "
                        f"full swing from 30 yards was accepted.",
                    )
                )
            else:
                swing = check_swing(shot.swing, pose.frames(shot.path))
                if not swing.verifiable:
                    verdict.findings.append(
                        Finding(
                            Severity.BLOCKING,
                            f"{shot.name}: swing",
                            f"{swing.explain()}. Under the {MIN_SWING_COVERAGE:.0%} "
                            f"coverage floor, a peak over this few frames is 'cannot say' "
                            f"rather than a pass — and missing the top of the backswing "
                            f"understates it, which is the direction that lets a full "
                            f"swing through.",
                        )
                    )
                elif swing.above_shoulder_line and shot.swing != "full":
                    # The one anatomically anchored call in the check: the hands went
                    # above the shoulder line of the same frame. No putt, chip, pitch or
                    # half swing does that, at any camera distance or lens.
                    verdict.findings.append(
                        Finding(
                            Severity.BLOCKING,
                            f"{shot.name}: swing",
                            f"{swing.explain()}. Hands above the shoulder line is a full "
                            f"swing, and this shot is a {shot.swing}. A 30-yard pitch "
                            f"played with a full swing reads as made by someone who has "
                            f"never played.",
                        )
                    )
                elif swing.longer_than_declared:
                    # Longer than asked for but short of the shoulder line. The ceilings
                    # between kinds are conventional rather than calibrated, so this is
                    # reported for a human and never refused on.
                    verdict.findings.append(
                        Finding(
                            Severity.REVIEW,
                            f"{shot.name}: swing",
                            f"{swing.explain()}. Longer than the shot asks for, but short "
                            f"of the shoulder line — and only that line is anchored, so a "
                            f"human decides whether this still reads as a "
                            f"{shot.swing}.",
                        )
                    )
                elif shot.swing == "full" and not swing.above_shoulder_line:
                    # The mirror fault, and the same anchor read the other way: a full
                    # swing takes the hands past the shoulders. REVIEW rather than
                    # BLOCKING because a shot cut before the top of the backswing is a
                    # legitimate framing, and this cannot tell the two apart.
                    verdict.findings.append(
                        Finding(
                            Severity.REVIEW,
                            f"{shot.name}: swing",
                            f"{swing.explain()}. A full swing takes the hands past the "
                            f"shoulder line and these did not, so either the swing is "
                            f"short of what was asked for or the clip ends before the top.",
                        )
                    )

        # ----------------------------------------------------------- audio --
        # Provenance, not detection. The sound-effects model generates speech when it
        # sees a person, whatever the prompt asked for, and finding a voice in a
        # waveform is far less reliable than knowing which stage made the sound.
        if shot.audio_source == "sfx" and scores:
            verdict.findings.append(
                Finding(
                    Severity.BLOCKING,
                    f"{shot.name}: audio provenance",
                    "generated sound effects on a shot with a visible face. That model is "
                    "conditioned on the video and invents speech when it sees a person — "
                    "measured on 2026-09-30. Only the voice provider may supply audio for a "
                    "shot her face appears in.",
                )
            )
        if shot.speaks and shot.audio_source != "voice":
            verdict.findings.append(
                Finding(
                    Severity.BLOCKING,
                    f"{shot.name}: audio provenance",
                    f"a speaking shot whose audio came from {shot.audio_source!r} rather "
                    f"than the voice provider.",
                )
            )
        if shot.speaks and not _has_audio(shot.path):
            verdict.findings.append(
                Finding(
                    Severity.BLOCKING,
                    f"{shot.name}: audio",
                    "a speaking shot with no audio stream at all.",
                )
            )

    # ------------------------------------------- the piece, not the shots --
    # Per-shot permissiveness must not let the whole piece escape verification. Three
    # clips that each legitimately declare no face would, shot by shot, raise no identity
    # finding at all — and a piece that never verified identity anywhere is a piece of an
    # unverified person, whatever its shots were entitled to skip.
    if shots and not any(s.face_expected for s in shots):
        verdict.findings.append(
            Finding(
                Severity.BLOCKING,
                "identity",
                f"no shot in this piece ({len(shots)} shots) expects a verifiable face, so "
                f"identity was never checked anywhere in it. At least one shot must be one "
                f"the gate can verify her in.",
            )
        )

    # ------------------------------------------- what this cannot measure --
    # Golf correctness beyond swing length. Said on every piece, because ACCEPTED has
    # twice been read as "the golf is right" when nothing checked it. ADR 0016 closed
    # swing length; everything else in the frame is still unmeasured, and `golf.py`
    # reads the PROMPT rather than the render — so a prompt that says nothing about
    # golf bags passes while the model parks one on the green.
    #
    # Measured faults the gate passed, 2026-10-13, in `broll/result_take_0`: a bag and
    # a trolley sitting on the putting surface, two flagsticks, and the hole cut in the
    # fringe rather than on the green. And 2026-10-15, in `bunker/address_keyframe`: the
    # clubhead resting in the sand at address, which is a two-stroke penalty and the most
    # recognisable tell in a bunker clip. The prompt for that keyframe said, in as many
    # words, "holding the clubhead just above the sand without touching it".
    #
    # Why this stays a checklist rather than becoming a measurement: swing length is
    # measurable because wrists are a standard pose landmark and the shoulder line is
    # read off the same frame. Clubheads are not landmarks. `swing.py` says finding a
    # club in a generated frame is fragile, and a flaky grounding detector would refuse
    # good footage on a metric nobody has calibrated — the mistake this project has
    # already made four times. So the gate names what to look for instead of guessing,
    # and the list is specific because "check the golf" is not an instruction anyone
    # can act on at 11pm.
    if shots:
        verdict.findings.append(
            Finding(
                Severity.REVIEW,
                "golf content",
                "a human who plays must watch this. Nothing below is measured — only "
                "swing length is (ADR 0016), and only on shots that declare one. In a "
                "bunker: is the clubhead GROUNDED in the sand at address (two strokes, "
                "and the clip's most obvious tell)? Is she aimed at the target or away "
                "from it? Elsewhere: the lie, the club for the shot, one flagstick not "
                "two, the hole on the green rather than the fringe, bags and trolleys "
                "off the putting surface, one glove, one club in hand, and whether the "
                "club strikes the ball before the ball moves. ACCEPTED does not mean "
                "the golf is right.",
            )
        )
    if len(shots) > 1:
        verdict.findings.append(
            Finding(
                Severity.REVIEW,
                "continuity",
                f"{len(shots)} shots. Wardrobe, hair, height and time of day are not "
                f"measured here and have drifted in every multi-shot piece so far. "
                f"A human must confirm it reads as one person on one day.",
            )
        )
    if any(s.speaks for s in shots):
        verdict.findings.append(
            Finding(
                Severity.REVIEW,
                "lip sync",
                "whether the mouth matches the words is not measurable here. A human must "
                "watch and listen.",
            )
        )
    if roll_swing_deg is not None:
        # Reported, not scored. The owner has flagged a head tilt twice, and it is now
        # measured — but what counts as too much swing has never been calibrated against
        # anything, so a number here would be invented. Saying it out loud lets the one
        # instrument that has caught it twice do so sooner.
        verdict.findings.append(
            Finding(
                Severity.REVIEW,
                "head tilt",
                f"the chosen take swings {roll_swing_deg:.1f} degrees of head roll"
                + (f" and drifts {roll_drift_deg:+.1f} by the end" if roll_drift_deg else "")
                + ". No calibrated ceiling exists for this, so a human must say whether it "
                "reads as a person or as a glitch.",
            )
        )
    if captioned:
        verdict.findings.append(
            Finding(
                Severity.REVIEW,
                "caption timing",
                "cue timings are apportioned by character count, which is a proxy for how "
                "long a phrase takes to say and not a measurement of it. A human must "
                "check the words appear when they are spoken.",
            )
        )
    return verdict


@dataclass(frozen=True)
class StillScreen:
    """One keyframe, scored before anything downstream is paid for."""

    path: Path
    score: float
    passes: bool
    #: The strongest composite seam found, or None when the still could not be read.
    #:
    #: Screening for identity alone is what let a keyframe with a hard pasted edge
    #: across its lower third become the still our one approved shot was built from.
    #: A seam scores a perfectly good identity number.
    seam: SeamReading | None = None

    @property
    def seamed(self) -> bool:
        return self.seam is not None and self.seam.seamed


def screen_still(
    path: Path, *, reference: Embedding, embedder: DlibEmbedder, threshold: float
) -> StillScreen:
    """Score a keyframe against the still threshold.

    Separate from `assess` because it runs at a different time, for a different reason.
    `assess` judges a finished piece; this judges the first input to it, while changing
    course still costs $0.07 instead of $0.83.
    """
    try:
        embedding = read_still(path, embedder).embedding
        seam = scan_for_seams(path)
    except Exception:
        return StillScreen(path=path, score=float("nan"), passes=False)
    if embedding is None:
        # No face found is not a low score. It is an unscorable candidate, and
        # `best_still` must not let it win by comparing as anything at all.
        return StillScreen(path=path, score=float("nan"), passes=False, seam=seam)
    score = float(cosine(embedding, reference))
    # Identity AND no seam. Both, because they fail independently: the keyframe that
    # shipped scored fine on identity and had a pasted rectangle in it.
    return StillScreen(
        path=path,
        score=score,
        passes=score >= threshold and not seam.seamed,
        seam=seam,
    )


def best_still(screens: list[StillScreen]) -> StillScreen:
    """The highest-scoring keyframe, whether or not any of them passed.

    Returns the best rather than raising so the caller can report the spread: knowing
    that four candidates all landed near 0.947 says something a refusal does not, namely
    that the prompt is off-identity rather than that this one draw was unlucky.
    """
    if not screens:
        raise ValueError("no keyframe candidates to choose between")
    scored = [s for s in screens if s.score == s.score]  # NaN fails this
    if not scored:
        raise ValueError("no keyframe candidate had a detectable face to score")
    # A seamed candidate is never "best", however well it scores on identity — the seam
    # survives into every frame of everything built on it, and identity does not see it.
    # Fall back to the full set only so the caller still gets a spread to report.
    clean = [s for s in scored if not s.seamed]
    return max(clean or scored, key=lambda s: s.score)

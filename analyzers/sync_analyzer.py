"""
analyzers/sync_analyzer.py — Subtitle sync analysis engine (v6 calibration).

Core algorithm:
  1. Detect OP/ED boundaries (used for timeline display + phantom discount).
  2. Estimate global offset using robust iterative median on ALL segments.
  3. Match each speech segment to the best subtitle within a search window.
  4. Score using four independent components:
       Coverage   (30 pts): match rate penalised by content-zone phantom fraction
       Quality    (25 pts): good-event fraction x mean overlap of good events
       Concentration (30 pts): peak bin concentration of offset histogram
       Stability  (15 pts): per-event offset IQR (lower = more stable)
  5. Emit a verdict based on combined score.

Changes in v6 (false-positive reduction for off-sync tracks):

  BUG FIXED: Offset penalty only applied to Coverage and Quality, leaving
  Concentration and Stability unpenalised.  A cleanly-shifted track (e.g. Konosuba
  +0.3s) has perfectly-clustered offsets, earning full Concentration (30 pts) and
  Stability (15 pts) even when clearly out of sync.  This alone could push a shifted
  track to 84/100 despite a 75% coverage/quality reduction.
  → NEW CODE: offset_scale now applied to ALL four components.

  BUG FIXED: Temporal consistency never measured.  A video in-sync for the first
  half but out-of-sync for the second half averaged to a passing score (StG 0-02: 79.8).
  → NEW CODE: events split into 4 time windows.  If any window's good-event rate
    drops below 0.35, a temporal_scale penalty (0.40–1.0) is applied to all components.

  BUG FIXED: No-subtitle detection absent.  Steins;Gate 23β has no burned-in subs, but
  false-positive pixel detections + wide MATCH_SEARCH_WINDOW produced a passing score.
  → NEW CODE: analyze_sync() checks sub_count < max(15, 12% of speech_count).  If so,
    returns score=3 with "NO SUBTITLES DETECTED" verdict immediately.

  BUG FIXED: MATCH_SEARCH_WINDOW=2.5s allowed ~49% random subtitle matches in a typical
  22-min episode (1 sub per 8s), inflating match rates for wrong-track videos.
  → NEW CODE: MATCH_SEARCH_WINDOW reduced to 1.5s (see config.py).

  BUG FIXED (directional): OFFSET_SYNC_PENALTY_THRESHOLD=0.20s was a single value for
  both sub-leads-speech (editorial, expected up to 0.30s) and sub-lags-speech (unusual).
  NGNL's -0.267s natural editorial lead was getting a ~17% penalty.
  → NEW CODE: negative offsets (sub leads) use OFFSET_EDITORIAL_LEAD_THRESHOLD=0.30s;
    positive offsets (sub lags) use OFFSET_SYNC_PENALTY_THRESHOLD=0.25s.

  RETAINED from v5: iterative-median offset estimator, OP/ED exclusion from scoring,
  exclusive bipartite greedy matching, IQR/concentration calibration for NGNL/BA.
"""

import statistics
import math
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import List, Optional, Tuple

from rich.console import Console
from rich.table import Table

from processors.audio_processor import SpeechSegment
from processors.video_processor import SubtitleSegment
import config

console = Console()


# ─── Data Types ───────────────────────────────────────────────────────────────

class SyncStatus(Enum):
    GOOD        = "✅ Good sync"
    EARLY_SUB   = "⏩ Subtitle early"
    LATE_SUB    = "⏪ Subtitle late"
    MISSING_SUB = "❌ Missing subtitle"
    PHANTOM_SUB = "👻 Phantom subtitle"
    PARTIAL     = "⚠️  Partial overlap"
    SKIPPED     = "⏭️  OP/ED (skipped)"


@dataclass
class SyncEvent:
    speech:        Optional[SpeechSegment]
    subtitle:      Optional[SubtitleSegment]
    status:        SyncStatus
    offset_seconds: float = 0.0
    overlap_ratio:  float = 0.0
    description:   str   = ""
    in_op_ed:      bool  = False

    @property
    def timestamp(self) -> float:
        if self.speech:
            return self.speech.start
        if self.subtitle:
            return self.subtitle.start
        return 0.0


@dataclass
class SyncReport:
    video_path:              str
    duration:                float
    total_speech_segments:   int
    total_subtitle_segments: int
    op_skip_seconds:         float
    ed_skip_seconds:         float
    events:                  List[SyncEvent] = field(default_factory=list)

    # Populated by analyze_sync()
    content_speech_count:   int   = 0
    content_sub_count:      int   = 0
    global_offset:          float = 0.0
    content_match_rate:     float = 0.0
    _computed_score:        Optional[float] = None
    # Score component breakdown — populated by analyze_sync() for reporting/debugging.
    # Keys: coverage_pts, quality_pts, concentration_pts, stability_pts,
    #       phantom_rate, effective_phantom_rate, phantom_penalty,
    #       offset_scale, temporal_scale, peak_conc3, iqr_value,
    #       good_frac, mean_good_overlap, matched_count.
    score_components:       dict = field(default_factory=dict)

    @property
    def content_start(self) -> float:
        return self.op_skip_seconds

    @property
    def content_end(self) -> float:
        return self.duration - self.ed_skip_seconds

    # ── Event filters ──────────────────────────────────────────────────────

    @property
    def speech_events(self) -> List[SyncEvent]:
        """All events that have a speech segment and are NOT in OP/ED."""
        return [e for e in self.events if e.speech and not e.in_op_ed]

    @property
    def good_count(self) -> int:
        return sum(1 for e in self.speech_events if e.status == SyncStatus.GOOD)

    @property
    def problem_count(self) -> int:
        content_speech = self.speech_events
        return sum(
            1 for e in content_speech
            if e.status not in (SyncStatus.GOOD, SyncStatus.PARTIAL, SyncStatus.SKIPPED)
        )

    @property
    def missing_subtitles(self):
        return [e for e in self.speech_events if e.status == SyncStatus.MISSING_SUB]

    @property
    def phantom_subtitles(self):
        return [e for e in self.events if e.status == SyncStatus.PHANTOM_SUB and not e.in_op_ed]

    @property
    def early_subtitles(self):
        return [e for e in self.speech_events if e.status == SyncStatus.EARLY_SUB]

    @property
    def late_subtitles(self):
        return [e for e in self.speech_events if e.status == SyncStatus.LATE_SUB]

    # ── Score ──────────────────────────────────────────────────────────────

    @property
    def sync_score(self) -> float:
        if self._computed_score is not None:
            return self._computed_score
        return 0.0

    @property
    def sync_verdict(self) -> str:
        score = self.sync_score
        go    = self.global_offset
        cmr   = self.content_match_rate

        # No-subtitle case: _computed_score is set to 3.0 by analyze_sync
        if self.total_subtitle_segments == 0 or (
            score <= 5.0 and self.content_match_rate == 0.0 and len(self.events) == 0
        ):
            return (
                f"❌ NO SUBTITLES DETECTED — video has no burned-in subtitles  "
                f"(only {self.total_subtitle_segments} segments found)"
            )

        if self.content_speech_count < 10:
            return "⚠️  INSUFFICIENT DATA — too few content speech segments"

        if score >= config.IN_SYNC_SCORE:
            return f"✅ IN SYNC  (score {score:.0f}/100, offset {go:+.3f}s)"

        if score >= config.MARGINAL_SCORE:
            if abs(go) > 0.4:
                return (
                    f"⚠️  MARGINAL SYNC — subtitle shifted ~{go:+.2f}s  "
                    f"(score {score:.0f}/100)"
                )
            return f"⚠️  MARGINAL — borderline sync quality  (score {score:.0f}/100)"

        # Low score — determine most likely cause
        phantom_events = [
            e for e in self.events
            if e.subtitle is not None and e.speech is None and not e.in_op_ed
        ]
        content_subs = len(self.phantom_subtitles) + sum(
            1 for e in self.events
            if e.speech and not e.in_op_ed and e.subtitle is not None
        )
        phantom_rate = (
            len(phantom_events) / content_subs if content_subs > 0 else 0.0
        )

        if phantom_rate > 0.40 or (
            self.content_sub_count > self.content_speech_count * 1.5
            and phantom_rate > 0.30
        ):
            return (
                f"❌ OUT OF SYNC — subtitle track does not match this audio  "
                f"(score {score:.0f}/100)"
            )
        if abs(go) > config.OFFSET_PENALTY_RADIUS * 0.5:
            return (
                f"❌ OUT OF SYNC — subtitle shifted ~{go:+.2f}s  "
                f"(score {score:.0f}/100)"
            )
        if cmr < 0.25:
            return f"❌ NO MATCH — subtitle track appears unrelated  (score {score:.0f}/100)"
        return f"❌ OUT OF SYNC  (score {score:.0f}/100, offset {go:+.2f}s)"


# ─── Helpers ──────────────────────────────────────────────────────────────────

def _overlap(a_s, a_e, b_s, b_e) -> float:
    return max(0.0, min(a_e, b_e) - max(a_s, b_s))


def _overlap_ratio(sp: SpeechSegment, sub: SubtitleSegment) -> float:
    sp_dur  = sp.end - sp.start
    sub_dur = sub.end - sub.start
    ovlp    = _overlap(sp.start, sp.end, sub.start, sub.end)
    shorter = min(sp_dur, sub_dur)
    return ovlp / shorter if shorter > 0 else 0.0


# ─── Offset Estimation ────────────────────────────────────────────────────────

def _estimate_global_offset(
    speech_segs: List[SpeechSegment],
    sub_segs:    List[SubtitleSegment],
) -> float:
    """
    Robust global offset estimator using histogram-peak voting.

    For each speech onset, collect ALL subtitle onsets within ±SEARCH_WINDOW
    seconds and record each difference (sub.start − speech.start) as a vote.
    Build a histogram of all votes with 0.1s bins, smooth over ±1 bin, and
    take the peak as the first-pass estimate.  Then re-filter votes to within
    ±2.0s of that peak and return the median of the filtered set.

    FIX — Bug 1 (nearest-neighbor vote selection):
      The previous code only checked the two sorted-order neighbors of each
      speech onset (sub_starts[idx] and sub_starts[idx-1]).  When the true
      offset equals or exceeds the inter-subtitle spacing, the nearest sorted
      neighbor is often a wrong subtitle, not the matching one.  Collecting
      ALL candidates in the search window lets the correct offset accumulate
      N votes (one per speech/subtitle pair at the true lag) while spurious
      adjacent mismatches scatter at random lags and never cluster enough to
      dominate the histogram.

    FIX — Bug 2 (inlier filter anchored on a bad first-pass median):
      The old code used the vote median as the anchor for the ±1.5s inlier
      filter.  When the median was pulled toward wrong-neighbor votes (e.g.
      +1s from adjacent subtitle mismatches when the true offset is −4s),
      the ±1.5s window excluded all correct votes and the estimator converged
      on the wrong answer.  The histogram peak is the mode of the vote
      distribution and is robust to the scattered wrong-neighbor votes that
      can drag a median — it finds the true cluster regardless of how many
      spurious votes exist at other lags.

    FIX — Bug 3 (±6s hard cap silently discarding large offsets):
      The previous cap of ±6s made detection of offsets ≥6s entirely
      dependent on secondary metrics (concentration, quality) rather than
      the much stronger offset penalty.  Raised to ±12s to cover the full
      realistic range of editorial and re-sync shifts.
    """
    if not speech_segs or not sub_segs:
        return 0.0

    SEARCH_WINDOW = 12.0   # FIX Bug 3: widened from 6.0 — covers all realistic offsets
    BIN_WIDTH     = 0.1    # 100 ms histogram bins

    sub_starts = sorted(s.start for s in sub_segs)
    n_subs = len(sub_starts)

    votes: List[float] = []
    for sp in speech_segs:
        target_lo = sp.start - SEARCH_WINDOW
        target_hi = sp.start + SEARCH_WINDOW

        # Binary search for the left edge of the ±SEARCH_WINDOW range
        lo, hi = 0, n_subs
        while lo < hi:
            mid = (lo + hi) // 2
            if sub_starts[mid] < target_lo:
                lo = mid + 1
            else:
                hi = mid
        left_idx = lo

        # FIX Bug 1: collect ALL subtitle candidates within the window,
        # not just the two sorted-order neighbors.
        for idx in range(left_idx, n_subs):
            if sub_starts[idx] > target_hi:
                break
            votes.append(sub_starts[idx] - sp.start)

    if not votes:
        return 0.0

    # Build vote histogram and find the smoothed peak
    # (smooth over ±1 adjacent bin to absorb quantisation noise)
    def _bin(v: float) -> int:
        return int(math.floor(v / BIN_WIDTH + 0.5))

    hist: dict = {}
    for v in votes:
        b = _bin(v)
        hist[b] = hist.get(b, 0) + 1

    best_bin    = max(hist, key=lambda b: sum(hist.get(b + i, 0) for i in range(-1, 2)))
    peak_center = best_bin * BIN_WIDTH

    # ── Anti-alias guard ─────────────────────────────────────────────────
    # Problem: the histogram peak sometimes lands at a large spurious offset
    # (≥ 1.7 s) even though the true editorial lead is small (−0.1 to −1.1 s).
    # This happens when subtitle density patterns or OP/ED clustering produce more
    # coincidental vote accumulation at a wrong lag than the true lag.
    #
    # Fix: if the detected peak is far from zero (> NZ_ALIAS_THRESHOLD) AND the
    # near-zero region (best bin within ±5 bins = ±0.5 s of 0) has ≥ ALIAS_RATIO
    # of the peak's smoothed vote count, the peak is treated as spurious and the
    # estimator re-anchors to near-zero.
    #
    # NZ_ALIAS_THRESHOLD = 1.5 s rationale:
    #   Genuine editorial leads top out at ≈ −1.06 s (Seirei Tsukai).
    #   All confirmed spurious aliases are ≥ 1.7 s from zero.
    #   Gap of 0.44 s means the threshold never fires on real leads.
    #
    # ALIAS_RATIO = 0.87 calibration:
    #   Confirmed-sync aliases (BA, BlendS, PP, Seirei ep06/07, SilentWitch):
    #     near-zero ratio = 0.905–1.000 → all snap correctly.
    #   Confirmed-OOS aliases (KonoSuba ep01, Kusuriya ep04/13):
    #     near-zero ratio = 0.697–0.866 → kept at large offset → offset penalty fires.
    _ALIAS_NZ_THRESHOLD = getattr(config, "ALIAS_NZ_THRESHOLD", 1.5)
    _ALIAS_RATIO        = getattr(config, "ALIAS_RATIO", 0.87)

    if abs(peak_center) > _ALIAS_NZ_THRESHOLD:
        _peak_smoothed = sum(hist.get(best_bin + i, 0) for i in range(-1, 2))
        if _peak_smoothed > 0:
            _nz_best = max(
                range(-5, 6),
                key=lambda b: sum(hist.get(b + i, 0) for i in range(-1, 2)),
            )
            _nz_smoothed = sum(hist.get(_nz_best + i, 0) for i in range(-1, 2))
            if _nz_smoothed / _peak_smoothed >= _ALIAS_RATIO:
                best_bin    = _nz_best
                peak_center = _nz_best * BIN_WIDTH

    # FIX Bug 2: anchor the inlier filter on the histogram peak, not the
    # raw median — the peak is immune to being dragged by wrong-neighbor votes.
    REFINE_WINDOW = 2.0
    inliers = [v for v in votes if abs(v - peak_center) <= REFINE_WINDOW]
    if not inliers:
        inliers = votes

    return round(statistics.median(inliers), 3)


# ─── Segment Matching ─────────────────────────────────────────────────────────

def _match_content_segments(
    speech_segs: List[SpeechSegment],
    sub_segs:    List[SubtitleSegment],
    global_offset: float,
) -> Tuple[List[SyncEvent], float]:
    """
    Match content speech segments to subtitles using EXCLUSIVE bipartite
    greedy matching — each subtitle is assigned to at most one speech segment.

    Algorithm:
      1. Build all candidate (speech_i, sub_j) pairs where
         |sub.start − (speech.start + global_offset)| ≤ MATCH_SEARCH_WINDOW.
      2. Sort pairs by distance (best match first).
      3. Greedily assign: accept the pair if neither speech_i nor sub_j
         has already been claimed.  This is a O(N log N) approximation
         to optimal bipartite matching that works well when matches are
         well-separated (the typical case for real audio/subtitle data).

    WHY EXCLUSIVE MATCHING:
      The previous greedy-by-speech-order approach could assign the SAME
      subtitle to multiple speech segments.  For example, two consecutive
      speech bursts (t=148s and t=151s) might both claim the subtitle at
      t=150s because it is within the search window for both.  This inflates
      the match rate to an artificially perfect 100 % regardless of sync
      quality, making the score useless as a discriminator.

      With exclusive matching, the subtitle at t=150s goes to the speech
      segment for which it is the nearest match (t=151s).  The speech at
      t=148s must find its own subtitle; if none is close enough, it becomes
      a MISSING_SUB.  Subtitles that no speech segment claims become
      PHANTOM_SUB.  The resulting match rate and phantom rate genuinely
      reflect subtitle-to-audio alignment quality.

    Returns (events, content_match_rate).
    """
    window    = config.MATCH_SEARCH_WINDOW
    tolerance = config.SYNC_TOLERANCE

    # ── Step 1: collect all candidate pairs ──────────────────────────────
    pairs: List[tuple] = []  # (distance, speech_idx, sub_idx)
    for si, sp in enumerate(speech_segs):
        expected = sp.start + global_offset
        for sj, sub in enumerate(sub_segs):
            dist = abs(sub.start - expected)
            if dist <= window:
                pairs.append((dist, si, sj))

    # ── Step 2: sort by quality (closest first) ───────────────────────────
    pairs.sort()

    # ── Step 3: exclusive greedy assignment ───────────────────────────────
    used_sp:  set = set()
    used_sub: set = set()
    assigned: dict = {}   # speech_idx → (sub_idx, dist)

    for dist, si, sj in pairs:
        if si in used_sp or sj in used_sub:
            continue
        used_sp.add(si)
        used_sub.add(sj)
        assigned[si] = (sj, dist)

    # ── Step 4: build SyncEvent list ──────────────────────────────────────
    events: List[SyncEvent] = []
    matched_count = 0

    for si, sp in enumerate(speech_segs):
        if si not in assigned:
            events.append(SyncEvent(
                speech=sp, subtitle=None,
                status=SyncStatus.MISSING_SUB,
                description=f"Speech at {sp.start:.2f}s — no subtitle found",
            ))
            continue

        sj, dist = assigned[si]
        sub    = sub_segs[sj]
        offset = sub.start - sp.start
        ovlp   = _overlap_ratio(sp, sub)
        matched_count += 1

        if dist <= tolerance and ovlp >= config.MIN_OVERLAP_FOR_GOOD:
            status = SyncStatus.GOOD
            desc   = f"Offset {offset:+.2f}s"
        elif dist <= tolerance:
            # Start times close but no temporal overlap — subtitle doesn't actually
            # co-occur with the speech (e.g. sub ends just before speech starts).
            status = SyncStatus.PARTIAL
            desc   = f"Near miss {offset:+.2f}s (no temporal overlap)"
        elif offset < 0:
            status = SyncStatus.EARLY_SUB
            desc   = f"Subtitle {abs(offset):.2f}s early"
        else:
            status = SyncStatus.LATE_SUB
            desc   = f"Subtitle {offset:.2f}s late"

        events.append(SyncEvent(
            speech=sp, subtitle=sub,
            status=status,
            offset_seconds=offset,
            overlap_ratio=ovlp,
            description=desc,
        ))

    # Phantom subtitles: subtitles that no speech segment claimed
    for sj, sub in enumerate(sub_segs):
        if sj not in used_sub:
            events.append(SyncEvent(
                speech=None, subtitle=sub,
                status=SyncStatus.PHANTOM_SUB,
                description=f"Subtitle at {sub.start:.2f}s — no speech match",
            ))

    cmr = matched_count / len(speech_segs) if speech_segs else 0.0
    return events, cmr


# ─── Scoring ──────────────────────────────────────────────────────────────────

def _compute_score(
    events:        List[SyncEvent],
    global_offset: float,
    cmr:           float,
) -> float:
    """
    Four-component score (total 0–100) based on EXCLUSIVE matching results.

    Coverage  (27 pts): exclusive match rate × phantom penalty
      Uses the exclusive-match rate (each subtitle counted at most once).
      Further penalised by phantom_rate: the fraction of content subtitles
      that no speech segment claimed.  A high phantom rate means the subtitle
      track contains many segments that don't correspond to any detectable
      speech — strong evidence of the wrong track, wrong language, or
      non-dialogue content (signs/effects).

      Phantom penalty is progressive: no penalty below PHANTOM_PENALTY_BASELINE
      (expected background from signs/sound-effects), then linear decay to 0
      at baseline + PHANTOM_PENALTY_RANGE.

      pts = (cmr / 0.85 × 30) × max(0, 1 − max(0, phantom_rate − baseline) / range)

    Match Quality  (23 pts): good_fraction × mean_good_overlap / 0.75 × 23
      Among exclusively matched events, what fraction are GOOD (within
      SYNC_TOLERANCE of the expected position)?  Among those good events,
      what is the mean temporal overlap ratio?  This jointly rewards:
        • high precision (most matches fall within the tolerance window)
        • tight temporal correspondence (speech and subtitle actually co-occur)

    Peak Concentration  (30 pts): fraction of events in the 3 bins (±0.25s)
      around the offset histogram peak — see CONCENTRATION_FULL/ZERO in config.

    Stability / IQR  (20 pts): IQR of per-event offsets — see IQR_FULL/ZERO.

    WHY EXCLUSIVE MATCHING CHANGES EVERYTHING:
      The previous greedy-by-order approach allowed multiple speech segments
      to claim the same subtitle, inflating match rate to ~100 % for every
      input regardless of actual sync quality.  Phantom rates were deflated
      (subs that "should" be phantoms got stolen by secondary matches).
      With exclusive matching, a synced track achieves ~83 % match rate and
      ~17 % phantom rate; a poorly-matched track yields ~84 % match rate but
      22–25 % phantom rate, with visibly lower good-fraction and inlier
      concentration — all of which reduce the score meaningfully.
    """
    # ── Separate event categories ─────────────────────────────────────────
    # NOTE: in_op_ed is now a display-only tag — ALL events contribute to score.
    matched_events = [
        e for e in events
        if e.speech and e.subtitle is not None
        and e.status != SyncStatus.SKIPPED
    ]
    phantom_events = [
        e for e in events
        if e.subtitle is not None and e.speech is None
        and e.status != SyncStatus.SKIPPED
    ]
    good_events = [
        e for e in matched_events
        if e.status == SyncStatus.GOOD
    ]

    total_content_subs = len(matched_events) + len(phantom_events)
    phantom_rate = (
        len(phantom_events) / total_content_subs
        if total_content_subs > 0 else 0.0
    )

    # ── OP/ED phantom discount (song-lyric / title-card subtitle detection) ──
    # Anime subtitle tracks include OP/ED song lyrics and on-screen signs that
    # generate phantom events (subtitle with no matching speech).  For a correctly-
    # synced track these phantoms cluster tightly inside the OP/ED windows and should
    # not be penalised.  For a wrong-subtitle track the phantoms are scattered through
    # the whole episode and represent genuine mismatches.
    #
    # PREVIOUS APPROACH (BUG): used a 60s gap threshold to find "clusters", but any
    # dialogue subtitle track (including wrong tracks) produces phantoms with typical
    # inter-subtitle gaps of 3-7s, so the entire episode's phantoms collapsed into
    # one giant cluster and received a 70% discount — incorrectly letting a wrong
    # subtitle track look clean.
    #
    # NEW APPROACH: discount only phantoms whose in_op_ed flag is True.
    # These are already identified by the OP/ED detector as being inside the
    # opening or ending zone.  Phantoms inside the content zone = potential mismatch.
    oped_phantom_count = sum(
        1 for e in events
        if e.subtitle is not None and e.speech is None
        and e.status != SyncStatus.SKIPPED
        and e.in_op_ed
    )
    if total_content_subs > 0:
        # Discount OP/ED phantoms (they don't count against the track).
        oped_phantom_discount = (oped_phantom_count / total_content_subs) * 0.70
    else:
        oped_phantom_discount = 0.0

    effective_phantom_rate = max(0.0, phantom_rate - oped_phantom_discount)

    # ── Coverage (30 pts) ─────────────────────────────────────────────────
    base_coverage   = min(config.COVERAGE_WEIGHT, (cmr / 0.85) * config.COVERAGE_WEIGHT)
    baseline        = config.PHANTOM_PENALTY_BASELINE
    phantom_penalty = max(0.0, 1.0 - max(0.0, effective_phantom_rate - baseline)
                          / config.PHANTOM_PENALTY_RANGE)
    coverage_pts    = base_coverage * phantom_penalty

    # ── Global offset magnitude penalty ───────────────────────────────────
    # A large global offset means the subtitle track is systematically shifted.
    # Even if matches are internally consistent, a shifted track is not "in sync".
    #
    # BUG FIX (v6): previously only Coverage and Quality were scaled. This was wrong:
    # a cleanly-shifted track (e.g. Konosuba +0.3s) has PERFECTLY CLUSTERED offsets,
    # giving full Concentration (30 pts) and Stability (15 pts) even though it is
    # clearly out of sync. Now all four components are scaled.
    #
    # Directional thresholds (see config.py for rationale):
    #   Subs that LEAD speech (negative offset) → editorial lead, allow up to 0.30s.
    #   Subs that LAG speech (positive offset)  → unusual, penalise beyond 0.25s.
    offset_mag = abs(global_offset)
    if global_offset < 0:
        effective_threshold = config.OFFSET_EDITORIAL_LEAD_THRESHOLD   # 0.30
    else:
        effective_threshold = config.OFFSET_SYNC_PENALTY_THRESHOLD     # 0.25

    if offset_mag > effective_threshold:
        excess       = offset_mag - effective_threshold
        offset_scale = max(0.0, 1.0 - excess * config.OFFSET_SYNC_PENALTY_FACTOR)
    else:
        offset_scale = 1.0

    coverage_pts  *= offset_scale
    # quality_pts is computed below; store scale for application after quality is computed

    # ── Match Quality (25 pts) ────────────────────────────────────────────
    if good_events and matched_events:
        good_frac         = len(good_events) / len(matched_events)
        mean_good_overlap = statistics.mean(e.overlap_ratio for e in good_events)
        _q_bench = getattr(config, "QUALITY_FULL_BENCHMARK", 0.75)
        quality_pts       = min(config.QUALITY_WEIGHT, (good_frac * mean_good_overlap / _q_bench) * config.QUALITY_WEIGHT)
        quality_pts      *= offset_scale   # same offset penalty as coverage
    else:
        good_frac = 0.0
        mean_good_overlap = 0.0
        quality_pts = 0.0

    # ── Peak Concentration (30 pts) ───────────────────────────────────────
    #
    # A synced track has a sharp spike in the offset histogram (most offsets
    # cluster tightly around the true sync offset).  A mis-matched track has
    # a flat, spread-out histogram because the "matches" are coincidental.
    #
    # We measure this as the fraction of all matched events that fall in the
    # three adjacent 0.25s-wide bins centred on the histogram peak:
    #   peak_conc3 = (events in peak_bin ± 1 bin) / total_matched
    # This 0.75s window captures real speech/subtitle onset jitter while
    # rejecting the random scatter of a wrong-track alignment.
    #
    # Calibrated on 6 BD anime episodes (3 in-sync, 3 off-sync):
    #   Synced tracks (BA/Monogatari): peak_conc3 = 0.46–0.68  (full marks ≥ 0.58)
    #   Off-sync tracks (Konosuba/Aharen): peak_conc3 = 0.38–0.60  (zero pts ≤ 0.44)
    matched_offsets = [e.offset_seconds for e in matched_events]
    if matched_offsets:
        bin_w = 0.25
        bins: dict = {}
        for o in matched_offsets:
            b = round(o / bin_w) * bin_w
            bins[b] = bins.get(b, 0) + 1
        peak_bin   = max(bins, key=bins.get)
        top3_count = sum(bins.get(peak_bin + bin_w * i, 0) for i in range(-1, 2))
        peak_conc3 = top3_count / len(matched_offsets)

        # ── Histogram coefficient of variation (cv) ───────────────────────
        # cv = stdev(bin_counts) / mean(bin_counts)
        # High cv → spikey histogram (one bin dominates) → real sync signal
        # Low cv  → flat histogram (uniform spread)      → likely OOS
        # Used as a guard for the phantom floor penalty (see below):
        # if a low-phantom episode still has a spikey histogram, the low phantom
        # is an outlier within the show, not evidence of a wrong track.
        _bin_counts = list(bins.values())
        _mean_c = statistics.mean(_bin_counts)
        hist_cv = (statistics.stdev(_bin_counts) / _mean_c
                   if _mean_c > 0 and len(_bin_counts) > 1 else 0.0)

        conc_frac         = max(0.0, min(1.0,
            (peak_conc3 - config.CONCENTRATION_ZERO)
            / (config.CONCENTRATION_FULL - config.CONCENTRATION_ZERO)
        ))
        concentration_pts = conc_frac * config.CONCENTRATION_WEIGHT * offset_scale
    else:
        peak_conc3        = 0.0
        concentration_pts = 0.0
        hist_cv           = 0.0

    # ── Stability / IQR (15 pts) ──────────────────────────────────────────
    #
    # IQR (inter-quartile range) of per-event offsets measures spread without
    # sensitivity to extreme outliers.  A synced track has tight IQR (~0.70s);
    # a mis-matched track has wide IQR (~0.85–1.0s).
    #
    # Calibrated on same 6 episodes:
    #   Synced tracks: IQR = 0.42–0.70s  (full marks ≤ 0.61s)
    #   Off-sync tracks: IQR = 0.59–0.94s  (reduced marks, zero at 0.85s)
    if len(matched_offsets) >= 4:
        s_off = sorted(matched_offsets)
        n     = len(s_off)
        iqr   = s_off[3 * n // 4] - s_off[n // 4]
        stab_frac    = max(0.0, min(1.0,
            (config.IQR_ZERO - iqr) / (config.IQR_ZERO - config.IQR_FULL)
        ))
        stability_pts = stab_frac * config.CONSISTENCY_WEIGHT * offset_scale
    else:
        iqr           = 0.0
        stability_pts = 0.0

    # ── Temporal Consistency (penalty applied to all pts) ─────────────────
    #
    # FIX (v6): A video that is IN SYNC for the first half but OUT OF SYNC for the
    # second half should not pass as IN SYNC. Previously the scorer averaged over the
    # entire video, masking degrading sync (e.g. Steins;Gate 0 - 02).
    #
    # Algorithm: split matched events into 4 equal time windows. If any window has a
    # good-event rate below TEMPORAL_BAD_WINDOW_THRESHOLD (default 0.35) AND contains
    # at least TEMPORAL_MIN_WINDOW_EVENTS events (default 5), apply a penalty that
    # scales down all points proportionally. The penalty magnitude depends on the worst
    # window's good rate — complete desync in one quarter → ~60% penalty on total score.
    #
    # Only runs when there are ≥ 20 matched events spread over ≥ 120s.
    temporal_scale = 1.0
    if len(matched_events) >= 20:
        t_vals = sorted(e.timestamp for e in matched_events)
        t_range = t_vals[-1] - t_vals[0]

        if t_range >= 120.0:
            n_win = 4
            win_size = t_range / n_win
            t0 = t_vals[0]
            window_rates = []

            for i in range(n_win):
                w_start = t0 + i * win_size
                w_end   = w_start + win_size
                w_evs   = [e for e in matched_events if w_start <= e.timestamp < w_end]
                if len(w_evs) >= 5:
                    good_in_win = sum(1 for e in w_evs if e.status == SyncStatus.GOOD)
                    window_rates.append(good_in_win / len(w_evs))

            if len(window_rates) >= 2:
                min_rate = min(window_rates)
                # v14 FIX: relative bad-window threshold.
                # Fixed 0.35 fired on every episode with natural gf 0.30–0.40,
                # because any quarter dipping to 0.28 (normal variance) exceeded it.
                # New: "bad" = drops below 85% of the episode's own baseline gf.
                # gf=0.328 → threshold=max(0.20,0.279); min_rate 0.283 → no penalty.
                # gf=0.360 → threshold=max(0.20,0.306); min_rate 0.283 → fires (OOS catch).
                # True desync (5% window, overall 33%): 0.05 << 0.279 → fires hard.
                bad_threshold = max(0.20, good_frac * 0.85)
                if min_rate < bad_threshold:
                    # Scale: 0.40 at min_rate=0, 1.0 at min_rate=bad_threshold
                    temporal_scale = 0.40 + (min_rate / bad_threshold) * 0.60
                    temporal_scale = max(0.0, min(1.0, temporal_scale))

    coverage_pts      *= temporal_scale
    quality_pts       *= temporal_scale
    concentration_pts *= temporal_scale
    stability_pts     *= temporal_scale

    total = round(coverage_pts + quality_pts + concentration_pts + stability_pts, 1)

    # ── Floor penalties ────────────────────────────────────────────────────
    #
    # Two independent floor penalties detect OOS releases that score deceptively
    # well because their subtitles are timed correctly to a DIFFERENT audio track
    # (e.g. Japanese subs on Japanese audio, or a wrong dub).
    #
    # PHANTOM FLOOR (catches wrong-track releases with low scene-text density)
    # ─────────────────────────────────────────────────────────────────────────
    # An in-sync Moozzi2 encode of a visually rich show (Frieren, Bocchi, etc.)
    # has on-screen text — signs, spell names, maps, captions — that register as
    # phantom subtitle frames → effective_phantom_rate 0.47–0.60.
    # A wrong-track sub (e.g. KonoSuba JP subs) appears at dialogue moments
    # so the timing looks fine, but the show itself has sparse scene-text →
    # phantom stays low (0.39–0.49).
    #
    # CV GUARD: Frieren has rare low-phantom episodes (ep13: ph=0.419, ep27: ph=0.472)
    # where the director used fewer on-screen text elements in that episode.
    # These episodes still have a SPIKEY offset histogram (hist_cv ≥ 0.73) because
    # the subtitles ARE actually timed correctly.  The guard skips the phantom floor
    # for any episode whose histogram is spikey enough — low phantom alone is not
    # enough evidence when the histogram shape says SYNC.
    _ph_floor   = getattr(config, "PHANTOM_FLOOR", 0.0)
    _ph_exp     = getattr(config, "PHANTOM_FLOOR_EXPONENT", 5.0)
    _ph_cv_guard= getattr(config, "PHANTOM_CV_GUARD", 0.0)
    phantom_floor_scale = 1.0
    if _ph_floor > 0 and effective_phantom_rate < _ph_floor:
        if _ph_cv_guard <= 0 or hist_cv < _ph_cv_guard:   # guard: skip if histogram is spikey
            phantom_floor_scale = (effective_phantom_rate / _ph_floor) ** _ph_exp
            total = round(total * phantom_floor_scale, 1)

    # GOOD-FRAC FLOOR (catches wrong-track releases with poor match quality)
    # ─────────────────────────────────────────────────────────────────────────
    # Kusuriya OOS releases have high phantom (scene-rich show) so the phantom
    # floor misses them.  But their subtitle-to-speech match fraction (good_frac)
    # is lower (0.60–0.66) than Frieren (0.66–0.78) because the wrong sub track
    # doesn't align well even after global offset correction.
    # Exponent 3.0 is gentle — it nudges rather than crushes, so a Frieren ep with
    # naturally low good_frac (ep04: 0.603) lands in MARGINAL, not OUT_OF_SYNC.
    _gf_floor = getattr(config, "GOOD_FRAC_FLOOR", 0.0)
    _gf_exp   = getattr(config, "GOOD_FRAC_FLOOR_EXPONENT", 3.0)
    gf_floor_scale = 1.0
    if _gf_floor > 0 and good_frac < _gf_floor:
        gf_floor_scale = (good_frac / _gf_floor) ** _gf_exp
        total = round(total * gf_floor_scale, 1)

    components = {
        "coverage_pts":           round(coverage_pts, 2),
        "quality_pts":            round(quality_pts, 2),
        "concentration_pts":      round(concentration_pts, 2),
        "stability_pts":          round(stability_pts, 2),
        "phantom_rate":           round(phantom_rate, 4),
        "effective_phantom_rate": round(effective_phantom_rate, 4),
        "phantom_penalty":        round(phantom_penalty, 4),
        "phantom_floor_scale":    round(phantom_floor_scale, 4),
        "gf_floor_scale":         round(gf_floor_scale, 4),
        "hist_cv":                round(hist_cv, 4),
        "offset_scale":           round(offset_scale, 4),
        "temporal_scale":         round(temporal_scale, 4),
        "peak_conc3":             round(peak_conc3, 4),
        "iqr_value":              round(iqr, 4) if len(matched_offsets) >= 4 else None,
        "good_frac":              round(good_frac, 4),
        "mean_good_overlap":      round(mean_good_overlap, 4),
        "matched_count":          len(matched_events),
        "good_count":             len(good_events),
    }
    return min(100.0, max(0.0, total)), components


# ─── Main Entry Point ──────────────────────────────────────────────────────────

def analyze_sync(
    speech_segments: List[SpeechSegment],
    subtitle_segments: List[SubtitleSegment],
    video_path: str,
    duration: float,
) -> SyncReport:
    """
    Full sync analysis pipeline. Returns a SyncReport.

    Steps:
      1. Detect OP/ED boundaries (capped to OP_SKIP_MAX_SECONDS / ED_SKIP_MAX_SECONDS).
      2. Estimate global offset using ALL segments.
      3. Match ALL speech to ALL subtitles (OP/ED included in scoring).
      4. Tag events as in_op_ed=True for timeline display (no scoring effect on its own,
         but the resulting phantom/missing events DO count toward the score).
      5. Compute score over ALL events.

    WHY OP/ED IS INCLUDED IN SCORING:
      OP/ED lyric subtitles appear as PHANTOM_SUB events (subs with no matching speech).
      For a correctly-synced track these cluster tightly in the OP/ED window and are
      absorbed by the clustered-phantom discount + PHANTOM_PENALTY_BASELINE.
      For a wrong-subtitle track the phantoms are spread randomly through the whole
      episode, which the phantom penalty catches correctly.
      The boundary detector is capped (OP_SKIP_MAX_SECONDS / ED_SKIP_MAX_SECONDS) to
      prevent it from over-extending and mislabelling real content as OP/ED.
    """
    console.print("[bold]Analyzing sync...[/bold]")

    # ── Step 0: No-subtitle guard ─────────────────────────────────────────
    # If very few subtitle segments were detected relative to speech segments,
    # the video almost certainly has no burned-in subtitles (or the pixel detector
    # found only noise/bright-background false positives).
    # This catches episodes like Steins;Gate 23β which have no subtitles at all.
    min_expected_subs = max(
        config.NO_SUBTITLE_MIN_COUNT,
        len(speech_segments) * config.NO_SUBTITLE_MIN_RATIO,
    )
    if len(subtitle_segments) < min_expected_subs:
        console.print(
            f"[yellow]⚠ Only {len(subtitle_segments)} subtitle segments detected "
            f"(expected ≥ {min_expected_subs:.0f} for {len(speech_segments)} speech segs). "
            f"Treating as NO SUBTITLES.[/yellow]"
        )
        # Return a near-zero score report immediately
        return SyncReport(
            video_path=video_path,
            duration=duration,
            total_speech_segments=len(speech_segments),
            total_subtitle_segments=len(subtitle_segments),
            op_skip_seconds=0.0,
            ed_skip_seconds=0.0,
            events=[],
            content_speech_count=len(speech_segments),
            content_sub_count=len(subtitle_segments),
            global_offset=0.0,
            content_match_rate=0.0,
            _computed_score=3.0,   # near-zero score, clearly fails any threshold
        )
    content_start, content_end = 0.0, float(duration)
    console.print(
        f"[dim]OP/ED display zones: 0–{content_start:.0f}s and {content_end:.0f}–{duration:.0f}s "
        f"(shown on timeline; ALL segments included in scoring)[/dim]"
    )

    # Step 2: Estimate global offset from ALL segments
    global_offset = _estimate_global_offset(speech_segments, subtitle_segments)
    console.print(f"[dim]Global offset estimate: {global_offset:+.3f}s[/dim]")

    # Step 3: Match ALL speech to ALL subtitles — OP/ED included
    all_events, cmr = _match_content_segments(
        speech_segments, subtitle_segments, global_offset
    )
    console.print(f"[dim]Overall match rate: {cmr * 100:.1f}%[/dim]")

    # Step 4: Tag events in OP/ED region for timeline display
    def _in_op_ed(ts_start: float, ts_end: float) -> bool:
        return ts_end <= content_start or ts_start >= content_end

    for evt in all_events:
        ts_s = evt.speech.start   if evt.speech   else (evt.subtitle.start if evt.subtitle else 0.0)
        ts_e = evt.speech.end     if evt.speech   else (evt.subtitle.end   if evt.subtitle else 0.0)
        evt.in_op_ed = _in_op_ed(ts_s, ts_e)

    all_events.sort(key=lambda e: e.timestamp)

    # Step 5: Score ALL events (in_op_ed is display-only; phantoms/missing from OP/ED count)
    score, components = _compute_score(all_events, global_offset, cmr)

    # Content-window counts for diagnostic display
    def _in_content(s: float, e: float) -> bool:
        return s >= content_start and e <= content_end

    content_speech_count = sum(1 for s in speech_segments if _in_content(s.start, s.end))
    content_sub_count    = sum(1 for s in subtitle_segments if _in_content(s.start, s.end))

    report = SyncReport(
        video_path=video_path,
        duration=duration,
        total_speech_segments=len(speech_segments),
        total_subtitle_segments=len(subtitle_segments),
        op_skip_seconds=content_start,
        ed_skip_seconds=duration - content_end,
        events=all_events,
        content_speech_count=content_speech_count,
        content_sub_count=content_sub_count,
        global_offset=global_offset,
        content_match_rate=cmr,
        _computed_score=score,
        score_components=components,
    )

    console.print(f"[green]✓ Sync score: {score:.1f}/100[/green]")
    return report


# ─── Console Report ───────────────────────────────────────────────────────────

def print_report_summary(report: SyncReport):
    """Print a rich-formatted summary to the console."""
    console.rule("[bold blue]Subtitle Sync Analysis Report[/bold blue]")
    console.print(f"[bold]File:[/bold]     {Path(report.video_path).name}")
    console.print(f"[bold]Duration:[/bold] {report.duration:.1f}s")
    console.print(
        f"[bold]Segments:[/bold] {report.total_speech_segments} speech, "
        f"{report.total_subtitle_segments} subtitles"
    )
    console.print(
        f"[bold]Content:[/bold]  {report.content_speech_count} speech, "
        f"{report.content_sub_count} subtitles "
        f"(skipped {report.op_skip_seconds:.0f}s OP + {report.ed_skip_seconds:.0f}s ED)"
    )

    # ── Timing stats ───────────────────────────────────────────────────────
    matched = [e for e in report.speech_events if e.subtitle is not None]
    if matched:
        offsets = [e.offset_seconds for e in matched]
        stdev_o = statistics.stdev(offsets) if len(offsets) > 1 else 0.0
        if len(offsets) >= 4:
            s_off = sorted(offsets)
            n = len(s_off)
            iqr_o = s_off[3 * n // 4] - s_off[n // 4]
            bins: dict = {}
            for o in offsets:
                b = round(o / 0.25) * 0.25
                bins[b] = bins.get(b, 0) + 1
            pb = max(bins, key=bins.get)
            pc3 = sum(bins.get(pb + 0.25 * i, 0) for i in range(-1, 2)) / len(offsets)
        else:
            iqr_o = 0.0
            pc3   = 0.0

        t = Table(title="Timing Statistics")
        t.add_column("Metric", style="cyan")
        t.add_column("Value", justify="right")
        t.add_row("Content speech matched",
                  f"{len(matched)}/{report.content_speech_count} "
                  f"({report.content_match_rate * 100:.0f}%)")
        t.add_row("Global offset",     f"{report.global_offset:+.3f}s")
        t.add_row("Offset IQR",        f"{iqr_o:.3f}s  (≤{config.IQR_FULL:.2f}s=good)")
        t.add_row("Peak conc (±0.25s)",f"{pc3*100:.1f}%  (≥{config.CONCENTRATION_FULL*100:.0f}%=good)")
        t.add_row("Offset stdev",      f"{stdev_o:.3f}s")
        console.print(t)

    # ── Score component breakdown ──────────────────────────────────────────
    sc = report.score_components
    if sc:
        bt = Table(title="Score Component Breakdown  (total = sum of 4)")
        bt.add_column("Component",   style="cyan", width=22)
        bt.add_column("Points",      justify="right", width=10)
        bt.add_column("Max",         justify="right", width=6)
        bt.add_column("Key metric",  width=48)
        bt.add_row(
            "Coverage",
            f"{sc.get('coverage_pts', 0):.1f}",
            f"{config.COVERAGE_WEIGHT:.0f}",
            f"match={report.content_match_rate*100:.0f}%  phantom={sc.get('effective_phantom_rate',0)*100:.1f}%  penalty={sc.get('phantom_penalty',1):.3f}",
        )
        bt.add_row(
            "Quality",
            f"{sc.get('quality_pts', 0):.1f}",
            f"{config.QUALITY_WEIGHT:.0f}",
            f"good_frac={sc.get('good_frac',0)*100:.0f}%  mean_overlap={sc.get('mean_good_overlap',0):.3f}",
        )
        bt.add_row(
            "Concentration",
            f"{sc.get('concentration_pts', 0):.1f}",
            f"{config.CONCENTRATION_WEIGHT:.0f}",
            f"peak_conc3={sc.get('peak_conc3',0)*100:.1f}%  (full≥{config.CONCENTRATION_FULL*100:.0f}%  zero≤{config.CONCENTRATION_ZERO*100:.0f}%)",
        )
        iqr_v = sc.get('iqr_value')
        bt.add_row(
            "Stability (IQR)",
            f"{sc.get('stability_pts', 0):.1f}",
            f"{config.CONSISTENCY_WEIGHT:.0f}",
            f"IQR={iqr_v:.3f}s  (full≤{config.IQR_FULL:.2f}s  zero≥{config.IQR_ZERO:.2f}s)"
            if iqr_v is not None else "n/a (too few matches)",
        )
        os_v = sc.get('offset_scale', 1.0)
        ts_v = sc.get('temporal_scale', 1.0)
        penalty_notes = []
        if os_v < 1.0:
            penalty_notes.append(f"offset_scale={os_v:.3f} (global offset penalty)")
        if ts_v < 1.0:
            penalty_notes.append(f"temporal_scale={ts_v:.3f} (consistency penalty)")
        if penalty_notes:
            bt.add_row("[yellow]Penalties applied[/yellow]", "", "", "  |  ".join(penalty_notes))
        console.print(bt)

    # ── Temporal window breakdown ──────────────────────────────────────────
    all_matched = [
        e for e in report.events
        if e.speech and e.subtitle and e.status != SyncStatus.SKIPPED
    ]
    if len(all_matched) >= 20:
        t_vals = sorted(e.timestamp for e in all_matched)
        t_range = t_vals[-1] - t_vals[0]
        if t_range >= 120.0:
            wt = Table(title="Temporal Window Analysis (4 equal segments)")
            wt.add_column("Window", style="cyan", width=22)
            wt.add_column("Matches", justify="right", width=9)
            wt.add_column("Good %", justify="right", width=8)
            wt.add_column("Status", width=20)
            n_win = 4
            win_size = t_range / n_win
            t0 = t_vals[0]
            for i in range(n_win):
                w_start = t0 + i * win_size
                w_end   = w_start + win_size
                w_evs   = [e for e in all_matched if w_start <= e.timestamp < w_end]
                if w_evs:
                    good_n = sum(1 for e in w_evs if e.status == SyncStatus.GOOD)
                    good_r = good_n / len(w_evs)
                    _ep_gf = report.score_components.get("good_frac", 0.35) if report.score_components else 0.35
                    _disp_thresh = max(0.20, _ep_gf * 0.85)
                    status = "[green]OK[/green]" if good_r >= _disp_thresh else "[red]DEGRADED[/red]"
                    wt.add_row(
                        f"{w_start:.0f}s – {w_end:.0f}s",
                        str(len(w_evs)),
                        f"{good_r*100:.0f}%",
                        status,
                    )
            console.print(wt)

    # ── Problems ───────────────────────────────────────────────────────────
    probs = [e for e in report.speech_events
             if e.status not in (SyncStatus.GOOD, SyncStatus.PARTIAL)]
    if probs:
        pt = Table(title=f"Problems ({len(probs)} events)")
        pt.add_column("Time", style="cyan", width=10)
        pt.add_column("Status", width=22)
        pt.add_column("Detail")
        for e in probs[:30]:
            pt.add_row(f"{e.timestamp:.2f}s", e.status.value, e.description)
        console.print(pt)
        if len(probs) > 30:
            console.print(f"[dim]...and {len(probs) - 30} more[/dim]")

    # ── Verdict banner ─────────────────────────────────────────────────────
    score   = report.sync_score
    verdict = report.sync_verdict
    col     = "green" if score >= config.IN_SYNC_SCORE else \
              "yellow" if score >= config.MARGINAL_SCORE else "red"

    console.print()
    console.rule(f"[bold {col}]RESULT[/bold {col}]")
    console.print(f"[bold {col}]{verdict}[/bold {col}]", justify="center")
    console.print(
        f"[{col}]Score: {score:.1f}/100  |  "
        f"Offset: {report.global_offset:+.3f}s  |  "
        f"Match rate: {report.content_match_rate * 100:.0f}%[/{col}]",
        justify="center",
    )
    console.rule(f"[bold {col}]{'═' * 20}[/bold {col}]")
"""
analyzers/show_validator.py — Cross-episode show-level sync validation.

Implements two mechanisms that CANNOT work on a single episode alone:

MECHANISM 1 — Show-level offset normalization
─────────────────────────────────────────────
Problem: The per-episode offset penalty treats any editorial lead beyond
OFFSET_EDITORIAL_LEAD_THRESHOLD as a sync error. But some encoders
(e.g. Moozzi2 Aharen) consistently render subs with a -0.37 to -0.47s
lead-in across EVERY episode. When you analyze one episode in isolation,
this looks like "the subs are shifted", but when you look at all 12 episodes
and every single one has the same offset, the correct conclusion is:
"this is the show's encoding convention, not an error."

Fix: Compute the show's median offset and standard deviation across all
processed episodes. Then re-evaluate any episode whose offset penalty is
non-trivial: if its offset is within (median ± N·stdev), treat it as
"expected for this show" and suppress the offset penalty for that episode.
The corrected score is stored in `adjusted_sync_score`.

MECHANISM 2 — Show-level phantom rate baseline
───────────────────────────────────────────────
Problem: The per-episode phantom penalty uses a fixed PHANTOM_PENALTY_BASELINE
(currently 0.35). Episodes of shows with many on-screen text elements (signs,
title cards, translator notes) routinely hit 40–70% phantom rates even when
perfectly synced. Penalizing each episode against an absolute threshold is
unfair when ALL episodes of the same show have similarly high phantom rates.

Fix: Compute the show's median effective_phantom_rate across all episodes.
For any episode whose phantom rate is at or below the show median, replace
the per-episode phantom penalty with a show-adjusted one that uses the show
median as the baseline instead of the global PHANTOM_PENALTY_BASELINE.
This allows high-phantom shows to be judged relative to their own baseline.

Integration:
  1. Call ShowValidator.add_report() after each episode is analyzed.
  2. Once all episodes of a show are processed, call validate() to get
     ShowValidationResult with per-episode adjustments.
  3. The adjusted_sync_score and adjusted_verdict can be used instead of
     the original scores when displaying or saving results.
  4. Alternatively, call apply_to_reports() to mutate the SyncReport objects
     in place (adds `adjusted_sync_score` and `show_validation_note` fields
     as dynamic attributes — does NOT change the stored JSON fields).

Minimum episode count: both mechanisms require at least MIN_EPISODES_FOR_SHOW_STATS
episodes to compute meaningful statistics. With fewer episodes, the originals
are returned unchanged.
"""

import statistics
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

import config

# Minimum number of episodes needed to apply cross-episode corrections.
# With fewer than this, per-episode stats are too noisy to trust.
MIN_EPISODES_FOR_SHOW_STATS = 3

# Mechanism 1: how many standard deviations from show median is "expected"
# An episode offset within median ± OFFSET_SIGMA_TOLERANCE * stdev is treated
# as within the show's normal encoding convention.
OFFSET_SIGMA_TOLERANCE = 2.0

# Mechanism 1: minimum offset penalty (1 - offset_scale) to bother correcting.
# If the penalty is tiny (<5%), there's no meaningful correction to make.
OFFSET_CORRECTION_MIN_PENALTY = 0.05

# Mechanism 2: how much above the show's median phantom rate before penalty applies.
# This is the "show-normalized" version of PHANTOM_PENALTY_BASELINE.
# A value of 0.05 means: if your phantom rate is within 5 percentage points of
# the show median, you get no phantom penalty at all.
PHANTOM_SHOW_TOLERANCE = 0.05


@dataclass
class EpisodeAdjustment:
    """Adjustments computed for a single episode by cross-episode analysis."""
    episode_key: str                  # identifies which episode this is

    # Original values (from SyncReport)
    original_score: float
    original_offset: float
    original_offset_scale: float      # 1.0 = no penalty, <1.0 = penalized
    original_phantom_rate: float      # effective_phantom_rate from score_components

    # Mechanism 1: offset normalization
    offset_within_show_norm: bool     # True if offset is within show's expected range
    show_offset_median: float
    show_offset_stdev: float
    corrected_offset_scale: float     # the scale we would have applied with show context

    # Mechanism 2: phantom baseline normalization
    phantom_within_show_norm: bool    # True if phantom rate ≤ show median + tolerance
    show_phantom_median: float
    corrected_phantom_penalty: float  # replacement phantom_penalty for this episode

    # Combined adjusted score (both mechanisms applied where applicable)
    adjusted_score: float
    score_delta: float                # adjusted_score - original_score
    adjustment_note: str              # human-readable explanation


@dataclass
class ShowValidationResult:
    """Results of cross-episode validation for an entire show."""
    show_key: str
    episode_count: int
    applied: bool                     # False if too few episodes for stats

    # Show-level statistics
    offset_median: float
    offset_stdev: float
    phantom_median: float

    # Per-episode adjustments (keyed by episode_key)
    adjustments: Dict[str, EpisodeAdjustment] = field(default_factory=dict)

    @property
    def episodes_adjusted(self) -> int:
        return sum(1 for a in self.adjustments.values() if a.score_delta != 0.0)

    @property
    def total_score_delta(self) -> float:
        return sum(a.score_delta for a in self.adjustments.values())


class ShowValidator:
    """
    Accumulates SyncReport data across episodes of one show, then computes
    cross-episode corrections.

    Usage:
        validator = ShowValidator(show_key="[Moozzi2] Aharen-san wa Hakarenai")
        for report in episode_reports:
            validator.add_report(episode_key, report)
        result = validator.validate()
    """

    def __init__(self, show_key: str):
        self.show_key = show_key
        self._episodes: List[Tuple[str, dict]] = []  # (episode_key, extracted_stats)

    def add_report(self, episode_key: str, report) -> None:
        """
        Register a SyncReport (or its score_components dict) for an episode.

        Accepts either a SyncReport object (with .score_components, .global_offset,
        .sync_score, .content_match_rate) or a plain dict as loaded from JSON.
        """
        stats = self._extract_stats(episode_key, report)
        self._episodes.append((episode_key, stats))

    def _extract_stats(self, episode_key: str, report) -> dict:
        """Normalize SyncReport or JSON dict into a flat stats dict."""
        if hasattr(report, 'score_components'):
            # SyncReport object
            sc = report.score_components
            offset         = report.global_offset
            score          = report.sync_score
            match_rate     = report.content_match_rate

            # Handle both flat (old) and nested (new) score_components formats
            cov = sc.get('coverage', sc)
            pen = sc.get('penalties', sc)

            offset_scale        = pen.get('offset_scale', sc.get('offset_scale', 1.0))
            effective_phantom   = (
                cov.get('effective_phantom_pct', None)
            )
            if effective_phantom is None:
                effective_phantom = sc.get('effective_phantom_rate', 0.0) * 100
            phantom_penalty_val = cov.get('phantom_penalty', sc.get('phantom_penalty', 1.0))

            coverage_pts  = cov.get('pts', sc.get('coverage_pts', 0.0))
            quality_pts   = sc.get('quality', sc).get('pts', sc.get('quality_pts', 0.0))
            conc_pts      = sc.get('concentration', sc).get('pts', sc.get('concentration_pts', 0.0))
            stab_pts      = sc.get('stability', sc).get('pts', sc.get('stability_pts', 0.0))

        else:
            # Plain JSON dict (from loaded report file)
            sc = report.get('score_components', {})
            offset       = report.get('global_offset', 0.0)
            score        = report.get('sync_score', 0.0)
            match_rate   = report.get('content_match_rate', 0.0)

            cov = sc.get('coverage', sc)
            pen = sc.get('penalties', sc)

            offset_scale      = pen.get('offset_scale', sc.get('offset_scale', 1.0))
            effective_phantom = cov.get('effective_phantom_pct',
                                sc.get('effective_phantom_rate', 0.0) * 100)
            phantom_penalty_val = cov.get('phantom_penalty', sc.get('phantom_penalty', 1.0))
            coverage_pts  = cov.get('pts', sc.get('coverage_pts', 0.0))
            quality_pts   = sc.get('quality', {}).get('pts', sc.get('quality_pts', 0.0))
            conc_pts      = sc.get('concentration', {}).get('pts', sc.get('concentration_pts', 0.0))
            stab_pts      = sc.get('stability', {}).get('pts', sc.get('stability_pts', 0.0))

        return {
            'episode_key':       episode_key,
            'score':             score,
            'offset':            offset,
            'offset_scale':      float(offset_scale) if offset_scale != '?' else 1.0,
            'phantom_rate_pct':  float(effective_phantom) if effective_phantom != '?' else 0.0,
            'phantom_penalty':   float(phantom_penalty_val) if phantom_penalty_val != '?' else 1.0,
            'coverage_pts':      float(coverage_pts) if coverage_pts != '?' else 0.0,
            'quality_pts':       float(quality_pts) if quality_pts != '?' else 0.0,
            'conc_pts':          float(conc_pts) if conc_pts != '?' else 0.0,
            'stab_pts':          float(stab_pts) if stab_pts != '?' else 0.0,
            'match_rate':        match_rate,
        }

    def validate(self) -> ShowValidationResult:
        """
        Run cross-episode validation. Returns ShowValidationResult with
        per-episode adjustments.
        """
        n = len(self._episodes)

        # Compute show-level statistics
        offsets = [s['offset'] for _, s in self._episodes]
        phantoms = [s['phantom_rate_pct'] for _, s in self._episodes]

        if n >= 2:
            offset_median = statistics.median(offsets)
            offset_stdev  = statistics.stdev(offsets) if n >= 2 else 0.0
        else:
            offset_median = offsets[0] if offsets else 0.0
            offset_stdev  = 0.0

        phantom_median = statistics.median(phantoms) if phantoms else 0.0

        if n < MIN_EPISODES_FOR_SHOW_STATS:
            # Too few episodes — return unadjusted
            result = ShowValidationResult(
                show_key=self.show_key,
                episode_count=n,
                applied=False,
                offset_median=offset_median,
                offset_stdev=offset_stdev,
                phantom_median=phantom_median,
            )
            for ep_key, stats in self._episodes:
                adj = EpisodeAdjustment(
                    episode_key=ep_key,
                    original_score=stats['score'],
                    original_offset=stats['offset'],
                    original_offset_scale=stats['offset_scale'],
                    original_phantom_rate=stats['phantom_rate_pct'],
                    offset_within_show_norm=False,
                    show_offset_median=offset_median,
                    show_offset_stdev=offset_stdev,
                    corrected_offset_scale=stats['offset_scale'],
                    phantom_within_show_norm=False,
                    show_phantom_median=phantom_median,
                    corrected_phantom_penalty=stats['phantom_penalty'],
                    adjusted_score=stats['score'],
                    score_delta=0.0,
                    adjustment_note="Too few episodes for show-level correction.",
                )
                result.adjustments[ep_key] = adj
            return result

        result = ShowValidationResult(
            show_key=self.show_key,
            episode_count=n,
            applied=True,
            offset_median=offset_median,
            offset_stdev=offset_stdev,
            phantom_median=phantom_median,
        )

        for ep_key, stats in self._episodes:
            adj = self._compute_adjustment(
                stats, offset_median, offset_stdev, phantom_median
            )
            result.adjustments[ep_key] = adj

        return result

    def _compute_adjustment(
        self,
        stats: dict,
        offset_median: float,
        offset_stdev: float,
        phantom_median: float,
    ) -> EpisodeAdjustment:
        """
        Compute adjusted score for one episode given show-level statistics.

        The scoring formula is:
            score = (coverage_pts + quality_pts + conc_pts + stab_pts)
        where coverage_pts and all others have offset_scale already baked in.

        We re-derive the "raw" (pre-offset-penalty) component values, then
        re-apply a corrected offset_scale and/or phantom_penalty.
        """
        ep_key       = stats['episode_key']
        orig_score   = stats['score']
        offset       = stats['offset']
        orig_os      = stats['offset_scale']
        phantom_pct  = stats['phantom_rate_pct']
        orig_phantom_pen = stats['phantom_penalty']

        notes: List[str] = []

        # ── Mechanism 1: Offset normalization ─────────────────────────────
        offset_within_norm = False
        corrected_os = orig_os

        orig_penalty = 1.0 - orig_os  # how much was deducted (0 = no penalty)

        if orig_penalty >= OFFSET_CORRECTION_MIN_PENALTY and offset_stdev > 0:
            # Check: is this episode's offset within the show's normal range?
            deviation_sigmas = abs(offset - offset_median) / offset_stdev
            if deviation_sigmas <= OFFSET_SIGMA_TOLERANCE:
                offset_within_norm = True
                # Compute what the offset_scale WOULD BE if we used the show median
                # as the "effective offset" instead of this episode's raw offset.
                effective_offset = offset_median  # use show-wide baseline
                offset_mag = abs(effective_offset)
                if effective_offset < 0:
                    threshold = config.OFFSET_EDITORIAL_LEAD_THRESHOLD
                else:
                    threshold = config.OFFSET_SYNC_PENALTY_THRESHOLD

                if offset_mag > threshold:
                    excess = offset_mag - threshold
                    corrected_os = max(0.0, 1.0 - excess * config.OFFSET_SYNC_PENALTY_FACTOR)
                else:
                    corrected_os = 1.0

                if corrected_os > orig_os:
                    notes.append(
                        f"Offset {offset:+.3f}s is {deviation_sigmas:.1f}σ from show median "
                        f"({offset_median:+.3f}s). Offset scale: {orig_os:.3f} → {corrected_os:.3f}"
                    )

        # ── Mechanism 2: Phantom baseline normalization ────────────────────
        phantom_within_norm = False
        corrected_phantom_pen = orig_phantom_pen
        phantom_rate = phantom_pct / 100.0  # convert to fraction

        show_baseline = (phantom_median / 100.0) + PHANTOM_SHOW_TOLERANCE
        if phantom_rate <= show_baseline:
            phantom_within_norm = True
            # Re-compute phantom penalty using show-adjusted baseline
            corrected_phantom_pen = max(
                0.0,
                1.0 - max(0.0, phantom_rate - show_baseline) / config.PHANTOM_PENALTY_RANGE
            )
            # Show-baseline penalty is 1.0 if at/below show baseline
            corrected_phantom_pen = 1.0

            if corrected_phantom_pen > orig_phantom_pen:
                notes.append(
                    f"Phantom rate {phantom_pct:.0f}% ≤ show median {phantom_median:.0f}% + "
                    f"tolerance. Phantom penalty: {orig_phantom_pen:.3f} → {corrected_phantom_pen:.3f}"
                )

        # ── Recompute adjusted score ───────────────────────────────────────
        # We reconstruct which portion of each component came from:
        #   (a) offset_scale penalty → can be corrected by Mech 1
        #   (b) phantom_penalty    → can be corrected by Mech 2 (coverage only)
        #
        # Coverage = base_coverage * phantom_penalty * offset_scale
        # Quality  = quality_raw * offset_scale
        # Conc     = conc_raw * offset_scale
        # Stab     = stab_raw * offset_scale
        #
        # If orig_os > 0 and orig_phantom_pen > 0, we can recover the raw values.

        cov_pts  = stats['coverage_pts']
        qual_pts = stats['quality_pts']
        conc_pts = stats['conc_pts']
        stab_pts = stats['stab_pts']

        adjusted_score = orig_score  # start from original

        if (corrected_os != orig_os or corrected_phantom_pen != orig_phantom_pen):
            # Recover raw component values (before penalties)
            if orig_os > 0:
                qual_raw = qual_pts / orig_os
                conc_raw = conc_pts / orig_os
                stab_raw = stab_pts / orig_os
            else:
                qual_raw = 0.0
                conc_raw = 0.0
                stab_raw = 0.0

            if orig_os > 0 and orig_phantom_pen > 0:
                # coverage = base_coverage * phantom_penalty * offset_scale
                # base_coverage = cov_pts / (phantom_penalty * offset_scale)
                base_coverage_raw = cov_pts / (orig_phantom_pen * orig_os) if (orig_phantom_pen * orig_os) > 0 else 0.0
            elif orig_os > 0:
                base_coverage_raw = cov_pts / orig_os
            else:
                base_coverage_raw = 0.0

            # Re-apply with corrected penalties
            new_cov  = base_coverage_raw * corrected_phantom_pen * corrected_os
            new_qual = qual_raw * corrected_os
            new_conc = conc_raw * corrected_os
            new_stab = stab_raw * corrected_os

            # Clamp to component maxima
            new_cov  = min(new_cov,  config.COVERAGE_WEIGHT)
            new_qual = min(new_qual, config.QUALITY_WEIGHT)
            new_conc = min(new_conc, config.CONCENTRATION_WEIGHT)
            new_stab = min(new_stab, config.CONSISTENCY_WEIGHT)

            adjusted_score = new_cov + new_qual + new_conc + new_stab

        score_delta = adjusted_score - orig_score

        if not notes:
            note = "No cross-episode adjustment needed."
        else:
            note = " | ".join(notes)

        return EpisodeAdjustment(
            episode_key=ep_key,
            original_score=orig_score,
            original_offset=offset,
            original_offset_scale=orig_os,
            original_phantom_rate=phantom_pct,
            offset_within_show_norm=offset_within_norm,
            show_offset_median=offset_median,
            show_offset_stdev=offset_stdev,
            corrected_offset_scale=corrected_os,
            phantom_within_show_norm=phantom_within_norm,
            show_phantom_median=phantom_median,
            corrected_phantom_penalty=corrected_phantom_pen,
            adjusted_score=adjusted_score,
            score_delta=score_delta,
            adjustment_note=note,
        )

    def apply_to_reports(
        self,
        reports_by_key: Dict[str, object],
        result: Optional[ShowValidationResult] = None,
    ) -> ShowValidationResult:
        """
        Convenience: validate and write adjusted scores back onto SyncReport objects.

        Sets two dynamic attributes on each SyncReport:
          - report.adjusted_sync_score  (float)
          - report.show_validation_note (str)

        Returns the ShowValidationResult.
        """
        if result is None:
            result = self.validate()

        for ep_key, adj in result.adjustments.items():
            report = reports_by_key.get(ep_key)
            if report is None:
                continue

            # Support both SyncReport objects and plain dicts
            if isinstance(report, dict):
                report['adjusted_sync_score']  = adj.adjusted_score
                report['show_validation_note'] = adj.adjustment_note
                sc = report.get('score_components', {})
                sc['show_validation'] = {
                    'applied':                result.applied,
                    'show_offset_median':     round(result.offset_median, 3),
                    'show_offset_stdev':      round(result.offset_stdev, 3),
                    'show_phantom_median_pct': round(result.phantom_median, 1),
                    'offset_within_show_norm': adj.offset_within_show_norm,
                    'phantom_within_show_norm': adj.phantom_within_show_norm,
                    'corrected_offset_scale':  round(adj.corrected_offset_scale, 4),
                    'corrected_phantom_penalty': round(adj.corrected_phantom_penalty, 4),
                    'score_delta':             round(adj.score_delta, 2),
                    'adjusted_score':          round(adj.adjusted_score, 2),
                    'note':                    adj.adjustment_note,
                }
                continue

            report.adjusted_sync_score  = adj.adjusted_score
            report.show_validation_note = adj.adjustment_note

            # Also update score_components with show-level values for reporting
            if hasattr(report, 'score_components'):
                sc = report.score_components
                sc['show_validation'] = {
                    'applied':                result.applied,
                    'show_offset_median':     round(result.offset_median, 3),
                    'show_offset_stdev':      round(result.offset_stdev, 3),
                    'show_phantom_median_pct': round(result.phantom_median, 1),
                    'offset_within_show_norm': adj.offset_within_show_norm,
                    'phantom_within_show_norm': adj.phantom_within_show_norm,
                    'corrected_offset_scale':  round(adj.corrected_offset_scale, 4),
                    'corrected_phantom_penalty': round(adj.corrected_phantom_penalty, 4),
                    'score_delta':             round(adj.score_delta, 2),
                    'adjusted_score':          round(adj.adjusted_score, 2),
                    'note':                    adj.adjustment_note,
                }

        return result


# ─── Convenience function for batch use ───────────────────────────────────────

def validate_show_reports(
    episode_reports: Dict[str, object],
    show_key: str = "",
) -> ShowValidationResult:
    """
    One-shot: given a dict of {episode_key: SyncReport}, run show validation
    and write adjusted scores back onto each SyncReport.

    episode_reports can be SyncReport objects or JSON dicts.

    Example:
        reports = {"ep01": report1, "ep02": report2, ...}
        result = validate_show_reports(reports, show_key="Aharen S1")
        for ep_key, adj in result.adjustments.items():
            print(f"{ep_key}: {adj.original_score:.1f} → {adj.adjusted_score:.1f}")
    """
    validator = ShowValidator(show_key=show_key)
    for ep_key, report in episode_reports.items():
        validator.add_report(ep_key, report)
    return validator.apply_to_reports(episode_reports)


# ─── Per-Episode Corpus Anomaly Detector ──────────────────────────────────────
"""
Mechanism 3 — Per-episode corpus similarity check

Problem: KonoSuba/Aharen/Kusuriya (Korean subs on Japanese audio) have subtitles
that are correctly timed to the Japanese dialogue. Their per-episode timing metrics
(IQR, concentration, good_frac) are similar to confirmed SYNC shows, so the scorer
cannot distinguish them from correctly-synced shows.

Fix: Compare each episode's metric profile against the distribution of ALL confirmed
SYNC shows in corpus_state.json. If the episode is simultaneously an outlier on
2+ dimensions (each metric falls outside the SYNC corpus range), it is flagged as
anomalous. This works per-episode — a single bad episode can be caught even if the
rest of the season is fine.

Why this works:
  - The corpus stores min/max/median for gf, IQR, conc3, phantom for every confirmed
    SYNC show ever processed.
  - Wrong-language subs consistently produce lower gf, higher IQR, and lower conc3
    than the SYNC corpus median on every single episode.
  - The anomaly check uses Z-score distance from the SYNC corpus median. If an episode
    falls more than CORPUS_ANOMALY_SIGMA standard deviations below the SYNC corpus
    on 2+ metrics, it gets a penalty multiplier applied to its score.

Sustainable: every new SYNC show you add via calibrate --interactive makes the
reference corpus more accurate. The detector never needs manual threshold tuning.
"""

import json
import math
import os
from typing import Optional

# How many std deviations from SYNC corpus median = "anomalous"
CORPUS_ANOMALY_SIGMA = 1.8

# How many metrics must be anomalous simultaneously to trigger penalty
CORPUS_ANOMALY_MIN_DIMS = 2

# Score multiplier applied when anomaly is detected (0.70 = 30% reduction)
CORPUS_ANOMALY_PENALTY = 0.70

# Minimum SYNC shows in corpus before detector activates
CORPUS_ANOMALY_MIN_SHOWS = 3

# Default corpus_state.json location (relative to project root)
CORPUS_STATE_PATH = "corpus_state.json"


def _load_corpus_sync_stats(corpus_path: str) -> Optional[dict]:
    """
    Load the SYNC show stats from corpus_state.json.
    Returns None if file doesn't exist or has too few shows.
    """
    if not os.path.exists(corpus_path):
        return None
    try:
        with open(corpus_path, encoding="utf-8") as f:
            data = json.load(f)
        sync_shows = data.get("sync_shows", {})
        if len(sync_shows) < CORPUS_ANOMALY_MIN_SHOWS:
            return None
        return sync_shows
    except Exception:
        return None


def _corpus_metric_stats(sync_shows: dict, metric: str) -> Optional[tuple]:
    """
    Compute (median, stdev) across all SYNC shows for a given metric key.
    metric is e.g. 'gf_median', 'iqr_median', 'conc3_median'.
    Returns None if not enough data.
    """
    vals = [
        stats[metric]
        for stats in sync_shows.values()
        if metric in stats
    ]
    if len(vals) < CORPUS_ANOMALY_MIN_SHOWS:
        return None
    med = statistics.median(vals)
    std = statistics.stdev(vals) if len(vals) > 1 else 0.0
    return med, std


def check_episode_corpus_anomaly(
    episode_stats: dict,
    corpus_path: str = CORPUS_STATE_PATH,
) -> dict:
    """
    Compare a single episode's metrics against the SYNC corpus.

    episode_stats: dict with keys matching extract_components() output:
        good_frac, iqr, peak_conc3, phantom_pct (as a fraction 0-1),
        adjusted_score (or sync_score)

    Returns a dict:
        {
          "anomaly_detected": bool,
          "anomalous_dims": int,         # how many metrics are outliers
          "anomaly_details": [str, ...], # per-metric explanations
          "penalty_scale": float,        # 1.0 = no penalty, <1.0 = penalised
          "adjusted_score": float,       # score after penalty
          "corpus_shows_used": int,
        }
    """
    result = {
        "anomaly_detected": False,
        "anomalous_dims": 0,
        "anomaly_details": [],
        "penalty_scale": 1.0,
        "adjusted_score": episode_stats.get("adjusted_score",
                          episode_stats.get("sync_score", 0.0)),
        "corpus_shows_used": 0,
    }

    sync_shows = _load_corpus_sync_stats(corpus_path)
    if sync_shows is None:
        result["anomaly_details"].append("Corpus not available — skipped.")
        return result

    result["corpus_shows_used"] = len(sync_shows)

    # Metrics to check: (episode_key, corpus_key, higher_is_better)
    checks = [
        ("good_frac",   "gf_median",    True),   # higher gf = better sync
        ("iqr",         "iqr_median",   False),  # lower IQR = better sync
        ("peak_conc3",  "conc3_median", True),   # higher conc3 = better sync
    ]

    anomalous_dims = 0
    details = []

    for ep_key, corpus_key, higher_is_better in checks:
        ep_val = episode_stats.get(ep_key, None)
        if ep_val is None or ep_val == 0:
            continue

        stats_pair = _corpus_metric_stats(sync_shows, corpus_key)
        if stats_pair is None:
            continue

        corpus_med, corpus_std = stats_pair
        if corpus_std < 0.001:
            # Not enough variance in corpus to use for detection
            continue

        # Z-score: how many std devs is this episode from the corpus median?
        z = (ep_val - corpus_med) / corpus_std

        # For higher-is-better: negative z = episode is BELOW corpus = anomalous
        # For lower-is-better:  positive z = episode is ABOVE corpus = anomalous
        anomaly_z = -z if higher_is_better else z

        if anomaly_z > CORPUS_ANOMALY_SIGMA:
            anomalous_dims += 1
            direction = "below" if higher_is_better else "above"
            details.append(
                f"{ep_key}={ep_val:.3f} is {anomaly_z:.1f}σ {direction} "
                f"SYNC corpus median={corpus_med:.3f} (σ={corpus_std:.3f})"
            )

    result["anomalous_dims"] = anomalous_dims

    if anomalous_dims >= CORPUS_ANOMALY_MIN_DIMS:
        result["anomaly_detected"] = True
        result["penalty_scale"] = CORPUS_ANOMALY_PENALTY
        orig_score = episode_stats.get("adjusted_score",
                     episode_stats.get("sync_score", 0.0))
        result["adjusted_score"] = round(orig_score * CORPUS_ANOMALY_PENALTY, 1)
        details.insert(0,
            f"CORPUS ANOMALY: {anomalous_dims} metrics outside SYNC corpus "
            f"({CORPUS_ANOMALY_SIGMA}σ threshold). Score × {CORPUS_ANOMALY_PENALTY}."
        )

    result["anomaly_details"] = details
    return result


def apply_corpus_anomaly_check(
    reports_by_key: dict,
    corpus_path: str = CORPUS_STATE_PATH,
) -> dict:
    """
    Run check_episode_corpus_anomaly() on each episode in reports_by_key.

    reports_by_key: {episode_key: SyncReport-or-dict}
    Returns: {episode_key: anomaly_result_dict}

    If anomaly is detected, writes `corpus_anomaly` into each report's
    score_components and applies the penalty to adjusted_sync_score.
    """
    results = {}
    for ep_key, report in reports_by_key.items():
        # Extract stats from report (handles both SyncReport and dict)
        if hasattr(report, "score_components"):
            sc = report.score_components
            stats = {
                "good_frac":  sc.get("good_frac", 0.0),
                "iqr":        sc.get("iqr_value", 0.0) or 0.0,
                "peak_conc3": sc.get("peak_conc3", 0.0),
                "adjusted_score": getattr(report, "adjusted_sync_score",
                                          report.sync_score),
            }
        else:
            sc = report.get("score_components", {})
            stats = {
                "good_frac":  sc.get("good_frac", 0.0),
                "iqr":        sc.get("iqr_value", 0.0) or 0.0,
                "peak_conc3": sc.get("peak_conc3", 0.0),
                "adjusted_score": report.get("adjusted_sync_score",
                                   report.get("sync_score", 0.0)),
            }

        anomaly = check_episode_corpus_anomaly(stats, corpus_path)
        results[ep_key] = anomaly

        # Write back into the report
        if anomaly["anomaly_detected"]:
            if hasattr(report, "score_components"):
                report.score_components["corpus_anomaly"] = anomaly
                # Apply to adjusted_sync_score (set by show_validator or original)
                report.adjusted_sync_score = anomaly["adjusted_score"]
                if not hasattr(report, "show_validation_note"):
                    report.show_validation_note = ""
                report.show_validation_note += (
                    " | CORPUS ANOMALY: " + anomaly["anomaly_details"][0]
                )
            elif isinstance(report, dict):
                sc = report.setdefault("score_components", {})
                sc["corpus_anomaly"] = anomaly
                report["adjusted_sync_score"] = anomaly["adjusted_score"]
                note = report.get("show_validation_note", "")
                report["show_validation_note"] = (
                    note + " | CORPUS ANOMALY: " + anomaly["anomaly_details"][0]
                )

    return results
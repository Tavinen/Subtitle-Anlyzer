"""
diagnostics/diagnostic_generator.py — Comprehensive diagnostic output for debugging.

Generates a machine-readable JSON file containing ALL internal state from the
analysis pipeline. If the sync result seems wrong, share this JSON with Claude
and the issue can be diagnosed and fixed precisely.

Usage:
    from diagnostics.diagnostic_generator import save_diagnostic
    save_diagnostic(report, speech_segments, subtitle_segments, frames, output_dir)

Output file: {output_dir}/{video_stem}_diagnostic.json
"""

import json
import math
import os
import statistics
from pathlib import Path
from typing import List, Optional

from analyzers.sync_analyzer import SyncReport, SyncStatus
from processors.audio_processor import SpeechSegment
from processors.video_processor import SubtitleFrame, SubtitleSegment
import config


def _offset_histogram(offsets: List[float], bin_width: float = 0.2) -> dict:
    """Build a histogram of offset values for visualization."""
    if not offsets:
        return {"bins": [], "counts": [], "bin_width": bin_width}

    lo = min(offsets) - bin_width
    hi = max(offsets) + bin_width
    n_bins = int((hi - lo) / bin_width) + 1
    counts = [0] * n_bins
    bin_edges = [round(lo + i * bin_width, 2) for i in range(n_bins + 1)]

    for v in offsets:
        idx = int((v - lo) / bin_width)
        if 0 <= idx < n_bins:
            counts[idx] += 1

    # Find peak
    peak_idx  = counts.index(max(counts)) if counts else 0
    peak_bin  = round(lo + peak_idx * bin_width, 2)

    return {
        "bin_width":  bin_width,
        "bin_edges":  bin_edges,
        "counts":     counts,
        "peak_at":    peak_bin,
        "peak_count": counts[peak_idx] if counts else 0,
    }


def save_diagnostic(
    report:           SyncReport,
    speech_segs:      List[SpeechSegment],
    subtitle_segs:    List[SubtitleSegment],
    frames:           Optional[List[SubtitleFrame]],
    output_dir:       str,
) -> str:
    """
    Save a full diagnostic JSON file.

    Contents:
      config_snapshot       — active config values
      video_info            — path, duration, content window
      raw_speech            — every speech segment (start, end, duration)
      raw_subtitles         — every subtitle segment (start, end, avg_score)
      content_analysis      — segments in the content window only
      global_offset_detail  — offset histogram + stats
      match_events          — every matched pair with offsets
      problem_events        — missing/phantom/early/late events
      op_ed_info            — what was excluded and why
      score_breakdown       — coverage, offset, stability components
      frame_samples         — subtitle score for every 10th frame (diagnostic)
      verdict               — final verdict text
    """
    os.makedirs(output_dir, exist_ok=True)
    stem     = Path(report.video_path).stem
    out_path = os.path.join(output_dir, f"{stem}_diagnostic.json")

    # ── Config snapshot ───────────────────────────────────────────────────
    cfg_snap = {
        "FRAME_SAMPLE_RATE":          config.FRAME_SAMPLE_RATE,
        "SUBTITLE_REGION_RATIO":      config.SUBTITLE_REGION_RATIO,
        "SUBTITLE_SCORE_THRESHOLD":   config.SUBTITLE_SCORE_THRESHOLD,
        "SUBTITLE_MIN_AVG_SCORE":     config.SUBTITLE_MIN_AVG_SCORE,
        "MIN_SUBTITLE_DURATION":      config.MIN_SUBTITLE_DURATION,
        "MAX_SUBTITLE_SEGMENT_DURATION": config.MAX_SUBTITLE_SEGMENT_DURATION,
        "VAD_THRESHOLD":              config.VAD_THRESHOLD,
        "VAD_MIN_SILENCE_MS":         config.VAD_MIN_SILENCE_MS,
        "MIN_SPEECH_DURATION":        config.MIN_SPEECH_DURATION,
        "MAX_SPEECH_SEGMENT_DURATION": config.MAX_SPEECH_SEGMENT_DURATION,
        "SYNC_TOLERANCE":             config.SYNC_TOLERANCE,
        "MATCH_SEARCH_WINDOW":        config.MATCH_SEARCH_WINDOW,
        "OFFSET_PENALTY_RADIUS":      config.OFFSET_PENALTY_RADIUS,
        "IN_SYNC_SCORE":              config.IN_SYNC_SCORE,
        "MARGINAL_SCORE":             config.MARGINAL_SCORE,
        "PHANTOM_FLOOR":              getattr(config, "PHANTOM_FLOOR", 0.0),
        "PHANTOM_FLOOR_EXPONENT":     getattr(config, "PHANTOM_FLOOR_EXPONENT", 5.0),
        "PHANTOM_CV_GUARD":           getattr(config, "PHANTOM_CV_GUARD", 0.0),
        "GOOD_FRAC_FLOOR":            getattr(config, "GOOD_FRAC_FLOOR", 0.0),
        "GOOD_FRAC_FLOOR_EXPONENT":   getattr(config, "GOOD_FRAC_FLOOR_EXPONENT", 3.0),
    }

    # ── Content window ────────────────────────────────────────────────────
    c_start = report.content_start
    c_end   = report.content_end
    content_speech = [s for s in speech_segs if s.start >= c_start and s.end <= c_end]
    content_subs   = [s for s in subtitle_segs if s.start >= c_start and s.end <= c_end]
    oped_speech    = [s for s in speech_segs if not (s.start >= c_start and s.end <= c_end)]
    oped_subs      = [s for s in subtitle_segs if not (s.start >= c_start and s.end <= c_end)]

    # ── Offset data from events ───────────────────────────────────────────
    matched_events = [
        e for e in report.events
        if e.speech and e.subtitle and not e.in_op_ed
    ]
    all_offsets = [round(e.offset_seconds, 3) for e in matched_events]

    offset_stats = {}
    if all_offsets:
        offset_stats = {
            "count":  len(all_offsets),
            "min":    round(min(all_offsets), 3),
            "max":    round(max(all_offsets), 3),
            "mean":   round(statistics.mean(all_offsets), 3),
            "median": round(statistics.median(all_offsets), 3),
            "stdev":  round(statistics.stdev(all_offsets), 3) if len(all_offsets) > 1 else 0.0,
            "histogram": _offset_histogram(all_offsets),
        }

    # ── Score breakdown (mirrors _compute_score exactly — v6) ────────────
    cmr = report.content_match_rate
    go  = report.global_offset

    matched_ev = [e for e in report.events if e.speech and e.subtitle and e.status.name != "SKIPPED"]
    phantom_ev = [e for e in report.events if e.subtitle and not e.speech and e.status.name != "SKIPPED"]
    good_ev    = [e for e in matched_ev if e.status.name == "GOOD"]

    total_content_subs = len(matched_ev) + len(phantom_ev)
    phantom_rate = len(phantom_ev) / total_content_subs if total_content_subs > 0 else 0.0

    oped_phantom_count = sum(
        1 for e in report.events
        if e.subtitle is not None and e.speech is None
        and e.status.name != "SKIPPED"
        and e.in_op_ed
    )
    if total_content_subs > 0:
        oped_phantom_discount = (oped_phantom_count / total_content_subs) * 0.70
    else:
        oped_phantom_discount = 0.0

    effective_phantom_rate = max(0.0, phantom_rate - oped_phantom_discount)
    baseline        = config.PHANTOM_PENALTY_BASELINE
    phantom_penalty = max(0.0, 1.0 - max(0.0, effective_phantom_rate - baseline)
                          / config.PHANTOM_PENALTY_RANGE)
    base_coverage   = min(30.0, (cmr / 0.85) * 30.0)
    coverage_pts    = round(base_coverage * phantom_penalty, 2)

    # v6: directional offset threshold, applied to ALL components
    offset_mag = abs(go)
    if go < 0:
        effective_threshold = getattr(config, 'OFFSET_EDITORIAL_LEAD_THRESHOLD', 0.30)
    else:
        effective_threshold = config.OFFSET_SYNC_PENALTY_THRESHOLD
    if offset_mag > effective_threshold:
        excess = offset_mag - effective_threshold
        offset_scale = max(0.0, 1.0 - excess * config.OFFSET_SYNC_PENALTY_FACTOR)
    else:
        offset_scale = 1.0
    coverage_pts = round(coverage_pts * offset_scale, 2)

    if good_ev and matched_ev:
        good_frac         = len(good_ev) / len(matched_ev)
        mean_good_overlap = statistics.mean(e.overlap_ratio for e in good_ev)
        quality_pts       = round(min(25.0, (good_frac * mean_good_overlap / 0.75) * 25.0) * offset_scale, 2)
    else:
        good_frac         = 0.0
        mean_good_overlap = 0.0
        quality_pts       = 0.0

    matched_offsets = [e.offset_seconds for e in matched_ev]

    if matched_offsets:
        bin_w = 0.25
        bins: dict = {}
        for o in matched_offsets:
            b = round(o / bin_w) * bin_w
            bins[b] = bins.get(b, 0) + 1
        peak_bin   = max(bins, key=bins.get)
        top3_count = sum(bins.get(peak_bin + bin_w * i, 0) for i in range(-1, 2))
        peak_conc3 = top3_count / len(matched_offsets)

        # Histogram coefficient of variation: mirrors sync_analyzer exactly.
        # High cv → spikey (one offset dominates) → real sync.
        # Low cv  → flat histogram → potential wrong-track.
        _bin_counts = list(bins.values())
        _mean_c     = statistics.mean(_bin_counts)
        hist_cv     = (statistics.stdev(_bin_counts) / _mean_c
                       if _mean_c > 0 and len(_bin_counts) > 1 else 0.0)
    else:
        peak_conc3 = 0.0
        hist_cv    = 0.0
    conc_frac      = max(0.0, min(1.0,
        (peak_conc3 - config.CONCENTRATION_ZERO)
        / (config.CONCENTRATION_FULL - config.CONCENTRATION_ZERO)
    ))
    concentration_pts = round(conc_frac * config.CONCENTRATION_WEIGHT * offset_scale, 2)

    if len(matched_offsets) >= 4:
        s_off = sorted(matched_offsets)
        n     = len(s_off)
        iqr   = s_off[3 * n // 4] - s_off[n // 4]
        _iqr_range = config.IQR_ZERO - config.IQR_FULL
        if _iqr_range > 0:
            stab_frac = max(0.0, min(1.0, (config.IQR_ZERO - iqr) / _iqr_range))
        else:
            stab_frac = 0.0
        stability_pts = round(stab_frac * config.CONSISTENCY_WEIGHT * offset_scale, 2)
    else:
        iqr           = 0.0
        stability_pts = 0.0

    # v6: temporal consistency penalty
    temporal_scale = 1.0
    if len(matched_ev) >= 20:
        t_vals = sorted(e.timestamp for e in matched_ev)
        t_range = t_vals[-1] - t_vals[0]
        if t_range >= 120.0:
            n_win = 4
            win_size = t_range / n_win
            t0 = t_vals[0]
            window_rates = []
            for i in range(n_win):
                w_start = t0 + i * win_size
                w_end   = w_start + win_size
                w_evs   = [e for e in matched_ev if w_start <= e.timestamp < w_end]
                if len(w_evs) >= 5:
                    good_in_win = sum(1 for e in w_evs if e.status.name == "GOOD")
                    window_rates.append(good_in_win / len(w_evs))
            if len(window_rates) >= 2:
                min_rate = min(window_rates)
                if min_rate < 0.35:
                    temporal_scale = max(0.0, min(1.0, 0.40 + (min_rate / 0.35) * 0.60))

    coverage_pts      = round(coverage_pts * temporal_scale, 2)
    quality_pts       = round(quality_pts * temporal_scale, 2)
    concentration_pts = round(concentration_pts * temporal_scale, 2)
    stability_pts     = round(stability_pts * temporal_scale, 2)
    total_pts         = round(coverage_pts + quality_pts + concentration_pts + stability_pts, 2)

    # ── Floor penalties — MUST mirror sync_analyzer._compute_score exactly ─
    _ph_floor  = getattr(config, "PHANTOM_FLOOR", 0.0)
    _ph_exp    = getattr(config, "PHANTOM_FLOOR_EXPONENT", 5.0)
    _ph_cv_grd = getattr(config, "PHANTOM_CV_GUARD", 0.0)
    phantom_floor_scale = 1.0
    if _ph_floor > 0 and effective_phantom_rate < _ph_floor:
        if _ph_cv_grd <= 0 or hist_cv < _ph_cv_grd:
            phantom_floor_scale = (effective_phantom_rate / _ph_floor) ** _ph_exp
            total_pts = round(total_pts * phantom_floor_scale, 2)

    _gf_floor = getattr(config, "GOOD_FRAC_FLOOR", 0.0)
    _gf_exp   = getattr(config, "GOOD_FRAC_FLOOR_EXPONENT", 3.0)
    gf_floor_scale = 1.0
    if _gf_floor > 0 and good_frac < _gf_floor:
        gf_floor_scale = (good_frac / _gf_floor) ** _gf_exp
        total_pts = round(total_pts * gf_floor_scale, 2)

    score_breakdown = {
        "coverage_pts":          coverage_pts,
        "exclusive_match_rate":  round(cmr, 4),
        "phantom_rate":          round(phantom_rate, 4),
        "phantom_penalty":       round(phantom_penalty, 4),
        "coverage_note":         (
            f"{cmr*100:.1f}% exclusive match × phantom_penalty={phantom_penalty:.3f} "
            f"(phantom_rate={phantom_rate*100:.1f}%)"
        ),
        "quality_pts":           quality_pts,
        "good_frac":             round(good_frac, 4),
        "mean_good_overlap":     round(mean_good_overlap, 4),
        "quality_note":          (
            f"{good_frac*100:.1f}% good events × {mean_good_overlap:.3f} mean overlap"
        ),
        "offset_scale":          round(offset_scale, 4),
        "offset_scale_note":     (
            f"global_offset={go:+.3f}s, threshold={'editorial' if go < 0 else 'lag'}="
            f"{effective_threshold:.2f}s → scale={offset_scale:.3f}"
        ),
        "temporal_scale":        round(temporal_scale, 4),
        "temporal_scale_note":   (
            f"min window good-rate applied as {temporal_scale:.3f} penalty"
            if temporal_scale < 1.0 else "no temporal consistency penalty"
        ),
        "concentration_pts":     concentration_pts,
        "peak_conc3":            round(peak_conc3, 4),
        "concentration_note":    (
            f"Peak bin concentration {peak_conc3*100:.1f}% in ±0.25s window "
            f"(full marks ≥{config.CONCENTRATION_FULL*100:.0f}%, zero ≤{config.CONCENTRATION_ZERO*100:.0f}%)"
        ),
        "stability_pts":         stability_pts,
        "iqr_value":             round(iqr, 4),
        "stability_note":        f"Offset IQR {iqr:.3f}s (lower = tighter clustering)",
        "total":                  total_pts,
        "threshold_in_sync":      config.IN_SYNC_SCORE,
        "threshold_marginal":     config.MARGINAL_SCORE,
        "effective_phantom_rate": round(effective_phantom_rate, 4),
        "phantom_floor_scale":    round(phantom_floor_scale, 4),
        "gf_floor_scale":         round(gf_floor_scale, 4),
        "hist_cv":                round(hist_cv, 4),
        "verdict":                report.sync_verdict,
    }

    # ── Per-event details ─────────────────────────────────────────────────
    def _event_dict(e):
        d = {
            "timestamp": round(e.timestamp, 3),
            "status":    e.status.name,
            "in_op_ed":  e.in_op_ed,
            "description": e.description,
        }
        if e.speech:
            d["speech"] = {
                "start": round(e.speech.start, 3),
                "end":   round(e.speech.end, 3),
                "dur":   round(e.speech.end - e.speech.start, 3),
            }
        if e.subtitle:
            d["subtitle"] = {
                "start":     round(e.subtitle.start, 3),
                "end":       round(e.subtitle.end, 3),
                "dur":       round(e.subtitle.end - e.subtitle.start, 3),
                "avg_score": round(e.subtitle.avg_score, 4),
            }
        if e.speech and e.subtitle:
            d["offset_seconds"] = round(e.offset_seconds, 3)
            d["overlap_ratio"]  = round(e.overlap_ratio, 3)
        return d

    match_events   = [_event_dict(e) for e in matched_events]
    problem_events = [
        _event_dict(e) for e in report.events
        if e.status not in (
            SyncStatus.GOOD, SyncStatus.PARTIAL, SyncStatus.SKIPPED
        )
    ]

    # ── Frame samples (every 10th frame, max 200) ─────────────────────────
    frame_samples = []
    if frames:
        step = max(1, len(frames) // 200)
        for i in range(0, len(frames), step):
            f = frames[i]
            frame_samples.append({
                "t":          round(f.timestamp, 3),
                "has_sub":    bool(f.has_subtitle),   # cast numpy.bool_ → Python bool
                "score":      round(float(f.subtitle_score), 4),
            })

    # ── Assemble ──────────────────────────────────────────────────────────
    data = {
        "_version":       5,
        "_description":   (
            "Diagnostic JSON for subtitle sync analysis v5. "
            "Share this file with Claude when results seem wrong."
        ),
        "config":         cfg_snap,
        "video_info": {
            "path":          report.video_path,
            "duration":      round(report.duration, 2),
            "content_start": round(c_start, 2),
            "content_end":   round(c_end, 2),
            "op_skip":       round(report.op_skip_seconds, 2),
            "ed_skip":       round(report.ed_skip_seconds, 2),
        },
        "segment_counts": {
            "total_speech":       len(speech_segs),
            "total_subtitles":    len(subtitle_segs),
            "content_speech":     len(content_speech),
            "content_subtitles":  len(content_subs),
            "oped_speech":        len(oped_speech),
            "oped_subtitles":     len(oped_subs),
        },
        "raw_speech": [
            {"start": round(s.start, 3), "end": round(s.end, 3),
             "dur": round(s.end - s.start, 3)}
            for s in speech_segs
        ],
        "raw_subtitles": [
            {"start": round(s.start, 3), "end": round(s.end, 3),
             "dur": round(s.end - s.start, 3), "avg_score": round(s.avg_score, 4)}
            for s in subtitle_segs
        ],
        "global_offset_estimate": go,
        "offset_statistics":      offset_stats,
        "score_breakdown":        score_breakdown,
        "match_events":           match_events,
        "problem_events":         problem_events,
        "op_ed_display_zones": {
            "note": "OP/ED detection is now used for TIMELINE DISPLAY ONLY — all segments contribute to score.",
            "content_start": round(c_start, 2),
            "content_end": round(c_end, 2),
            "speech_in_op_ed": [
                {"start": round(s.start, 3), "end": round(s.end, 3)}
                for s in speech_segs if not (s.start >= c_start and s.end <= c_end)
            ],
            "subtitles_in_op_ed": [
                {"start": round(s.start, 3), "end": round(s.end, 3)}
                for s in subtitle_segs if not (s.start >= c_start and s.end <= c_end)
            ],
        },
        "frame_samples": frame_samples,
        "verdict":        report.sync_verdict,
        "sync_score":     report.sync_score,
    }

    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)

    from rich.console import Console
    Console().print(f"[green]✓ Diagnostic saved:[/green] {out_path}")
    return out_path
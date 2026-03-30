"""
report/report_generator.py — Save JSON report + timeline PNG.
"""

import json
import os
from pathlib import Path
from typing import Optional

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import matplotlib.patches as mpatches

from analyzers.sync_analyzer import SyncReport, SyncStatus
import config


def save_json_report(report: SyncReport, output_dir: str) -> str:
    os.makedirs(output_dir, exist_ok=True)
    stem     = Path(report.video_path).stem
    out_path = os.path.join(output_dir, f"{stem}_sync_report.json")

    data = {
        "video_path":              report.video_path,
        "duration_seconds":        round(report.duration, 2),
        "sync_score":              round(report.sync_score, 2),
        "global_offset":           round(report.global_offset, 3),
        "content_match_rate":      round(report.content_match_rate, 4),
        "verdict":                 report.sync_verdict,
        "total_speech_segments":   report.total_speech_segments,
        "total_subtitle_segments": report.total_subtitle_segments,
        "content_speech_count":    report.content_speech_count,
        "content_sub_count":       report.content_sub_count,
        "op_skip_seconds":         round(report.op_skip_seconds, 2),
        "ed_skip_seconds":         round(report.ed_skip_seconds, 2),
        "summary": {
            "good_sync":        report.good_count,
            "missing_subtitles": len(report.missing_subtitles),
            "phantom_subtitles": len(report.phantom_subtitles),
            "early_subtitles":   len(report.early_subtitles),
            "late_subtitles":    len(report.late_subtitles),
        },
        # Score component breakdown — use these to understand WHY a video passed or failed.
        # Each component shows its raw points and the key metric that drove it.
        # If a video is misclassified, the component that's "wrong" points to which
        # config threshold needs adjustment.
        "score_components": {
            "coverage": {
                "pts":                    report.score_components.get("coverage_pts"),
                "max_pts":                config.COVERAGE_WEIGHT,
                "match_rate_pct":         round(report.content_match_rate * 100, 1),
                "phantom_rate_pct":       round(report.score_components.get("phantom_rate", 0) * 100, 1),
                "effective_phantom_pct":  round(report.score_components.get("effective_phantom_rate", 0) * 100, 1),
                "phantom_penalty":        report.score_components.get("phantom_penalty"),
            },
            "quality": {
                "pts":               report.score_components.get("quality_pts"),
                "max_pts":           config.QUALITY_WEIGHT,
                "good_frac_pct":     round(report.score_components.get("good_frac", 0) * 100, 1),
                "good_frac":         report.score_components.get("good_frac"),
                "mean_good_overlap": report.score_components.get("mean_good_overlap"),
                "tight_inlier_pct":  round(report.score_components.get("tight_inlier_rate", 0) * 100, 1),
            },
            "concentration": {
                "pts":          report.score_components.get("concentration_pts"),
                "max_pts":      config.CONCENTRATION_WEIGHT,
                "peak_conc3":   report.score_components.get("peak_conc3"),
                "full_at":      config.CONCENTRATION_FULL,
                "zero_at":      config.CONCENTRATION_ZERO,
            },
            "stability": {
                "pts":      report.score_components.get("stability_pts"),
                "max_pts":  config.CONSISTENCY_WEIGHT,
                "iqr_s":    report.score_components.get("iqr_value"),
                "full_at":  config.IQR_FULL,
                "zero_at":  config.IQR_ZERO,
            },
            "penalties": {
                "offset_scale":        report.score_components.get("offset_scale"),
                "temporal_scale":      report.score_components.get("temporal_scale"),
                "phantom_floor_scale": report.score_components.get("phantom_floor_scale", 1.0),
                "gf_floor_scale":      report.score_components.get("gf_floor_scale", 1.0),
                "hist_cv":                    report.score_components.get("hist_cv"),
                "transition_coherence_scale": report.score_components.get("transition_coherence_scale", 1.0),
                "transition_coherence_rate":  report.score_components.get("transition_coherence_rate"),
            },
            "thresholds": {
                "in_sync":  config.IN_SYNC_SCORE,
                "marginal": config.MARGINAL_SCORE,
            },
        },
        "events": [],
    }

    for evt in report.events:
        entry = {
            "timestamp":     round(evt.timestamp, 3),
            "status":        evt.status.name,
            "in_op_ed":      evt.in_op_ed,
            "description":   evt.description,
            "offset_seconds": round(evt.offset_seconds, 3),
            "overlap_ratio":  round(evt.overlap_ratio, 3),
        }
        if evt.speech:
            entry["speech"] = {
                "start": round(evt.speech.start, 3),
                "end":   round(evt.speech.end, 3),
            }
        if evt.subtitle:
            entry["subtitle"] = {
                "start": round(evt.subtitle.start, 3),
                "end":   round(evt.subtitle.end, 3),
            }
        data["events"].append(entry)

    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)

    from rich.console import Console
    Console().print(f"[green]✓ JSON report:[/green] {out_path}")
    return out_path


def save_timeline_image(report: SyncReport, output_dir: str) -> Optional[str]:
    if not config.GENERATE_TIMELINE:
        return None

    os.makedirs(output_dir, exist_ok=True)
    stem     = Path(report.video_path).stem
    out_path = os.path.join(output_dir, f"{stem}_timeline.png")

    duration  = report.duration
    fig_width = min(max(duration / 10, 20), 200)
    fig, axes = plt.subplots(4, 1, figsize=(fig_width, 8), sharex=True)
    score_str = f"{report.sync_score:.1f}/100  |  offset {report.global_offset:+.3f}s"
    # Strip emoji/non-BMP characters that matplotlib's default font can't render
    # (causes UserWarning and potential layout glitches on the saved PNG).
    import unicodedata
    def _safe(text: str) -> str:
        return "".join(
            c for c in text
            if unicodedata.category(c) not in ("So", "Cs")   # remove Symbols/surrogates
            and ord(c) < 0x10000   # keep BMP only
        ).strip()
    safe_verdict = _safe(report.sync_verdict)
    fig.suptitle(
        f"Sync Analysis — {stem}\n{safe_verdict}\nScore: {score_str}",
        fontsize=11, fontweight="bold",
    )

    ax_sp, ax_sub, ax_op, ax_iss = axes

    # Content window shading
    for ax in axes:
        ax.axvspan(0, report.content_start, alpha=0.08, color="orange", label="_nolegend_")
        ax.axvspan(report.content_end, duration, alpha=0.08, color="orange", label="_nolegend_")

    # Track 1: speech
    ax_sp.set_ylabel("Speech", fontsize=8)
    ax_sp.set_ylim(0, 1); ax_sp.set_yticks([])
    for e in report.events:
        if e.speech:
            col = "#808080" if e.in_op_ed else "#4a90d9"
            ax_sp.barh(0.5, e.speech.end - e.speech.start,
                       left=e.speech.start, height=0.6, color=col, alpha=0.8)

    # Track 2: subtitles (content)
    ax_sub.set_ylabel("Subtitles", fontsize=8)
    ax_sub.set_ylim(0, 1); ax_sub.set_yticks([])
    seen = set()
    for e in report.events:
        if e.subtitle and not e.in_op_ed:
            sid = id(e.subtitle)
            if sid not in seen:
                seen.add(sid)
                ax_sub.barh(0.5, e.subtitle.end - e.subtitle.start,
                            left=e.subtitle.start, height=0.6, color="#27ae60", alpha=0.8)

    # Track 3: OP/ED subtitles
    ax_op.set_ylabel("OP/ED Subs", fontsize=8)
    ax_op.set_ylim(0, 1); ax_op.set_yticks([])
    seen2 = set()
    for e in report.events:
        if e.subtitle and e.in_op_ed:
            sid = id(e.subtitle)
            if sid not in seen2:
                seen2.add(sid)
                ax_op.barh(0.5, e.subtitle.end - e.subtitle.start,
                           left=e.subtitle.start, height=0.6, color="#f39c12", alpha=0.5)

    # Track 4: issues
    ax_iss.set_ylabel("Issues", fontsize=8)
    ax_iss.set_ylim(0, 1); ax_iss.set_yticks([])
    cmap = {
        SyncStatus.MISSING_SUB: "#e74c3c",
        SyncStatus.PHANTOM_SUB: "#9b59b6",
        SyncStatus.EARLY_SUB:   "#3498db",
        SyncStatus.LATE_SUB:    "#e67e22",
        SyncStatus.PARTIAL:     "#f1c40f",
        SyncStatus.GOOD:        "#2ecc71",
    }
    for e in report.events:
        if e.in_op_ed:
            continue
        col = cmap.get(e.status, "gray")
        ax_iss.axvline(x=e.timestamp, color=col, linewidth=1.2, alpha=0.75)

    ax_iss.set_xlabel("Time (seconds)", fontsize=8)
    ax_iss.set_xlim(0, duration)

    patches = [
        mpatches.Patch(color="#4a90d9",  label="Speech (content)"),
        mpatches.Patch(color="#27ae60",  label="Subtitle (content)"),
        mpatches.Patch(color="#e74c3c",  label="Missing sub"),
        mpatches.Patch(color="#9b59b6",  label="Phantom sub"),
        mpatches.Patch(color="#3498db",  label="Early sub"),
        mpatches.Patch(color="#e67e22",  label="Late sub"),
        mpatches.Patch(color="orange",   alpha=0.2, label="OP/ED excluded"),
    ]
    fig.legend(handles=patches, loc="lower center", ncol=4,
               fontsize=7, bbox_to_anchor=(0.5, -0.01))
    plt.tight_layout(rect=[0, 0.06, 1, 1])
    plt.savefig(out_path, dpi=130, bbox_inches="tight")
    plt.close(fig)

    from rich.console import Console
    Console().print(f"[green]✓ Timeline:[/green] {out_path}")
    return out_path


def generate_all_reports(report: SyncReport, output_dir: str = config.OUTPUT_DIR):
    json_path = save_json_report(report, output_dir)
    png_path  = save_timeline_image(report, output_dir)
    return json_path, png_path
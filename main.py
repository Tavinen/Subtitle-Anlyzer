"""
main.py — Command-line entry point for subtitle sync analysis.

Usage:
    python main.py path/to/video.mp4 [path/to/another.mp4 ...]

    # Process a whole season folder (show-level cross-episode corrections applied):
    python main.py /path/to/show/Season1/*.mp4

Reports are saved to ./output/ as JSON + PNG.
A diagnostic JSON is also saved for debugging.

Cross-episode validation (show_validator):
    When multiple episodes of the SAME SHOW are processed together, two
    additional corrections are applied after all episodes finish:

    1. Show-level offset normalization:
       If an episode's global offset is within 2σ of the show's median offset,
       its offset penalty is recalculated using the show median as the baseline.
       This fixes false failures on shows where a consistent editorial lead
       (e.g. Moozzi2 Aharen's -0.37 to -0.47s lead) is misread as a sync error.

    2. Show-level phantom baseline:
       If an episode's effective phantom rate is at or below the show median,
       its phantom penalty is suppressed. This fixes false failures on shows
       with many on-screen text elements that generate high phantom rates in
       every episode.

    Show grouping: episodes are grouped by the first part of their filename
    (everything before " - XX " or " XX "). Override with --show-key.
"""

import re
import sys
from collections import defaultdict
from pathlib import Path

from rich.console import Console
from rich.table import Table

import config
from utils.device_utils import setup_environment
from processors.audio_processor import AudioProcessor
from processors.video_processor import VideoProcessor
from analyzers.sync_analyzer import analyze_sync, print_report_summary
from analyzers.show_validator import ShowValidator, ShowValidationResult
from report.report_generator import generate_all_reports
from diagnostics.diagnostic_generator import save_diagnostic

console = Console()


def _infer_show_key(video_path: str) -> str:
    """
    Extract show name from video filename for grouping.

    Examples:
      "[Moozzi2] Aharen-san wa Hakarenai - 01 (BD ...).mkv"
          → "[Moozzi2] Aharen-san wa Hakarenai"
      "[ReinForce] Bakemonogatari - 01 (BDRip ...).mkv"
          → "[ReinForce] Bakemonogatari"
    """
    stem = Path(video_path).stem
    # Pattern: "show name - NN ..." or "show name NN ..."
    m = re.match(r'^(.+?)\s*[-–]\s*\d+', stem)
    if m:
        return m.group(1).strip()
    m = re.match(r'^(.+?)\s+\d+\s', stem)
    if m:
        return m.group(1).strip()
    return stem  # single file → its own "show"


def analyze_video(video_path: str, device) -> dict:
    """
    Process one video. Returns a dict with the report and episode key.
    The report is a SyncReport object (show_validator will adjust it later).
    """
    console.rule(f"[bold blue]{Path(video_path).name}[/bold blue]")

    # Audio
    audio = AudioProcessor(device)
    speech_segs, duration = audio.process(video_path)

    # Video
    video = VideoProcessor(device)
    frames, sub_segs = video.process(video_path)

    # Sync analysis
    report = analyze_sync(speech_segs, sub_segs, video_path, duration)

    # Save initial reports immediately (will be updated after show validation)
    save_diagnostic(report, speech_segs, sub_segs, frames, config.OUTPUT_DIR)

    return {
        'video_path': video_path,
        'report':     report,
        'speech_segs': speech_segs,
        'sub_segs':   sub_segs,
        'frames':     frames,
    }


def print_show_validation_summary(
    show_key: str,
    result: ShowValidationResult,
    episode_results: list,
) -> None:
    """Print a rich table summarising cross-episode adjustments."""
    if not result.applied:
        console.print(
            f"[dim]Show validation skipped ({result.episode_count} episode(s) — "
            f"need {3}+ for cross-episode stats)[/dim]"
        )
        return

    console.rule(f"[bold cyan]Show-Level Validation: {show_key}[/bold cyan]")
    console.print(
        f"  Offset median: [cyan]{result.offset_median:+.3f}s[/cyan]  "
        f"stdev: [cyan]{result.offset_stdev:.3f}s[/cyan]  "
        f"Phantom median: [cyan]{result.phantom_median:.0f}%[/cyan]"
    )

    t = Table(show_header=True, header_style="bold")
    t.add_column("Episode", style="cyan", width=10)
    t.add_column("Orig", justify="right", width=7)
    t.add_column("Adj",  justify="right", width=7)
    t.add_column("Δ",    justify="right", width=7)
    t.add_column("Verdict", width=14)
    t.add_column("Reason", width=55)

    adjusted = 0
    for res in episode_results:
        ep_key = res['ep_key']
        adj    = result.adjustments.get(ep_key)
        if adj is None:
            continue
        delta = adj.score_delta
        if abs(delta) > 0.05:
            adjusted += 1

        orig_v = ("✅" if adj.original_score  >= config.IN_SYNC_SCORE else
                  "⚠️" if adj.original_score  >= config.MARGINAL_SCORE else "❌")
        adj_v  = ("✅" if adj.adjusted_score   >= config.IN_SYNC_SCORE else
                  "⚠️" if adj.adjusted_score   >= config.MARGINAL_SCORE else "❌")
        verdict_str = f"{orig_v} → {adj_v}" if orig_v != adj_v else f"  {orig_v}"

        # Truncate note for display
        note = adj.adjustment_note
        if len(note) > 53:
            note = note[:50] + "..."

        delta_str = f"[green]+{delta:.1f}[/green]" if delta > 0.1 else (
                    f"[red]{delta:.1f}[/red]"      if delta < -0.1 else
                    f"[dim]{delta:.1f}[/dim]")

        t.add_row(
            ep_key,
            f"{adj.original_score:.1f}",
            f"{adj.adjusted_score:.1f}",
            delta_str,
            verdict_str,
            note,
        )

    console.print(t)
    console.print(
        f"  [cyan]{adjusted}/{result.episode_count}[/cyan] episodes adjusted  |  "
        f"Total score delta: [cyan]{result.total_score_delta:+.1f}[/cyan]"
    )


def main():
    if len(sys.argv) < 2:
        console.print("[red]Usage: python main.py video1.mp4 [video2.mp4 ...][/red]")
        sys.exit(1)

    device = setup_environment(config.OPENCV_THREADS)

    # ── Step 1: Process all videos individually ────────────────────────────
    all_results = []   # list of {video_path, ep_key, show_key, report, ...}
    failed      = []

    from concurrent.futures import ThreadPoolExecutor, as_completed

    paths = [Path(p) for p in sys.argv[1:]]
    valid_paths = []
    for p in paths:
        if not p.exists():
            console.print(f"[red]File not found: {p}[/red]")
        else:
            valid_paths.append(p)

    # Run up to cpu_count//4 videos in parallel (min 2, max 8).
    # Old hard-cap of 2 left 14 cores idle on 16-core machines during CLI runs.
    import os as _os_mp
    max_workers = min(max(2, (_os_mp.cpu_count() or 4) // 4), 8, len(valid_paths))
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futures = {pool.submit(analyze_video, str(p), device): p for p in valid_paths}
        for future in as_completed(futures):
            p = futures[future]
            try:
                result = future.result()
                show_key = _infer_show_key(str(p))
                stem = p.stem
                ep_m = re.search(r'[-–]\s*(\d+)', stem) or re.search(r'\b(\d+)\b', stem)
                ep_key = f"ep{ep_m.group(1)}" if ep_m else stem[:12]
                result['show_key'] = show_key
                result['ep_key']   = ep_key
                all_results.append(result)
            except Exception as ex:
                console.print(f"[red]Error processing {p.name}: {ex}[/red]")
                import traceback
                console.print(traceback.format_exc())
                failed.append(str(p))

    if not all_results:
        console.print("[red]No episodes processed successfully.[/red]")
        sys.exit(1)

    # ── Step 2: Group episodes by show and run cross-episode validation ────
    shows: dict = defaultdict(list)
    for res in all_results:
        shows[res['show_key']].append(res)

    for show_key, ep_list in shows.items():
        # Build validator
        validator   = ShowValidator(show_key)
        reports_map = {}
        for res in ep_list:
            validator.add_report(res['ep_key'], res['report'])
            reports_map[res['ep_key']] = res['report']

        # Apply corrections (writes adjusted_sync_score onto each SyncReport)
        val_result = validator.apply_to_reports(reports_map)

        # Print show-level summary
        print_show_validation_summary(show_key, val_result, ep_list)

        # ── Step 3: Save final reports (with adjusted scores) ─────────────
        for res in ep_list:
            report = res['report']
            print_report_summary(report)
            generate_all_reports(report, config.OUTPUT_DIR)

    # ── Final summary ──────────────────────────────────────────────────────
    if len(all_results) > 1:
        console.rule("[bold]Processing Complete[/bold]")
        console.print(f"  Processed: [cyan]{len(all_results)}[/cyan] episode(s)")
        if failed:
            console.print(f"  Failed:    [red]{len(failed)}[/red]: {', '.join(Path(f).name for f in failed)}")

        pass_count = sum(
            1 for r in all_results
            if getattr(r['report'], 'adjusted_sync_score', r['report'].sync_score) >= config.IN_SYNC_SCORE
        )
        marg_count = sum(
            1 for r in all_results
            if config.MARGINAL_SCORE <= getattr(r['report'], 'adjusted_sync_score', r['report'].sync_score) < config.IN_SYNC_SCORE
        )
        fail_count = sum(
            1 for r in all_results
            if getattr(r['report'], 'adjusted_sync_score', r['report'].sync_score) < config.MARGINAL_SCORE
        )
        console.print(
            f"  Results:   [green]{pass_count} IN SYNC[/green]  |  "
            f"[yellow]{marg_count} MARGINAL[/yellow]  |  "
            f"[red]{fail_count} OUT OF SYNC[/red]"
        )


if __name__ == "__main__":
    main()
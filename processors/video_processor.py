"""
processors/video_processor.py — Fast OpenCV subtitle detector for burned-in anime subs.

Pipeline per frame (runs at 24fps):
  1. Isolate subtitle region (bottom 22% of frame)
  2. Build text-color mask (white, yellow, cyan, blue, green, magenta — common anime sub colors)
  3. Multi-cue scoring:
       Cue A: text-pixel ratio
       Cue B: connected component analysis (character blobs)
       Cue C: outline detection (dark ring around bright text)
       Cue D: edge density (text = high edge density)
       Cue E: vertical compactness (text in a band, not scattered)
  4. Accept frames above score threshold
  5. Merge accepted frames into subtitle segments
  6. Filter segments by duration and average score

No OCR needed — we detect text PRESENCE, not content.

Changes vs v8.0 base:
  - _build_text_mask: added blue, green, magenta channels for broader sub color coverage
  - score_frame: returns pixel_sig (compact 8×32 signature) alongside score
  - _merge: transition detector added (Pass 1.5); splits long segments at pixel-diff peaks
  - _reader_thread: uses 'file:' prefix so filenames with [ ] are treated literally by ffmpeg
  - _reader_thread: hwaccel fallback — tries d3d11va first, drops to software on failure
  - SubtitleFrame: pixel_sig field added (Optional[np.ndarray])
  - SubtitleSegment: transition_times field added (List[float])
  PERFORMANCE NOTE: FAST_REJECT_RATIO is intentionally kept at 0.004 (not 0.001) so the
  fast-exit gate remains effective — this is the single biggest determinant of scan speed.
"""

import os
import time as _time
import subprocess
import threading
import queue
from concurrent.futures import ThreadPoolExecutor, Future
from dataclasses import dataclass, field
from typing import List, Optional, Tuple

import cv2
import numpy as np
import torch
from tqdm import tqdm
from rich.console import Console

import config

console = Console()

# ── Module-level worker count — updated live by the ResourceMonitor ───────────
_target_workers:  int = max(1, (os.cpu_count() or 4) - 1)
_max_pool_workers: int = max(2, os.cpu_count() or 4)
# Number of concurrent analysis jobs running right now.
# Set by gui_app._start_job / _cleanup_worker so each job's ThreadPoolExecutor
# is sized to cpu_count // active_jobs — prevents the 5-job × 16-thread = 80
# thread explosion that saturates the scheduler without doing useful work.
_active_jobs: int = 1


@dataclass
class SubtitleFrame:
    timestamp: float
    has_subtitle: bool
    subtitle_score: float = 0.0
    # Compact 8×32 binary signature used by the transition detector.
    # None when the frame has no subtitle.
    pixel_sig: Optional[np.ndarray] = field(default=None, repr=False)


@dataclass
class SubtitleSegment:
    start: float
    end: float
    texts: List[str] = field(default_factory=list)
    avg_score: float = 0.0
    # Internal transition timestamps detected within this segment.
    transition_times: List[float] = field(default_factory=list)


# ─── Per-frame Detection ──────────────────────────────────────────────────────

def _build_text_mask(region: np.ndarray) -> np.ndarray:
    """
    Create a binary mask of pixels that look like subtitle text.
    Covers white, yellow, cyan, blue, green, magenta — the common anime sub colors.
    Also runs adaptive threshold on grayscale to catch semi-transparent / aliased text.
    """
    r = region[:, :, 2].astype(np.float32)
    g = region[:, :, 1].astype(np.float32)
    b = region[:, :, 0].astype(np.float32)

    white   = (r > 165) & (g > 165) & (b > 165)
    yellow  = (r > 175) & (g > 155) & (b < 110)
    cyan    = (g > 155) & (b > 155) & (r < 110)
    blue    = (b > 160) & (r < 110) & (g < 130)
    green   = (g > 160) & (r < 110) & (b < 110)
    magenta = (r > 160) & (b > 140) & (g < 110)
    bright  = (r + g + b) > 570

    pixel_mask = (white | yellow | cyan | blue | green | magenta | bright).astype(np.uint8) * 255

    gray = cv2.cvtColor(region, cv2.COLOR_BGR2GRAY)
    adaptive = cv2.adaptiveThreshold(
        gray, 255,
        cv2.ADAPTIVE_THRESH_GAUSSIAN_C,
        cv2.THRESH_BINARY,
        blockSize=15, C=-8,
    )

    return cv2.bitwise_or(pixel_mask, adaptive)


def _score_connected_components(text_mask: np.ndarray) -> Tuple[int, float]:
    """
    Run connected components on the text mask.
    Returns (valid_blob_count, horizontal_spread).
    A "valid blob" looks like a character glyph (right size, right aspect).
    """
    kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (2, 2))
    cleaned = cv2.morphologyEx(text_mask, cv2.MORPH_CLOSE, kernel)

    n, _, stats, _ = cv2.connectedComponentsWithStats(cleaned, connectivity=8)
    if n <= 1:
        return 0, 0.0

    h, w = text_mask.shape
    valid = []
    for i in range(1, n):
        bw   = stats[i, cv2.CC_STAT_WIDTH]
        bh   = stats[i, cv2.CC_STAT_HEIGHT]
        area = stats[i, cv2.CC_STAT_AREA]
        aspect = bw / bh if bh > 0 else 0
        if (
            8 <= area < h * w * 0.12
            and 4 <= bh < h * 0.85
            and aspect < 7
        ):
            valid.append(stats[i])

    if not valid:
        return 0, 0.0

    x_centres = [s[cv2.CC_STAT_LEFT] + s[cv2.CC_STAT_WIDTH] // 2 for s in valid]
    h_spread = (max(x_centres) - min(x_centres)) / w if len(x_centres) > 1 else 0.0
    return len(valid), h_spread


def _has_dark_outline(region: np.ndarray, text_mask: np.ndarray) -> bool:
    """
    Anime subtitles almost always have a dark outline.
    Dilate the text mask and check if the surrounding ring is dark.
    """
    kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (3, 3))
    dilated  = cv2.dilate(text_mask, kernel, iterations=2)
    outline  = cv2.bitwise_and(dilated, cv2.bitwise_not(text_mask))

    gray = cv2.cvtColor(region, cv2.COLOR_BGR2GRAY)
    px   = gray[outline > 0]
    if len(px) == 0:
        return False
    return float((px < 95).sum()) / len(px) > 0.32


def _edge_density(gray: np.ndarray) -> float:
    edges = cv2.Canny(gray, 45, 140)
    return float((edges > 0).sum()) / edges.size


def _vertical_compactness(text_mask: np.ndarray) -> float:
    """
    Returns 1.0 when all blob y-centres are in a compact horizontal band (text line).
    Returns 0.0 when blobs are scattered vertically (noise / background).
    """
    kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (2, 2))
    cleaned = cv2.morphologyEx(text_mask, cv2.MORPH_CLOSE, kernel)
    n, _, stats, _ = cv2.connectedComponentsWithStats(cleaned, connectivity=8)
    if n <= 2:
        return 0.0

    h = text_mask.shape[0]
    ys = []
    for i in range(1, n):
        area = stats[i, cv2.CC_STAT_AREA]
        if area >= 8:
            ys.append(stats[i, cv2.CC_STAT_TOP] + stats[i, cv2.CC_STAT_HEIGHT] // 2)

    if len(ys) < 2:
        return 0.0

    spread = (max(ys) - min(ys)) / h
    # Compact = small vertical spread (< 0.45 of region height = one or two lines)
    return max(0.0, 1.0 - spread / 0.45) if spread < 0.45 else 0.0


def _pixel_signature(region: np.ndarray) -> np.ndarray:
    """
    Compute a compact 8×32 binary signature of the subtitle region.
    Used by the transition detector to find sub-change boundaries within long segments.
    Only called on frames that already passed the subtitle threshold (cheap gate).
    """
    small = cv2.resize(region, (32, 8), interpolation=cv2.INTER_AREA)
    mask  = _build_text_mask(small)
    return (mask > 0).astype(np.uint8)


def score_frame(region: np.ndarray) -> Tuple[bool, float, Optional[np.ndarray]]:
    """
    Main per-frame detection. Returns (has_subtitle, confidence_score 0–1, pixel_sig).
    pixel_sig is None when has_subtitle is False (saves computation).

    Score accumulation:
      text_ratio cue    →  up to 0.25
      blob count cue    →  up to 0.25
      outline cue       →  0.30 (binary, strong indicator)
      edge density cue  →  up to 0.12
      vertical compact  →  up to 0.15
    """
    h, w = region.shape[:2]
    if h < 8 or w < 8:
        return False, 0.0, None

    text_mask  = _build_text_mask(region)
    text_ratio = float((text_mask > 0).sum()) / text_mask.size

    if text_ratio < config.FAST_REJECT_RATIO:
        return False, 0.0, None

    score = 0.0

    # Cue A: text pixel ratio
    if text_ratio > 0.006:
        score += 0.15
    if text_ratio > 0.015:
        score += 0.10

    # Cue B: connected components
    blob_count, h_spread = _score_connected_components(text_mask)
    if blob_count >= 3:
        score += 0.15
    if blob_count >= 7:
        score += 0.10
    if h_spread > 0.22:
        score += 0.10  # blobs spread horizontally = text line

    # Cue C: dark outline (very strong indicator)
    if blob_count >= 2 and _has_dark_outline(region, text_mask):
        score += 0.30

    # Cue D: edge density
    gray = cv2.cvtColor(region, cv2.COLOR_BGR2GRAY)
    ed = _edge_density(gray)
    if ed > 0.05:
        score += 0.07
    if ed > 0.10:
        score += 0.05

    # Cue E: vertical compactness
    if blob_count >= 2:
        vc = _vertical_compactness(text_mask)
        score += vc * 0.13

    has_sub = score >= config.SUBTITLE_SCORE_THRESHOLD
    sig     = _pixel_signature(region) if has_sub else None
    return has_sub, round(score, 4), sig


# ─── VideoProcessor ───────────────────────────────────────────────────────────

class VideoProcessor:
    def __init__(self, device: torch.device):
        self.device = device
        cv2.ocl.setUseOpenCL(True)
        ocl = cv2.ocl.useOpenCL()
        status = "OpenCL GPU ✓" if ocl else "CPU"
        console.print(f"[bold]Video Processor:[/bold] {status} | {config.FRAME_SAMPLE_RATE}fps sampling")

    # ── ffmpeg reader thread ────────────────────────────────────────────────

    def _reader_thread(self, video_path: str, out_q: queue.Queue):
        # Prefix with "file:" so ffmpeg treats [ ] in filenames as literals, not glob wildcards.
        safe_input = f"file:{video_path}"

        try:
            probe = subprocess.run(
                ["ffprobe", "-v", "error", "-select_streams", "v:0",
                 "-show_entries", "stream=width,height",
                 "-of", "csv=p=0", safe_input],
                capture_output=True, text=True, timeout=12,
            )
            w, h = map(int, probe.stdout.strip().split(","))
        except Exception as ex:
            console.print(f"[red]ffprobe failed: {ex}[/red]")
            out_q.put(None)
            return

        # Apply decode-time scale — cuts pipe bandwidth ~4x at DECODE_SCALE=0.5.
        scale  = max(0.25, min(1.0, config.DECODE_SCALE))
        out_w  = max(2, int(w * scale / 2) * 2)   # round to even
        out_h  = max(2, int(h * scale / 2) * 2)

        frame_bytes = out_w * out_h * 3
        sub_h = int(out_h * config.SUBTITLE_REGION_RATIO)
        sub_y = out_h - sub_h
        sample_rate = config.FRAME_SAMPLE_RATE

        hwaccel    = getattr(config, "FFMPEG_HWACCEL", "d3d11va")
        vf         = f"fps={sample_rate},scale={out_w}:{out_h}:flags=bilinear"

        def _build_cmd(use_hw: bool) -> list:
            c = ["ffmpeg", "-loglevel", "error", "-threads", "0"]
            if use_hw and hwaccel:
                c += ["-hwaccel", hwaccel]
            c += ["-i", safe_input, "-vf", vf, "-f", "rawvideo", "-pix_fmt", "bgr24", "pipe:1"]
            return c

        def _open_proc(use_hw: bool):
            return subprocess.Popen(
                _build_cmd(use_hw),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                bufsize=frame_bytes * 16,
            )

        # Try hwaccel first; fall back to software on failure.
        proc      = _open_proc(use_hw=bool(hwaccel))
        probe_raw = proc.stdout.read(frame_bytes)

        if len(probe_raw) < frame_bytes and hwaccel:
            err = proc.stderr.read(300).decode(errors="replace").strip()
            proc.stdout.close(); proc.stderr.close(); proc.wait()
            console.print(
                f"[yellow]⚠ hwaccel ({hwaccel}) failed "
                f"({err[:100] if err else 'empty pipe'}) — retrying CPU-only[/yellow]"
            )
            proc      = _open_proc(use_hw=False)
            proc.stderr.close()
            probe_raw = proc.stdout.read(frame_bytes)
        else:
            proc.stderr.close()

        try:
            idx   = 0
            batch: list = []

            def _push(raw: bytes, i: int):
                frame  = np.frombuffer(raw, dtype=np.uint8).reshape((out_h, out_w, 3))
                region = frame[sub_y:, :].copy()
                batch.append((i / sample_rate, region))
                if len(batch) >= config.OCR_BATCH_SIZE:
                    out_q.put(list(batch))
                    batch.clear()

            if len(probe_raw) == frame_bytes:
                _push(probe_raw, idx); idx += 1

            while True:
                raw = proc.stdout.read(frame_bytes)
                if len(raw) < frame_bytes:
                    break
                _push(raw, idx); idx += 1

            if batch:
                out_q.put(list(batch))

        except Exception as ex:
            console.print(f"[red]Frame reader error: {ex}[/red]")
        finally:
            try:
                proc.stdout.close()
                proc.wait()
            except Exception:
                pass
        out_q.put(None)

    # ── frame processing ────────────────────────────────────────────────────

    def _scan_frames(self, video_path: str) -> List[SubtitleFrame]:
        # Probe duration for progress bar
        duration = 0.0
        try:
            pr = subprocess.run(
                ["ffprobe", "-v", "error",
                 "-show_entries", "format=duration",
                 "-of", "default=noprint_wrappers=1:nokey=1", f"file:{video_path}"],
                capture_output=True, text=True,
            )
            duration = float(pr.stdout.strip())
        except Exception:
            pass

        estimated = int(duration * config.FRAME_SAMPLE_RATE) or 1000
        console.print(
            f"Video: {duration:.1f}s — sampling at {config.FRAME_SAMPLE_RATE}fps "
            f"(~{estimated} frames)  |  decode scale {config.DECODE_SCALE}×"
            f"  |  {_target_workers} scoring threads (adaptive)"
            f"  |  {max(2, _max_pool_workers // max(1, _active_jobs))} pool workers"
            f"  |  batch {config.OCR_BATCH_SIZE}fr"
        )

        # Queue sized to keep all scoring threads well-fed without wasting RAM.
        buf_size = max(_max_pool_workers * 3, config.FRAME_BUFFER_SIZE // config.OCR_BATCH_SIZE)
        out_q: queue.Queue = queue.Queue(maxsize=buf_size)

        reader = threading.Thread(
            target=self._reader_thread, args=(video_path, out_q), daemon=True
        )
        reader.start()

        def _score_batch(batch: list) -> List[SubtitleFrame]:
            out = []
            for ts, region in batch:
                has_sub, sc, sig = score_frame(region)
                out.append(SubtitleFrame(timestamp=ts, has_subtitle=has_sub,
                                         subtitle_score=sc, pixel_sig=sig))
            return out

        all_results: List[SubtitleFrame] = []
        pending: List[Future] = []   # kept in submission order for monotonic timestamps

        pbar = tqdm(total=estimated, desc="Frame scan", unit="fr")

        # Size the pool to cpu_count // active_jobs so 5 concurrent jobs each
        # get ~3 threads (≈15 total) instead of 5 × 16 = 80 threads thrashing
        # the kernel scheduler. _target_workers still throttles in-flight batches.
        per_job_pool = max(2, _max_pool_workers // max(1, _active_jobs))
        with ThreadPoolExecutor(max_workers=per_job_pool) as pool:
            while True:
                # ── Throttle: drain ANY completed future when too many in-flight ──
                # FIX 1: was sleep(0.02) — 20ms idle gap was visible as per-core valleys
                #         in Task Manager. Now 2ms: cores idle at most 2ms between batches.
                # FIX 2: was draining front-only (pending[0]). If front is slow (complex
                #         frames) but later futures finished, we slept repeatedly even
                #         though results were ready. Now drains the first completed future
                #         found anywhere in the list, then re-checks the ceiling.
                #         Final sort on timestamp restores order after out-of-order drains.
                while len(pending) >= _target_workers + 4:
                    drained = False
                    for i, fut in enumerate(pending):
                        if fut.done():
                            res = pending.pop(i).result()
                            all_results.extend(res)
                            pbar.update(len(res))
                            drained = True
                            break
                    if not drained:
                        _time.sleep(0.002)  # 2ms yield — was 0.02 (10x too long)

                try:
                    batch = out_q.get(timeout=10.0)
                except queue.Empty:
                    break
                if batch is None:
                    break

                pending.append(pool.submit(_score_batch, batch))

                # FIX 3: opportunistic drain of ANY completed future, not just front.
                # Keeps all_results growing continuously and ceiling from filling up.
                i = 0
                while i < len(pending):
                    if pending[i].done():
                        res = pending.pop(i).result()
                        all_results.extend(res)
                        pbar.update(len(res))
                    else:
                        i += 1

            # Final drain (order does not matter — sort below handles it)
            for fut in pending:
                res = fut.result()
                all_results.extend(res)
                pbar.update(len(res))

        pbar.close()
        reader.join()

        sub_count = sum(1 for f in all_results if f.has_subtitle)
        console.print(
            f"[green]✓ {sub_count}/{len(all_results)} frames flagged as subtitle[/green]"
        )
        # Results are already in order (futures drained in submission order),
        # but sort defensively in case any out-of-order drain happened.
        all_results.sort(key=lambda f: f.timestamp)
        return all_results

    # ── segment merging ─────────────────────────────────────────────────────

    def _merge(self, frames: List[SubtitleFrame]) -> List[SubtitleSegment]:
        """
        Merge consecutive subtitle frames into segments.

        Bridge gap: up to 2 frame-intervals (handles one missed detection).
        Pass 1.5: transition detector — splits long sub segments at pixel-diff peaks.
        Max duration: forced split at weakest frame when segment is too long.
        Min duration + min core score: filter out noise.
        """
        if not frames:
            return []

        fi = 1.0 / config.FRAME_SAMPLE_RATE
        bridge = min(fi * 2.5, 0.45)   # max 0.45s bridge regardless of fps
        max_dur = config.MAX_SUBTITLE_SEGMENT_DURATION
        min_dur = config.MIN_SUBTITLE_DURATION
        min_core = config.SUBTITLE_MIN_AVG_SCORE

        # Pass 1: basic merge
        raw: List[Tuple[float, float, List[SubtitleFrame]]] = []
        seg_start: Optional[float] = None
        seg_end: Optional[float] = None
        seg_frames: List[SubtitleFrame] = []

        for f in frames:
            if f.has_subtitle:
                if seg_start is None:
                    seg_start, seg_end, seg_frames = f.timestamp, f.timestamp, [f]
                elif f.timestamp - seg_end <= bridge:
                    seg_end = f.timestamp
                    seg_frames.append(f)
                else:
                    raw.append((seg_start, seg_end, seg_frames))
                    seg_start, seg_end, seg_frames = f.timestamp, f.timestamp, [f]
            else:
                if seg_start is not None:
                    raw.append((seg_start, seg_end, seg_frames))
                    seg_start = seg_end = None
                    seg_frames = []

        if seg_start is not None:
            raw.append((seg_start, seg_end, seg_frames))

        # Pass 1.5: transition detection within each raw segment.
        # Compares the compact pixel_sig of adjacent subtitle frames; a spike in
        # XOR-difference indicates a subtitle change (new line / new sub appearing).
        TRANSITION_DIFF_FACTOR   = getattr(config, "SUBTITLE_TRANSITION_FACTOR",   3.0)
        TRANSITION_MIN_DIFF      = getattr(config, "SUBTITLE_TRANSITION_MIN_DIFF",  0.10)
        TRANSITION_COOLDOWN_SECS = getattr(config, "SUBTITLE_TRANSITION_COOLDOWN",  0.5)

        def _find_transitions(flist: List[SubtitleFrame]) -> List[float]:
            sig_frames = [f for f in flist if f.pixel_sig is not None]
            if len(sig_frames) < 3:
                return []
            n_pixels = sig_frames[0].pixel_sig.size
            diffs = [
                float(np.bitwise_xor(sig_frames[i].pixel_sig,
                                     sig_frames[i - 1].pixel_sig).sum()) / n_pixels
                for i in range(1, len(sig_frames))
            ]
            if not diffs:
                return []
            import statistics as _st
            threshold   = max(_st.median(diffs) * TRANSITION_DIFF_FACTOR, TRANSITION_MIN_DIFF)
            transitions = []
            last_ts     = -999.0
            for i, diff in enumerate(diffs):
                if diff >= threshold:
                    ts = sig_frames[i].timestamp
                    if ts - last_ts >= TRANSITION_COOLDOWN_SECS:
                        transitions.append(ts)
                        last_ts = ts
            return transitions

        raw_with_transitions = [(s, e, fl, _find_transitions(fl)) for s, e, fl in raw]

        # Pass 2: force-split long segments at weakest-score frame
        def _split(start, end, flist) -> List[SubtitleSegment]:
            if end - start <= max_dur or len(flist) < 2:
                return [SubtitleSegment(start=start, end=end)]
            # weakest point in middle 60%
            margin = max(1, int(len(flist) * 0.20))
            mid = flist[margin:-margin] if margin < len(flist) - margin else flist
            si = min(range(len(mid)), key=lambda i: mid[i].subtitle_score)
            si += margin
            left, right = flist[:si], flist[si:]
            out = []
            if left:
                out += _split(left[0].timestamp, left[-1].timestamp, left)
            if right:
                out += _split(right[0].timestamp, right[-1].timestamp, right)
            return out

        # Pass 3: apply duration + score filters; attach transition times
        def _core_score(flist: List[SubtitleFrame]) -> float:
            if not flist:
                return 0.0
            scores = sorted((f.subtitle_score for f in flist), reverse=True)
            top = scores[: max(1, int(len(scores) * 0.70))]
            return top[len(top) // 2]  # median of top 70%

        out: List[SubtitleSegment] = []
        for s, e, fl, transitions in raw_with_transitions:
            for piece in _split(s, e, fl):
                dur = piece.end - piece.start
                if dur < min_dur:
                    continue
                pf = [f for f in fl if piece.start - 0.02 <= f.timestamp <= piece.end + 0.02]
                cs = _core_score(pf)
                if cs < min_core:
                    continue
                piece.avg_score        = cs
                piece.transition_times = [t for t in transitions if piece.start < t < piece.end]
                out.append(piece)

        n_trans = sum(len(s.transition_times) for s in out)
        if n_trans:
            console.print(f"[dim]  Transition detector: {n_trans} transitions found[/dim]")
        return out

    # ── public API ──────────────────────────────────────────────────────────

    def process(self, video_path: str) -> Tuple[List[SubtitleFrame], List[SubtitleSegment]]:
        console.print(f"[bold]Scanning video:[/bold] {video_path}")
        frames   = self._scan_frames(video_path)
        segments = self._merge(frames)
        console.print(f"[green]✓ {len(segments)} subtitle segments detected[/green]")
        return frames, segments
"""
processors/audio_processor.py — Voice Activity Detection for anime audio.

Pipeline:
  1. Extract audio to a temporary 16kHz mono WAV via ffmpeg.
  2. Run Silero VAD to get raw speech segments.
  3. Post-split any segment > MAX_SPEECH_SEGMENT_DURATION at its quietest point.
  4. Return list of SpeechSegment with start/end in seconds.
"""

import os
import tempfile
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import List, Tuple

import numpy as np
import torch
from tqdm import tqdm
from rich.console import Console

import config

console = Console()


@dataclass
class SpeechSegment:
    start: float
    end: float
    confidence: float = 1.0
    is_vocal: bool = True

    @property
    def duration(self) -> float:
        return self.end - self.start


class AudioProcessor:
    def __init__(self, device: torch.device):
        self.device = device
        self._model = None
        self._utils = None
        console.print("[bold]Loading Silero VAD...[/bold]")
        self._load_vad()

    def _load_vad(self):
        self._model, self._utils = torch.hub.load(
            repo_or_dir="snakers4/silero-vad",
            model="silero_vad",
            force_reload=False,
            onnx=False,
            verbose=False,
        )
        # No .to("cpu") — Silero loads to CPU by default; calling .to() inside a QThread deadlocks
        console.print("[green]✓ Silero VAD loaded (CPU)[/green]")

    # ── audio extraction ────────────────────────────────────────────────────

    def extract_audio(self, video_path: str) -> Tuple[str, float]:
        """Extract audio to a temp 16kHz mono WAV. Returns (path, duration_s)."""
        console.print(f"[bold]Extracting audio:[/bold] {Path(video_path).name}")
        tmp = tempfile.NamedTemporaryFile(suffix=".wav", delete=False)
        tmp.close()

        # Build the base ffmpeg command.
        # -threads 0 → use all available CPU cores for demux/decode/resample.
        # -resampler soxr → faster, higher-quality resampler (optional compile
        #   feature — not present in all Windows ffmpeg builds). We attempt it
        #   first and silently fall back to the default resampler (swr) if
        #   ffmpeg returns a non-zero exit code, which avoids breaking on builds
        #   that don't include libsoxr.
        # Prefix input with "file:" so ffmpeg treats [ ] in filenames like
        # [ReinForce] as literal characters, not glob wildcards.
        safe_input = f"file:{video_path}"

        base_cmd = [
            "ffmpeg", "-y",
            "-threads", "0",
            "-i", safe_input,
            "-vn", "-acodec", "pcm_s16le",
            "-ar", "16000", "-ac", "1",
            "-loglevel", "error", tmp.name,
        ]

        # Try with soxr first; fall back to default resampler if unsupported.
        result = subprocess.run(
            base_cmd[:-1] + ["-resampler", "soxr"] + [base_cmd[-1]],
            capture_output=True,
        )
        if result.returncode != 0:
            console.print("[dim]soxr resampler unavailable — using default[/dim]")
            subprocess.run(base_cmd, capture_output=True, check=True)

        dur_result = subprocess.run(
            ["ffprobe", "-v", "error",
             "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", f"file:{video_path}"],
            capture_output=True, text=True,
        )
        duration = float(dur_result.stdout.strip()) if dur_result.returncode == 0 else 0.0

        # Validate the extracted file is non-empty.
        # ffmpeg can exit 0 but produce an empty file when the audio stream
        # is missing, the codec is unsupported, or a Windows permission issue
        # silently discarded the output. Detect this here so the GUI shows a
        # clear message instead of crashing inside Silero with a confusing error.
        import os as _os
        _wav_path = tmp.name
        _wav_size = _os.path.getsize(_wav_path) if _os.path.exists(_wav_path) else 0
        if _wav_size < 1024:  # < 1 KB = empty / truncated
            raise RuntimeError(
                f"ffmpeg produced an empty audio file ({_wav_size} bytes).\n"
                f"File: {Path(video_path).name}\n\n"
                "Possible causes:\n"
                "  • The file has no audio track\n"
                "  • The audio codec is not supported by your ffmpeg build\n"
                "  • Windows denied write access to the temp folder\n"
                "    (try running the app as Administrator)\n"
                "  • The source file is corrupted or still being downloaded\n\n"
                "Confirm the file plays audio in VLC before retrying."
            )
        console.print(f"[green]✓ Audio extracted ({duration:.1f}s)[/green]")
        return tmp.name, duration

    # ── VAD ─────────────────────────────────────────────────────────────────

    def detect_speech(self, audio_path: str) -> List[SpeechSegment]:
        """Run Silero VAD then split over-long segments by audio energy."""
        console.print("[bold]Running VAD...[/bold]")

        (get_speech_timestamps,
         save_audio, read_audio, VADIterator, collect_chunks) = self._utils

        wav = read_audio(audio_path, sampling_rate=16000).to("cpu")

        raw_ts = get_speech_timestamps(
            wav, self._model,
            threshold=config.VAD_THRESHOLD,
            sampling_rate=16000,
            min_speech_duration_ms=int(config.MIN_SPEECH_DURATION * 1000),
            min_silence_duration_ms=config.VAD_MIN_SILENCE_MS,
            speech_pad_ms=int(config.SPEECH_PADDING * 1000),
            return_seconds=True,
        )

        segments = [SpeechSegment(start=float(t["start"]), end=float(t["end"])) for t in raw_ts]
        console.print(f"[green]✓ VAD: {len(segments)} raw segments[/green]")

        # Energy-based splitting of long segments
        wav_np = wav.numpy()
        sr = 16000
        max_dur = config.MAX_SPEECH_SEGMENT_DURATION

        def _split_energy(start: float, end: float) -> List[SpeechSegment]:
            if end - start <= max_dur:
                return [SpeechSegment(start=start, end=end)]

            s_i = int(start * sr)
            e_i = int(end * sr)
            chunk = wav_np[s_i:e_i]

            win = int(0.050 * sr)
            hop = int(0.025 * sr)
            energies = []
            for i in range(0, max(0, len(chunk) - win), hop):
                rms = float(np.sqrt(np.mean(chunk[i:i + win] ** 2)))
                energies.append((start + (i + win // 2) / sr, rms))

            if len(energies) < 4:
                return [SpeechSegment(start=start, end=end)]

            margin = max(1, int(len(energies) * 0.20))
            candidates = energies[margin:-margin]
            avg = sum(e for _, e in energies) / len(energies)
            split_t, split_e = min(candidates, key=lambda x: x[1])

            if split_e > avg * config.SPEECH_SPLIT_SILENCE_RATIO:
                return [SpeechSegment(start=start, end=end)]

            return _split_energy(start, split_t) + _split_energy(split_t, end)

        final: List[SpeechSegment] = []
        for seg in segments:
            for piece in _split_energy(seg.start, seg.end):
                if piece.duration >= config.MIN_SPEECH_DURATION:
                    final.append(piece)

        delta = len(final) - len(segments)
        if delta:
            console.print(f"[green]✓ After energy split: {len(final)} segments ({delta:+d})[/green]")

        return final

    # ── full pipeline ────────────────────────────────────────────────────────

    def process(self, video_path: str) -> Tuple[List[SpeechSegment], float]:
        """Extract audio → VAD → split. Returns (segments, duration_s)."""
        audio_path, duration = self.extract_audio(video_path)
        try:
            segments = self.detect_speech(audio_path)
            if not getattr(config, "SKIP_PITCH_FILTER", True):
                segments = self._pitch_filter(segments, audio_path)
            else:
                console.print("[dim]Pitch filter skipped[/dim]")
        finally:
            if os.path.exists(audio_path):
                os.unlink(audio_path)
        return segments, duration

    def _pitch_filter(
        self, segments: List[SpeechSegment], audio_path: str
    ) -> List[SpeechSegment]:
        """Optional: keep only segments whose F0 is in the vocal range."""
        try:
            import librosa
        except ImportError:
            console.print("[yellow]librosa not installed — skipping pitch filter[/yellow]")
            return segments

        y, sr = librosa.load(audio_path, sr=None, mono=True)
        kept = []
        for seg in tqdm(segments, desc="Pitch filter"):
            chunk = y[int(seg.start * sr): int(seg.end * sr)]
            if len(chunk) < int(sr * 0.1):
                kept.append(seg)
                continue
            try:
                _, vf, _ = librosa.pyin(
                    chunk, fmin=80, fmax=500, sr=sr, frame_length=2048
                )
                ratio = float(vf.sum()) / len(vf)
                seg.is_vocal = ratio >= 0.3
                seg.confidence = ratio
                if seg.is_vocal:
                    kept.append(seg)
            except Exception:
                kept.append(seg)
        console.print(f"[green]✓ Pitch filter: {len(kept)}/{len(segments)} vocal[/green]")
        return kept
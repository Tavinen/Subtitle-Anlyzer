# Subtitle Sync Analyzer

Analyzes whether burned-in subtitles are correctly synchronized with the spoken dialogue in anime MP4 files. Outputs a sync score (0–100), a verdict, and a timeline visualization.

---

## Requirements

- Python 3.10+
- FFmpeg + FFprobe (must be on PATH)
- PyTorch (CPU or GPU — see [GPU Setup](#gpu-setup))
- See `requirements.txt` for all Python packages

Install Python dependencies:

```bash
pip install -r requirements.txt
```

---

## GPU Setup

The analyzer uses Silero VAD for voice detection. PyTorch will run on CPU by default, but GPU acceleration is supported.

### Linux — AMD GPU (ROCm)

```bash
pip install torch torchvision torchaudio --index-url https://download.pytorch.org/whl/rocm5.7
```

### Windows — AMD GPU (DirectML)

```bash
pip install torch torchvision torchaudio
pip install torch-directml
```

### NVIDIA GPU (CUDA)

Install the appropriate CUDA-enabled PyTorch build from https://pytorch.org/get-started/locally/

### CPU fallback

```bash
pip install torch torchvision torchaudio
```

---

## Usage

```bash
python main.py path/to/video.mp4 [path/to/another.mp4 ...]
```

Reports are saved to `./output/` as:
- `{stem}_sync_report.json` — machine-readable sync report
- `{stem}_timeline.png` — visual timeline of speech vs subtitles
- `{stem}_diagnostic.json` — full debug data (share with Claude if results seem wrong)

### GUI

```bash
python gui_app.py
```

---

## Project Structure

```
main.py                         CLI entry point
gui_app.py                      Tkinter GUI
config.py                       All tunable parameters
processors/
  audio_processor.py            Silero VAD speech detection
  video_processor.py            OpenCV burned-in subtitle detection
analyzers/
  sync_analyzer.py              Core sync scoring engine
report/
  report_generator.py           JSON + PNG report output
diagnostics/
  diagnostic_generator.py       Full debug JSON output
utils/
  device_utils.py               AMD/NVIDIA/CPU device selection
```

---

## How It Works

### 1. Speech Detection (audio_processor.py)
Uses Silero VAD to detect speech segments. Long segments are split at quiet energy troughs. The audio is extracted to a temporary 16kHz mono WAV via FFmpeg.

### 2. Subtitle Detection (video_processor.py)
Samples the video at 24fps using FFmpeg. Each frame's bottom 22% (subtitle region) is scored by five cues:
- White/yellow/cyan pixel ratio
- Connected-component blob count and spread
- Dark outline detection (anime subs almost always have outlines)
- Edge density
- Vertical compactness

Frames above a score threshold are merged into subtitle segments.

### 3. OP/ED Detection (sync_analyzer.py)
A sliding 30s window identifies zones with low speech density and high subtitle density — these are OP/ED song regions. These zones are tagged (`in_op_ed=True`) for the timeline display and for the phantom discount (see below).

### 4. Offset Estimation
For each speech segment, the nearest subtitle onset is found. The median of all differences is taken as the global offset. Outliers beyond ±1.5s of the median are removed and the median is recalculated.

### 5. Exclusive Bipartite Matching
Each speech segment is matched to the single best subtitle within a 2.5s search window (adjusted by global offset). Each subtitle can only be claimed once (exclusive matching). Unmatched speech → `MISSING_SUB`. Unclaimed subtitles → `PHANTOM_SUB`.

### 6. Scoring (0–100)

| Component | Weight | Measures |
|-----------|--------|----------|
| Coverage | 30 pts | Exclusive match rate × phantom penalty |
| Quality | 25 pts | Fraction of GOOD events × mean temporal overlap |
| Concentration | 30 pts | Peak bin concentration in offset histogram (±0.25s) |
| Stability | 15 pts | IQR of per-event offsets (lower = tighter) |

**Phantom penalty**: Phantoms in the content zone (not OP/ED) indicate subtitles with no corresponding speech — a sign of a wrong or shifted subtitle track. OP/ED phantoms (song lyrics, title cards) are discounted 70% since they are expected.

**Global offset penalty**: If the estimated global offset exceeds 0.20s, Coverage and Quality scores are scaled down proportionally (2.5× per second over threshold).

### 7. Verdict

| Score | Verdict |
|-------|---------|
| ≥ 78 | ✅ IN SYNC |
| ≥ 65 | ⚠️ MARGINAL |
| < 65 | ❌ OUT OF SYNC |

---

## Calibration Notes (v5)

The scoring thresholds were calibrated on the following test corpus:

| Series | Episodes | Status | Notes |
|--------|----------|--------|-------|
| No Game No Life | 12 eps (BDRip x264) | SYNC | Older encode, wider offset histogram |
| Blue Archive | 2 eps (BD x265) | SYNC | Clean BD encode |
| Kusuriya no Hitorigoto | 1 ep (BD x265) | UNSYNC | Wrong subtitle track |
| Aharen-san | ~12 eps (BD) | UNSYNC | Subtitle track shifted +0.3–0.5s |

**Key calibration insight**: Older BDRip encodes (NGNL) and stylized/colorful anime (NGNL, BlueArchive) produce wider offset histograms than clean BD encodes (Bocchi), because the burned-in subtitle frame detector has more positional jitter in scenes with complex backgrounds. The `CONCENTRATION_FULL` and `IQR_FULL` thresholds were relaxed accordingly.

**Limitation**: Videos where the subtitle CONTENT is wrong (different translation, wrong language) but the TIMING is correct will score as IN SYNC, because this analyzer only measures timing alignment, not content.

---

## Configuration (config.py)

Key parameters:

| Parameter | Default | Effect |
|-----------|---------|--------|
| `SUBTITLE_REGION_RATIO` | 0.22 | Bottom % of frame scanned for subtitles |
| `WHITE_MIN_VALUE` | 165 | Minimum brightness for white subtitle pixels |
| `SUBTITLE_SCORE_THRESHOLD` | 0.38 | Per-frame score needed to flag as subtitle |
| `SUBTITLE_MIN_AVG_SCORE` | 0.55 | Minimum core score for a subtitle segment |
| `VAD_THRESHOLD` | 0.35 | Silero VAD sensitivity (lower = catch quieter speech) |
| `SYNC_TOLERANCE` | 0.8 | Max offset (s) to call a match GOOD |
| `IN_SYNC_SCORE` | 78 | Minimum score to label IN SYNC |
| `MARGINAL_SCORE` | 65 | Minimum score to label MARGINAL |
| `CONCENTRATION_FULL` | 0.45 | Peak histogram concentration for full concentration pts |
| `IQR_FULL` | 0.90 | Offset IQR (s) for full stability pts |
| `OFFSET_SYNC_PENALTY_THRESHOLD` | 0.20 | Global offset (s) before penalty applies |

---

## Troubleshooting

**Score is lower than expected for a synced video:**
- Check the diagnostic JSON → `score_breakdown` for which component is lowest
- If `concentration_pts` is low: the offset histogram is wide — this can happen with older BDRip encodes or heavily stylized visuals
- If `coverage_pts` is low: high phantom rate — check if the OP/ED boundaries were detected correctly
- If `quality_pts` is low: poor temporal overlap between speech and subtitle — check `global_offset`

**False positive (unsync labeled as sync):**
- If the subtitle content is wrong but timing is correct, this analyzer cannot detect it
- OCR-based content comparison is not implemented (USE_OCR=False by default)

**FFmpeg errors:**
- Ensure FFmpeg 4.0+ is installed and on PATH
- For H.265/HEVC files, ensure your FFmpeg build includes libx265 decoder

**Memory issues on large files:**
- Lower `FRAME_BUFFER_SIZE` in config.py
- Lower `DECODE_SCALE` (e.g., 0.4) for lower resolution processing
- Reduce `_max_pool_workers` in video_processor.py

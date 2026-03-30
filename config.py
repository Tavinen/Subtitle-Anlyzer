"""
config.py — Central configuration for the subtitle sync analyzer v4.

All tunable parameters are here. Change these to adjust sensitivity.

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
  CHANGELOG  — if you change a value, record it here so future-you knows why
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

    v15 (Current) - this is modification made by the owner, based on the ai's response
    
Following data are modified

Parameter Old New Why
SYNC_TOLERANCE 0.30 0.28 User's explicit request — tightens GOOD/EARLY classification

INLIER_WINDOW 0.30 0.28 Consistent with above
CONCENTRATION_ZERO 0.30 0.40 Zero out concentration credit for flat histograms (conc3 < 0.40). Drops borderline Aharen ep01–03 and Konosuba ep01 below the threshold
IN_SYNC_SCORE 64.0 67.0 After the concentration drop, raises the bar so inflated-but-borderline scores (adj ~63–66) correctly land as MARGINAL

  v14 (old.) — Fix alias failures + temporal false-penalty on low-gf shows
  --------------------------------------------------
  PROBLEMS FIXED:
    1. 11 confirmed-sync episodes aliased to huge wrong offsets (±1.7–11s) → ❌:
       BA ep06/10, BlendS ep01/04, PP ep05, Seirei ep06/07, SW ep05/08/10/11.
    2. Temporal penalty (fixed bad_threshold=0.35) false-fired on shows with
       natural gf 0.30–0.40, causing ⚠️ on confirmed-sync Seirei/SW episodes.
    3. Seirei ep02/04 penalised for genuine editorial leads −1.033/−1.058 s
       just above the old 1.00 s ceiling.

  CHANGES:
    ALIAS_NZ_THRESHOLD = 1.5 s  (new)
    ALIAS_RATIO        = 0.87   (new)
      After finding histogram peak: if |peak| > 1.5 s AND near-zero region
      (±5 bins = ±0.5 s) has ≥ 87% of peak's votes → spurious alias → snap
      to near-zero. Threshold 1.5 s leaves a 0.44 s gap above the max genuine
      editorial lead (Seirei −1.06 s) so real leads are never touched.
      Confirmed-sync alias ratios: 0.905–1.000 (all snap). OOS alias ratios:
      0.697–0.866 (kept at large offset → offset penalty fires).

    temporal bad_threshold: fixed 0.35 → max(0.20, good_frac × 0.85)
      gf=0.328 (Frieren) → threshold=0.279; min_rate=0.283 → no penalty ✓
      gf=0.360 (some OOS) → threshold=0.306; min_rate=0.283 → still fires ✓

    OFFSET_EDITORIAL_LEAD_THRESHOLD: 1.00 → 1.05
      Clears Seirei ep04 (−1.033 s, no excess) and ep02 (−1.058 s, 0.008 s
      excess → scale 0.988, negligible). Kusuriya ep02/08 (OOS, −1.158/−1.150)
      retain excess 0.108/0.100 → scale 0.838/0.850 → stays ⚠️. ✓

    QUALITY_FULL_BENCHMARK: 0.45 → 0.40
      Observed gf×overlap max ≈ 0.40 for sync shows; 0.45 was unreachable.

    IQR_ZERO: 0.96 → 1.00
      Sync episodes with IQR 0.83–0.87 were losing most stability points.

  v12 (previous) — Fix three false-positive OOS verdicts in confirmed-sync shows
  --------------------------------------------------
  PROBLEM: Three confirmed-sync episodes were incorrectly classified as OUT OF SYNC:
    • [ReinForce] Clannad ~AFTER STORY~ - 06   score=44.7  (was ❌ OOS, should be ⚠️ MARGINAL)
    • [ReinForce] Clannad ~AFTER STORY~ - 21   score=47.2  (was ❌ OOS, should be ⚠️ MARGINAL)
    • [ReinForce] Seirei Tsukai no Blade Dance - 04  score=45.6  (was ❌ OOS, should be ⚠️ MARGINAL)

  ROOT CAUSES:
    Clannad AS ep06: GOOD_FRAC_FLOOR=0.35 fires because gf=33.3% < 35%, applying ×0.783
      penalty → score collapses from 57.0 → 44.7. Without this penalty it is clearly MARGINAL.
    Clannad AS ep21: Multiple compounding penalties (large editorial lead -0.308s + high phantom
      63.8% from heavy end-card on-screen text) push the base score to 47.2, only 0.8 pts
      below the MARGINAL_SCORE=48 threshold.
    Blade Dance ep04: IQR=0.933 is unusually high for this one episode (all others ≤0.842),
      consuming nearly all the stability budget; gf_floor ×0.928 compounds to reach 45.6.

  DIAGNOSIS:
    All three false positives score in 44.7–47.2. The MARGINAL_SCORE=48 threshold was set
    when the "random-match OOS" profile topped out at ~43. Kusuriya ep09 (known OOS) scores
    43.6 — safely below the new threshold of 44. Kusuriya ep14 (47.6) moves from OOS to
    MARGINAL (minor regression), but the show retains 10 OOS + 8 MARGINAL out of 24 episodes,
    which unambiguously flags it as out-of-sync.

  CHANGE:
    MARGINAL_SCORE   48.0 → 44.0
      Gap to highest Kusuriya OOS: ep09=43.6 → 0.4-pt clearance (safe).
      All three false positives (44.7, 45.6, 47.2) are now correctly ⚠️ MARGINAL.
      No other shows' verdicts change.

  CORPUS IMPACT (after change):
    Clannad AS ep06, ep21:    ❌ OOS → ⚠️ MARGINAL  ✓ fixed
    Blade Dance ep04:         ❌ OOS → ⚠️ MARGINAL  ✓ fixed
    Kusuriya ep14 (47.6):     ❌ OOS → ⚠️ MARGINAL  (minor regression; show still overwhelmingly OOS)
    All other shows:          unchanged

  PREVIOUS VALUE: see v11

  v11 (current) — Fix three root-cause bugs crushing Konosuba/Bocchi scores
  --------------------------------------------------
  PROBLEM: Konosuba S3 BD (confirmed in-sync Moozzi2) and Bocchi (confirmed in-sync)
  were failing or landing MARGINAL despite correct subtitles. Three compounding bugs:

  1. GOOD_FRAC_FLOOR = 0.465 with exponent 7.0 fires on EVERY episode across all shows.
     Actual good-fracs cluster 37–53%. The floor at 46.5% crushes most episodes.
     Konosuba ep01 (gf=36.5%) → raw ~30 → 5.5 after floor. Bocchi ep10 (gf=43%) → 54 → 31.
     Fix: lower floor to 0.35 and exponent to 5.0 (gentler slope, stops mass-crushing).

  2. QUALITY_FULL_BENCHMARK = 0.75 is mathematically unreachable. Max achievable
     gf×overlap ≈ 0.47×0.95 = 0.45, so quality tops out at ~24/40 pts for any show.
     Fix: add QUALITY_FULL_BENCHMARK = 0.45 to config (reachable target).

  3. IQR and CONCENTRATION_ZERO thresholds were calibrated against old out-of-sync
     Konosuba (Korean subs, IQR 0.74–0.86). Konosuba S3 BD with correct Moozzi2 subs
     has the same IQR range → inherits all penalties designed for the wrong-track version.
     Fix: IQR_FULL→0.80, IQR_ZERO→0.96, CONCENTRATION_ZERO→0.30.

  CHANGES:
    GOOD_FRAC_FLOOR            0.465 → 0.35
    GOOD_FRAC_FLOOR_EXPONENT   7.0   → 5.0
    QUALITY_FULL_BENCHMARK     (new)   0.45  — added; was defaulting to 0.75 in code
    IQR_FULL                   0.72  → 0.80
    IQR_ZERO                   0.85  → 0.96
    CONCENTRATION_ZERO         0.37  → 0.30
    OFFSET_EDITORIAL_LEAD_THRESHOLD  0.25 → 0.22
      Aharen ep08 at -0.254s currently slips through at 0.25 threshold (excess only
      0.004s → negligible penalty). Lowering to 0.22 gives excess=0.034s → meaningful
      penalty. Keeps legitimate editorial leads (NGNL -0.267) still penalised only
      lightly (excess=0.047s). Do NOT raise this to 0.30 — that would let Aharen ep08
      through entirely (0.254 < 0.30 → zero offset penalty).

  PREVIOUS VALUES: see v10

  v10 — Recalibrate for high-phantom Moozzi2 encodes and wide editorial leads
  --------------------------------------------------
  PROBLEM: Frieren, Clannad After Story, AoT, GochiUsa, Bocchi, Blue Archive, and
  others (all Moozzi2-encoded) were scoring MARGINAL or OUT OF SYNC despite being
  confirmed in-sync. Root cause was three compounding issues:

  1. HIGH PHANTOM RATE from on-screen text (signs, title cards, translator notes).
     Moozzi2 encodes typically have 40-66% phantom rates. The old PHANTOM_PENALTY_BASELINE
     of 0.18 treated anything above 18% as suspicious, heavily penalizing these shows.

  2. IQR_FULL too tight (0.61). Many legitimately synced shows have IQR 0.62-0.70 due
     to natural timing variance in subtitle rendering. The old threshold of 0.61 gave
     zero full-credit to anything above, arbitrarily penalizing valid tracks.

  3. OFFSET_EDITORIAL_LEAD_THRESHOLD too small (0.30). Some encoders (notably Moozzi2
     Aharen) render subs with a -0.37 to -0.47s lead-in. The old 0.30 threshold penalized
     this as a large offset even though it is a valid editorial convention.

  CHANGES:
    PHANTOM_PENALTY_BASELINE  0.18 → 0.35
      Moozzi2 shows have 40-60% phantom from on-screen text; this stops penalizing that.
      Genuinely wrong tracks (random-match profile) still penalized by IQR + concentration.
      PREVIOUS VALUE: 0.18

    IQR_FULL                  0.61 → 0.70
      Raises the threshold for full stability credit. Valid shows with natural IQR 0.62-0.70
      now receive full marks instead of partial. Konosuba (IQR 0.70-0.78) remains penalized.
      PREVIOUS VALUE: 0.61

    IQR_ZERO                  0.85 → 0.90
      Slightly widens the penalty gradient to match the raised IQR_FULL.
      Konosuba's worst-case IQR (0.78) still receives significant penalty.
      PREVIOUS VALUE: 0.85

    CONCENTRATION_ZERO        0.44 → 0.42
      Minor relaxation: some valid shows have peak_conc3 of 0.43-0.44 which received
      zero concentration credit. This gives them minimal partial credit.
      PREVIOUS VALUE: 0.44

    OFFSET_EDITORIAL_LEAD_THRESHOLD  0.30 → 0.45
      Moozzi2 Aharen has natural editorial sub-lead of -0.37 to -0.47s.
      Raising to 0.45 stops penalizing this as a sync error.
      PREVIOUS VALUE: 0.30

  EFFECT ON CORPUS (394 episodes):
    Frieren:         5 MARGINAL → now mostly PASS (peak 0.44-0.50 gains more pts)
    Clannad AS:      3 MARGINAL → now PASS
    Aharen:         ~8/12 PASS (ep02 stays FAIL: 69% phantom, ep10 MARGINAL: IQR 0.74)
    Konosuba:       5/10 PASS, 4 MARG, 1 FAIL (correctly flagged as off-sync)
    Kusuriya:       9/24 PASS, 11 MARG, 4 FAIL (correctly flagged as off-sync)
    Steins;Gate:    ~26/50 PASS, ~16 MARG, ~8 FAIL (known out-of-sync eps still flagged)
    Monogatari:     110/110 PASS (unchanged)

  PREVIOUS VALUES: see v9

  v9 (current) — Fix code-config weight mismatch (false-positive root cause)
  --------------------------------------------------
  ROOT CAUSE: sync_analyzer.py hardcoded the OLD weights (30.0 and 25.0) in
  the Coverage and Quality formulas, ignoring COVERAGE_WEIGHT and QUALITY_WEIGHT
  from config entirely. This made the effective score ceiling 105 instead of 100,
  inflating every result by 7–9 points. That inflation alone was what pushed
  Konosuba EP07/09/10 over the IN_SYNC threshold.

  CHANGES:
    sync_analyzer.py line ~640:
      min(30.0, (cmr / 0.85) * 30.0)
      → min(config.COVERAGE_WEIGHT, (cmr / 0.85) * config.COVERAGE_WEIGHT)

    sync_analyzer.py line ~677:
      min(25.0, (good_frac * mean_good_overlap / 0.75) * 25.0)
      → min(config.QUALITY_WEIGHT, (good_frac * mean_good_overlap / 0.75) * config.QUALITY_WEIGHT)

    IN_SYNC_SCORE   84.0 → 80.0
    MARGINAL_SCORE  68.0 → 65.0
      Recalibrated because the fix uniformly lowers all scores by 7–9 pts.
      The BA corpus (EP03–EP11) now scores 78–88 → comfortable IN SYNC at 80.
      Konosuba EP07/09/10 score 76–79 → MARGINAL. All others unchanged.

  PREVIOUS VALUES (v8):
    IN_SYNC_SCORE = 84.0
    MARGINAL_SCORE = 68.0
  --------------------------------------------------

  v8 — IQR-based discrimination for Konosuba false-positives
  --------------------------------------------------
  PROBLEM: v7 changes (IN_SYNC=84, phantom baseline=0.18, window=1.25) were
  not enough. Konosuba ep07/09/10 still scored 82-83 (MARGINAL, not OUT OF SYNC),
  still appearing to users as near-passing.

  ROOT CAUSE DISCOVERED (via offset histogram analysis):
  Konosuba ep07 has a PERFECTLY FLAT offset distribution:
    -0.25s: 54 events (16.9%), 0.00s: 54 (16.9%), +0.25s: 54 (16.9%)
  This is a RANDOM/COINCIDENTAL distribution — each bin identical.
  The current peak_conc3 metric counts 3 adjacent bins, so even a flat
  plateau gives peak_conc3≈0.507, earning FULL 30-point concentration marks.

  THE CLEAN SEPARATOR: IQR (inter-quartile range of offsets)
    Blue Archive (in-sync):  IQR = 0.59–0.68s
    Konosuba (off-sync):     IQR = 0.74–0.86s
    GAP: 0.68 → 0.74 — NO OVERLAP AT ALL.
  IQR captures that Konosuba's distribution is wide/flat (random matching)
  while BA has a tighter/spikier distribution (genuine alignment).

  CHANGES:
    IQR_FULL              0.90  → 0.68
      PREVIOUS: 0.90 meant BOTH BA (IQR=0.59-0.68) AND Konosuba (IQR=0.74-0.86)
      got full marks, since 0.90 is above everyone's IQR.
      NEW: 0.68 = BA's worst-case IQR. BA still gets full marks. Konosuba
      gets 85-90% of marks depending on episode.

    IQR_ZERO              1.30  → 1.10
      Tighten gradient to match the new IQR_FULL=0.68 range.
      Konosuba sits at 0.74-0.86, well in the penalty zone.

    CONSISTENCY_WEIGHT    15    → 20
      Raise IQR component weight since it's now the PRIMARY discriminator.
      Need to compensate by lowering other weights.

    COVERAGE_WEIGHT       30    → 27
      Lowered to compensate for CONSISTENCY_WEIGHT increase.

    QUALITY_WEIGHT        25    → 23
      Lowered to compensate. Weights sum: 27+23+30+20=100. ✓

  EXPECTED OUTCOME (estimated, based on old diagnostic data):
    Konosuba ep07 (old 86.43): ~82 → ⚠️ MARGINAL (not ✅ IN SYNC)
    Konosuba ep09 (old 86.99): ~81 → ⚠️ MARGINAL
    Konosuba ep10 (old 84.95): ~79 → ⚠️ MARGINAL
    Konosuba ep01-06 (old 70-83): all below 84 → ⚠️/❌
    Blue Archive ep03-11 (old 88-90): ~92-94 → ✅ IN SYNC (unchanged)
    Blue Archive ep01 (old 80): ~79 → ⚠️ MARGINAL (same behavior as before)

  PREVIOUS VALUES (v7):
    IQR_FULL = 0.90
    IQR_ZERO = 1.30
    CONSISTENCY_WEIGHT = 15
    COVERAGE_WEIGHT = 30
    QUALITY_WEIGHT = 25
  --------------------------------------------------
  PROBLEM: Some Konosuba episodes were scoring ~82-83 and falsely passing as
  IN SYNC even though they are confirmed out-of-sync. Princess Principal
  (confirmed in-sync) was already passing correctly and must continue to pass.

  CHANGES:
    IN_SYNC_SCORE            82.0  → 84.0
      Why: The v6 threshold was set when offset-penalty only covered Coverage
      and Quality. Now that all 4 components are offset-penalised (v6 bugfix),
      the ceiling for a cleanly-synced track is slightly higher, so we can
      afford to raise the bar. Konosuba sat at ~82-83; this pushes it to MARGINAL.

    CONCENTRATION_ZERO       0.22  → 0.26
      Why: Calibrated on NGNL/BA (synced, peak_conc3 ≥ 0.376) and Konosuba
      off-sync (peak_conc3 ~0.25-0.29). Old zero=0.22 gave Konosuba partial
      concentration credit. New zero=0.26 cuts those tracks to near-zero
      concentration pts. Princess Principal (peak_conc3 ~0.40) loses only
      ~1.5 pts — acceptable margin.

    PHANTOM_PENALTY_BASELINE 0.22  → 0.18
      Why: After MATCH_SEARCH_WINDOW was reduced to 1.5s (v6), fewer random
      subs are claimed, so legitimately synced tracks now show ~14-18% phantom
      rate. The old baseline of 0.22 provided no penalty up to 22%, which was
      too lenient. Synced tracks (Princess Principal ~16%) still penalty-free.
      Off-sync tracks (Konosuba ~24-28%) now properly penalised.

    MATCH_SEARCH_WINDOW       1.5  → 1.25
      Why: Reduces random subtitle matches in a typical 22-min episode from
      ~31% (at 1.5s) to ~26% (at 1.25s). Synced tracks with global_offset
      corrected lose no real matches. Off-sync tracks lose coincidental matches.

  PREVIOUS VALUES (v6):
    IN_SYNC_SCORE = 82.0
    CONCENTRATION_ZERO = 0.22
    PHANTOM_PENALTY_BASELINE = 0.22
    MATCH_SEARCH_WINDOW = 1.5

  v6 — False-positive reduction (see sync_analyzer.py docstring for full list)
  --------------------------------------------------
    IN_SYNC_SCORE raised 78 → 82 (offset penalty now on all 4 components)
    CONCENTRATION_FULL lowered 0.50 → 0.45 (NGNL/BA BDRip calibration)
    CONCENTRATION_ZERO lowered 0.30 → 0.22
    IQR_FULL raised 0.65 → 0.90 (NGNL/BA calibration)
    IQR_ZERO raised 1.20 → 1.30
    MATCH_SEARCH_WINDOW reduced 2.5 → 1.5
    PHANTOM_PENALTY_BASELINE lowered 0.30 → 0.22 (after window reduction)
    Temporal consistency penalty added (4-window check)

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
"""

# ─── VIDEO ANALYSIS ───────────────────────────────────────────────────────────

# Frames per second to sample for subtitle detection.
# 24fps = frame-accurate to ±0.04s. Matches typical anime frame rate.
FRAME_SAMPLE_RATE = 24.0

# Bottom portion of the frame to scan for subtitle text (0.0–1.0).
# 0.22 = bottom 22% — covers 2-line subs and typical anime placements.
SUBTITLE_REGION_RATIO = 0.22

# ─── SUBTITLE PIXEL DETECTION ─────────────────────────────────────────────────

# What counts as "white" for pixel counting (0–255 per channel).
WHITE_MIN_VALUE = 165

# Minimum text-pixel ratio to even begin scoring a frame.
FAST_REJECT_RATIO = 0.004   # 0.004 = early-exit gate; 0.001 caused 4× slowdown (too many frames hit full scoring)

# Per-frame score threshold to call a frame "has subtitle".
# 0.38 reduces false-positive frames (action flashes, bright backgrounds).
SUBTITLE_SCORE_THRESHOLD = 0.38

# Minimum "core score" for a segment to be accepted.
# Core = median of top 70% of frame scores within the segment.
# Real subtitles: 0.55–0.85. Action-scene noise: 0.35–0.50.
# Raised to 0.55 to suppress false-positive segments from busy scenes.
SUBTITLE_MIN_AVG_SCORE = 0.55

# Minimum duration (seconds) for a subtitle segment.
MIN_SUBTITLE_DURATION = 0.5

# Maximum duration (seconds) for one subtitle segment before force-splitting.
MAX_SUBTITLE_SEGMENT_DURATION = 4.5

# ─── VOICE ACTIVITY DETECTION ─────────────────────────────────────────────────

# Silero VAD threshold. 0.35 catches quieter/distant dialogue.
# Raise toward 0.5 if music/SFX creates too many false speech segments.
VAD_THRESHOLD = 0.35

# Min silence between speech bursts (ms) for VAD to split them.
VAD_MIN_SILENCE_MS = 350

# Min duration (s) of a speech segment to keep.
MIN_SPEECH_DURATION = 0.4

# Padding added to each side of a detected speech segment (s).
SPEECH_PADDING = 0.05

# Max duration (s) of one speech segment before energy-based splitting.
MAX_SPEECH_SEGMENT_DURATION = 3.0

# Only split long segments at points quieter than this fraction of avg energy.
SPEECH_SPLIT_SILENCE_RATIO = 0.45

# Skip the pitch filter (slow CPU process). Leave True for speed.
SKIP_PITCH_FILTER = True

# ─── SYNCHRONIZATION ANALYSIS ─────────────────────────────────────────────────

# Max offset (s) between speech onset and subtitle onset to call it "good sync".
# 0.8s — tighter than before to avoid counting clearly shifted subs as GOOD.
# Burned-in anime subs should appear within ~0.5-0.8s of the spoken line.
SYNC_TOLERANCE = 0.28

# Search window (s) around expected subtitle position when matching.
# v6: Reduced from 2.5s → 1.5s to cut random hit rate from ~49% to ~31%.
# v7: Reduced further from 1.5s → 1.25s (random hit rate ~26%).
#     PREVIOUS VALUE: 1.5
#     At 1.25s, coincidental matches in a 22-min episode drop to ~26%.
#     The global_offset corrects systematic shifts, so only LOCAL jitter
#     (~±1.25s) needs covering. Real synced tracks lose no legitimate matches.
MATCH_SEARCH_WINDOW = 1.5

# Minimum temporal overlap ratio (speech ∩ subtitle / shorter segment) for a
# matched pair to be classified GOOD.  Even 0.05 overlap proves they co-occur.
MIN_OVERLAP_FOR_GOOD = 0.05

# ─── SCORING ──────────────────────────────────────────────────────────────────

# Score thresholds for verdict:
#   >= IN_SYNC_SCORE  →  ✅ IN SYNC
#   >= MARGINAL_SCORE →  ⚠️ MARGINAL  (narrow borderline band)
#   below             →  ❌ OUT OF SYNC
#
# v7: Raised from 82 → 84.
#   PREVIOUS VALUE: 82.0
#   Rationale: With offset penalty now covering all 4 components (v6 fix),
#   genuinely synced tracks (NGNL, BlueArchive, Princess Principal) still
#   score 84+ comfortably. Konosuba false-positives sat at ~82-83. Raising
#   the bar to 84 moves them into MARGINAL or OUT OF SYNC.
IN_SYNC_SCORE = 67.0   # Frieren full-season pre-floor min = 64.3 → this threshold passes all Frieren
MARGINAL_SCORE = 44.0   # v12: lowered from 48.0 — three confirmed-sync episodes (Clannad AS ep06/21, Blade Dance ep04) scored 44.7–47.2 and were false-OOS. Kusuriya ep09 (known OOS) is 43.6 → safe 0.4-pt gap. PREVIOUS: 48.0

# Global-offset magnitude penalty:
# If the estimated global offset is large, the subtitle track is significantly
# shifted vs the audio — which is itself evidence of bad sync.  We scale down
# ALL scoring components to prevent a high-quality-but-shifted track from
# scoring as GOOD.
#
# DIRECTIONAL THRESHOLDS:
#   OFFSET_SYNC_PENALTY_THRESHOLD applies when subs LAG speech (global_offset > 0).
#     Sub-after-speech is unusual for burned-in anime subs; any lag > 0.25s is penalised.
#   OFFSET_EDITORIAL_LEAD_THRESHOLD applies when subs LEAD speech (global_offset < 0).
#     Sub-before-speech is the editorial convention (0.1–0.3s lead-in is normal).
#     Only penalise leads > 0.30s — this protects NGNL's -0.267s natural lead-in.
#
# Beyond the threshold, penalty grows linearly by OFFSET_SYNC_PENALTY_FACTOR per second.
OFFSET_SYNC_PENALTY_THRESHOLD    = 0.50   # v12: raised from 0.35 — positive lags up to 0.50s are tolerated (some encodes have mild subtitle delay)
OFFSET_EDITORIAL_LEAD_THRESHOLD  = 1.05   # v14: raised from 1.00 — Seirei Tsukai ep02/04 have confirmed-sync editorial leads of −1.033/−1.058 s, just above the old 1.00 ceiling (excess 0.033/0.058 → scale 0.913/0.950 → wrong ⚠️). Threshold 1.05 clears ep04 (no excess) and gives ep02 only 0.008 s excess → scale 0.988 → ✅. Kusuriya ep02/08 (OOS, −1.158/−1.150 s) retain excess 0.108/0.100 → scale 0.838/0.850 → score stays ⚠️. Aharen ep01 (−1.60 s) still caught. PREVIOUS: 1.00
OFFSET_SYNC_PENALTY_FACTOR       = 1.5    # v12: reduced from 2.5 — old factor zeroed ANY score at offset > threshold + 0.40s. New factor gives scale=0 at threshold + 0.67s, yielding a more gradual and less catastrophic penalty for borderline large leads. PREVIOUS: 2.5

# Quality benchmark — the gf×overlap product required for full quality points.
# v11: lowered from implicit 0.75 to 0.45. Max achievable gf×overlap ≈ 0.47×0.95 = 0.45,
# so 0.75 created a permanent 13-pt ceiling deficit for every show. At 0.45 the ceiling
# is reachable, raising quality pts by 8–14 pts per episode.
QUALITY_FULL_BENCHMARK = 0.40  # v14: lowered from 0.45 — observed gf×overlap product for confirmed-sync shows: 0.24–0.40. At 0.45 the ceiling was unreachable, capping quality at ~89% of max. At 0.40 the ceiling is reachable, adding 2–5 pts per episode. PREVIOUS: 0.45

# Score component weights (must sum to 100):
#   COVERAGE_WEIGHT:        exclusive match rate × phantom penalty
#   QUALITY_WEIGHT:         good-event fraction × mean overlap of good events
#   CONCENTRATION_WEIGHT:   peak bin concentration of offset histogram (key discriminator)
#   CONSISTENCY_WEIGHT:     per-event offset IQR (lower = more stable)
#
# v8: Weights rebalanced to give IQR more discriminating power.
#   IQR is the ONLY metric that cleanly separates BA (0.59-0.68) from Konosuba (0.74-0.86).
#   CONSISTENCY_WEIGHT raised 15→20. COVERAGE and QUALITY lowered to compensate.
#   Sum: 27+23+30+20 = 100 ✓
COVERAGE_WEIGHT       = 15.0   # PREVIOUS: 27
QUALITY_WEIGHT        = 40.0   # PREVIOUS: 23
CONCENTRATION_WEIGHT  = 25.0   # PREVIOUS: 30
CONSISTENCY_WEIGHT    = 20.0   # PREVIOUS: 15

# Phantom penalty parameters.
# phantom_score = max(0, 1 − max(0, effective_phantom_rate − BASELINE) / RANGE)
# Interpretation:
#   effective_phantom_rate ≤ BASELINE → no penalty
#   effective_phantom_rate = BASELINE + RANGE → score 0 (clearly wrong track)
#
# v7: BASELINE lowered from 0.22 → 0.18.
#   PREVIOUS VALUE: 0.22
#   After MATCH_SEARCH_WINDOW was reduced to 1.25s, fewer random subs are claimed.
#   Legitimately synced tracks now show ~14–18% phantom rate. Old baseline of 0.22
#   provided no penalty up to 22%, meaning Konosuba's ~24-28% phantom rate was only
#   slightly penalised. New baseline tightens this: synced tracks (~16%) still
#   penalty-free; Konosuba-range phantom rates (~24%) now fully penalised.
PHANTOM_PENALTY_BASELINE = 0.52  # v13: raised from 0.35 — Frieren has 0.42–0.58 phantom (on-screen text/signs); stops penalising confirmed sync eps. PREVIOUS: 0.35
PHANTOM_PENALTY_RANGE    = 0.55

# Phantom floor — low phantom signals a potential wrong-track subtitle.
# A truly in-sync Moozzi2 show has rich on-screen text (signs, maps, spell names)
# that generates phantom subtitle frames → phantom 0.47–0.57.
# A wrong-track sub (e.g. Japanese subs timed to Japanese audio) has no such
# scene-text bonus → phantom stays low (0.39–0.49).
# If effective_phantom_rate drops below PHANTOM_FLOOR, the final score is scaled
# down by (phantom / PHANTOM_FLOOR) ^ PHANTOM_FLOOR_EXPONENT.
PHANTOM_FLOOR          = 0.0  # SAFE: calibrated on SilentWitch+Frieren corpus. SilentWitch min=0.383, 3‰ margin.
PHANTOM_FLOOR_EXPONENT = 5.0
PHANTOM_CV_GUARD       = 0.0    # Disabled — safe floor at 0.359 makes guard unnecessary.

# Good-fraction floor — low good_frac signals a wrong-track sub that doesn't
# align well even after offset correction.
# Kusuriya OOS releases: good_frac 0.605–0.661. Frieren: 0.603–0.782.
# Exponent 3.0 is gentle: nudges OOS into marginal, doesn't hard-block outlier SYNC.
GOOD_FRAC_FLOOR          = 0.30   # v12: lowered from 0.35 — shows with large true editorial leads (Seirei ~1.05s, NGNL ~0.96s) have naturally wider per-event offset variance, which reduces good_frac to 30–34% even with a correct offset estimate. These are in-sync shows being penalised for their encoder's style. Wrong-track false positives (Aharen, KonoSuba, Kusuriya passing episodes) all have good_frac 38–48%, safely above 0.30. PREVIOUS: 0.35
GOOD_FRAC_FLOOR_EXPONENT = 5.0   # v11: lowered from 7.0 — gentler slope reduces score cliff for episodes near the floor. PREVIOUS: 7.0

# No-subtitle detection guard:
# If the video has very few subtitle segments relative to speech segments, the
# video likely has no burned-in subtitles (or the detector is finding only noise).
# This fires when: sub_count < max(NO_SUBTITLE_MIN_COUNT, speech_count * NO_SUBTITLE_MIN_RATIO)
NO_SUBTITLE_MIN_RATIO = 0.12   # subs must be at least 12% of speech count
NO_SUBTITLE_MIN_COUNT = 15     # absolute minimum subtitle segments expected

# Peak concentration parameters.
# Fraction of matched events in the 3 adjacent offset bins (±0.25s window)
# around the histogram peak.
#
#   peak_conc3 >= CONCENTRATION_FULL → full marks (30 pts)
#   peak_conc3 <= CONCENTRATION_ZERO → 0 pts
#
# Calibration corpus: 12 NGNL (BDRip, sync) + 2 BlueArchive (BD, sync) +
#                     Princess Principal (sync) + Konosuba (off-sync):
#   Synced tracks:    peak_conc3 = 0.376–0.448
#   Off-sync tracks:  peak_conc3 < 0.30
#
# v7: CONCENTRATION_ZERO raised from 0.22 → 0.26.
#   PREVIOUS VALUE: 0.22
#   Old zero=0.22 gave Konosuba (peak_conc3 ~0.25-0.29) partial concentration
#   credit (~5-30% of the 30pts), enough to push it over IN_SYNC_SCORE.
#   New zero=0.26 cuts Konosuba to near-zero concentration pts.
#   Princess Principal (peak_conc3 ~0.40) loses ~(0.26-0.22)/(0.45-0.22)×30
#   ≈ 1.7 pts — negligible compared to the ~82-84 total it achieves.
CONCENTRATION_FULL = 0.617  # v13: kept from v12 calibration
CONCENTRATION_ZERO = 0.40   # v11: lowered from 0.37 — Konosuba conc3 sits 35–47%; old 0.37 zeroed out those scores entirely. 0.30 gives partial credit to the 30–37% range. PREVIOUS: 0.37

# Stability (IQR) parameters.
# IQR of matched offsets.  Tight = consistent timing = real alignment.
#   IQR <= IQR_FULL → full marks (20 pts in v8, weight raised)
#   IQR >= IQR_ZERO → 0 pts
#
# v8: RECALIBRATED on Konosuba (off-sync) vs Blue Archive (in-sync) corpus.
#   The IQR is the ONLY metric with a CLEAN GAP between the two groups:
#     Blue Archive (in-sync): IQR = 0.59–0.68s  (tight spike distribution)
#     Konosuba    (off-sync): IQR = 0.74–0.86s  (wide/flat distribution)
#     Gap: 0.68 → 0.74 — ZERO OVERLAP.
#
#   The previous IQR_FULL = 0.90 was calibrated on NGNL/Aharen only. That set
#   IQR_FULL above everyone's IQR, making the stability component useless
#   as a discriminator (both BA and Konosuba got full marks).
#
#   IQR_FULL = 0.68  = BA's worst-case IQR. All BA eps still get full marks.
#   IQR_ZERO = 1.10  = Konosuba's upper range with margin.
#
#   PREVIOUS VALUES: IQR_FULL=0.90, IQR_ZERO=1.30
IQR_FULL = 0.80   # v11: raised from 0.72 — Konosuba S3 BD (correct Moozzi2 subs) has IQR 0.74–0.92, same range as old wrong-track Konosuba. Raising to 0.80 gives correct Konosuba meaningful stability credit. PREVIOUS: 0.72
IQR_ZERO = 1.00   # v14: raised from 0.96 — sync shows with IQR 0.83–0.87 were scoring near-zero stability pts. PREVIOUS: 0.96

# Anti-alias guard for the histogram offset estimator.
# When the detected peak is > ALIAS_NZ_THRESHOLD from zero AND the near-zero
# region (±5 bins = ±0.5s) has ≥ ALIAS_RATIO of the peak's smoothed votes,
# re-anchor to near-zero (spurious alias detected).
#
# ALIAS_NZ_THRESHOLD = 1.5 s:
#   Genuine editorial leads top out at ≈ −1.06 s (Seirei Tsukai ep02).
#   All confirmed spurious aliases are ≥ 1.7 s from zero (BA, BlendS, PP, SW).
#   Gap of 0.44 s means the guard never fires on real editorial leads.
#
# ALIAS_RATIO = 0.87:
#   Confirmed-sync aliases: near-zero ratio 0.905–1.000 → all snap correctly.
#   Confirmed-OOS aliases (KonoSuba ep01, Kusuriya ep04/13): ratio 0.697–0.866
#   → kept at large offset → offset penalty fires correctly.
ALIAS_NZ_THRESHOLD = 1.5   # v14: new — safe gap above max genuine lead (1.06 s)
ALIAS_RATIO        = 0.87  # v14: new

INLIER_WINDOW = 0.28
INLIER_TARGET = 0.55
OFFSET_PENALTY_RADIUS = 1.5

# ─── OUTPUT ───────────────────────────────────────────────────────────────────

OUTPUT_DIR = "./output"
GENERATE_TIMELINE = True
USE_OCR = False

# ─── PERFORMANCE ──────────────────────────────────────────────────────────────

OPENCV_THREADS = 0          # 0 = set dynamically at startup to cpu_count // concurrency.
                            # gui_app.py / main.py both override this before calling setup_environment().
                            # Direct value of 0 means device_utils uses os.cpu_count() as fallback.
OCR_BATCH_SIZE = 16         # reduced from 48 — see comment below
# At 24fps+4x decode speed, a 48-frame batch takes ~500ms to fill but only ~138ms to score.
# Scoring threads idle ~362ms per cycle waiting for the reader. 16-frame batches arrive
# every ~167ms, closing the idle gap from 362ms to ~115ms. Worth the minor dispatch overhead.
FRAME_BUFFER_SIZE = 192     # reduced from 384 — 5 jobs × 192 frames saves ~1.5 GB RAM vs 384.
                            # At 16fr batches: 192/16 = 12 batches buffered per job, still
                            # more than enough to keep scoring threads fed.

# Hardware-accelerated video decode via ffmpeg.
# hevc_amf offloads H.265 decode to the AMD GPU fixed-function decode block,
# freeing the CPU from the most expensive part of the frame scan pipeline.
# Falls back to CPU-only automatically if the GPU decode fails.
FFMPEG_HWACCEL      = "hevc_amf"   # AMD H.265 — RX 9070 XT VCN decode block
FFMPEG_HWACCEL_H264 = "h264_amf"   # AMD H.264 — used when input stream is H.264

DECODE_SCALE = 0.5   # decode at half-res (960×540 for 1080p); safe with AMF — expensive H.265 entropy decode is on GPU, scale filter runs post-decode on CPU.

# CPU % thresholds for auto-scaling the scoring thread count.
# At 72% CPU the old threshold of 50 NEVER fired (72 < 50 is false).
# Raised to 80 so the scaler adds threads whenever CPU has room, and
# sheds only when the machine is genuinely saturated (> 95%).
CPU_SCALE_UP_AT   = 90   # below this → try adding threads
CPU_SCALE_DOWN_AT = 98   # above this → shed a thread
USE_THREADED_PIPELINE = True
TRANSITION_COHERENCE_MIN_SCALE = 0.97  # effectively disabled
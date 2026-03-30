"""
gui_app.py  ─  SubSync Analyzer  (PyQt6 GUI)
============================================

Drop alongside config.py in your project root.

Layout:
    project/
    ├── gui_app.py
    ├── config.py
    ├── processors/
    │   ├── audio_processor.py
    │   └── video_processor.py
    ├── analyzers/sync_analyzer.py
    ├── utils/device_utils.py
    └── report/report_generator.py

pip install PyQt6
python gui_app.py
"""

# ══════════════════════════════════════════════════════════════════════════════
#  INTERCEPT LAYER — must happen BEFORE any analysis module is imported
#  We patch rich.Console AND tqdm so every print/progress line routes to GUI.
# ══════════════════════════════════════════════════════════════════════════════
import re, threading, sys, os, time, json, uuid, subprocess, multiprocessing
from pathlib import Path
from typing import Optional, List, Dict, Callable

# ── rich interception ────────────────────────────────────────────────────────
import rich.console as _rc

_LOG_CBS:  Dict[int, Callable] = {}   # tid → log callback
_PROG_CBS: Dict[int, Callable] = {}   # tid → progress callback (n, total, desc)


def _strip(args) -> str:
    raw = " ".join(str(a) for a in args)
    return re.sub(r"\[/?[^\]]*\]", "", raw).strip()


def _patched_print(self, *args, **kwargs):
    tid = threading.get_ident()
    txt = _strip(args)
    if txt:
        cb = _LOG_CBS.get(tid)
        if cb:
            cb(txt)


def _patched_rule(self, *args, **kwargs):
    tid = threading.get_ident()
    cb = _LOG_CBS.get(tid)
    if cb:
        title = _strip(args)
        cb(("── " + title + " ──") if title else "─" * 48)


_rc.Console.print = _patched_print
_rc.Console.rule  = _patched_rule

# ── tqdm interception ────────────────────────────────────────────────────────
import tqdm as _tqdm_module
_OrigTqdm = _tqdm_module.tqdm


class _GUITqdm(_OrigTqdm):
    """Replace tqdm so frame-scan & pitch-filter progress goes to the GUI."""
    def __init__(self, *args, **kwargs):
        kwargs.setdefault("file", open(os.devnull, "w"))
        kwargs["disable"] = True          # suppress console bars
        super().__init__(*args, **kwargs)
        self._tid = threading.get_ident()
        self._desc = kwargs.get("desc", "")
        self._total = kwargs.get("total", None)
        if self._total is None and args:
            try:
                self._total = len(args[0])
            except Exception:
                pass
        self._n_sent = 0

    def update(self, n=1):
        super().update(n)
        self._n_sent += n
        cb = _PROG_CBS.get(self._tid)
        if cb:
            cb(self._n_sent, self._total or 0, self._desc)

    def close(self):
        super().close()


_tqdm_module.tqdm = _GUITqdm
# Also patch the tqdm imported inside video_processor / audio_processor
import importlib
for _mod_name in list(sys.modules):
    _mod = sys.modules[_mod_name]
    if hasattr(_mod, "tqdm") and _mod.tqdm is _OrigTqdm:
        _mod.tqdm = _GUITqdm

# ══════════════════════════════════════════════════════════════════════════════
#  NOW safe to import everything else
# ══════════════════════════════════════════════════════════════════════════════
from PyQt6.QtCore    import Qt, QThread, pyqtSignal, QTimer, QElapsedTimer
from PyQt6.QtGui     import (QColor, QPalette, QDragEnterEvent, QDropEvent,
                              QTextCursor, QTextCharFormat, QPainter, QFont,
                              QFontMetrics)
from PyQt6.QtWidgets import (
    QApplication, QMainWindow, QDialog, QWidget,
    QVBoxLayout, QHBoxLayout, QGridLayout,
    QLabel, QPushButton, QTextEdit, QScrollArea, QFrame,
    QProgressBar, QStackedWidget, QFileDialog, QMessageBox,
    QSizePolicy, QSplitter
)

import config
from utils.device_utils          import setup_environment
from processors.audio_processor  import AudioProcessor
from processors.video_processor  import VideoProcessor
from analyzers.sync_analyzer     import analyze_sync, print_report_summary, SyncStatus
from report.report_generator     import generate_all_reports
from diagnostics.diagnostic_generator import save_diagnostic


# ══════════════════════════════════════════════════════════════════════════════
#  PALETTE  —  pure monochrome dark  +  status accents only
# ══════════════════════════════════════════════════════════════════════════════
C = {
    "bg0":   "#2a2a2a",   # main background — medium-dark grey
    "bg1":   "#323232",   # panel background
    "bg2":   "#3a3a3a",   # card background
    "bg3":   "#424242",   # hover / active
    "bd":    "#4a4a4a",   # normal border
    "bd2":   "#5a5a5a",   # bright border
    "w0":    "#f0f0f0",   # primary text
    "w1":    "#aaaaaa",   # secondary text
    "w2":    "#707070",   # dim text / decorative
    "green": "#3ddc84",
    "amber": "#f5a623",
    "red":   "#e05252",
    "blue":  "#5ba3e0",
    "purple":"#a07ed8",
}

GLOBAL_SS = f"""
* {{
    font-family: 'Segoe UI', 'SF Pro Text', 'Helvetica Neue', Arial, sans-serif;
    font-size: 13px;
    color: {C['w0']};
}}
QMainWindow, QDialog {{ background: {C['bg0']}; }}
QWidget {{ background: transparent; }}
QScrollBar:vertical {{
    background: transparent; width: 5px; margin: 0;
}}
QScrollBar::handle:vertical {{
    background: {C['bd2']}; border-radius: 2px; min-height: 24px;
}}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{ height: 0; }}
QScrollBar:horizontal {{
    background: transparent; height: 5px;
}}
QScrollBar::handle:horizontal {{
    background: {C['bd2']}; border-radius: 2px;
}}
QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal {{ width: 0; }}
QTextEdit {{
    selection-background-color: {C['bd2']};
}}
"""


# ══════════════════════════════════════════════════════════════════════════════
#  HELPERS
# ══════════════════════════════════════════════════════════════════════════════

def lbl(text="", color=None, size=13, bold=False, mono=False, wrap=False) -> QLabel:
    w = QLabel(text)
    c  = color or C["w0"]
    ff = "'Consolas','Courier New',monospace" if mono else "'Segoe UI',Arial,sans-serif"
    fw = "700" if bold else "400"
    w.setStyleSheet(f"color:{c};font-size:{size}px;font-weight:{fw};font-family:{ff};")
    if wrap:
        w.setWordWrap(True)
    return w


def sep() -> QFrame:
    f = QFrame()
    f.setFrameShape(QFrame.Shape.HLine)
    f.setFixedHeight(1)
    f.setStyleSheet(f"background:{C['bd']};border:none;")
    return f


def fmt_time(s: float) -> str:
    s = int(s)
    h, m, sc = s // 3600, (s % 3600) // 60, s % 60
    return f"{h}:{m:02d}:{sc:02d}" if h else f"{m:02d}:{sc:02d}"


def fmt_size(b: int) -> str:
    if b < 1_048_576:     return f"{b/1024:.1f} KB"
    if b < 1_073_741_824: return f"{b/1_048_576:.1f} MB"
    return f"{b/1_073_741_824:.2f} GB"


def get_meta(path: str) -> dict:
    m = {"dur": 0., "w": 0, "h": 0, "fps": 0., "size": 0}
    try:
        m["size"] = os.path.getsize(path)
    except Exception:
        pass
    try:
        r = subprocess.run(
            ["ffprobe", "-v", "error",
             "-select_streams", "v:0",
             "-show_entries", "stream=width,height,r_frame_rate",
             "-show_entries", "format=duration",
             "-of", "json", path],
            capture_output=True, text=True, timeout=12)
        if r.returncode == 0:
            d  = json.loads(r.stdout)
            m["dur"] = float(d.get("format", {}).get("duration", 0))
            st = d.get("streams", [{}])
            if st:
                m["w"] = st[0].get("width", 0)
                m["h"] = st[0].get("height", 0)
                n, den = st[0].get("r_frame_rate", "0/1").split("/")
                m["fps"] = round(float(n) / float(den), 2) if float(den) else 0
    except Exception:
        pass
    return m


# ══════════════════════════════════════════════════════════════════════════════
#  SYSTEM AUTO-DETECTION — no dialog, fully automatic
# ══════════════════════════════════════════════════════════════════════════════

def _score_gpu_name(name: str) -> int:
    """
    Score a GPU name so discrete > integrated.
    Discrete AMD GPUs always have 'RX' in the name (e.g. 'Radeon RX 9070 XT').
    Integrated AMD GPUs say 'Radeon(TM) Graphics' or 'Radeon Vega' — no 'RX'.
    Higher score = more preferred.
    """
    name_up = name.upper()
    if any(k in name_up for k in ["MICROSOFT", "BASIC RENDER"]):
        return -1                          # virtual/software renderer — always skip
    score = 0
    # Strong discrete indicators
    if " RX " in name_up or name_up.startswith("RX "):
        score += 100                       # AMD RX series (discrete)
    if any(k in name_up for k in ["RTX", "GTX"]):
        score += 100                       # NVIDIA discrete
    if any(k in name_up for k in ["9070", "9060", "7900", "7800", "7600",
                                   "6900", "6800", "6700", "6600"]):
        score += 50                        # known high-end AMD discrete model numbers
    if "RADEON" in name_up and " RX " not in name_up:
        score += 10                        # generic Radeon (likely iGPU) — low score
    if "RADEON" in name_up and " RX " in name_up:
        score += 80                        # definitely discrete Radeon
    if "ARC" in name_up and "INTEL" in name_up:
        score += 60                        # Intel Arc discrete
    return score


def _wmic_gpu_list() -> list:
    """Return list of (score, name) for all video controllers via wmic, best first."""
    results = []
    try:
        r = subprocess.run(
            ["wmic", "path", "win32_VideoController", "get", "name"],
            capture_output=True, text=True, timeout=8,
        )
        for line in r.stdout.splitlines():
            line = line.strip()
            if not line or line.lower() == "name":
                continue
            sc = _score_gpu_name(line)
            if sc >= 0:
                results.append((sc, line))
        results.sort(key=lambda x: -x[0])   # highest score first
    except Exception:
        pass
    return results


def auto_detect_system() -> dict:
    cores = multiprocessing.cpu_count()
    ram_gb = 0
    try:
        import psutil
        ram_gb = psutil.virtual_memory().total / (1024 ** 3)
    except ImportError:
        try:
            with open("/proc/meminfo") as f:
                for line in f:
                    if "MemTotal" in line:
                        ram_gb = int(line.split()[1]) / (1024 ** 2)
                        break
        except Exception:
            pass

    gpu_name, has_gpu = "CPU", False

    # ── Step 0: Build a ranked GPU list from wmic (Windows only) ─────────────
    # Do this first so every subsequent method can use it to pick the right GPU.
    wmic_gpus = _wmic_gpu_list() if sys.platform == "win32" else []
    best_wmic = wmic_gpus[0][1] if wmic_gpus else None

    # ── Priority 1: ROCm / CUDA ──────────────────────────────────────────────
    try:
        import torch
        if torch.cuda.is_available():
            gpu_name, has_gpu = torch.cuda.get_device_name(0), True
    except Exception:
        pass

    # ── Priority 2: DirectML — pick the highest-scored discrete device ────────
    if not has_gpu:
        try:
            import torch_directml as dml
            n = dml.device_count()
            if n > 0:
                # Score every DirectML device and pick the best
                best_idx, best_score = 0, -1
                for i in range(n):
                    nm = dml.device_name(i)
                    sc = _score_gpu_name(nm)
                    if sc > best_score:
                        best_score, best_idx = sc, i
                gpu_name = dml.device_name(best_idx)
                has_gpu = True
        except ImportError:
            pass
        except Exception:
            pass

    # ── Priority 3: OpenCV OpenCL — but use wmic ranking to confirm ───────────
    # cv2.ocl.Device.getDefault() returns whichever OpenCL platform is first
    # (usually the iGPU). We accept it only if it matches the best wmic device,
    # or if we have no wmic data to compare against.
    if not has_gpu:
        try:
            import cv2
            cv2.ocl.setUseOpenCL(True)
            if cv2.ocl.useOpenCL():
                try:
                    dev = cv2.ocl.Device.getDefault()
                    ocl_name = dev.name() if dev.name() else "OpenCL GPU"
                except Exception:
                    ocl_name = "OpenCL GPU"

                if best_wmic:
                    # Prefer the best wmic name (already ranked by discrete score)
                    # only use OpenCL name as label if no wmic data
                    gpu_name = best_wmic
                else:
                    gpu_name = ocl_name
                has_gpu = True
        except Exception:
            pass

    # ── Priority 4: wmic fallback — pick the best-ranked device ──────────────
    if not has_gpu and best_wmic:
        gpu_name = best_wmic
        has_gpu = True

    # ── Concurrency: up to cores//3 parallel jobs (min 4), RAM-capped ─────────
    # Old cap was min(4, ...) which left ~half the cores idle on 16-core machines.
    # With GPU decode offloading H.265 entropy work off the CPU, more jobs can
    # run concurrently before the CPU saturates.
    if has_gpu:
        concurrency_by_ram = max(1, int(ram_gb // 2)) if ram_gb > 0 else 4
        target = max(4, min(6, cores // 3))   # 8-core → 4; 12-core → 4; 16-core → 5; 24-core → 6
        concurrency = min(target, concurrency_by_ram)
    else:
        concurrency = 1

    return {
        "gpu": gpu_name, "has_gpu": has_gpu,
        "cores": cores, "ram_gb": round(ram_gb, 1),
        "concurrency": concurrency,
    }


# ══════════════════════════════════════════════════════════════════════════════
#  CUSTOM PAINTED PROGRESS BAR
# ══════════════════════════════════════════════════════════════════════════════

class MiniBar(QWidget):
    def __init__(self, h=4, col=None, parent=None):
        super().__init__(parent)
        self.setFixedHeight(h)
        self._pct = 0
        self._col = col or C["w1"]
        self.setStyleSheet("background:transparent;border:none;")

    def set(self, pct: int, col: str = None):
        self._pct = max(0, min(100, pct))
        if col: self._col = col
        self.update()

    @property
    def _pct_val(self): return self._pct

    def paintEvent(self, _):
        p = QPainter(self)
        p.fillRect(0, 0, self.width(), self.height(), QColor(C["bd"]))
        w = int(self.width() * self._pct / 100)
        if w > 0:
            p.fillRect(0, 0, w, self.height(), QColor(self._col))


# ══════════════════════════════════════════════════════════════════════════════
#  PILL BADGE
# ══════════════════════════════════════════════════════════════════════════════

class Pill(QLabel):
    _STYLES = {
        "queued":  (C["w2"],    C["bg2"]),
        "running": (C["w0"],    C["bg3"]),
        "done":    (C["green"], "#0b221a"),
        "error":   (C["red"],   "#220b0b"),
    }

    def __init__(self, status="queued", parent=None):
        super().__init__(parent)
        self.set(status)

    def set(self, s: str):
        col, bg = self._STYLES.get(s, (C["w2"], C["bg2"]))
        self.setText(s.upper())
        self.setStyleSheet(
            f"color:{col};background:{bg};border:1px solid {col}44;"
            f"border-radius:9px;padding:1px 8px;"
            f"font-family:'Consolas',monospace;font-size:9px;font-weight:700;"
            f"letter-spacing:0.8px;"
        )


# ══════════════════════════════════════════════════════════════════════════════
#  BUTTONS
# ══════════════════════════════════════════════════════════════════════════════

class AccBtn(QPushButton):
    def __init__(self, text, parent=None):
        super().__init__(text, parent)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setStyleSheet(
            f"QPushButton{{background:{C['w0']};color:#000;border:none;"
            f"border-radius:6px;padding:0 18px;font-weight:700;font-size:13px;}}"
            f"QPushButton:hover{{background:#fff;}}"
            f"QPushButton:disabled{{background:{C['bd2']};color:{C['w2']};}}"
        )


class GhostBtn(QPushButton):
    def __init__(self, text, danger=False, parent=None):
        super().__init__(text, parent)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        c = C["red"] if danger else C["w1"]
        self.setStyleSheet(
            f"QPushButton{{background:transparent;color:{c};"
            f"border:1px solid {C['bd']};border-radius:6px;padding:0 12px;font-size:12px;}}"
            f"QPushButton:hover{{border-color:{c};color:{C['w0']};}}"
            f"QPushButton:disabled{{color:{C['w2']};border-color:{C['bd']};}}"
        )


# ══════════════════════════════════════════════════════════════════════════════
#  LIVE PROGRESS POPUP — one per video job
# ══════════════════════════════════════════════════════════════════════════════

STAGES = [
    (0,  "Audio Extract",   "Extracting WAV from video…"),
    (1,  "VAD",             "Detecting speech segments…"),
    (3,  "Pitch Filter",    "Filtering by vocal pitch…"),
    (4,  "Frame Scan",      "Scanning frames for subtitles…"),
    (96, "Sync Analysis",   "Comparing speech vs subtitles…"),
    (98, "Save Reports",    "Writing JSON + timeline PNG…"),
]

STATUS_META = {
    "GOOD":        ("✔ SYNC",     C["green"]),
    "MISSING_SUB": ("✗ NO SUB",   C["red"]),
    "PHANTOM_SUB": ("◌ PHANTOM",  C["purple"]),
    "EARLY_SUB":   ("⏩ EARLY",    C["blue"]),
    "LATE_SUB":    ("⏪ LATE",     C["amber"]),
    "PARTIAL":     ("~ PARTIAL",  C["amber"]),
}

LOG_TINTS = {
    "✔": C["green"], "✓": C["green"],
    "✗": C["red"],   "ERROR": C["red"],
    "⚠": C["amber"], "WARNING": C["amber"],
    "──": C["w2"],
}


class ProgressPopup(QDialog):
    """Floating window per video: stage pipeline, tqdm progress, live log, sync events."""

    def __init__(self, vid: dict, parent=None):
        super().__init__(parent)
        self._vid   = vid
        self._start = time.time()
        self._done  = False
        self._scan_start: Optional[float] = None   # when frame scan began (tqdm data)
        self._scan_pct4_time: Optional[float] = None  # when pct first hit 4 (fallback ETA)
        self._scan_n     = 0
        self._scan_total = 0

        self.setWindowTitle(f"Analyzing  ·  {vid['name']}")
        self.setMinimumSize(740, 600)
        self.resize(820, 660)   # comfortable default, user can resize
        self.setWindowFlags(Qt.WindowType.Window | Qt.WindowType.WindowCloseButtonHint)
        self.setStyleSheet(
            f"QDialog{{background:{C['bg1']};border:1px solid {C['bd2']};}}"
        )
        self._build()

        self._clock = QTimer(self)
        self._clock.timeout.connect(self._tick_clock)
        self._clock.start(400)

    # ─────────────────────────── BUILD ──────────────────────────────────────

    def _build(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(22, 18, 22, 16)
        root.setSpacing(12)

        # ── header: icon + name + meta ──────────────────────────────────────
        hdr = QHBoxLayout(); hdr.setSpacing(12)
        icon = QLabel("▶")
        icon.setFixedSize(46, 32)
        icon.setAlignment(Qt.AlignmentFlag.AlignCenter)
        icon.setStyleSheet(
            f"background:{C['bg0']};border:1px solid {C['bd2']};"
            f"border-radius:6px;font-size:16px;color:{C['w2']};"
        )
        hdr.addWidget(icon)

        tc = QVBoxLayout(); tc.setSpacing(3)
        self._name_lbl = QLabel()
        self._name_lbl.setStyleSheet(
            f"color:{C['w0']};font-size:15px;font-weight:700;"
        )
        fm = QFontMetrics(self._name_lbl.font())
        self._name_lbl.setText(fm.elidedText(
            self._vid["name"], Qt.TextElideMode.ElideRight, 560))
        tc.addWidget(self._name_lbl)

        meta_parts = [
            self._vid.get("duration_str", ""),
            self._vid.get("resolution", ""),
            self._vid.get("size_str", ""),
            self._vid.get("format", ""),
        ]
        meta_line = "   ·   ".join(p for p in meta_parts if p)
        tc.addWidget(lbl(meta_line, color=C["w2"], size=10, mono=True))
        hdr.addLayout(tc, stretch=1)
        root.addLayout(hdr)
        root.addWidget(sep())

        # ── stage pipeline ───────────────────────────────────────────────────
        stage_row = QHBoxLayout(); stage_row.setSpacing(0)
        self._sbars:  List[MiniBar] = []
        self._slbls:  List[QLabel]  = []
        stage_names = [s[1] for s in STAGES]
        for i, name in enumerate(stage_names):
            col_w = QVBoxLayout(); col_w.setSpacing(3); col_w.setContentsMargins(0,0,0,0)
            b = MiniBar(h=3, col=C["w2"]); self._sbars.append(b); col_w.addWidget(b)
            l = lbl(name, color=C["w2"], size=8, mono=True)
            l.setAlignment(Qt.AlignmentFlag.AlignCenter)
            self._slbls.append(l); col_w.addWidget(l)
            sw = QWidget(); sw.setLayout(col_w); stage_row.addWidget(sw, stretch=1)
            if i < len(stage_names) - 1:
                arr = lbl("›", color=C["w2"], size=12)
                arr.setFixedWidth(12)
                arr.setAlignment(Qt.AlignmentFlag.AlignCenter)
                stage_row.addWidget(arr)
        root.addLayout(stage_row)

        # ── main progress row: [percent]  [bar]  [ETA info] ─────────────────
        prog_row = QHBoxLayout(); prog_row.setSpacing(12)
        self._pct_lbl = lbl("  0%", color=C["w0"], size=14, bold=True, mono=True)
        self._pct_lbl.setFixedWidth(52)
        prog_row.addWidget(self._pct_lbl)
        self._main_bar = MiniBar(h=6, col=C["w1"])
        prog_row.addWidget(self._main_bar, stretch=1)
        self._eta_lbl = lbl("Elapsed: 0s", color=C["w0"], size=12, bold=True, mono=True)
        prog_row.addWidget(self._eta_lbl)
        root.addLayout(prog_row)

        # ── live stats row ───────────────────────────────────────────────────
        stats_row = QHBoxLayout(); stats_row.setSpacing(6)

        def stat_cell(caption, init_val="—", init_col=C["w1"]):
            w = QWidget()
            w.setStyleSheet(
                f"background:{C['bg2']};border:1px solid {C['bd']};"
                f"border-radius:7px;"
            )
            cl = QVBoxLayout(w); cl.setContentsMargins(12, 7, 12, 7); cl.setSpacing(1)
            cap_l = lbl(caption, color=C["w2"], size=8, mono=True)
            cap_l.setStyleSheet(cap_l.styleSheet() + "background:transparent;border:none;")
            cl.addWidget(cap_l)
            val_l = lbl(init_val, color=init_col, size=20, bold=True)
            val_l.setStyleSheet(val_l.styleSheet() + "background:transparent;border:none;")
            cl.addWidget(val_l)
            stats_row.addWidget(w)
            return val_l

        self._v_speech = stat_cell("SPEECH SEGMENTS")
        self._v_sub    = stat_cell("SUBTITLE SEGMENTS")
        self._v_issues = stat_cell("ISSUES", "—", C["w2"])

        # live sync event cell (wider)
        ev_w = QWidget()
        ev_w.setStyleSheet(
            f"background:{C['bg2']};border:1px solid {C['bd']};border-radius:7px;"
        )
        ev_l = QVBoxLayout(ev_w); ev_l.setContentsMargins(14, 7, 14, 7); ev_l.setSpacing(2)
        ev_l.addWidget(lbl("LATEST EVENT", color=C["w2"], size=8, mono=True))
        self._event_lbl = lbl("Waiting…", color=C["w2"], size=11, mono=True, wrap=True)
        self._event_lbl.setStyleSheet(self._event_lbl.styleSheet() + "background:transparent;border:none;")
        ev_l.addWidget(self._event_lbl)
        stats_row.addWidget(ev_w, stretch=1)
        root.addLayout(stats_row)

        root.addWidget(sep())

        # ── log header ───────────────────────────────────────────────────────
        lhdr = QHBoxLayout()
        lhdr.addWidget(lbl("ANALYSIS LOG", color=C["w2"], size=9, mono=True))
        lhdr.addStretch()
        self._log_status = lbl("Running…", color=C["w2"], size=10, mono=True)
        lhdr.addWidget(self._log_status)
        root.addLayout(lhdr)

        # ── scrolling log ────────────────────────────────────────────────────
        self._log = QTextEdit()
        self._log.setReadOnly(True)
        self._log.setStyleSheet(
            f"QTextEdit{{background:{C['bg0']};border:1px solid {C['bd']};"
            f"border-radius:6px;padding:10px 14px;"
            f"font-family:'Consolas','Courier New',monospace;font-size:11px;"
            f"color:{C['w1']};}}"
        )
        root.addWidget(self._log, stretch=1)

        # ── bottom: result banner + controls ─────────────────────────────────
        bot = QHBoxLayout(); bot.setSpacing(8)
        self._result_lbl = lbl("", size=12, bold=True)
        bot.addWidget(self._result_lbl, stretch=1)

        def _ctrl_btn(text, color=C["w1"], bg=C["bg2"]):
            b = QPushButton(text)
            b.setFixedHeight(30)
            b.setMinimumWidth(80)
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            b.setStyleSheet(
                f"QPushButton{{background:{bg};color:{color};"
                f"border:1px solid {C['bd2']};border-radius:6px;font-size:12px;padding:0 10px;}}"
                f"QPushButton:hover{{border-color:{C['w1']};color:{C['w0']};}}"
                f"QPushButton:disabled{{color:{C['w2']};border-color:{C['bd']};}}"
            )
            return b

        self._pause_btn = _ctrl_btn("⏸  Pause", color=C["amber"])
        self._pause_btn.clicked.connect(self._on_pause_clicked)
        bot.addWidget(self._pause_btn)

        self._stop_btn = _ctrl_btn("⏹  Stop", color=C["red"])
        self._stop_btn.clicked.connect(self._on_stop_clicked)
        bot.addWidget(self._stop_btn)

        self._close_btn = _ctrl_btn("Close")
        self._close_btn.setEnabled(False)
        self._close_btn.clicked.connect(self.close)
        bot.addWidget(self._close_btn)

        root.addLayout(bot)

    # ─────────────────────────── SLOTS ──────────────────────────────────────

    def closeEvent(self, event):
        """Allow closing freely when done/stopped; stop the worker and wait before closing."""
        if self._done:
            event.accept()
            return
        # Still running — signal stop, wait for thread to finish, then close.
        # Without wait() Qt destroys the QThread object while the thread is
        # still running, causing "QThread: Destroyed while thread is still running".
        self._done = True
        self._clock.stop()
        w = getattr(self, '_worker', None)
        if w is not None and w.isRunning():
            w.stop()
            w.wait(3000)   # wait up to 3 s for thread to exit cleanly
        event.accept()

    def set_worker(self, worker):
        """Link a Worker so pause/stop buttons can control it."""
        self._worker = worker

    def _on_pause_clicked(self):
        w = getattr(self, '_worker', None)
        if w is None or self._done:
            return
        if w.is_paused:
            w.resume()
            self._pause_btn.setText("⏸  Pause")
            self._pause_btn.setStyleSheet(self._pause_btn.styleSheet()
                .replace(C["green"], C["amber"]))
            self._log_status.setText("Running…")
            self.append_log("▶ Analysis resumed.")
        else:
            w.pause()
            self._pause_btn.setText("▶  Resume")
            # swap amber→green on the button to signal "click to resume"
            ss = self._pause_btn.styleSheet()
            ss = ss.replace(C["amber"], C["green"])
            self._pause_btn.setStyleSheet(ss)
            self._log_status.setText("Paused ⏸")
            self.append_log("⏸ Analysis paused — click Resume to continue.")

    def _on_stop_clicked(self):
        w = getattr(self, '_worker', None)
        if w is None or self._done:
            return
        self._stop_btn.setEnabled(False)
        self._pause_btn.setEnabled(False)
        self._log_status.setText("Stopping…")
        self.append_log("⏹ Stop requested — waiting for current stage to finish…")
        w.stop()

    def set_stopped(self):
        """Called when worker was stopped mid-run."""
        self._done = True
        self._clock.stop()
        self._close_btn.setEnabled(True)
        self._pause_btn.setEnabled(False)
        self._stop_btn.setEnabled(False)
        self._log_status.setText("Stopped ⏹")
        elapsed = time.time() - self._start
        self._eta_lbl.setText(f"Stopped after {elapsed:.1f}s")
        self._result_lbl.setText("Analysis stopped by user")
        self._result_lbl.setStyleSheet(f"color:{C['amber']};font-size:12px;font-weight:700;")

    def _tint(self, msg: str) -> str:
        for k, v in LOG_TINTS.items():
            if k in msg:
                return v
        return C["w1"]

    def append_log(self, msg: str):
        col = self._tint(msg)
        cur = self._log.textCursor()
        cur.movePosition(QTextCursor.MoveOperation.End)
        ts = QTextCharFormat(); ts.setForeground(QColor(C["w2"]))
        cur.setCharFormat(ts); cur.insertText(f"{time.strftime('%H:%M:%S')}  ")
        mc = QTextCharFormat(); mc.setForeground(QColor(col))
        cur.setCharFormat(mc); cur.insertText(msg + "\n")
        self._log.setTextCursor(cur)
        self._log.ensureCursorVisible()

    def set_stage(self, stage_idx: int):
        for i, (b, l_) in enumerate(zip(self._sbars, self._slbls)):
            if i < stage_idx:
                b.set(100, C["green"])
                l_.setStyleSheet(l_.styleSheet().replace(C["w2"], C["green"]).replace(C["w0"], C["green"]))
            elif i == stage_idx:
                b.set(55, C["w0"])
                l_.setStyleSheet(l_.styleSheet().replace(C["w2"], C["w0"]).replace(C["green"], C["w0"]))
            else:
                b.set(0, C["w2"])
                l_.setStyleSheet(l_.styleSheet().replace(C["w0"], C["w2"]).replace(C["green"], C["w2"]))

    def set_progress(self, pct: int):
        self._pct_lbl.setText(f"{pct:3d}%")
        col = C["green"] if pct >= 100 else C["w0"] if pct > 60 else C["w1"]
        self._main_bar.set(pct, col)

    def set_sub_progress(self, n: int, total: int, desc: str):
        # Only handle frame scan tqdm updates
        if total <= 0 or not desc or "frame" not in desc.lower():
            return
        # Record when frame scan actually started (first update with n>0)
        if self._scan_start is None and n > 0:
            self._scan_start = time.time()
        self._scan_n     = n
        self._scan_total = total
        # Map into overall 4–96% band
        frame_pct = int(4 + (n / total) * 92)
        self.set_progress(frame_pct)

    def set_speech(self, n: int):  self._v_speech.setText(str(n))
    def set_sub(self, n: int):     self._v_sub.setText(str(n))

    def set_issues(self, n: int):
        col = C["red"] if n > 0 else C["green"]
        self._v_issues.setText(str(n))
        ss = self._v_issues.styleSheet()
        for old in [C["w2"], C["w1"], C["green"], C["red"]]:
            ss = ss.replace(old, col)
        self._v_issues.setStyleSheet(ss)

    def add_sync_event(self, ts: float, status: str, desc: str, col: str):
        label, _ = STATUS_META.get(status, (status, C["w1"]))
        self._event_lbl.setText(f"{fmt_time(ts)}   {label}   {desc}")
        ss = self._event_lbl.styleSheet()
        for old in [C["w2"], C["w1"], C["green"], C["red"], C["amber"], C["blue"], C["purple"]]:
            ss = ss.replace(old, col)
        self._event_lbl.setStyleSheet(ss)

    def set_done(self, result: dict):
        self._done = True
        self._clock.stop()
        self._close_btn.setEnabled(True)
        self._pause_btn.setEnabled(False)
        self._stop_btn.setEnabled(False)
        self._log_status.setText("Complete ✔")
        self.set_progress(100)
        for b in self._sbars: b.set(100, C["green"])
        for l_ in self._slbls:
            ss = l_.styleSheet()
            for old in [C["w2"], C["w1"], C["w0"]]:
                ss = ss.replace(old, C["green"])
            l_.setStyleSheet(ss)
        score = result["score"]
        col   = C["green"] if score >= 69 else C["blue"] if score >= 55 else C["red"]
        self._result_lbl.setText(f"Score: {score}/100  ·  {result.get('verdict','')}")
        self._result_lbl.setStyleSheet(f"color:{col};font-size:12px;font-weight:700;")
        elapsed = time.time() - self._start
        self._eta_lbl.setText(f"Done in {elapsed:.1f}s")

    def set_error(self, err: str):
        self._done = True
        self._clock.stop()
        self._close_btn.setEnabled(True)
        self._pause_btn.setEnabled(False)
        self._stop_btn.setEnabled(False)
        self._log_status.setText("Error ✗")
        self._result_lbl.setText(f"Error: {err[:90]}")
        self._result_lbl.setStyleSheet(f"color:{C['red']};font-size:12px;font-weight:700;")

    def _tick_clock(self):
        if self._done:
            return
        elapsed = time.time() - self._start
        pct = self._main_bar._pct_val

        # Record the moment the scan bar first reaches pct=4 (frame scan starts)
        if pct >= 4 and self._scan_pct4_time is None:
            self._scan_pct4_time = time.time()

        # ── Best case: we have real frame scan rate data from tqdm ────────────
        if (self._scan_start is not None
                and self._scan_n > 10
                and self._scan_total > 0):
            scan_elapsed = time.time() - self._scan_start
            frames_left  = self._scan_total - self._scan_n
            rate         = self._scan_n / scan_elapsed if scan_elapsed > 0 else 1
            rem          = max(0., frames_left / rate) if rate > 0 else 0.
            eta          = (f"{int(rem//60)}m {int(rem%60)}s"
                            if rem >= 60 else f"{int(rem)}s")
            self._eta_lbl.setText(f"Elapsed {elapsed:.0f}s  ·  {eta} remaining")
            return

        # ── Fallback: use only scan-phase elapsed, not total elapsed ──────────
        # Using total elapsed (which includes audio/VAD pre-scan) at a low pct
        # like 8% (only 4/92 scan done) would massively inflate the estimate.
        # Instead we use time elapsed only since the scan bar hit pct=4.
        if pct >= 4 and self._scan_pct4_time is not None:
            scan_elapsed = time.time() - self._scan_pct4_time
            scan_done = max(0.0, (pct - 4) / 92.0)
            if scan_done > 0.01 and scan_elapsed > 0:
                rem = max(0., scan_elapsed / scan_done * (1.0 - scan_done))
                eta = (f"{int(rem//60)}m {int(rem%60)}s" if rem >= 60 else f"{int(rem)}s")
                self._eta_lbl.setText(f"Elapsed {elapsed:.0f}s  ·  {eta} remaining")
                return

        self._eta_lbl.setText(f"Elapsed {elapsed:.0f}s  ·  estimating…")


# ══════════════════════════════════════════════════════════════════════════════
#  WORKER THREAD
# ══════════════════════════════════════════════════════════════════════════════

class Worker(QThread):
    sig_log       = pyqtSignal(str)
    sig_stage     = pyqtSignal(int)
    sig_progress  = pyqtSignal(int)
    sig_sub_prog  = pyqtSignal(int, int, str)
    sig_speech    = pyqtSignal(int)
    sig_sub_count = pyqtSignal(int)
    sig_sync_evt  = pyqtSignal(float, str, str, str)
    sig_issues    = pyqtSignal(int)
    sig_done      = pyqtSignal(dict)
    sig_error     = pyqtSignal(str)
    sig_stopped   = pyqtSignal()   # emitted when stopped mid-run

    _STATUS_COLORS = {
        SyncStatus.GOOD:        C["green"],
        SyncStatus.MISSING_SUB: C["red"],
        SyncStatus.PHANTOM_SUB: C["purple"],
        SyncStatus.EARLY_SUB:   C["blue"],
        SyncStatus.LATE_SUB:    C["amber"],
        SyncStatus.PARTIAL:     C["amber"],
        SyncStatus.SKIPPED:     C["w2"],
    }

    def __init__(self, path: str, device, parent=None):
        super().__init__(parent)
        self.path   = path
        self.device = device
        self._pause_evt = threading.Event()
        self._pause_evt.set()   # not paused initially
        self._stop_evt  = threading.Event()

    # ── public controls (safe to call from any thread) ───────────────────────
    def pause(self):
        self._pause_evt.clear()

    def resume(self):
        self._pause_evt.set()

    def stop(self):
        self._stop_evt.set()
        self._pause_evt.set()   # unblock if paused

    @property
    def is_paused(self) -> bool:
        return not self._pause_evt.is_set()

    def _check(self):
        """Call at checkpoints: block while paused, raise if stopped."""
        self._pause_evt.wait()   # blocks until resumed
        if self._stop_evt.is_set():
            raise InterruptedError("Analysis stopped by user")

    def run(self):
        tid = threading.get_ident()
        _LOG_CBS[tid]  = lambda m: self.sig_log.emit(m)
        # Wrap sub-progress callback to also honour pause/stop
        def _prog_cb(n, tot, desc):
            self._pause_evt.wait()
            self.sig_sub_prog.emit(n, tot, desc)
        _PROG_CBS[tid] = _prog_cb
        try:
            self._pipeline()
        except InterruptedError:
            self.sig_log.emit("⚠ Analysis stopped by user.")
            self.sig_stopped.emit()
        except Exception as ex:
            import traceback
            self.sig_log.emit(f"ERROR: {ex}")
            self.sig_log.emit(traceback.format_exc())
            self.sig_error.emit(str(ex))
        finally:
            _LOG_CBS.pop(tid, None)
            _PROG_CBS.pop(tid, None)

    def _pipeline(self):
        path = self.path

        # ── Stage 0 Audio extract ─────────────────────────────────────────
        self.sig_stage.emit(0); self.sig_progress.emit(3)
        self.sig_log.emit("─" * 48)
        self.sig_log.emit(f"Processing: {Path(path).name}")

        audio = AudioProcessor(self.device)
        self.sig_stage.emit(1); self.sig_progress.emit(1)  # VAD

        self._check()
        speech_segs, duration = audio.process(path)
        self.sig_speech.emit(len(speech_segs))
        self.sig_progress.emit(4)

        # ── Stage 3 Frame scan ────────────────────────────────────────────
        self._check()
        self.sig_stage.emit(3); self.sig_progress.emit(4)

        video = VideoProcessor(self.device)
        frames, sub_segs = video.process(path)
        self.sig_sub_count.emit(len(sub_segs))
        self.sig_progress.emit(96)

        # ── Stage 4 Sync analysis ─────────────────────────────────────────
        self._check()
        self.sig_stage.emit(4); self.sig_progress.emit(96)

        report = analyze_sync(speech_segs, sub_segs, path, duration)

        for evt in report.events:
            col = self._STATUS_COLORS.get(evt.status, C["w1"])
            self.sig_sync_evt.emit(
                round(evt.timestamp, 2),
                evt.status.name,
                evt.description,
                col,
            )
        self.sig_issues.emit(report.problem_count)
        self.sig_progress.emit(97)

        # ── Stage 5 Save ──────────────────────────────────────────────────
        self._check()
        self.sig_stage.emit(5); self.sig_progress.emit(98)
        print_report_summary(report)
        generate_all_reports(report, config.OUTPUT_DIR)
        save_diagnostic(report, speech_segs, sub_segs, frames, config.OUTPUT_DIR)
        self.sig_progress.emit(100)

        issues = [
            {"ts":   round(e.timestamp, 2),
             "type": e.status.name.lower(),
             "desc": e.description}
            for e in report.events
            if not e.in_op_ed and e.status not in (
                SyncStatus.GOOD, SyncStatus.PARTIAL, SyncStatus.SKIPPED
            )
        ]

        self.sig_done.emit({
            "score":         round(report.sync_score, 1),
            "verdict":       report.sync_verdict,
            "duration":      round(duration, 1),
            "speech_count":  report.total_speech_segments,
            "sub_count":     report.total_subtitle_segments,
            "good_count":    report.good_count,
            "issue_count":   report.problem_count,
            "global_offset": round(report.global_offset, 3),
            "content_speech": report.content_speech_count,
            "content_subs":  report.content_sub_count,
            "match_rate":    round(report.content_match_rate * 100, 1),
            "issues":        issues,
        })


# ══════════════════════════════════════════════════════════════════════════════
#  DROP OVERLAY — full panel, shown when queue is empty
# ══════════════════════════════════════════════════════════════════════════════

EXTS = {".mp4", ".mkv", ".avi", ".mov", ".wmv", ".m4v"}


class DropOverlay(QWidget):
    files_dropped = pyqtSignal(list)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAcceptDrops(True)
        self._hovered = False
        self._build()
        self._restyle()

    def _build(self):
        lay = QVBoxLayout(self)
        lay.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lay.setSpacing(10)

        self._arrow = QLabel("↓")
        self._arrow.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._arrow.setStyleSheet(
            f"color:{C['w2']};font-size:42px;background:transparent;border:none;")
        lay.addWidget(self._arrow)

        t = QLabel("Drop video files here")
        t.setAlignment(Qt.AlignmentFlag.AlignCenter)
        t.setStyleSheet(
            f"color:{C['w1']};font-size:14px;font-weight:600;background:transparent;border:none;")
        lay.addWidget(t)

        s = QLabel("MP4 · MKV · AVI · MOV · WMV")
        s.setAlignment(Qt.AlignmentFlag.AlignCenter)
        s.setStyleSheet(
            f"color:{C['w2']};font-size:10px;font-family:'Consolas',monospace;"
            f"background:transparent;border:none;")
        lay.addWidget(s)

        b = QPushButton("Browse files…")
        b.setFixedSize(120, 30)
        b.setCursor(Qt.CursorShape.PointingHandCursor)
        b.setStyleSheet(
            f"QPushButton{{background:transparent;color:{C['w1']};"
            f"border:1px solid {C['bd2']};border-radius:6px;font-size:11px;}}"
            f"QPushButton:hover{{border-color:{C['w0']};color:{C['w0']};}}"
        )
        b.clicked.connect(self._browse)
        lay.addWidget(b, alignment=Qt.AlignmentFlag.AlignCenter)

    def _restyle(self):
        if self._hovered:
            bg  = "rgba(255,255,255,0.04)"
            bdc = C["w1"]
        else:
            bg  = "transparent"
            bdc = C["bd2"]
        self.setStyleSheet(
            f"background:{bg};border:1.5px dashed {bdc};border-radius:12px;"
        )

    def _browse(self):
        paths, _ = QFileDialog.getOpenFileNames(
            self, "Select Videos", "", "Video Files (*.mp4 *.mkv *.avi *.mov *.wmv *.m4v)")
        if paths:
            self.files_dropped.emit([p for p in paths if Path(p).suffix.lower() in EXTS])

    def dragEnterEvent(self, e: QDragEnterEvent):
        if e.mimeData().hasUrls():
            e.acceptProposedAction()
            self._hovered = True
            self._restyle()

    def dragLeaveEvent(self, _):
        self._hovered = False
        self._restyle()

    def dropEvent(self, e: QDropEvent):
        self._hovered = False
        self._restyle()
        paths = [u.toLocalFile() for u in e.mimeData().urls()]
        good  = [p for p in paths if Path(p).suffix.lower() in EXTS]
        if good:
            self.files_dropped.emit(good)


# ══════════════════════════════════════════════════════════════════════════════
#  VIDEO QUEUE ITEM
# ══════════════════════════════════════════════════════════════════════════════

class VideoItem(QWidget):
    clicked          = pyqtSignal(str)
    open_folder      = pyqtSignal(str)
    delete_requested = pyqtSignal(str)   # Delete/Backspace on selected item

    def __init__(self, vid: dict, parent=None):
        super().__init__(parent)
        self.vid     = vid
        self._active = False
        self.setFixedHeight(90)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self._build()
        self._restyle()

    def _build(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(12, 10, 12, 10)
        root.setSpacing(5)

        # top row: icon + info + pill
        top = QHBoxLayout(); top.setSpacing(10)

        icon = QLabel("▶")
        icon.setFixedSize(36, 26)
        icon.setAlignment(Qt.AlignmentFlag.AlignCenter)
        icon.setStyleSheet(
            f"background:{C['bg1']};border:1px solid {C['bd2']};"
            f"border-radius:4px;font-size:12px;color:{C['w2']};"
        )
        top.addWidget(icon)

        info = QVBoxLayout(); info.setSpacing(2)
        self._raw_name = self.vid["name"]
        self._name_lbl_widget = QLabel()
        self._name_lbl_widget.setStyleSheet(f"color:{C['w0']};font-size:11px;font-weight:600;")
        fm = QFontMetrics(self._name_lbl_widget.font())
        self._name_lbl_widget.setText(fm.elidedText(self._raw_name, Qt.TextElideMode.ElideRight, 196))
        info.addWidget(self._name_lbl_widget)

        meta_row = QHBoxLayout(); meta_row.setSpacing(10)
        for t in [self.vid.get("duration_str","—"),
                  self.vid.get("size_str","—"),
                  self.vid.get("format","—")]:
            meta_row.addWidget(lbl(t, color=C["w2"], size=9, mono=True))
        meta_row.addStretch()
        info.addLayout(meta_row)
        top.addLayout(info, stretch=1)

        self._pill = Pill(self.vid["status"])
        top.addWidget(self._pill, alignment=Qt.AlignmentFlag.AlignTop)
        root.addLayout(top)

        # progress bar (visible only when running)
        self._bar = MiniBar(h=3); self._bar.setVisible(False)
        root.addWidget(self._bar)

        # score label (visible only when done)
        self._score_lbl = lbl("", color=C["green"], size=10, mono=True)
        self._score_lbl.setVisible(False)
        root.addWidget(self._score_lbl)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if hasattr(self, '_name_lbl_widget') and hasattr(self, '_raw_name'):
            # Available width: total - left margin(12) - icon(36) - spacing(10)
            #                        - right margin(12) - pill(~60) - buffer(10)
            avail = max(60, self.width() - 140)
            fm = QFontMetrics(self._name_lbl_widget.font())
            self._name_lbl_widget.setText(
                fm.elidedText(self._raw_name, Qt.TextElideMode.ElideRight, avail))

    def _restyle(self):
        bg = C["bg3"] if self._active else C["bg2"]
        bd = C["bd2"] if self._active else C["bd"]
        self.setStyleSheet(
            f"background:{bg};border:1px solid {bd};border-radius:8px;"
        )

    def set_active(self, v: bool):
        self._active = v
        self._restyle()

    def set_status(self, s: str, pct: int = 0):
        self.vid["status"] = s
        self._pill.set(s)
        self._bar.setVisible(s == "running")
        if s == "running":
            self._bar.set(pct, C["blue"] if pct < 100 else C["green"])
            self._score_lbl.setVisible(False)
        elif s == "done":
            score = self.vid.get("score")
            if score is not None:
                col = C["green"] if score >= 69 else C["blue"] if score >= 55 else C["red"]
                self._score_lbl.setText(f"Score: {score}/100")
                self._score_lbl.setStyleSheet(
                    f"color:{col};font-size:10px;font-family:'Consolas',monospace;")
                self._score_lbl.setVisible(True)
                self._bar.setVisible(False)
        self._restyle()

    def mousePressEvent(self, _):
        self.clicked.emit(self.vid["id"])
        # Walk up to give keyboard focus to the QueuePanel (duck-typed by delete_video attr)
        p = self.parentWidget()
        while p is not None:
            if hasattr(p, 'delete_video'):
                p.setFocus()
                break
            p = p.parentWidget()

    def mouseDoubleClickEvent(self, _):
        self.open_folder.emit(self.vid["id"])


# ══════════════════════════════════════════════════════════════════════════════
#  QUEUE PANEL (left)
# ══════════════════════════════════════════════════════════════════════════════

class QueuePanel(QWidget):
    video_selected = pyqtSignal(str)
    files_added    = pyqtSignal(list)
    item_deleted   = pyqtSignal(str)   # emits vid_id that was removed

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setMinimumWidth(160)
        self.setAcceptDrops(True)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setStyleSheet(
            f"background:{C['bg1']};border-right:1px solid {C['bd']};"
        )
        self._items:     Dict[str, VideoItem] = {}
        self._active_id: Optional[str] = None
        self._build()

    def _build(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # header
        hdr = QHBoxLayout(); hdr.setContentsMargins(14, 12, 14, 12)
        t = QLabel("QUEUE")
        t.setStyleSheet(
            f"color:{C['w2']};font-size:10px;font-weight:700;"
            f"letter-spacing:2.5px;font-family:'Consolas',monospace;"
        )
        hdr.addWidget(t); hdr.addStretch()
        add_btn = GhostBtn("+ Add"); add_btn.setFixedHeight(26)
        add_btn.clicked.connect(self._browse)
        hdr.addWidget(add_btn)
        root.addLayout(hdr)
        root.addWidget(sep())

        # stacked: drop overlay vs list
        self._stack = QStackedWidget()
        self._stack.setStyleSheet("background:transparent;border:none;")

        overlay_wrap = QWidget(); overlay_wrap.setStyleSheet("background:transparent;")
        ol = QVBoxLayout(overlay_wrap); ol.setContentsMargins(16, 16, 16, 16)
        self._overlay = DropOverlay(); self._overlay.files_dropped.connect(self._on_files)
        ol.addWidget(self._overlay)
        self._stack.addWidget(overlay_wrap)   # page 0

        # list page
        list_page = QWidget(); list_page.setStyleSheet("background:transparent;border:none;")
        lp = QVBoxLayout(list_page); lp.setContentsMargins(0, 0, 0, 0); lp.setSpacing(0)

        # mini drop banner inside list page
        banner = QWidget(); banner.setFixedHeight(38); banner.setAcceptDrops(True)
        banner.setStyleSheet(f"background:transparent;border-bottom:1px solid {C['bd']};")
        bl = QHBoxLayout(banner); bl.setContentsMargins(14, 0, 14, 0); bl.setSpacing(4)
        bl.addWidget(lbl("Drop more here, or", color=C["w2"], size=10))
        bb = QPushButton("browse"); bb.setFlat(True)
        bb.setCursor(Qt.CursorShape.PointingHandCursor)
        bb.setStyleSheet(
            f"color:{C['w1']};background:transparent;border:none;"
            f"font-size:10px;text-decoration:underline;")
        bb.clicked.connect(self._browse); bl.addWidget(bb); bl.addStretch()
        banner.dragEnterEvent = lambda e: e.acceptProposedAction() if e.mimeData().hasUrls() else None
        banner.dropEvent      = lambda e: self._on_files(
            [u.toLocalFile() for u in e.mimeData().urls()])
        lp.addWidget(banner)

        sc = QScrollArea(); sc.setWidgetResizable(True)
        sc.setStyleSheet("QScrollArea{border:none;background:transparent;}")
        sc.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._list_w = QWidget(); self._list_w.setStyleSheet("background:transparent;border:none;")
        self._list_lay = QVBoxLayout(self._list_w)
        self._list_lay.setContentsMargins(8, 8, 8, 8); self._list_lay.setSpacing(5)
        self._list_lay.setAlignment(Qt.AlignmentFlag.AlignTop)
        sc.setWidget(self._list_w); lp.addWidget(sc, stretch=1)
        self._stack.addWidget(list_page)   # page 1

        root.addWidget(self._stack, stretch=1)
        self._stack.setCurrentIndex(0)

    def _browse(self):
        paths, _ = QFileDialog.getOpenFileNames(
            self, "Select Videos", "",
            "Video Files (*.mp4 *.mkv *.avi *.mov *.wmv *.m4v)")
        if paths:
            self._on_files(paths)

    def _on_files(self, paths: list):
        added = []
        for p in paths:
            if Path(p).suffix.lower() in EXTS:
                if self.add_video(p):
                    added.append(p)
        if added:
            self.files_added.emit(added)

    def add_video(self, path: str) -> bool:
        p = Path(path)
        if any(i.vid["path"] == str(p) for i in self._items.values()):
            return False
        meta = get_meta(path)
        vid = {
            "id":           str(uuid.uuid4()),
            "path":         str(p),
            "name":         p.name,
            "format":       p.suffix.lstrip(".").upper(),
            "size":         meta["size"],
            "size_str":     fmt_size(meta["size"]) if meta["size"] else "—",
            "duration":     meta["dur"],
            "duration_str": fmt_time(meta["dur"]) if meta["dur"] else "—",
            "resolution":   f"{meta['w']}×{meta['h']}" if meta["w"] else "—",
            "fps":          meta["fps"],
            "status":       "queued",
            "score":        None,
            "result":       None,
        }
        item = VideoItem(vid)
        item.clicked.connect(self._on_click)
        item.open_folder.connect(self._on_open_folder)
        self._items[vid["id"]] = item
        self._list_lay.addWidget(item)
        self._stack.setCurrentIndex(1)
        if self._active_id is None:
            self._on_click(vid["id"])
        return True

    def _on_click(self, vid_id: str):
        if self._active_id and self._active_id in self._items:
            self._items[self._active_id].set_active(False)
        self._active_id = vid_id
        if vid_id in self._items:
            self._items[vid_id].set_active(True)
            self._items[vid_id].setFocus()
        self.video_selected.emit(vid_id)

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key.Key_Delete, Qt.Key.Key_Backspace):
            if self._active_id:
                self.delete_video(self._active_id)
        else:
            super().keyPressEvent(event)

    def delete_video(self, vid_id: str):
        """Remove a video from the queue. Refuses if it is currently running."""
        item = self._items.get(vid_id)
        if item is None:
            return
        if item.vid.get("status") == "running":
            return   # silently ignore — can't delete while processing
        # Select next neighbour before removing
        ids = list(self._items.keys())
        idx = ids.index(vid_id)
        self._list_lay.removeWidget(item)
        item.deleteLater()
        del self._items[vid_id]
        self.item_deleted.emit(vid_id)
        # Pick a new active item
        if self._items:
            remaining = list(self._items.keys())
            new_id = remaining[min(idx, len(remaining) - 1)]
            self._active_id = None
            self._on_click(new_id)
        else:
            self._active_id = None
            self._stack.setCurrentIndex(0)

    def _on_open_folder(self, vid_id: str):
        item = self._items.get(vid_id)
        if not item:
            return
        folder = str(Path(item.vid["path"]).parent)
        if sys.platform == "win32":
            # Use /select to highlight the file in Explorer
            subprocess.Popen(["explorer", "/select,", item.vid["path"]])
        elif sys.platform == "darwin":
            subprocess.Popen(["open", "-R", item.vid["path"]])
        else:
            subprocess.Popen(["xdg-open", folder])

    def get(self, vid_id: str) -> Optional[dict]:
        return self._items[vid_id].vid if vid_id in self._items else None

    def all(self) -> List[dict]:
        return [i.vid for i in self._items.values()]

    def queued(self) -> List[dict]:
        return [i.vid for i in self._items.values() if i.vid["status"] == "queued"]

    def update_item(self, vid_id: str, status: str, pct: int = 0):
        item = self._items.get(vid_id)
        if item:
            item.set_status(status, pct)

    def clear(self):
        for item in list(self._items.values()):
            self._list_lay.removeWidget(item)
            item.deleteLater()
        self._items.clear()
        self._active_id = None
        self._stack.setCurrentIndex(0)

    def dragEnterEvent(self, e):
        if e.mimeData().hasUrls():
            e.acceptProposedAction()

    def dropEvent(self, e):
        self._on_files([u.toLocalFile() for u in e.mimeData().urls()])


# ══════════════════════════════════════════════════════════════════════════════
#  CENTER PANEL — video details header + persistent log
# ══════════════════════════════════════════════════════════════════════════════

class CenterPanel(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setStyleSheet(f"background:{C['bg0']};")
        self._build()

    def _build(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # ── video title bar ──
        title_bar = QWidget(); title_bar.setFixedHeight(62)
        title_bar.setStyleSheet(f"background:{C['bg1']};border-bottom:1px solid {C['bd']};")
        tbl = QHBoxLayout(title_bar); tbl.setContentsMargins(18, 0, 18, 0); tbl.setSpacing(14)

        self._icon = QLabel("▶")
        self._icon.setFixedSize(48, 34)
        self._icon.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._icon.setStyleSheet(
            f"background:{C['bg0']};border:1px solid {C['bd2']};"
            f"border-radius:6px;font-size:17px;color:{C['w2']};"
        )
        tbl.addWidget(self._icon)

        tc = QVBoxLayout(); tc.setSpacing(3)
        self._name_lbl = QLabel("Select a video from the queue")
        self._name_lbl.setStyleSheet(f"color:{C['w0']};font-size:14px;font-weight:700;")
        tc.addWidget(self._name_lbl)
        self._path_lbl = QLabel("Drop files or use the + Add button")
        self._path_lbl.setStyleSheet(
            f"color:{C['w2']};font-size:10px;font-family:'Consolas',monospace;")
        tc.addWidget(self._path_lbl)
        tbl.addLayout(tc, stretch=1)
        root.addWidget(title_bar)

        # ── metadata strip ──
        meta_bar = QWidget(); meta_bar.setFixedHeight(46)
        meta_bar.setStyleSheet(f"background:{C['bg1']};border-bottom:1px solid {C['bd']};")
        ml = QHBoxLayout(meta_bar); ml.setContentsMargins(0, 0, 0, 0); ml.setSpacing(0)
        self._meta: Dict[str, QLabel] = {}
        for key, cap in [
            ("duration",   "DURATION"),
            ("resolution", "RESOLUTION"),
            ("fps",        "FPS"),
            ("format",     "FORMAT"),
            ("size",       "FILE SIZE"),
            ("score",      "SYNC SCORE"),
            ("status",     "STATUS"),
        ]:
            cell = QWidget()
            cell.setStyleSheet(
                f"border-right:1px solid {C['bd']};background:transparent;")
            cl = QVBoxLayout(cell); cl.setContentsMargins(14, 5, 14, 5); cl.setSpacing(1)
            cap_l = QLabel(cap)
            cap_l.setStyleSheet(
                f"color:{C['w2']};font-size:8px;font-family:'Consolas',monospace;"
                f"letter-spacing:1px;border:none;")
            cl.addWidget(cap_l)
            val_l = QLabel("—")
            val_l.setStyleSheet(
                f"color:{C['w1']};font-size:11px;font-weight:500;"
                f"font-family:'Consolas',monospace;border:none;")
            cl.addWidget(val_l)
            ml.addWidget(cell, stretch=1)
            self._meta[key] = val_l
        root.addWidget(meta_bar)

        # ── log header ──
        log_hdr = QWidget(); log_hdr.setFixedHeight(30)
        log_hdr.setStyleSheet(
            f"background:{C['bg1']};border-bottom:1px solid {C['bd']};")
        lhl = QHBoxLayout(log_hdr); lhl.setContentsMargins(18, 0, 18, 0)
        lhl.addWidget(lbl("ANALYSIS LOG", color=C["w2"], size=9, mono=True))
        lhl.addStretch()
        self._log_status = lbl("Idle", color=C["w2"], size=10, mono=True)
        lhl.addWidget(self._log_status)
        root.addWidget(log_hdr)

        # ── log ──
        self._log = QTextEdit(); self._log.setReadOnly(True)
        self._log.setStyleSheet(
            f"QTextEdit{{background:{C['bg0']};border:none;"
            f"font-family:'Consolas','Courier New',monospace;"
            f"font-size:11px;color:{C['w1']};padding:12px 18px;}}"
        )
        root.addWidget(self._log, stretch=1)

        # ── 3px progress strip at very bottom ──
        self._prog_bar = QProgressBar()
        self._prog_bar.setFixedHeight(3)
        self._prog_bar.setTextVisible(False)
        self._prog_bar.setRange(0, 100)
        self._prog_bar.setValue(0)
        self._prog_bar.setStyleSheet(
            f"QProgressBar{{background:{C['bd']};border:none;}}"
            f"QProgressBar::chunk{{background:{C['w1']};}}"
        )
        root.addWidget(self._prog_bar)

    # ── public ──────────────────────────────────────────────────────────────

    def load_video(self, vid: dict, log_lines: Optional[List[str]] = None):
        self._name_lbl.setText(vid["name"])
        p = vid["path"]
        self._path_lbl.setText(("…" + p[-72:]) if len(p) > 75 else p)

        self._meta["duration"].setText(vid.get("duration_str", "—"))
        self._meta["resolution"].setText(vid.get("resolution", "—"))
        self._meta["fps"].setText(str(vid.get("fps", "—")))
        self._meta["format"].setText(vid.get("format", "—"))
        self._meta["size"].setText(vid.get("size_str", "—"))

        score = vid.get("score")
        if score is not None:
            col = C["green"] if score >= 69 else C["blue"] if score >= 55 else C["red"]
            self._meta["score"].setText(f"{score}/100")
            self._meta["score"].setStyleSheet(
                f"color:{col};font-size:11px;font-weight:600;"
                f"font-family:'Consolas',monospace;border:none;")
        else:
            self._meta["score"].setText("—")
            self._meta["score"].setStyleSheet(
                f"color:{C['w1']};font-size:11px;"
                f"font-family:'Consolas',monospace;border:none;")

        status = vid.get("status", "queued")
        sc = {
            "queued": C["w2"], "running": C["w0"],
            "done": C["green"], "error": C["red"],
        }.get(status, C["w2"])
        self._meta["status"].setText(status.capitalize())
        self._meta["status"].setStyleSheet(
            f"color:{sc};font-size:11px;font-weight:600;"
            f"font-family:'Consolas',monospace;border:none;")

        pct = 100 if status == "done" else 0
        self._prog_bar.setValue(pct)

        self._log.clear()
        if log_lines:
            for line in log_lines:
                self._append_line(line)

        self._log_status.setText(
            "Running…" if status == "running" else
            "Complete ✔" if status == "done" else
            "Error ✗" if status == "error" else
            "Idle"
        )

    def _append_line(self, msg: str):
        col = C["w1"]
        for k, v in LOG_TINTS.items():
            if k in msg:
                col = v; break
        cur = self._log.textCursor()
        cur.movePosition(QTextCursor.MoveOperation.End)
        tf = QTextCharFormat(); tf.setForeground(QColor(C["w2"]))
        cur.setCharFormat(tf); cur.insertText(f"{time.strftime('%H:%M:%S')}  ")
        mf = QTextCharFormat(); mf.setForeground(QColor(col))
        cur.setCharFormat(mf); cur.insertText(msg + "\n")
        self._log.setTextCursor(cur)
        self._log.ensureCursorVisible()

    def append_log(self, msg: str):
        self._append_line(msg)

    def set_progress(self, pct: int):
        self._prog_bar.setValue(pct)
        col = C["green"] if pct >= 100 else C["w1"]
        self._prog_bar.setStyleSheet(
            f"QProgressBar{{background:{C['bd']};border:none;}}"
            f"QProgressBar::chunk{{background:{col};}}"
        )

    def set_log_status(self, s: str):
        self._log_status.setText(s)


# ══════════════════════════════════════════════════════════════════════════════
#  RESULTS PANEL (right)
# ══════════════════════════════════════════════════════════════════════════════

class ResultsPanel(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setMinimumWidth(180)
        self.setStyleSheet(
            f"background:{C['bg1']};border-left:1px solid {C['bd']};")
        self._build()

    def _build(self):
        root = QVBoxLayout(self); root.setContentsMargins(0,0,0,0); root.setSpacing(0)
        hdr = QHBoxLayout(); hdr.setContentsMargins(14,12,14,12)
        t = QLabel("RESULTS")
        t.setStyleSheet(
            f"color:{C['w2']};font-size:10px;font-weight:700;"
            f"letter-spacing:2.5px;font-family:'Consolas',monospace;")
        hdr.addWidget(t); hdr.addStretch()
        root.addLayout(hdr); root.addWidget(sep())

        sc = QScrollArea(); sc.setWidgetResizable(True)
        sc.setStyleSheet("QScrollArea{border:none;background:transparent;}")
        sc.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._cw = QWidget(); self._cw.setStyleSheet("background:transparent;border:none;")
        self._cl = QVBoxLayout(self._cw)
        self._cl.setContentsMargins(10,10,10,10); self._cl.setSpacing(7)
        self._cl.setAlignment(Qt.AlignmentFlag.AlignTop)
        self.show_empty()
        sc.setWidget(self._cw); root.addWidget(sc, stretch=1)

    def _card(self, r=7):
        w = QFrame()
        w.setStyleSheet(
            f"background:{C['bg2']};border:1px solid {C['bd']};border-radius:{r}px;")
        return w

    def _clear(self):
        while self._cl.count():
            item = self._cl.takeAt(0)
            if item.widget(): item.widget().deleteLater()

    def show_empty(self):
        self._clear()
        em = QLabel("No results yet.\n\nRun analysis to see\nthe sync report here.")
        em.setAlignment(Qt.AlignmentFlag.AlignCenter)
        em.setStyleSheet(f"color:{C['w2']};font-size:12px;line-height:1.8;")
        self._cl.addWidget(em)

    def show_result(self, result: dict):
        self._clear()
        score = result["score"]
        col   = C["green"] if score >= 69 else C["blue"] if score >= 55 else C["red"]

        # ── big score card ──
        sc = self._card(10); sc.setFixedHeight(112)
        sl = QVBoxLayout(sc); sl.setContentsMargins(16, 12, 16, 12); sl.setSpacing(4)
        row = QHBoxLayout()
        sn = QLabel(str(score))
        sn.setStyleSheet(f"color:{col};font-size:46px;font-weight:800;"
                         f"font-family:'Segoe UI',Arial;")
        row.addWidget(sn)
        sub = QVBoxLayout(); sub.setSpacing(2)
        sub.addWidget(lbl("/100", color=C["w2"], size=11))
        v = result.get("verdict", "")
        vl = QLabel(v); vl.setWordWrap(True)
        vl.setStyleSheet(f"color:{col};font-size:9px;font-weight:600;"
                         f"font-family:'Consolas',monospace;")
        sub.addWidget(vl)
        row.addLayout(sub); row.addStretch()
        sl.addLayout(row)
        self._cl.addWidget(sc)

        # ── stat grid ──
        grid = QGridLayout(); grid.setSpacing(5)
        for i, (cap, val, vc) in enumerate([
            ("Speech",    str(result.get("speech_count",0)),  C["w0"]),
            ("Subtitles", str(result.get("sub_count",0)),     C["w0"]),
            ("Synced",    str(result.get("good_count",0)),    C["green"]),
            ("Issues",    str(result.get("issue_count",0)),
             C["red"] if result.get("issue_count",0) > 0 else C["green"]),
        ]):
            c_ = self._card(7)
            cl = QVBoxLayout(c_); cl.setContentsMargins(10,7,10,7); cl.setSpacing(1)
            cl.addWidget(lbl(cap, color=C["w2"], size=8, mono=True))
            cl.addWidget(lbl(val, color=vc, size=19, bold=True))
            grid.addWidget(c_, i//2, i%2)
        gw = QWidget(); gw.setStyleSheet("background:transparent;border:none;")
        gw.setLayout(grid); self._cl.addWidget(gw)

        # ── offset ──
        off = result.get("global_offset", 0)
        if abs(off) > 0.05:
            oc = self._card(7); ol = QVBoxLayout(oc)
            ol.setContentsMargins(12,8,12,8); ol.setSpacing(2)
            ol.addWidget(lbl("GLOBAL OFFSET", color=C["w2"], size=8, mono=True))
            direction = "subtitle early" if off < 0 else "subtitle late"
            ol.addWidget(lbl(f"{off:+.3f}s  ({direction})",
                             color=C["amber"], size=11, mono=True))
            self._cl.addWidget(oc)

        # ── issues list ──
        issues = result.get("issues", [])
        TYPE_COL = {
            "missing_sub": C["red"],   "phantom_sub": C["purple"],
            "early_sub":   C["blue"],  "late_sub":    C["amber"],
            "partial":     C["amber"],
        }
        if issues:
            self._cl.addWidget(lbl(f"ISSUES  ({len(issues)})", color=C["w2"], size=9, mono=True))
            for iss in issues[:50]:
                ic = self._card(6)
                il = QHBoxLayout(ic); il.setContentsMargins(10,5,10,5); il.setSpacing(8)
                tl = lbl(fmt_time(iss["ts"]), color=C["w2"], size=9, mono=True)
                tl.setFixedWidth(38); il.addWidget(tl)
                ib = QVBoxLayout(); ib.setSpacing(1)
                tc = TYPE_COL.get(iss["type"].lower(), C["w1"])
                ib.addWidget(lbl(iss["type"].upper().replace("_"," "), color=tc, size=8, mono=True))
                dl = lbl(iss.get("desc",""), color=C["w1"], size=10, wrap=True)
                ib.addWidget(dl); il.addLayout(ib); self._cl.addWidget(ic)
        else:
            ok = self._card(8); okl = QVBoxLayout(ok)
            okl.setContentsMargins(12,10,12,10)
            okl.addWidget(lbl("✔  No sync issues found!", color=C["green"], size=11))
            self._cl.addWidget(ok)

        self._cl.addStretch()


# ══════════════════════════════════════════════════════════════════════════════
#  RESOURCE MONITOR  — polls CPU / RAM / GPU every 2 s in a background thread
# ══════════════════════════════════════════════════════════════════════════════

class ResourceMonitor(QThread):
    """Background thread that emits CPU%, RAM%, GPU% and current thread count."""
    sig_stats  = pyqtSignal(float, float, float, int)   # cpu, ram, gpu, threads (legacy)
    sig_detail = pyqtSignal(object)  # dict: per_core, proc_cpu, proc_ram_mb, sys_cpu, sys_ram, gpu, threads

    def __init__(self, interval: float = 1.5, parent=None):
        super().__init__(parent)
        self._stop_evt  = threading.Event()
        self._interval  = interval
        self._psutil    = None
        self._gpu_avail: Optional[bool] = None   # None=untested

    def stop(self):
        self._stop_evt.set()

    # ── AMD / Intel Arc GPU utilisation via PowerShell performance counter ────
    def _gpu_ps(self) -> float:
        """Returns max GPU engine utilisation %, or -1.0 if unavailable."""
        try:
            cmd = [
                "powershell", "-NoProfile", "-NonInteractive", "-Command",
                "$c = Get-Counter '\\GPU Engine(*)\\Utilization Percentage'"
                " -ErrorAction SilentlyContinue;"
                " if ($c) {($c.CounterSamples"
                " | Measure-Object -Property CookedValue -Maximum).Maximum}"
                " else {-1}",
            ]
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=5)
            txt = r.stdout.strip()
            if txt:
                v = float(txt)
                if v >= 0:
                    return min(100.0, max(0.0, v))
        except Exception:
            pass
        return -1.0

    def run(self):
        import os as _os_mon
        try:
            import psutil as _ps
            self._psutil = _ps
            self._psutil.cpu_percent()          # prime system-level call
            self._psutil.cpu_percent(percpu=True)  # prime per-core call
        except ImportError:
            pass

        # Process-level tracker (this app's own PID)
        _proc = None
        if self._psutil:
            try:
                _proc = self._psutil.Process(_os_mon.getpid())
                _proc.cpu_percent(interval=None)   # prime
            except Exception:
                pass

        while not self._stop_evt.wait(self._interval):
            cpu = self._psutil.cpu_percent(interval=None) if self._psutil else -1.0
            ram = self._psutil.virtual_memory().percent  if self._psutil else -1.0

            # Per-core percentages (returns list of float, one per logical CPU)
            per_core: list = []
            if self._psutil:
                try:
                    per_core = self._psutil.cpu_percent(percpu=True)
                except Exception:
                    pass

            # Process-specific CPU and RAM
            proc_cpu    = -1.0
            proc_ram_mb = -1.0
            if _proc:
                try:
                    # cpu_percent() here is % of ONE core; divide by logical_cores
                    # to get "% of total system CPU" comparable to Task Manager's
                    # "Process CPU %" column.
                    raw_cpu      = _proc.cpu_percent(interval=None)
                    logical      = self._psutil.cpu_count(logical=True) or 1
                    proc_cpu     = min(100.0, raw_cpu / logical * 100)
                    proc_ram_mb  = _proc.memory_info().rss / (1024 * 1024)
                except Exception:
                    pass

            # Only try GPU once; if first call returns -1 skip future calls
            if self._gpu_avail is None:
                gpu = self._gpu_ps() if sys.platform == "win32" else -1.0
                self._gpu_avail = gpu >= 0
            elif self._gpu_avail:
                gpu = self._gpu_ps()
            else:
                gpu = -1.0

            # Read current thread target from video_processor module
            try:
                from processors import video_processor as _vp
                threads = _vp._target_workers
            except Exception:
                threads = 0

            self.sig_stats.emit(cpu, ram, gpu, threads)
            self.sig_detail.emit({
                "sys_cpu":     cpu,
                "sys_ram":     ram,
                "gpu":         gpu,
                "threads":     threads,
                "per_core":    per_core,
                "proc_cpu":    proc_cpu,
                "proc_ram_mb": proc_ram_mb,
            })


# ══════════════════════════════════════════════════════════════════════════════
#  CORE GRID  — custom-painted per-core CPU usage bars (like Task Manager grid)
# ══════════════════════════════════════════════════════════════════════════════

class CoreGrid(QWidget):
    """
    Paints per-core CPU utilisation as a 2-row grid of vertical mini-bars.
    Each bar is 8 px wide with 1 px gap; two rows make the widget ~30 px tall.
    Colors: green ≤65 %, amber ≤85 %, red >85 %.
    """
    def __init__(self, parent=None):
        super().__init__(parent)
        import os as _os_cg
        self._ncores  = _os_cg.cpu_count() or 4
        self._values  = [0.0] * self._ncores
        cols          = max(8, (self._ncores + 1) // 2)
        self.setFixedSize(cols * 9 + 1, 28)
        self.setStyleSheet("background:transparent;border:none;")

    def set_values(self, values: list):
        self._values = list(values)[: self._ncores]
        while len(self._values) < self._ncores:
            self._values.append(0.0)
        self.update()

    def paintEvent(self, _):
        p = QPainter(self)
        cols    = max(8, (self._ncores + 1) // 2)
        rows    = (self._ncores + cols - 1) // cols
        bar_w   = 8
        gap     = 1
        bar_h   = max(10, (self.height() - gap * (rows - 1)) // rows)
        bg      = QColor(C["bd"])

        for i, v in enumerate(self._values):
            col = i % cols
            row = i // cols
            x   = col * (bar_w + gap)
            y   = row * (bar_h + gap)
            p.fillRect(x, y, bar_w, bar_h, bg)
            fill_h = max(1, int(bar_h * v / 100)) if v > 0 else 0
            if fill_h:
                color = (QColor(C["red"])   if v > 85 else
                         QColor(C["amber"]) if v > 65 else
                         QColor(C["green"]))
                p.fillRect(x, y + bar_h - fill_h, bar_w, fill_h, color)


# ══════════════════════════════════════════════════════════════════════════════
#  RESOURCE PANEL  — horizontal strip: per-core grid | sys+proc meters | threads
# ══════════════════════════════════════════════════════════════════════════════

class ResourcePanel(QWidget):
    """
    54 px strip showing:
      • Per-core CPU grid (Task-Manager-style) — this program's usage at a glance
      • System CPU / RAM / GPU bars with % values
      • Process-specific CPU % and RAM MB (this program only)
      • Active scoring-thread count
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedHeight(54)
        self.setStyleSheet(
            f"background:{C['bg1']};border-bottom:1px solid {C['bd']};"
        )
        self._build()

    def _build(self):
        lay = QHBoxLayout(self)
        lay.setContentsMargins(12, 4, 12, 4)
        lay.setSpacing(0)

        # ── Section 1: per-core CPU grid ─────────────────────────────────────
        core_wrap = QWidget()
        core_wrap.setStyleSheet(
            f"background:transparent;border-right:1px solid {C['bd']};"
        )
        cwl = QVBoxLayout(core_wrap)
        cwl.setContentsMargins(0, 0, 14, 0)
        cwl.setSpacing(2)
        cap = lbl("CORES", color=C["w2"], size=8, mono=True)
        cwl.addWidget(cap)
        self._core_grid = CoreGrid()
        cwl.addWidget(self._core_grid)
        lay.addWidget(core_wrap)

        # ── Section 2: system-level CPU / RAM / GPU bars ──────────────────────
        self._meters: dict = {}
        for key, caption in [("cpu", "CPU"), ("ram", "RAM"), ("gpu", "GPU")]:
            cell = QWidget()
            cell.setStyleSheet(
                f"background:transparent;border-right:1px solid {C['bd']};"
            )
            cl = QVBoxLayout(cell)
            cl.setContentsMargins(14, 0, 14, 0)
            cl.setSpacing(2)

            # top row: label + value
            top = QHBoxLayout(); top.setSpacing(4)
            cap_l = lbl(caption, color=C["w2"], size=8, mono=True)
            cap_l.setFixedWidth(22)
            top.addWidget(cap_l)
            val_l = lbl("—", color=C["w1"], size=8, bold=True, mono=True)
            val_l.setFixedWidth(32)
            top.addWidget(val_l)
            top.addStretch()
            cl.addLayout(top)

            bar = MiniBar(h=4, col=C["w2"])
            bar.setFixedWidth(62)
            cl.addWidget(bar)
            lay.addWidget(cell)
            self._meters[key] = (bar, val_l)

        # ── Section 3: process-specific stats (this program only) ─────────────
        proc_cell = QWidget()
        proc_cell.setStyleSheet(
            f"background:transparent;border-right:1px solid {C['bd']};"
        )
        pl = QVBoxLayout(proc_cell)
        pl.setContentsMargins(14, 0, 14, 0)
        pl.setSpacing(2)
        pl.addWidget(lbl("PROCESS", color=C["w2"], size=8, mono=True))
        proc_vals = QHBoxLayout(); proc_vals.setSpacing(6)
        self._proc_cpu_lbl = lbl("—", color=C["w1"], size=8, bold=True, mono=True)
        self._proc_ram_lbl = lbl("—", color=C["w1"], size=8, mono=True)
        proc_vals.addWidget(lbl("CPU", color=C["w2"], size=8, mono=True))
        proc_vals.addWidget(self._proc_cpu_lbl)
        proc_vals.addWidget(lbl("RAM", color=C["w2"], size=8, mono=True))
        proc_vals.addWidget(self._proc_ram_lbl)
        pl.addLayout(proc_vals)
        lay.addWidget(proc_cell)

        # ── Section 4: thread count + note ───────────────────────────────────
        thread_cell = QWidget()
        thread_cell.setStyleSheet("background:transparent;border:none;")
        tl = QVBoxLayout(thread_cell)
        tl.setContentsMargins(14, 0, 0, 0)
        tl.setSpacing(2)
        tl.addWidget(lbl("THREADS", color=C["w2"], size=8, mono=True))
        thr_row = QHBoxLayout(); thr_row.setSpacing(5)
        self._thread_val  = lbl("—", color=C["w1"], size=9, bold=True, mono=True)
        self._thread_note = lbl("auto-scale", color=C["w2"], size=8, mono=True)
        thr_row.addWidget(self._thread_val)
        thr_row.addWidget(self._thread_note)
        tl.addLayout(thr_row)
        lay.addWidget(thread_cell)
        lay.addStretch()

    # ── called by MainWindow._on_resource_stats (legacy signal) ──────────────
    def update(self, cpu: float, ram: float, gpu: float, threads: int):  # type: ignore[override]
        for key, val in [("cpu", cpu), ("ram", ram), ("gpu", gpu)]:
            bar, val_l = self._meters[key]
            if val < 0:
                bar.set(0, C["w2"])
                val_l.setText("N/A")
                val_l.setStyleSheet(
                    f"color:{C['w2']};font-size:8px;"
                    f"font-family:'Consolas',monospace;"
                )
            else:
                col = C["red"] if val > 85 else C["amber"] if val > 65 else C["green"]
                bar.set(int(val), col)
                val_l.setText(f"{val:.0f}%")
                val_l.setStyleSheet(
                    f"color:{col};font-size:8px;font-weight:700;"
                    f"font-family:'Consolas',monospace;"
                )
        self._thread_val.setText(str(threads) if threads else "—")

    # ── called by MainWindow._on_resource_detail (new detail signal) ─────────
    def update_detail(self, detail: dict):
        per_core = detail.get("per_core", [])
        if per_core:
            self._core_grid.set_values(per_core)

        proc_cpu = detail.get("proc_cpu", -1.0)
        proc_ram = detail.get("proc_ram_mb", -1.0)
        if proc_cpu >= 0:
            col = C["red"] if proc_cpu > 85 else C["amber"] if proc_cpu > 65 else C["green"]
            self._proc_cpu_lbl.setText(f"{proc_cpu:.1f}%")
            self._proc_cpu_lbl.setStyleSheet(
                f"color:{col};font-size:8px;font-weight:700;"
                f"font-family:'Consolas',monospace;"
            )
        if proc_ram >= 0:
            if proc_ram >= 1024:
                self._proc_ram_lbl.setText(f"{proc_ram/1024:.1f}GB")
            else:
                self._proc_ram_lbl.setText(f"{proc_ram:.0f}MB")

        # Also refresh the main meters from the detail dict
        cpu     = detail.get("sys_cpu", -1.0)
        ram     = detail.get("sys_ram", -1.0)
        gpu     = detail.get("gpu",     -1.0)
        threads = detail.get("threads", 0)
        self.update(cpu, ram, gpu, threads)


# ══════════════════════════════════════════════════════════════════════════════
#  SHUTDOWN COUNTDOWN DIALOG
# ══════════════════════════════════════════════════════════════════════════════

class ShutdownDialog(QDialog):
    """
    Modal countdown dialog shown after all jobs finish when 'Shut down when done'
    is ticked.  The user can:
      • Wait — system shuts down when the timer hits 0
      • Shut Down Now — immediate shutdown without waiting
      • Cancel — abort the shutdown entirely
    """
    def __init__(self, seconds: int = 180, parent=None):
        super().__init__(parent)
        self._total   = seconds
        self._remaining = seconds
        self._cancelled = False
        self._immediate = False

        self.setWindowTitle("Shutting Down")
        self.setFixedSize(420, 260)
        self.setWindowFlags(
            Qt.WindowType.Window |
            Qt.WindowType.WindowStaysOnTopHint |
            Qt.WindowType.FramelessWindowHint
        )
        self.setStyleSheet(
            f"QDialog{{background:{C['bg1']};border:2px solid {C['red']}44;"
            f"border-radius:12px;}}"
        )
        self._build()

        self._timer = QTimer(self)
        self._timer.timeout.connect(self._tick)
        self._timer.start(1000)
        self._tick()   # paint immediately without waiting first second

    def _build(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(32, 28, 32, 24)
        root.setSpacing(0)

        # ── icon + title ──
        hdr = QHBoxLayout(); hdr.setSpacing(14)
        icon_lbl = QLabel("⏻")
        icon_lbl.setStyleSheet(
            f"color:{C['red']};font-size:32px;background:transparent;border:none;"
        )
        hdr.addWidget(icon_lbl)
        title = QLabel("System Shutdown")
        title.setStyleSheet(
            f"color:{C['w0']};font-size:17px;font-weight:700;background:transparent;border:none;"
        )
        hdr.addWidget(title)
        hdr.addStretch()
        root.addLayout(hdr)
        root.addSpacing(14)

        # ── subtitle ──
        sub = QLabel("All videos finished processing. The system will shut down.")
        sub.setWordWrap(True)
        sub.setStyleSheet(
            f"color:{C['w1']};font-size:11px;background:transparent;border:none;"
        )
        root.addWidget(sub)
        root.addSpacing(22)

        # ── big countdown ring / number ──
        self._count_lbl = QLabel("180")
        self._count_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._count_lbl.setStyleSheet(
            f"color:{C['red']};font-size:52px;font-weight:800;"
            f"font-family:'Segoe UI',Arial;background:transparent;border:none;"
        )
        root.addWidget(self._count_lbl)

        # ── progress bar (drains as time counts down) ──
        self._bar = MiniBar(h=5, col=C["red"])
        self._bar.set(100, C["red"])
        root.addWidget(self._bar)
        root.addSpacing(6)

        self._msg_lbl = QLabel("seconds until shutdown")
        self._msg_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._msg_lbl.setStyleSheet(
            f"color:{C['w2']};font-size:10px;font-family:'Consolas',monospace;"
            f"background:transparent;border:none;"
        )
        root.addWidget(self._msg_lbl)
        root.addSpacing(22)

        # ── buttons ──
        btn_row = QHBoxLayout(); btn_row.setSpacing(10)

        cancel_btn = GhostBtn("✕  Cancel")
        cancel_btn.setFixedHeight(34)
        cancel_btn.clicked.connect(self._on_cancel)
        btn_row.addWidget(cancel_btn)

        btn_row.addStretch()

        now_btn = QPushButton("⏻  Shut Down Now")
        now_btn.setFixedHeight(34)
        now_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        now_btn.setStyleSheet(
            f"QPushButton{{background:{C['red']};color:#fff;"
            f"border:none;border-radius:6px;font-size:12px;"
            f"font-weight:700;padding:0 18px;}}"
            f"QPushButton:hover{{background:#e86060;}}"
        )
        now_btn.clicked.connect(self._on_now)
        btn_row.addWidget(now_btn)

        root.addLayout(btn_row)

    def _tick(self):
        pct = int(self._remaining / self._total * 100)
        self._count_lbl.setText(str(self._remaining))
        col = C["red"] if self._remaining > 30 else C["amber"] if self._remaining > 10 else C["w0"]
        self._count_lbl.setStyleSheet(
            self._count_lbl.styleSheet().replace(
                self._count_lbl.styleSheet().split("color:")[1].split(";")[0],
                col
            )
        )
        self._bar.set(pct, col)
        if self._remaining <= 0:
            self._timer.stop()
            self.accept()   # time's up → caller executes shutdown
            return
        self._remaining -= 1

    def _on_cancel(self):
        self._cancelled = True
        self._timer.stop()
        self.reject()

    def _on_now(self):
        self._immediate = True
        self._timer.stop()
        self.accept()

    @property
    def was_cancelled(self):  return self._cancelled
    @property
    def was_immediate(self): return self._immediate


# ══════════════════════════════════════════════════════════════════════════════
#  MAIN WINDOW
# ══════════════════════════════════════════════════════════════════════════════

class MainWindow(QMainWindow):
    # Emitted from the semaphore-waiter thread → received on the main thread
    _job_ready = pyqtSignal(dict)

    def __init__(self, device, sys_info: dict):
        super().__init__()
        self.device      = device
        self.sys_info    = sys_info
        self.concurrency = sys_info["concurrency"]
        self._sem        = threading.Semaphore(self.concurrency)
        self._workers:   Dict[str, Worker]        = {}
        self._popups:    Dict[str, ProgressPopup] = {}
        self._logs:      Dict[str, List[str]]     = {}
        self._times:     Dict[str, float]         = {}
        self._active_id: Optional[str]            = None
        # Track which video IDs already have a launch thread waiting for the semaphore.
        # Prevents _on_done() from re-launching videos that are just waiting their turn.
        self._launching: set = set()
        # Connect the cross-thread signal to the main-thread slot
        self._job_ready.connect(self._start_job)

        # ── Resource monitor ─────────────────────────────────────────────────
        self._resource_ticks = 0         # throttle auto-scale adjustments
        self._monitor = ResourceMonitor(interval=1.5, parent=self)
        self._monitor.sig_stats.connect(self._on_resource_stats)
        self._monitor.sig_detail.connect(self._on_resource_detail)
        self._monitor.start()

        self.setWindowTitle("SubSync Analyzer")
        self.setMinimumSize(1280, 780)
        self.resize(1280, 780)
        self.setStyleSheet(GLOBAL_SS)
        self._build()

    # ─────────────────────────── UI BUILD ───────────────────────────────────

    def _build(self):
        cw = QWidget(); cw.setStyleSheet(f"background:{C['bg0']};")
        self.setCentralWidget(cw)
        root = QVBoxLayout(cw); root.setContentsMargins(0,0,0,0); root.setSpacing(0)

        # ── title bar ──
        tb = QWidget(); tb.setFixedHeight(48)
        tb.setStyleSheet(f"background:{C['bg1']};border-bottom:1px solid {C['bd']};")
        tbl = QHBoxLayout(tb); tbl.setContentsMargins(14,0,14,0); tbl.setSpacing(12)

        logo = QLabel("SS"); logo.setFixedSize(26,26)
        logo.setAlignment(Qt.AlignmentFlag.AlignCenter)
        logo.setStyleSheet(
            f"background:{C['w0']};color:#000;border-radius:5px;"
            f"font-size:10px;font-weight:900;")
        tbl.addWidget(logo)
        tbl.addWidget(lbl("SubSync Analyzer", size=14, bold=True))
        tbl.addWidget(lbl("v1.0", color=C["w2"], size=10, mono=True))
        tbl.addStretch()

        # system info chip
        gpu_short = self.sys_info["gpu"][:36]
        gpu_col   = C["green"] if self.sys_info["has_gpu"] else C["amber"]
        chip = QLabel(f"⬤  {gpu_short}")
        chip.setStyleSheet(
            f"color:{gpu_col};font-size:10px;background:{C['bg2']};"
            f"border:1px solid {C['bd']};border-radius:14px;"
            f"padding:4px 12px;font-family:'Consolas',monospace;")
        tbl.addWidget(chip)

        # auto concurrency badge (instance var — updated live by ResourceMonitor)
        self._con_badge = QLabel(f"⚡ 0/{self.concurrency} jobs  auto")
        self._con_badge.setStyleSheet(
            f"color:{C['w1']};font-size:10px;background:{C['bg2']};"
            f"border:1px solid {C['bd']};border-radius:14px;"
            f"padding:4px 12px;font-family:'Consolas',monospace;")
        tbl.addWidget(self._con_badge)

        self._run_btn = AccBtn("▶  Analyze")
        self._run_btn.setFixedHeight(32); self._run_btn.setDisabled(True)
        self._run_btn.clicked.connect(self._run)
        tbl.addWidget(self._run_btn)

        self._clear_btn = GhostBtn("✕ Clear", danger=True)
        self._clear_btn.setFixedHeight(32)
        self._clear_btn.clicked.connect(self._clear)
        tbl.addWidget(self._clear_btn)

        # ── precision mode toggle ──
        from PyQt6.QtWidgets import QCheckBox
        self._precision_cb = QCheckBox("⚙ Precision")
        self._precision_cb.setChecked(False)
        self._precision_cb.setToolTip(
            f"Precision mode — stricter thresholds for masterpiece-quality content.\n"
            f"Tightens sync tolerance and raises the pass bar."
        )
        self._precision_cb.setStyleSheet(
            f"QCheckBox{{color:{C['w1']};font-size:11px;spacing:6px;}}"
            f"QCheckBox::indicator{{width:14px;height:14px;"
            f"border:1px solid {C['bd2']};border-radius:3px;background:{C['bg2']};}}"
            f"QCheckBox::indicator:checked{{background:{C['purple']};"
            f"border-color:{C['purple']};}}"
        )
        self._precision_cb.stateChanged.connect(self._on_precision_toggle)
        tbl.addWidget(self._precision_cb)

        # ── shutdown when done checkbox ──
        from PyQt6.QtWidgets import QCheckBox as _QCB
        self._shutdown_cb = _QCB("Shut down when done")
        self._shutdown_cb.setChecked(False)
        self._shutdown_cb.setToolTip(
            "Shut down the system after all videos finish.\n"
            "A countdown dialog will appear — you can cancel or shut down immediately."
        )
        self._shutdown_cb.setStyleSheet(
            f"QCheckBox{{color:{C['w1']};font-size:11px;spacing:6px;}}"
            f"QCheckBox::indicator{{width:14px;height:14px;"
            f"border:1px solid {C['bd2']};border-radius:3px;background:{C['bg2']};}}"
            f"QCheckBox::indicator:checked{{background:{C['red']};"
            f"border-color:{C['red']};}}"
        )
        tbl.addWidget(self._shutdown_cb)

        root.addWidget(tb)

        # ── resource monitor strip ──
        self._res_panel = ResourcePanel()
        root.addWidget(self._res_panel)

        # ── body — resizable splitter ──
        self._splitter = QSplitter(Qt.Orientation.Horizontal)
        # Hide drag handles — proportions are locked
        self._splitter.setStyleSheet(f"""
            QSplitter::handle {{
                background: {C['bd2']}; width: 1px;
            }}
            QSplitter::handle:hover {{
                background: {C['bd2']};
            }}
        """)
        self._queue   = QueuePanel()
        self._center  = CenterPanel()
        self._results = ResultsPanel()
        self._queue.video_selected.connect(self._on_select)
        self._queue.files_added.connect(self._on_files_added)
        self._queue.item_deleted.connect(self._on_item_deleted)

        # Fixed proportions: Queue 26% | Center 50% | Results 24%
        # Panels cannot be collapsed; handles are non-interactive (1px hairline)
        self._queue.setMinimumWidth(80)
        self._results.setMinimumWidth(80)
        self._center.setMinimumWidth(120)
        self._splitter.setHandleWidth(1)

        self._splitter.addWidget(self._queue)
        self._splitter.addWidget(self._center)
        self._splitter.addWidget(self._results)
        self._splitter.setChildrenCollapsible(False)

        # Proportions locked — update on every resize via resizeEvent
        self._splitter_ratios = [0.26, 0.50, 0.24]
        self._apply_splitter_ratios()
        root.addWidget(self._splitter, stretch=1)

        # ── status bar ──
        sb = QWidget(); sb.setFixedHeight(28)
        sb.setStyleSheet(f"background:{C['bg1']};border-top:1px solid {C['bd']};")
        sbl = QHBoxLayout(sb); sbl.setContentsMargins(16,0,16,0); sbl.setSpacing(20)
        self._status_lbl = lbl("Ready", color=C["w2"], size=10, mono=True)
        sbl.addWidget(self._status_lbl)
        self._count_lbl  = lbl("0 files queued", color=C["w2"], size=10, mono=True)
        sbl.addWidget(self._count_lbl)
        sbl.addStretch()
        self._eta_lbl = lbl("", color=C["w2"], size=10, mono=True)
        sbl.addWidget(self._eta_lbl)
        root.addWidget(sb)

    # ─────────────────────────── LAYOUT ─────────────────────────────────────

    def _apply_splitter_ratios(self):
        """Distribute splitter sizes according to _splitter_ratios fractions."""
        total = self._splitter.width()
        if total < 10:
            total = 1280   # use default width before first paint
        handle_w = self._splitter.handleWidth() * 2   # 2 handles
        available = total - handle_w
        sizes = [max(80, int(r * available)) for r in self._splitter_ratios]
        # Correct rounding drift so sizes sum exactly to available
        sizes[-1] = available - sum(sizes[:-1])
        sizes[-1] = max(80, sizes[-1])
        self._splitter.setSizes(sizes)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if hasattr(self, '_splitter') and hasattr(self, '_splitter_ratios'):
            self._apply_splitter_ratios()

    # ─────────────────────────── HELPERS ─────────────────────────────────────

    def _update_count(self):
        n = len(self._queue.all())
        self._count_lbl.setText(f"{n} file{'s' if n!=1 else ''} queued")

    # ─────────────────────────── SLOTS ──────────────────────────────────────

    def closeEvent(self, event):
        """Stop all background threads and sub-windows cleanly on main window close."""
        # Stop the resource monitor
        self._monitor.stop()

        # Signal every running worker to stop, then wait for each thread to exit
        # before the QThread objects go out of scope.
        for worker in list(self._workers.values()):
            try:
                worker.stop()
            except Exception:
                pass

        # Close every popup window immediately (they will wait for their own workers)
        for popup in list(self._popups.values()):
            try:
                popup._done = True   # prevent closeEvent from re-waiting
                popup.close()
            except Exception:
                pass
        self._popups.clear()

        # Wait for each worker's thread to fully exit before we drop the reference.
        for worker in list(self._workers.values()):
            try:
                worker.wait(3000)
            except Exception:
                pass
        self._workers.clear()

        self._monitor.wait(1500)

        event.accept()
        # Force the whole application to quit so no orphan threads remain
        QApplication.instance().quit()

    def _on_files_added(self, _):
        self._update_count()
        # If analysis is already running, immediately start any newly queued files
        # rather than waiting for the user to click Analyze again.
        if self._workers:
            newly_queued = self._queue.queued()
            for vid in newly_queued:
                if vid["id"] not in self._launching:
                    self._launching.add(vid["id"])
                    threading.Thread(target=self._launch, args=(vid,), daemon=True).start()
        else:
            self._run_btn.setEnabled(True)

    def _on_item_deleted(self, vid_id: str):
        """Called when a queue item is deleted via Del/Backspace."""
        self._logs.pop(vid_id, None)
        if hasattr(self, '_scan_starts'):
            self._scan_starts.pop(vid_id, None)
        self._update_count()
        # If queue is now empty, reset the center panel
        if not self._queue.all():
            self._run_btn.setEnabled(False)
            self._center._log.clear()
            self._center.set_progress(0)
            self._center.set_log_status("Idle")
            self._results.show_empty()
            for key in self._center._meta:
                self._center._meta[key].setText("—")
            self._center._name_lbl.setText("Select a video from the queue")
            self._center._path_lbl.setText("Drop files or use the + Add button")
        elif not any(v["status"] == "queued" for v in self._queue.all()):
            self._run_btn.setEnabled(False)

    def _on_select(self, vid_id: str):
        self._active_id = vid_id
        vid = self._queue.get(vid_id)
        if not vid: return
        self._center.load_video(vid, self._logs.get(vid_id))
        if vid.get("result"):
            self._results.show_result(vid["result"])
        else:
            self._results.show_empty()

    def _run(self):
        q = self._queue.queued()
        if not q: return
        self._run_btn.setEnabled(False)
        self._status_lbl.setText("Processing…")
        for vid in q:
            self._launching.add(vid["id"])
            threading.Thread(target=self._launch, args=(vid,), daemon=True).start()

    def _launch(self, vid: dict):
        # Runs in a plain threading.Thread — only safe to block here.
        # Once the semaphore slot is free, signal the MAIN THREAD to do
        # all GUI work (ProgressPopup, Worker, etc.).
        self._sem.acquire()
        self._job_ready.emit(vid)   # queued connection → runs on main thread

    def _start_job(self, vid: dict):
        vid_id = vid["id"]
        self._launching.discard(vid_id)   # no longer just waiting — now active
        self._times[vid_id] = time.time()
        self._logs[vid_id]  = []
        vid["status"] = "running"
        self._queue.update_item(vid_id, "running")

        # open popup
        popup = ProgressPopup(vid)
        self._popups[vid_id] = popup
        popup.show()

        worker = Worker(vid["path"], self.device)
        self._workers[vid_id] = worker
        # Update video_processor so it knows how many jobs are active —
        # it uses this to divide the thread pool evenly across jobs.
        try:
            from processors import video_processor as _vp
            _vp._active_jobs = len(self._workers)
        except Exception:
            pass
        popup.set_worker(worker)   # link so pause/stop buttons work

        # log
        worker.sig_log.connect(lambda m, i=vid_id: self._on_log(i, m))
        # stage
        worker.sig_stage.connect(lambda idx, i=vid_id: self._on_stage(i, idx))
        # overall progress
        worker.sig_progress.connect(lambda pct, i=vid_id: self._on_progress(i, pct))
        # tqdm sub-progress
        worker.sig_sub_prog.connect(lambda n, tot, desc, i=vid_id: self._on_sub_prog(i, n, tot, desc))
        # counts
        worker.sig_speech.connect(lambda n, i=vid_id: self._on_speech(i, n))
        worker.sig_sub_count.connect(lambda n, i=vid_id: self._on_sub_c(i, n))
        # sync events
        worker.sig_sync_evt.connect(lambda ts,st,desc,col, i=vid_id:
                                    self._on_sync_evt(i, ts, st, desc, col))
        worker.sig_issues.connect(lambda n, i=vid_id: self._on_issues(i, n))
        # done / error / stopped
        worker.sig_done.connect(lambda res, i=vid_id: self._on_done(i, res))
        worker.sig_error.connect(lambda err, i=vid_id: self._on_error(i, err))
        worker.sig_stopped.connect(lambda i=vid_id: self._on_stopped(i))

        # ── IMPORTANT: clean up the worker ONLY after its thread fully exits. ──
        # Connecting to worker.finished (not sig_done/sig_error) guarantees that
        # the QThread object is not destroyed while run() is still executing its
        # finally-block — which is the root cause of the
        # "QThread: Destroyed while thread '' is still running" crash.
        worker.finished.connect(lambda i=vid_id: self._cleanup_worker(i))

        worker.start()

    # ─────────────────────────── WORKER CALLBACKS ───────────────────────────

    def _on_log(self, vid_id: str, msg: str):
        self._logs.setdefault(vid_id, []).append(msg)
        p = self._popups.get(vid_id)
        if p: p.append_log(msg)
        if vid_id == self._active_id:
            self._center.append_log(msg)

    def _on_stage(self, vid_id: str, idx: int):
        p = self._popups.get(vid_id)
        if p: p.set_stage(idx)
        if idx < len(STAGES):
            self._status_lbl.setText(STAGES[idx][2])

    def _on_progress(self, vid_id: str, pct: int):
        self._queue.update_item(vid_id, "running", pct)
        p = self._popups.get(vid_id)
        if p: p.set_progress(pct)
        if vid_id == self._active_id:
            self._center.set_progress(pct)
            elapsed = time.time() - self._times.get(vid_id, time.time())
            if pct > 2:
                rem = max(0, elapsed * (100 - pct) / pct)
                eta = (f"{int(rem//60)}m {int(rem%60)}s remaining" if rem >= 60 else f"{int(rem)}s remaining")
                self._eta_lbl.setText(f"ETA: {eta}")

    def _on_sub_prog(self, vid_id: str, n: int, total: int, desc: str):
        p = self._popups.get(vid_id)
        if p: p.set_sub_progress(n, total, desc)
        # Drive queue item bar and center panel progress during frame scan
        if total > 0 and desc and "frame" in desc.lower():
            frame_pct = int(4 + (n / total) * 92)
            self._queue.update_item(vid_id, "running", frame_pct)
            if vid_id == self._active_id:
                self._center.set_progress(frame_pct)
                # Use real frame rate if we have a start time for this job
                job_start = self._times.get(vid_id)
                # Pass-through: the popup already computes ETA accurately;
                # mirror the same rate-based logic here for the status bar
                if job_start is not None:
                    # Estimate scan start as job_start + ~12s (audio/VAD)
                    # but only once n > 10 so rate is meaningful
                    if n > 10:
                        # Use elapsed since frame scan started; we approximate
                        # scan start as when we first got a frame update (n≈1)
                        # by tracking it on first call per vid
                        if not hasattr(self, '_scan_starts'):
                            self._scan_starts = {}
                        if vid_id not in self._scan_starts:
                            self._scan_starts[vid_id] = time.time()
                        scan_elapsed = time.time() - self._scan_starts[vid_id]
                        if scan_elapsed > 0:
                            rate = n / scan_elapsed
                            rem  = max(0, (total - n) / rate)
                            eta  = (f"{int(rem//60)}m {int(rem%60)}s remaining"
                                    if rem >= 60 else f"{int(rem)}s remaining")
                            self._eta_lbl.setText(f"ETA: {eta}")

    def _on_speech(self, vid_id: str, n: int):
        p = self._popups.get(vid_id)
        if p: p.set_speech(n)

    def _on_sub_c(self, vid_id: str, n: int):
        p = self._popups.get(vid_id)
        if p: p.set_sub(n)

    def _on_sync_evt(self, vid_id: str, ts: float, status: str, desc: str, col: str):
        p = self._popups.get(vid_id)
        if p: p.add_sync_event(ts, status, desc, col)

    def _on_issues(self, vid_id: str, n: int):
        p = self._popups.get(vid_id)
        if p: p.set_issues(n)

    def _cleanup_worker(self, vid_id: str):
        """Called when a Worker's thread has fully exited (finished signal).
        It is only safe to drop the last Python reference to a QThread *after*
        this point — doing it earlier causes 'QThread: Destroyed while thread
        is still running'."""
        self._workers.pop(vid_id, None)
        if hasattr(self, '_scan_starts'):
            self._scan_starts.pop(vid_id, None)
        try:
            from processors import video_processor as _vp
            _vp._active_jobs = max(1, len(self._workers))
        except Exception:
            pass

    def _on_done(self, vid_id: str, result: dict):
        self._sem.release()
        vid = self._queue.get(vid_id)
        if vid:
            vid["status"] = "done"
            vid["score"]  = result["score"]
            vid["result"] = result
            self._queue.update_item(vid_id, "done")

        p = self._popups.pop(vid_id, None)
        if p:
            p.set_done(result)
            # Auto-close the popup — it was only needed while processing.
            # The result is visible in the main window's Results panel.
            QTimer.singleShot(1500, p.close)

        if vid_id == self._active_id:
            self._center.load_video(vid, self._logs.get(vid_id))
            self._center.set_progress(100)
            self._results.show_result(result)

        # Auto-launch any videos that were queued AFTER _run() snapshotted the queue
        # (videos already waiting in _launch() are tracked in self._launching — skip those)
        newly_queued = self._queue.queued()
        if newly_queued:
            for new_vid in newly_queued:
                if new_vid["id"] not in self._launching:
                    self._launching.add(new_vid["id"])
                    threading.Thread(target=self._launch, args=(new_vid,), daemon=True).start()

        remaining = [v for v in self._queue.all() if v["status"] in ("queued", "running")]
        if not remaining:
            self._status_lbl.setText("All done ✔")
            self._eta_lbl.setText("")
            self._run_btn.setEnabled(True)
            # ── shutdown countdown if checkbox is ticked ──────────────────
            if self._shutdown_cb.isChecked():
                QTimer.singleShot(600, self._start_shutdown_countdown)
        # NOTE: worker is removed in _cleanup_worker (connected to worker.finished)
        # to avoid destroying the QThread while run() is still in its finally block.

    def _on_stopped(self, vid_id: str):
        """Worker was stopped by user mid-run."""
        self._sem.release()
        vid = self._queue.get(vid_id)
        if vid:
            vid["status"] = "error"
            self._queue.update_item(vid_id, "error")

        p = self._popups.pop(vid_id, None)
        if p:
            p.set_stopped()
            QTimer.singleShot(2000, p.close)

        if vid_id == self._active_id:
            self._center.append_log("⏹ Analysis stopped by user.")
            self._center.set_log_status("Stopped")

        self._status_lbl.setText("Stopped")
        remaining = [v for v in self._queue.all() if v["status"] in ("queued","running")]
        if not remaining:
            self._run_btn.setEnabled(True)
        # NOTE: worker is removed in _cleanup_worker (connected to worker.finished)

    def _on_error(self, vid_id: str, err: str):
        self._sem.release()
        vid = self._queue.get(vid_id)
        if vid:
            vid["status"] = "error"
            self._queue.update_item(vid_id, "error")

        p = self._popups.pop(vid_id, None)
        if p:
            p.set_error(err)
            QTimer.singleShot(3000, p.close)

        if vid_id == self._active_id:
            self._center.append_log(f"✗ ERROR: {err}")
            self._center.set_log_status("Error ✗")

        self._status_lbl.setText("Error — check popup log")
        remaining = [v for v in self._queue.all() if v["status"] in ("queued","running")]
        if not remaining:
            self._run_btn.setEnabled(True)
        # NOTE: worker is removed in _cleanup_worker (connected to worker.finished)

    def _on_resource_detail(self, detail: dict):
        """Forward rich stats to the resource panel (per-core grid + process stats)."""
        self._res_panel.update_detail(detail)

    def _on_resource_stats(self, cpu: float, ram: float, gpu: float, threads: int):
        """Slot called every 1.5 s by ResourceMonitor. Updates display + auto-scales threads."""
        # ── Update resource panel display ─────────────────────────────────────
        self._res_panel.update(cpu, ram, gpu, threads)

        # ── Auto-scale scoring threads ────────────────────────────────────────
        # Fire every tick (was every 3rd tick = 4.5 s delay; now every 1.5 s).
        # Only scale when a job is actively running.
        if not self._workers:
            return

        try:
            from processors import video_processor as _vp
            import os as _os
        except Exception:
            return

        current = _vp._target_workers
        max_w   = _os.cpu_count() or 4

        if cpu < 0:
            return

        if cpu < config.CPU_SCALE_UP_AT and current < max_w:
            # Scale up by 3 threads at a time (was +2) — larger steps close
            # the utilisation gap faster when CPU has headroom.
            _vp._target_workers = min(current + 3, max_w)
        elif cpu > config.CPU_SCALE_DOWN_AT and current > 2:
            _vp._target_workers = max(current - 1, 2)

        active      = len(self._workers)
        new_threads = _vp._target_workers
        per_job     = max(1, (_os.cpu_count() or 4) // max(1, active))
        direction   = "↑" if new_threads > current else "↓" if new_threads < current else ""
        dir_str     = f" {direction}" if direction else ""
        self._con_badge.setText(
            f"⚡ {active}/{self.concurrency} jobs · {per_job}t/job{dir_str}  ({cpu:.0f}%)"
        )

    # ─────────────────────────── PRECISION MODE ─────────────────────────────

    def _on_precision_toggle(self, state):
        enabled = (state == 2)
        if enabled:
            if not hasattr(self, '_std_in_sync'):
                self._std_in_sync   = config.IN_SYNC_SCORE
                self._std_marginal  = config.MARGINAL_SCORE
                self._std_tolerance = config.SYNC_TOLERANCE
                self._std_conc_full = config.CONCENTRATION_FULL
                self._std_iqr_full  = config.IQR_FULL
            config.IN_SYNC_SCORE      = getattr(config, 'PRECISION_IN_SYNC_SCORE',      82.0)
            config.MARGINAL_SCORE     = getattr(config, 'PRECISION_MARGINAL_SCORE',     70.0)
            config.SYNC_TOLERANCE     = getattr(config, 'PRECISION_SYNC_TOLERANCE',     0.35)
            config.CONCENTRATION_FULL = getattr(config, 'PRECISION_CONCENTRATION_FULL', 0.62)
            config.IQR_FULL           = getattr(config, 'PRECISION_IQR_FULL',           0.62)
            config.PRECISION_MODE     = True
            self._status_lbl.setText("Precision mode ON")
            self._status_lbl.setStyleSheet(
                f"color:{C['purple']};font-size:10px;"
                f"font-family:'Consolas',monospace;font-weight:700;"
            )
        else:
            config.IN_SYNC_SCORE      = getattr(self, '_std_in_sync',   64.0)
            config.MARGINAL_SCORE     = getattr(self, '_std_marginal',  50.0)
            config.SYNC_TOLERANCE     = getattr(self, '_std_tolerance',  0.5)
            config.CONCENTRATION_FULL = getattr(self, '_std_conc_full',  0.617)
            config.IQR_FULL           = getattr(self, '_std_iqr_full',   0.65)
            config.PRECISION_MODE     = False
            self._status_lbl.setText("Precision mode OFF")
            self._status_lbl.setStyleSheet(
                f"color:{C['w2']};font-size:10px;font-family:'Consolas',monospace;"
            )

    # ─────────────────────────── SHUTDOWN ───────────────────────────────────

    def _start_shutdown_countdown(self):
        """Show the shutdown countdown dialog. Blocks until user decides or timer expires."""
        dlg = ShutdownDialog(seconds=180, parent=self)
        result = dlg.exec()   # blocks — modal dialog

        if dlg.was_cancelled:
            self._shutdown_cb.setChecked(False)
            self._status_lbl.setText("Shutdown cancelled")
            self._status_lbl.setStyleSheet(
                f"color:{C['w2']};font-size:10px;font-family:'Consolas',monospace;"
            )
            return

        # Either timer expired (result == Accepted) or user clicked Shut Down Now
        self._status_lbl.setText("Shutting down…")
        self._do_shutdown()

    def _do_shutdown(self):
        import subprocess as _sp
        try:
            if sys.platform == "win32":
                _sp.run(["shutdown", "/s", "/t", "0"], check=False)
            elif sys.platform == "darwin":
                _sp.run(["osascript", "-e",
                          'tell application "System Events" to shut down'], check=False)
            else:
                _sp.run(["shutdown", "-h", "now"], check=False)
        except Exception as ex:
            self._status_lbl.setText(f"Shutdown failed: {ex}")

    def _clear(self):
        if self._workers:
            QMessageBox.warning(self, "In Progress",
                                "Cannot clear queue while analysis is running.")
            return
        self._queue.clear()
        # Reset center panel to blank state
        self._center._name_lbl.setText("Select a video from the queue")
        self._center._path_lbl.setText("Drop files or use the + Add button")
        for key in self._center._meta:
            self._center._meta[key].setText("—")
            self._center._meta[key].setStyleSheet(
                f"color:{C['w1']};font-size:11px;"
                f"font-family:'Consolas',monospace;border:none;")
        self._center._log.clear()
        self._center.set_progress(0)
        self._center.set_log_status("Idle")
        self._results.show_empty()
        self._logs.clear()
        if hasattr(self, '_scan_starts'):
            self._scan_starts.clear()
        self._launching.clear()
        self._active_id = None
        self._run_btn.setEnabled(False)
        self._status_lbl.setText("Ready")
        self._eta_lbl.setText("")
        self._update_count()


# ══════════════════════════════════════════════════════════════════════════════
#  ENTRY POINT
# ══════════════════════════════════════════════════════════════════════════════

def main():
    app = QApplication(sys.argv)
    app.setApplicationName("SubSync Analyzer")
    app.setStyle("Fusion")

    pal = QPalette()
    for role, hx in [
        (QPalette.ColorRole.Window,          C["bg0"]),
        (QPalette.ColorRole.WindowText,      C["w0"]),
        (QPalette.ColorRole.Base,            C["bg1"]),
        (QPalette.ColorRole.AlternateBase,   C["bg2"]),
        (QPalette.ColorRole.Button,          C["bg2"]),
        (QPalette.ColorRole.ButtonText,      C["w0"]),
        (QPalette.ColorRole.Highlight,       C["blue"]),
        (QPalette.ColorRole.HighlightedText, C["w0"]),
        (QPalette.ColorRole.Text,            C["w0"]),
        (QPalette.ColorRole.ToolTipBase,     C["bg2"]),
        (QPalette.ColorRole.ToolTipText,     C["w0"]),
    ]:
        pal.setColor(role, QColor(hx))
    app.setPalette(pal)
    app.setStyleSheet(GLOBAL_SS)

    # ── auto-detect system (no dialogs) ──
    sys_info = auto_detect_system()

    # ── set OPENCV_THREADS to the full CPU count ──────────────────────────────
    # cv2.setNumThreads() configures a PROCESS-WIDE pool — NOT per-job.
    # With 5 concurrent jobs, dividing by concurrency (e.g. 16//5 = 3) meant
    # all 5 jobs shared only 3 OpenCV threads total, leaving 13 cores idle and
    # capping CPU at ~65%. Correct fix: give the process-wide pool all cores
    # so every job's morphology/Canny/connected-components calls can run freely.
    import os as _os_main
    config.OPENCV_THREADS = _os_main.cpu_count() or 0

    # ── init GPU/OpenCV, suppress any startup console noise ──
    tid = threading.get_ident()
    _LOG_CBS[tid] = lambda m: None   # swallow startup prints
    try:
        device = setup_environment(num_threads=config.OPENCV_THREADS)
    finally:
        _LOG_CBS.pop(tid, None)

    win = MainWindow(device, sys_info)
    win.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
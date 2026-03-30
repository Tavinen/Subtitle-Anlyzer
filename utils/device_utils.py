"""
utils/device_utils.py — AMD GPU detection and device selection.

Priority order:
  1. AMD GPU via ROCm (Linux) — torch with ROCm build
  2. AMD GPU via DirectML (Windows) — torch-directml
  3. CPU fallback

ROCm install:  pip install torch --index-url https://download.pytorch.org/whl/rocm5.7
DirectML:      pip install torch torch-directml
"""

import sys
import torch
from rich.console import Console

console = Console()


def get_torch_device() -> torch.device:
    """
    Detects the best available device for PyTorch operations.
    Prioritizes AMD RX 9070 XT (GPU 1) over integrated GPU (GPU 0).
    """
    # ROCm: AMD GPU on Linux
    if torch.cuda.is_available():
        device_name = torch.cuda.get_device_name(0)
        console.print(f"[green]✓ GPU detected (ROCm/CUDA): {device_name}[/green]")
        return torch.device("cuda")

    # DirectML: AMD GPU on Windows
    try:
        import torch_directml
        device_count = torch_directml.device_count()

        # Score every DirectML device and pick the discrete GPU.
        # Discrete AMD GPUs always have "RX" in the name.
        # Integrated GPUs say "Radeon(TM) Graphics" — no "RX".
        best_index, best_score = 0, -1
        for i in range(device_count):
            name = torch_directml.device_name(i)
            console.print(f"[dim]  GPU {i}: {name}[/dim]")
            if any(k in name for k in ["Microsoft", "Basic Render"]):
                continue
            score = 0
            if " RX " in name or name.upper().startswith("RX "):
                score += 100   # AMD RX discrete — strong match
            if any(k in name for k in ["9070", "9060", "7900", "7800", "7600", "6900", "6800"]):
                score += 50    # specific high-end AMD model number
            if any(k in name for k in ["RTX", "GTX"]):
                score += 100   # NVIDIA discrete
            if "Arc" in name:
                score += 60    # Intel Arc discrete
            if "Radeon" in name and " RX " not in name:
                score += 5     # generic Radeon = likely iGPU, lowest priority
            if score > best_score:
                best_score, best_index = score, i

        dml_device = torch_directml.device(best_index)
        chosen_name = torch_directml.device_name(best_index)
        console.print(f"[green]✓ GPU selected (DirectML GPU {best_index}): {chosen_name}[/green]")
        return dml_device
    except ImportError:
        pass
    except Exception as e:
        console.print(f"[yellow]⚠ DirectML found but failed: {e}[/yellow]")

    console.print("[yellow]⚠ No GPU acceleration found — running on CPU.[/yellow]")
    return torch.device("cpu")


def get_opencv_opencl_status() -> bool:
    """
    Enable OpenCV OpenCL acceleration (works on AMD GPUs without ROCm).
    This accelerates frame preprocessing operations.
    """
    import cv2
    cv2.ocl.setUseOpenCL(True)
    enabled = cv2.ocl.useOpenCL()
    if enabled:
        console.print("[green]✓ OpenCV OpenCL enabled (AMD GPU frame processing)[/green]")
    else:
        console.print("[yellow]⚠ OpenCV OpenCL not available — CPU frame processing[/yellow]")
    return enabled


def setup_environment(num_threads: int = 0):
    """Call once at startup to configure GPU/CPU environment.

    num_threads: passed from config.OPENCV_THREADS.  0 (or any value < 1) means
    'let OpenCV decide', which is equivalent to using all available cores.
    Setting it explicitly to a large value (e.g. cpu_count) is also fine —
    OpenCV internally caps at the hardware thread count.
    """
    import cv2
    import os
    # Use all logical cores unless an explicit positive override is given.
    effective = num_threads if num_threads > 0 else (os.cpu_count() or 0)
    cv2.setNumThreads(effective)
    actual = cv2.getNumThreads()
    console.print(f"[green]✓ OpenCV threads: {actual}[/green]")
    device = get_torch_device()
    get_opencv_opencl_status()
    return device
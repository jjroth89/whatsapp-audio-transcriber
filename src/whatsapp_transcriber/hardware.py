import ctypes
import importlib.util
import os
import site
import subprocess
import sys
import sysconfig
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional, Set

# Retain Windows os.add_dll_directory() handles so they are never garbage-collected.
_DLL_DIR_HANDLES: List[object] = []
_NVIDIA_SUBPACKAGES = ("cublas", "cudnn", "cuda_nvrtc")


@dataclass
class HardwareProfile:
    device: str               # "cuda" or "cpu"
    compute_type: str         # "float16", "int8_float16", "int8", "float32"
    gpu_name: Optional[str]   # e.g. "NVIDIA GeForce RTX 3090"
    vram_mb: Optional[int]    # e.g. 24576
    is_gpu: bool
    cuda_count: int
    details: str


def _discover_nvidia_wheel_bin_dirs() -> List[Path]:
    """Discover nvidia/{cublas,cudnn,cuda_nvrtc}/bin across venv/uv/system layouts."""
    dirs: List[Path] = []

    # 1. importlib spec lookup (works for venv, uv tool, editable, and custom site-packages).
    for sub in _NVIDIA_SUBPACKAGES:
        try:
            spec = importlib.util.find_spec(f"nvidia.{sub}")
        except Exception:
            spec = None
        if spec and spec.submodule_search_locations:
            for loc in spec.submodule_search_locations:
                bin_dir = Path(loc) / "bin"
                if bin_dir.is_dir():
                    dirs.append(bin_dir)

    # 2. Explicit site-packages roots as fallback.
    site_roots: List[Path] = []
    try:
        for p in site.getsitepackages():
            site_roots.append(Path(p))
    except Exception:
        pass
    try:
        user_site = site.getusersitepackages()
        if user_site:
            site_roots.append(Path(user_site))
    except Exception:
        pass
    try:
        paths = sysconfig.get_paths()
        for key in ("purelib", "platlib"):
            val = paths.get(key)
            if val:
                site_roots.append(Path(val))
    except Exception:
        pass
    site_roots.append(Path(sys.executable).parent.parent / "Lib" / "site-packages")

    for root in site_roots:
        nvidia_root = root / "nvidia"
        if not nvidia_root.is_dir():
            continue
        for sub in _NVIDIA_SUBPACKAGES:
            bin_dir = nvidia_root / sub / "bin"
            if bin_dir.is_dir():
                dirs.append(bin_dir)

    return dirs


def configure_system_cuda_paths() -> List[str]:
    """
    Discovers and registers CUDA 12 and cuDNN DLL directories on Windows across:
    1. Python wheel packages (nvidia.cublas, nvidia.cudnn, nvidia.cuda_nvrtc) — preferred
       so bundled CUDA 12 DLLs take precedence over newer system CUDA toolkits (e.g. 13.x).
    2. Environment variables (CUDA_PATH_V12_X before CUDA_PATH).
    3. Standard installation paths (C:\\Program Files\\NVIDIA GPU Computing Toolkit\\CUDA\\v12* first).
    """
    registered_paths: List[str] = []
    if sys.platform != "win32":
        return registered_paths

    candidate_dirs: List[Path] = []

    # 1. Python wheel DLL directories (highest priority).
    candidate_dirs.extend(_discover_nvidia_wheel_bin_dirs())

    # 2. Environment variables (prefer CUDA 12 over generic CUDA_PATH).
    for env_var in [
        "CUDA_PATH_V12_9",
        "CUDA_PATH_V12_8",
        "CUDA_PATH_V12_6",
        "CUDA_PATH_V12_5",
        "CUDA_PATH_V12_4",
        "CUDA_PATH_V12_3",
        "CUDA_PATH_V12_2",
        "CUDA_PATH_V12_1",
        "CUDA_PATH_V12_0",
        "CUDA_PATH",
        "CUDA_PATH_V11_8",
    ]:
        val = os.environ.get(env_var)
        if val:
            p = Path(val) / "bin"
            if p.is_dir():
                candidate_dirs.append(p)

    # 3. Standard Program Files toolkit root (prefer v12.* first).
    prog_files_toolkit = Path(r"C:\Program Files\NVIDIA GPU Computing Toolkit\CUDA")
    if prog_files_toolkit.is_dir():
        versions = sorted(
            prog_files_toolkit.iterdir(),
            key=lambda p: (0 if p.name.lower().startswith("v12") else 1, p.name.lower()),
        )
        for ver_folder in versions:
            bin_dir = ver_folder / "bin"
            if bin_dir.is_dir():
                candidate_dirs.append(bin_dir)

    existing_path_parts = [
        p.rstrip("\\/").lower()
        for p in os.environ.get("PATH", "").split(os.pathsep)
        if p
    ]
    to_prepend: List[str] = []
    seen: Set[str] = set()
    for c_dir in candidate_dirs:
        try:
            str_dir = str(c_dir.resolve())
        except OSError:
            continue
        low = str_dir.rstrip("\\/").lower()
        if low in seen:
            continue
        seen.add(low)
        if low not in existing_path_parts:
            to_prepend.append(str_dir)
        if hasattr(os, "add_dll_directory"):
            try:
                _DLL_DIR_HANDLES.append(os.add_dll_directory(str_dir))
                registered_paths.append(str_dir)
            except Exception:
                pass

    if to_prepend:
        current_path = os.environ.get("PATH", "")
        os.environ["PATH"] = os.pathsep.join(to_prepend) + (
            os.pathsep + current_path if current_path else ""
        )

    return registered_paths


def verify_cuda_runtime() -> None:
    """Verify CUDA 12 runtime DLLs required by CTranslate2/faster-whisper are loadable."""
    configure_system_cuda_paths()
    if sys.platform == "win32":
        missing = []
        for dll_name in ("cublas64_12.dll", "cudnn64_9.dll"):
            try:
                ctypes.WinDLL(dll_name)
            except OSError:
                missing.append(dll_name)
        if "cublas64_12.dll" in missing:
            raise RuntimeError(
                "CUDA 12 runtime library cublas64_12.dll is not found or cannot be loaded. "
                "Install the CUDA wheel extras (`pip install -e \".[producer,cuda]\"` or "
                "`uv tool install --reinstall \".[producer,cuda]\"` including `nvidia-cublas-cu12` "
                "and `nvidia-cudnn-cu12`), or run with `--device cpu`."
            )
        if missing:
            # Some CTranslate2 builds load cudnn lazily; warn if optional cudnn missing.
            print(
                f"[CUDA] Warning: {', '.join(missing)} could not be preloaded; "
                "install nvidia-cudnn-cu12 if transcription fails.",
                file=sys.stderr,
            )


def recommended_stt_workers(profile: HardwareProfile, requested: Optional[int] = None) -> int:
    """Choose concurrent CTranslate2 worker count based on VRAM (4 on 24 GB RTX 3090, 1 on CPU)."""
    if requested is not None:
        if type(requested) is not int or requested < 1:
            raise ValueError("stt_workers must be a positive integer")
        return requested
    if profile.is_gpu:
        return min(4, max(2, (profile.vram_mb or 8192) // 6000))
    return 1


def recommended_batch_size(profile: HardwareProfile, requested: Optional[int] = None) -> int:
    """Choose batched inference size based on VRAM (16 on >=16 GB GPUs, 8 on smaller, <=4 on CPU)."""
    if requested is not None:
        if type(requested) is not int or requested < 1:
            raise ValueError("batch_size must be a positive integer")
        return requested if profile.is_gpu else max(1, min(4, requested))
    if profile.is_gpu:
        return 16 if (profile.vram_mb or 0) >= 16000 else 8
    return 4


# Run DLL configuration on import
configure_system_cuda_paths()


def detect_hardware(requested_device: str = "auto", requested_compute: str = "auto") -> HardwareProfile:
    """
    Adaptively probes the current environment and selects the best available device
    and precision without crashing on non-GPU or non-CUDA systems.
    """
    configure_system_cuda_paths()
    try:
        import ctranslate2
        cuda_count = ctranslate2.get_cuda_device_count()
    except Exception:
        cuda_count = 0

    gpu_name = None
    vram_mb = None

    # Probe GPU metadata if available
    if cuda_count > 0:
        try:
            res = subprocess.run(
                ["nvidia-smi", "--query-gpu=name,memory.total", "--format=csv,noheader,nounits"],
                capture_output=True, text=True, timeout=5
            )
            if res.returncode == 0 and res.stdout.strip():
                parts = [p.strip() for p in res.stdout.strip().split(",")]
                if len(parts) >= 2:
                    gpu_name = parts[0]
                    vram_mb = int(float(parts[1]))
        except Exception:
            gpu_name = "NVIDIA CUDA GPU"

    # Evaluate device choice
    if requested_device == "cuda":
        if cuda_count < 1:
            raise RuntimeError(
                "Explicit '--device cuda' requested, but no CUDA-capable GPU is available on this system. "
                "Ensure your NVIDIA drivers and CUDA libraries are installed, or run with '--device auto' or '--device cpu'."
            )
        verify_cuda_runtime()
        target_device = "cuda"
    elif requested_device == "cpu":
        target_device = "cpu"
    else:
        # Auto selection
        if cuda_count > 0:
            try:
                verify_cuda_runtime()
                target_device = "cuda"
            except RuntimeError:
                target_device = "cpu"
        else:
            target_device = "cpu"

    # Evaluate compute precision
    if target_device == "cuda":
        import ctranslate2
        supported = ctranslate2.get_supported_compute_types("cuda")
        if requested_compute != "auto":
            target_compute = requested_compute
        else:
            if "float16" in supported:
                target_compute = "float16"
            elif "int8_float16" in supported:
                target_compute = "int8_float16"
            else:
                target_compute = "float32"

        details = f"GPU: {gpu_name or 'NVIDIA'} ({vram_mb or 'N/A'} MB VRAM) | Engine: CUDA {target_compute}"
        return HardwareProfile(
            device="cuda",
            compute_type=target_compute,
            gpu_name=gpu_name,
            vram_mb=vram_mb,
            is_gpu=True,
            cuda_count=cuda_count,
            details=details
        )
    else:
        # CPU Profile
        if requested_compute != "auto":
            target_compute = requested_compute
        else:
            target_compute = "int8"  # 8-bit quantized on CPU is 3-4x faster than float32

        details = f"Device: CPU | Engine: Quantized {target_compute} (portable mode)"
        return HardwareProfile(
            device="cpu",
            compute_type=target_compute,
            gpu_name=None,
            vram_mb=None,
            is_gpu=False,
            cuda_count=0,
            details=details
        )


def resolve_model_cache_dir(custom_path: Optional[Path] = None) -> Optional[Path]:
    """
    Locates an existing Whisper / HuggingFace model cache to prevent redundant 3GB downloads.
    Hierarchically checks:
    1. Explicit custom path (--model-dir)
    2. WHISPER_CACHE_DIR environment variable
    3. HF_HOME environment variable
    4. User's global ~/.cache/huggingface/hub if already populated
    """
    if custom_path and custom_path.exists():
        return custom_path.resolve()

    for env_var in ["WHISPER_MODELS_DIR", "WHISPER_CACHE_DIR", "HF_HOME"]:
        val = os.environ.get(env_var)
        if val and Path(val).is_dir():
            return Path(val).resolve()

    # Check global user HuggingFace hub cache
    hf_global = Path.home() / ".cache" / "huggingface" / "hub"
    if hf_global.is_dir():
        return hf_global

    return None

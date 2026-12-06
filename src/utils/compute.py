"""Vendor-agnostic accelerator detection.

Nothing downstream should import torch/onnxruntime and branch on
`torch.cuda.is_available()` directly — that silently assumes NVIDIA. Instead,
callers ask this module what's actually on the box and get back a backend
name for each capability (decode, inference). See docs/architecture.md
("Vendor-agnostic compute strategy") for why.
"""

from __future__ import annotations

import shutil
import subprocess  # nosec B404 -- used only with fixed argv, never shell=True
from dataclasses import dataclass, field
from pathlib import Path


@dataclass(frozen=True)
class ComputeCapabilities:
    vaapi_render_nodes: list[str] = field(default_factory=list)
    rocm_available: bool = False
    cuda_available: bool = False
    openvino_available: bool = False

    @property
    def decode_backend(self) -> str:
        """Hardware video decode backend, preferring vendor-neutral VA-API."""
        if self.vaapi_render_nodes:
            return "vaapi"
        if self.cuda_available:
            return "nvdec"
        return "software"

    @property
    def inference_backend(self) -> str:
        """ONNX Runtime execution provider to request, best available first."""
        if self.rocm_available:
            return "ROCMExecutionProvider"
        if self.openvino_available:
            return "OpenVINOExecutionProvider"
        if self.cuda_available:
            return "CUDAExecutionProvider"
        return "CPUExecutionProvider"


def _detect_vaapi_render_nodes() -> list[str]:
    dri = Path("/dev/dri")
    if not dri.is_dir():
        return []
    return sorted(str(p) for p in dri.glob("renderD*"))


def _detect_rocm() -> bool:
    if Path("/dev/kfd").exists():
        return True
    return shutil.which("rocm-smi") is not None


def _detect_cuda() -> bool:
    if shutil.which("nvidia-smi") is None:
        return False
    try:
        # fixed argv, no shell; resolved via shutil.which() above, not PATH-reliant.
        subprocess.run(  # nosec B603 B607
            ["nvidia-smi", "-L"],
            check=True,
            capture_output=True,
            timeout=5,
        )
        return True
    except (subprocess.SubprocessError, OSError):
        return False


def _detect_openvino() -> bool:
    try:
        import openvino  # noqa: F401

        return True
    except ImportError:
        return False


def detect_capabilities() -> ComputeCapabilities:
    """Probe the host once. Cheap enough to call at process startup."""
    return ComputeCapabilities(
        vaapi_render_nodes=_detect_vaapi_render_nodes(),
        rocm_available=_detect_rocm(),
        cuda_available=_detect_cuda(),
        openvino_available=_detect_openvino(),
    )

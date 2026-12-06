#!/usr/bin/env python3
"""Download + export the monocular depth model src/data_pipeline/reconstruct.py
loads at runtime.

Model: Depth-Anything-V2-Small ("depth-anything/Depth-Anything-V2-Small-hf"
on Hugging Face), DINOv2-small backbone, 24.8M params, Apache-2.0 license.
Outputs *relative* disparity, not metric depth -- see reconstruct.py's
`_disparity_to_depth` for how that's handled downstream.

This is a one-time dev-time tool, not part of the serving image: it needs
`torch` and `transformers` (not in requirements.txt -- multi-GB of torch
isn't worth shipping into the inference container just to run an export
that happens once per model version), which it imports lazily so the error
if they're missing is a clear `pip install` hint, not an ImportError
traceback. The exported .onnx is what reconstruct.py actually loads via
onnxruntime at runtime.

Usage:
    pip install torch transformers
    python scripts/fetch_depth_model.py
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

MODEL_ID = "depth-anything/Depth-Anything-V2-Small-hf"
DEFAULT_OUTPUT = Path("data/models/depth_anything_v2_small.onnx")
# Must match reconstruct.DEPTH_MODEL_INPUT_SIZE. 364 = 26 * 14, a multiple
# of the DINOv2 backbone's patch_size=14 (required), chosen smaller than the
# model's native 518x518 training resolution to keep CPU inference fast --
# see docs/architecture.md for the measured latency trade-off.
DEFAULT_IMAGE_SIZE = 364


def _require_export_deps() -> tuple[object, object]:
    try:
        import torch
        from transformers import AutoModelForDepthEstimation
    except ImportError as exc:
        raise SystemExit(
            "fetch_depth_model.py needs `torch` and `transformers` to export "
            "the model, and neither is a runtime dependency of this project "
            "(see this script's docstring). Install them first:\n"
            "    pip install torch transformers\n"
            f"(original error: {exc})"
        ) from exc
    return torch, AutoModelForDepthEstimation


def export_onnx(output_path: Path, image_size: int, force: bool) -> Path:
    if output_path.exists() and not force:
        print(f"{output_path} already exists, skipping (pass --force to re-export).")
        return output_path
    if image_size % 14 != 0:
        raise SystemExit(f"--image-size {image_size} must be a multiple of 14 (DINOv2 patch size)")

    torch, auto_model_cls = _require_export_deps()

    print(f"downloading {MODEL_ID} ...")
    model = auto_model_cls.from_pretrained(MODEL_ID)
    model.eval()

    class _DepthOnly(torch.nn.Module):  # type: ignore[misc,name-defined]
        """Unwraps HF's DepthEstimatorOutput to a single ONNX output tensor."""

        def __init__(self, wrapped: object) -> None:
            super().__init__()
            self.wrapped = wrapped

        def forward(self, pixel_values: object) -> object:
            return self.wrapped(pixel_values).predicted_depth

    output_path.parent.mkdir(parents=True, exist_ok=True)
    dummy_input = torch.randn(1, 3, image_size, image_size)
    print(f"exporting to {output_path} (input {image_size}x{image_size}) ...")
    torch.onnx.export(
        _DepthOnly(model),
        dummy_input,
        str(output_path),
        input_names=["image"],
        output_names=["depth"],
        opset_version=17,
        dynamo=False,
    )
    return output_path


def verify_onnx(model_path: Path, image_size: int) -> None:
    import numpy as np
    import onnxruntime as ort

    session = ort.InferenceSession(str(model_path), providers=["CPUExecutionProvider"])
    input_name = session.get_inputs()[0].name
    dummy = np.random.randn(1, 3, image_size, image_size).astype(np.float32)
    (depth,) = session.run(None, {input_name: dummy})
    if depth.shape != (1, image_size, image_size):
        raise SystemExit(f"unexpected output shape from exported model: {depth.shape}")
    print(f"verified: {model_path} runs under CPUExecutionProvider, output shape {depth.shape}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--image-size", type=int, default=DEFAULT_IMAGE_SIZE)
    parser.add_argument("--force", action="store_true", help="re-export even if --output exists")
    parser.add_argument(
        "--skip-verify", action="store_true", help="skip the post-export onnxruntime smoke test"
    )
    args = parser.parse_args()

    output_path = export_onnx(args.output, args.image_size, args.force)
    if not args.skip_verify:
        verify_onnx(output_path, args.image_size)


if __name__ == "__main__":
    sys.exit(main())

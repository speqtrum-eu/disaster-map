from src.utils.compute import ComputeCapabilities, detect_capabilities


def test_detect_capabilities_runs_on_any_host() -> None:
    caps = detect_capabilities()
    assert isinstance(caps, ComputeCapabilities)
    assert caps.decode_backend in {"vaapi", "nvdec", "software"}
    assert caps.inference_backend in {
        "ROCMExecutionProvider",
        "OpenVINOExecutionProvider",
        "CUDAExecutionProvider",
        "CPUExecutionProvider",
    }


def test_decode_backend_prefers_vaapi_over_cuda() -> None:
    caps = ComputeCapabilities(
        vaapi_render_nodes=["/dev/dri/renderD128"],
        rocm_available=False,
        cuda_available=True,
        openvino_available=False,
    )
    assert caps.decode_backend == "vaapi"


def test_decode_backend_falls_back_to_software() -> None:
    caps = ComputeCapabilities()
    assert caps.decode_backend == "software"


def test_inference_backend_prefers_rocm_over_cuda() -> None:
    caps = ComputeCapabilities(rocm_available=True, cuda_available=True)
    assert caps.inference_backend == "ROCMExecutionProvider"

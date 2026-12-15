"""Standalone worker launched with the configured Python in isolated mode."""

import importlib.metadata
import json
import sys
import time
from pathlib import Path


def versions() -> dict:
    result = {"paddleocr": importlib.metadata.version("paddleocr")}
    for name in ("paddlepaddle-gpu", "paddlepaddle"):
        try:
            result[name] = importlib.metadata.version(name)
        except importlib.metadata.PackageNotFoundError:
            pass
    if len(result) == 1:
        raise RuntimeError("PaddlePaddle is missing")
    return result


def plain(value):
    if hasattr(value, "tolist"):
        return plain(value.tolist())
    if isinstance(value, (list, tuple)):
        return [plain(item) for item in value]
    return value


def run(request: dict) -> dict:
    installed = versions()
    device = request["device"]
    if device.startswith("gpu:") and "paddlepaddle-gpu" not in installed:
        raise RuntimeError("GPU distribution is missing")
    if request["check"]:
        return {"versions": installed}
    import_start = time.perf_counter()
    from paddleocr import PaddleOCR

    import_seconds = time.perf_counter() - import_start

    init_start = time.perf_counter()
    engine = PaddleOCR(
        device=device,
        enable_mkldnn=request["enable_mkldnn"],
        text_detection_model_dir=request["detection_dir"],
        text_recognition_model_dir=request["recognition_dir"],
        text_detection_model_name=request["detection_model"],
        text_recognition_model_name=request["recognition_model"],
        use_doc_orientation_classify=False,
        use_doc_unwarping=False,
        use_textline_orientation=False,
        text_det_limit_type="max",
        text_det_limit_side_len=request["max_side"],
    )
    init_seconds = time.perf_counter() - init_start
    frames = []
    for image in request["frames"]:
        started = time.perf_counter()
        try:
            result = next(iter(engine.predict(image)))
            predicted = time.perf_counter()
            frame = {
                "rec_texts": plain(result["rec_texts"]),
                "rec_scores": plain(result["rec_scores"]),
                "rec_polys": plain(result["rec_polys"]),
            }
            json.dumps(frame, allow_nan=False)
            frame["timings"] = {
                "predict_seconds": round(predicted - started, 4),
                "serialize_seconds": round(time.perf_counter() - predicted, 4),
            }
            frames.append(frame)
        except Exception:
            frames.append(
                {
                    "error": "frame_inference_failed",
                    "elapsed_seconds": round(time.perf_counter() - started, 4),
                }
            )
    return {
        "versions": installed,
        "frames": frames,
        "timings": {
            "import_seconds": round(import_seconds, 4),
            "engine_init_seconds": round(init_seconds, 4),
        },
    }


if __name__ == "__main__":
    request_path, output_path = map(Path, sys.argv[1:])
    try:
        response = run(json.loads(request_path.read_text(encoding="utf-8")))
        output_path.write_text(json.dumps(response, allow_nan=False), encoding="utf-8")
    except Exception:
        sys.exit(1)

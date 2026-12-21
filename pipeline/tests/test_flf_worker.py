"""The video Job's own logic with stand-ins for torch and diffusers: no GPU needed."""

from __future__ import annotations

import importlib.util
import json
import sys
import types
from pathlib import Path

import numpy as np
from PIL import Image

from tryon_pipeline.config import PIPELINE_DIR
from tryon_pipeline.prompts import CLIP_PROMPTS, VIDEO_NEGATIVE


def fake_gpu_modules(calls: list[dict]) -> None:
    class Pipe:
        scheduler = types.SimpleNamespace(config={})

        @classmethod
        def from_pretrained(cls, source, **kw):
            calls.append({"load": str(source), **kw})
            return cls()

        def to(self, device):
            return self

        def set_progress_bar_config(self, **kw):
            pass

        def __call__(self, *, image, last_image, prompt, negative_prompt, width, height,
                     num_frames, num_inference_steps, guidance_scale, guidance_scale_2,
                     generator):
            calls.append({"size": image.size, "frames": num_frames, "prompt": prompt})
            frames = [np.zeros((height, width, 3), np.uint8) for _ in range(num_frames)]
            return types.SimpleNamespace(frames=[frames])

    diffusers = types.ModuleType("diffusers")
    diffusers.__version__ = "stub"
    diffusers.WanImageToVideoPipeline = Pipe
    diffusers.UniPCMultistepScheduler = types.SimpleNamespace(from_config=lambda c, **k: c)
    utils = types.ModuleType("diffusers.utils")
    utils.export_to_video = lambda frames, path, fps: Path(path).write_bytes(b"\0\0\0\0ftypmp4")
    torch = types.ModuleType("torch")
    torch.bfloat16 = "bf16"
    torch.Generator = lambda device: types.SimpleNamespace(manual_seed=lambda s: s)
    sys.modules |= {"diffusers": diffusers, "diffusers.utils": utils, "torch": torch}


def test_worker_makes_missing_clips_only(tmp_path, monkeypatch):
    calls: list[dict] = []
    fake_gpu_modules(calls)
    data = tmp_path / "data"
    for rid in ("a", "b"):
        (data / rid).mkdir(parents=True)
        for view in ("front", "back"):
            Image.new("RGB", (576, 1024)).save(data / rid / f"{view}.png")
    (data / "b" / "clipA.mp4").write_bytes(b"done before")  # from a preempted Job
    (data / "b" / "clipB.mp4").write_bytes(b"done before")
    manifest = data / "manifest.json"
    manifest.write_text(json.dumps({
        "items": [{"id": r, "front": str(data / r / "front.png"), "back": str(data / r / "back.png"),
                   "out": str(data / r)} for r in ("a", "b")],
        "seed_a": 0, "seed_b": 0, "frames": 41, "fps": 16, "size": [480, 832],
        "prompts": CLIP_PROMPTS, "negative": VIDEO_NEGATIVE, "weights": None,
        "metrics": str(data / "metrics.json"),
    }))
    spec = importlib.util.spec_from_file_location("flf_worker",
                                                  PIPELINE_DIR / "jobs" / "flf_worker.py")
    worker = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(worker)
    monkeypatch.setattr(sys, "argv", ["flf_worker.py", "--manifest", str(manifest)])
    worker.main()

    clips = [c for c in calls if "frames" in c]
    assert len(clips) == 2  # a's two clips; b was already done
    assert all(c["size"] == (480, 832) and c["frames"] == 41 for c in clips)
    assert calls[0]["load"] == worker.MODEL
    assert (data / "a" / "clipA.mp4").exists() and (data / "a" / "clipB.mp4").exists()
    assert (data / "b" / "clipA.mp4").read_bytes() == b"done before"
    metrics = json.loads((data / "metrics.json").read_text())
    assert metrics["todo"] == ["a"] and "finished_at" in metrics
    for name in ("diffusers", "diffusers.utils", "torch"):
        sys.modules.pop(name)

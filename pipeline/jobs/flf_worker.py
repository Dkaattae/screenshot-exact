"""The video Job: Wan2.2-I2V-A14B first-and-last-frame clips for a batch of try-ons.

Runs on a Nebius GPU Job with the bucket mounted at /data. The pipeline writes the manifest
and submits the Job (tryon_pipeline/models.py). For each item:

    clipA.mp4  front still -> back still
    clipB.mp4  back still  -> front still

The model loads once for the whole batch. A clip already in the bucket is skipped, so a Job
that replaces a preempted one only makes what is missing. From week 1's flf_turnaround.py.

    python flf_worker.py --manifest /data/runs/<run>/video/v1/manifest.json
"""

from __future__ import annotations

import argparse
import inspect
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path

MODEL = "Wan-AI/Wan2.2-I2V-A14B-Diffusers"
STEPS = 20
FLOW_SHIFT = 12.0  # the week 1 settings that gave the accepted turnaround


def log(message: str) -> None:
    print(time.strftime("%H:%M:%S"), message, flush=True)


def copy_out(local: Path, target: Path) -> None:
    """A bucket mount can't take a file written in place: write locally, then copy."""
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(local, target)


def write_json(target: Path, value: dict) -> None:
    local = Path(tempfile.gettempdir()) / f"{target.parent.name}-{target.name}"
    local.write_text(json.dumps(value, indent=2))
    copy_out(local, target)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--manifest", type=Path, required=True)
    args = parser.parse_args()
    m = json.loads(args.manifest.read_text())

    import diffusers

    log(f"diffusers {diffusers.__version__}")
    if "last_image" not in inspect.signature(diffusers.WanImageToVideoPipeline.__call__).parameters:
        log("this diffusers has no last_image; upgrading and restarting")
        subprocess.run([sys.executable, "-m", "pip", "install", "-q", "-U", "diffusers"],
                       check=True)
        os.execv(sys.executable, [sys.executable, *sys.argv])

    import torch
    from diffusers import UniPCMultistepScheduler, WanImageToVideoPipeline
    from diffusers.utils import export_to_video
    from PIL import Image, ImageOps

    todo = [i for i in m["items"]
            if not (Path(i["out"]) / "clipA.mp4").exists()
            or not (Path(i["out"]) / "clipB.mp4").exists()]
    metrics = {"started_at": datetime.now(UTC).isoformat(), "model": MODEL,
               "items": len(m["items"]), "todo": [i["id"] for i in todo]}
    if not todo:
        log("every clip is already in the bucket")
        write_json(Path(m["metrics"]), {**metrics, "finished_at": datetime.now(UTC).isoformat()})
        return

    t0 = time.time()
    weights = m.get("weights")
    if weights and Path(weights).is_dir():
        log(f"loading from the bucket: {weights}")
        pipe = WanImageToVideoPipeline.from_pretrained(weights, torch_dtype=torch.bfloat16,
                                                       local_files_only=True)
    else:
        log(f"downloading {MODEL}")
        pipe = WanImageToVideoPipeline.from_pretrained(MODEL, torch_dtype=torch.bfloat16)
    pipe.scheduler = UniPCMultistepScheduler.from_config(pipe.scheduler.config,
                                                         flow_shift=FLOW_SHIFT)
    pipe.to("cuda")
    pipe.set_progress_bar_config(disable=True)
    metrics["load_s"] = round(time.time() - t0, 1)
    log(f"loaded in {metrics['load_s']:.0f} s")

    size = tuple(m["size"])

    def frame(path: str) -> Image.Image:
        return ImageOps.fit(Image.open(path).convert("RGB"), size, method=Image.Resampling.LANCZOS)

    metrics["clips"] = {}
    for item in todo:
        keys = {"front": frame(item["front"]), "back": frame(item["back"])}
        out = Path(item["out"])
        seconds = {}
        for name, (first, last), seed in (("A", ("front", "back"), m["seed_a"]),
                                          ("B", ("back", "front"), m["seed_b"])):
            target = out / f"clip{name}.mp4"
            if target.exists():
                continue
            t = time.time()
            frames = pipe(
                image=keys[first], last_image=keys[last], prompt=m["prompts"][name],
                negative_prompt=m["negative"], width=size[0], height=size[1],
                num_frames=m["frames"], num_inference_steps=STEPS, guidance_scale=1.0,
                guidance_scale_2=1.0, generator=torch.Generator("cuda").manual_seed(seed),
            ).frames[0]
            local = Path(tempfile.gettempdir()) / f"{item['id']}-{target.name}"
            export_to_video(frames, str(local), fps=m["fps"])
            copy_out(local, target)
            seconds[name] = round(time.time() - t, 1)
            log(f"{item['id']} clip{name} in {seconds[name]:.0f} s")
        write_json(out / "clips.json", {"seed_a": m["seed_a"], "seed_b": m["seed_b"],
                                        "steps": STEPS, "flow_shift": FLOW_SHIFT,
                                        "seconds": seconds})
        metrics["clips"][item["id"]] = seconds
        write_json(Path(m["metrics"]), metrics)  # after each item, in case of preemption
    metrics["finished_at"] = datetime.now(UTC).isoformat()
    write_json(Path(m["metrics"]), metrics)
    log(f"done in {time.time() - t0:.0f} s")


if __name__ == "__main__":
    main()

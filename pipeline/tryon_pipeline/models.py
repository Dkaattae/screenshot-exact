"""The two GPU models and the judge, behind one interface, plus a fake set for dry runs.

    NebiusModels  Qwen-Image-Edit-2511 Endpoint (stills), Token Factory judge, Wan2.2 Job (clips)
    FakeModels    placeholder stills and clips, a scripted judge: no network, no cost

The pipeline (pipeline.py) decides what runs and in which order; a model only answers its call.
"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import subprocess
import time
from datetime import UTC, datetime
from typing import Protocol

from PIL import Image, ImageDraw, ImageOps

from tryon_pipeline.config import PIPELINE_DIR, Settings
from tryon_pipeline.judge import JudgeResult, Review, make_live_judge
from tryon_pipeline.prompts import CLIP_PROMPTS, VIDEO_NEGATIVE
from tryon_pipeline.store import Store, put_json

IMAGE_SIZE = (576, 1024)  # stills: the fixed human's size, 9:16
VIDEO_SIZE = (480, 832)  # Wan2.2 480p, portrait
CLIP_FRAMES = 41  # 4k + 1; A + B minus the shared back frame = 81 frames, ~5 s at 16 fps
FPS = 16
TERMINAL = {"COMPLETED", "FAILED", "ERROR", "CANCELLED", "CANCELED"}
WORKER = PIPELINE_DIR / "jobs" / "flf_worker.py"


def png(img: Image.Image) -> bytes:
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def png_bytes(data: bytes, max_side: int = 1536) -> bytes:
    """Any photo as PNG: rotated by its EXIF tag, RGB, no side longer than max_side."""
    img = ImageOps.exif_transpose(Image.open(io.BytesIO(data))).convert("RGB")
    img.thumbnail((max_side, max_side))
    return png(img)


class Models(Protocol):
    name: str

    def render(self, human: bytes, clothes: bytes, prompt: str, seed: int) -> tuple[bytes, float]:
        """The human (image 1) wearing the clothes (image 2): PNG bytes and seconds taken."""

    def judge(self, still: bytes, clothes: bytes, brief: str, *, record_id: str,
              view: str) -> JudgeResult: ...

    def submit_video(self, run_prefix: str, label: str, items: list[dict], seed_a: int,
                     seed_b: int) -> str:
        """Start the clips for items [{id, front, back}] (store keys). Returns a job ID."""

    def video_state(self, job_id: str) -> str: ...

    def video_seconds(self, job_id: str) -> float:
        """Billed seconds of a finished Job: created to finished."""


# ---------------------------------------------------------------- Nebius


class NebiusModels:
    name = "nebius"

    def __init__(self, settings: Settings, store: Store) -> None:
        if not settings.qwen_base_url:
            raise ValueError("Set TRYON_QWEN_EDIT_BASE_URL (and _TOKEN) to the Qwen Endpoint.")
        if not settings.judge_api_key:
            raise ValueError("Set TRYON_JUDGE_API_KEY or NEBIUS_API_KEY for the judge.")
        if not settings.bucket:
            raise ValueError("Set TRYON_BUCKET: the video Job reads and writes the bucket.")
        self.s = settings
        self.store = store
        self._judge = make_live_judge(settings.judge_api_key, settings.judge_base_url,
                                      settings.judge_model)

    # Qwen-Image-Edit-2511 on the vLLM-Omni Endpoint template: multipart POST /v1/images/edits
    def render(self, human: bytes, clothes: bytes, prompt: str, seed: int) -> tuple[bytes, float]:
        import certifi
        import requests

        files = [("image", (f"image{i}.png", png_bytes(b), "image/png"))
                 for i, b in enumerate([human, clothes], 1)]
        data = {
            "model": "Qwen/Qwen-Image-Edit-2511",
            "prompt": prompt,
            "size": f"{IMAGE_SIZE[0]}x{IMAGE_SIZE[1]}",
            "output_format": "png",
            "response_format": "b64_json",
            "num_inference_steps": "20",
            "seed": str(seed),
        }
        headers = {"Authorization": f"Bearer {self.s.qwen_token}"} if self.s.qwen_token else {}
        start = time.perf_counter()
        resp = requests.post(f"{self.s.qwen_base_url.rstrip('/')}/v1/images/edits",
                             headers=headers, data=data, files=files, timeout=600,
                             verify=certifi.where())
        seconds = time.perf_counter() - start
        if not resp.ok:
            raise RuntimeError(f"Qwen Endpoint HTTP {resp.status_code}: {resp.text[:300]}")
        out = base64.b64decode(resp.json()["data"][0]["b64_json"], validate=True)
        if not out.startswith(b"\x89PNG\r\n\x1a\n"):
            raise ValueError("Qwen Endpoint returned something that is not a PNG")
        return out, seconds

    def judge(self, still: bytes, clothes: bytes, brief: str, *, record_id: str,
              view: str) -> JudgeResult:
        return asyncio.run(_judge_once(self._judge, still, clothes, brief))

    # Wan2.2 first-and-last-frame, as one Job for the whole batch (weights load once)
    def submit_video(self, run_prefix: str, label: str, items: list[dict], seed_a: int,
                     seed_b: int) -> str:
        manifest_key = f"{run_prefix}/video/{label}/manifest.json"
        put_json(self.store, manifest_key, {
            "items": [{"id": i["id"], "front": f"/data/{i['front']}", "back": f"/data/{i['back']}",
                       "out": f"/data/{run_prefix}/{i['id']}"} for i in items],
            "seed_a": seed_a, "seed_b": seed_b, "frames": CLIP_FRAMES, "fps": FPS,
            "size": VIDEO_SIZE, "prompts": CLIP_PROMPTS, "negative": VIDEO_NEGATIVE,
            "weights": self.s.wan_weights, "metrics": f"/data/{run_prefix}/video/{label}/metrics.json",
        })
        request = self.job_request(manifest_key, f"{run_prefix.split('/')[-1]}-{label}"[:60])
        _cli(*request, "--dry-run")  # a bad flag fails here, before anything bills
        return json.loads(_cli(*request, "--async", "--format", "json"))["resource_id"]

    def job_request(self, manifest_key: str, name: str) -> list[str]:
        project = _cli("config", "get", "parent-id")
        bucket = json.loads(_cli("storage", "bucket", "get-by-name", "--name", self.s.bucket,
                                 "--parent-id", project, "--format", "json"))
        request = [
            "ai", "job", "create", "--parent-id", project, "--name", name,
            "--image", self.s.job_image, "--container-command", "python",
            "--args", f"/app/flf_worker.py --manifest /data/{manifest_key}",
            "--platform", self.s.job_platform, "--preset", self.s.job_preset,
            "--preemptible", "--follows-spot-price", "--disk-size", self.s.job_disk,
            "--timeout", self.s.job_timeout, "--restart-policy", "never",
            "--inject-file", f"{WORKER}:/app/flf_worker.py",
            "--volume", f"{bucket['metadata']['id']}:/data:rw",
        ]
        if self.s.job_subnet:
            request += ["--subnet-id", self.s.job_subnet]
        return request

    def _job(self, job_id: str) -> dict:
        return json.loads(_cli("ai", "job", "get", job_id, "--format", "json"))

    def video_state(self, job_id: str) -> str:
        return self._job(job_id)["status"]["state"]

    def video_seconds(self, job_id: str) -> float:
        job = self._job(job_id)
        start = datetime.fromisoformat(job["metadata"]["created_at"])
        end = job["status"].get("finished_at")
        # No end time (some Spot failures): count until now, an upper bound.
        end = datetime.fromisoformat(end) if end else datetime.now(UTC)
        return (end - start).total_seconds()


def _cli(*args: str) -> str:
    result = subprocess.run(["nebius", *args], capture_output=True, text=True, check=False)
    if result.returncode:
        raise RuntimeError(f"nebius {' '.join(args[:3])}: {result.stderr.strip() or result.stdout}")
    return result.stdout.strip()


async def _judge_once(agent, still: bytes, clothes: bytes, brief: str) -> JudgeResult:
    from pydantic_ai import BinaryContent, RunUsage, UnexpectedModelBehavior

    usage = RunUsage()
    start = time.perf_counter()
    try:
        run = await agent.run([
            brief,
            BinaryContent(data=still, media_type="image/png"),
            BinaryContent(data=png_bytes(clothes, 1024), media_type="image/png"),
        ], usage=usage)
        review, error = run.output, None
    except UnexpectedModelBehavior as e:
        review, error = None, str(e)[:300]
    return JudgeResult(review=review, tokens_in=usage.input_tokens,
                       tokens_out=usage.output_tokens, seconds=time.perf_counter() - start,
                       error=error)


# ---------------------------------------------------------------- fake


class FakeModels:
    """Same calls, no network. The judge returns RETRY on the first try of each still listed in
    `retry`, e.g. {("outfit-01", "back")}, so a dry run exercises the retry path."""

    name = "fake"

    def __init__(self, store: Store, retry: set[tuple[str, str]] | None = None,
                 fail_video: set[str] | None = None) -> None:
        self.store = store
        self.retry = retry or set()
        self.fail_video = fail_video or set()
        self.judged: dict[tuple[str, str], int] = {}
        self.jobs: dict[str, str] = {}
        self.render_calls = 0
        self.video_items: list[str] = []

    def render(self, human: bytes, clothes: bytes, prompt: str, seed: int) -> tuple[bytes, float]:
        self.render_calls += 1
        img = Image.open(io.BytesIO(human)).convert("RGB").resize(IMAGE_SIZE)
        thumb = ImageOps.exif_transpose(Image.open(io.BytesIO(clothes))).convert("RGB")
        thumb.thumbnail((260, 420))
        img.paste(thumb, ((IMAGE_SIZE[0] - thumb.width) // 2, 300))
        ImageDraw.Draw(img).text((10, 10), f"FAKE seed {seed}", fill="red")
        return png(img), 0.01

    def judge(self, still: bytes, clothes: bytes, brief: str, *, record_id: str,
              view: str) -> JudgeResult:
        key = (record_id, view)
        n = self.judged[key] = self.judged.get(key, 0) + 1
        if key in self.retry and n == 1:
            review = Review(verdict="RETRY", problems=["fake: the bag is missing"],
                            fix="show the light blue crossbody bag at her left hip")
        else:
            review = Review(verdict="PASS", problems=[], fix="")
        return JudgeResult(review=review, tokens_in=1500, tokens_out=60, seconds=0.01)

    def submit_video(self, run_prefix: str, label: str, items: list[dict], seed_a: int,
                     seed_b: int) -> str:
        job_id = f"fake-{label}"
        for item in items:
            if item["id"] in self.fail_video:
                continue
            self.video_items.append(item["id"])
            front, back = (Image.open(io.BytesIO(self.store.get(item[k]))) for k in ("front", "back"))
            for clip, (a, b) in {"A": (front, back), "B": (back, front)}.items():
                self.store.put(f"{run_prefix}/{item['id']}/clip{clip}.mp4", _crossfade(a, b),
                               "video/mp4")
            put_json(self.store, f"{run_prefix}/{item['id']}/clips.json",
                     {"seed_a": seed_a, "seed_b": seed_b, "seconds": {"A": 0.01, "B": 0.01}})
        put_json(self.store, f"{run_prefix}/video/{label}/metrics.json",
                 {"load_s": 0.0, "fake": True,
                  "started_at": datetime.now(UTC).isoformat(),
                  "finished_at": datetime.now(UTC).isoformat()})
        self.jobs[job_id] = "COMPLETED"
        return job_id

    def video_state(self, job_id: str) -> str:
        return self.jobs[job_id]

    def video_seconds(self, job_id: str) -> float:
        return 0.0


def _crossfade(a: Image.Image, b: Image.Image) -> bytes:
    import imageio.v3 as iio
    import numpy as np

    fa = np.asarray(ImageOps.fit(a.convert("RGB"), VIDEO_SIZE), dtype=np.float32)
    fb = np.asarray(ImageOps.fit(b.convert("RGB"), VIDEO_SIZE), dtype=np.float32)
    frames = [((1 - t) * fa + t * fb).astype(np.uint8) for t in np.linspace(0, 1, CLIP_FRAMES)]
    return iio.imwrite("<bytes>", np.stack(frames), extension=".mp4", fps=FPS, codec="libx264",
                       plugin="pyav")


def make_models(backend: str, settings: Settings, store: Store) -> Models:
    if backend == "nebius":
        return NebiusModels(settings, store)
    if backend == "fake":
        return FakeModels(store)
    raise ValueError(f"unknown backend {backend!r}: use nebius or fake")


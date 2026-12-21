"""The batch run: cutout -> stills with a judge loop -> one video Job -> turnaround.

Every record keeps its state in <run>/<id>/state.json in the store, written after each step.
Rerunning with the same run ID reads it back and skips what is done:

    a still with a PASS          is not rendered or judged again
    a record with both clips     is not sent to a video Job again
    a video Job still running    is waited for, not submitted again (receipt in video/jobs.json)

Each skip is logged as a `skip` event, so the trace shows what a resumed run reused.
"""

from __future__ import annotations

import hashlib
import io
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from PIL import Image

from tryon_pipeline import video
from tryon_pipeline.config import Settings
from tryon_pipeline.judge import gate
from tryon_pipeline.models import TERMINAL, Models, png
from tryon_pipeline.prompts import View, dress_prompt, judge_brief
from tryon_pipeline.records import Outfit
from tryon_pipeline.store import Store, get_json, put_json

VIEWS: tuple[View, ...] = ("front", "back")
MAX_VIDEO_JOBS = 3  # per run: a record that misses its clips this often is marked failed
SEED_A, SEED_B = 0, 0  # the video seeds that gave a full one-way 360 in week 1
POLL_S = 30


class Interrupted(RuntimeError):
    """Raised by --crash-after to show that a stopped run resumes without redoing work."""


def now() -> str:
    return datetime.now(UTC).isoformat()


class Run:
    def __init__(self, run_id: str, outfits: list[Outfit], models: Models, store: Store,
                 settings: Settings, *, crash_after: int | None = None,
                 cutout: str = "auto") -> None:
        self.run_id = run_id
        self.prefix = f"runs/{run_id}"
        self.outfits = outfits
        self.models = models
        self.store = store
        self.s = settings
        self.crash_after = crash_after  # renders in this process before a simulated crash
        self.cutout = cutout  # auto: cached -white.png or rembg; none: use the photo as is
        self.renders = 0
        self.states: dict[str, dict] = {}

    # ---------------------------------------------------------------- state and trace

    def key(self, record_id: str, name: str) -> str:
        return f"{self.prefix}/{record_id}/{name}"

    def state(self, record_id: str) -> dict:
        if record_id not in self.states:
            saved = get_json(self.store, self.key(record_id, "state.json"))
            self.states[record_id] = saved or {
                "id": record_id, "status": "pending", "clothes": {}, "stills": {},
                "clips": {}, "events": [], "started_at": now(),
            }
        return self.states[record_id]

    def save(self, record_id: str) -> None:
        put_json(self.store, self.key(record_id, "state.json"), self.state(record_id))

    def event(self, record_id: str, step: str, status: str, **fields: Any) -> None:
        self.state(record_id)["events"].append({"t": now(), "step": step, "status": status,
                                                **fields})

    def spent_usd(self) -> float:
        total = sum(e.get("usd", 0.0) for st in self.states.values() for e in st["events"])
        jobs = get_json(self.store, f"{self.prefix}/video/jobs.json") or []
        return total + sum(j.get("usd", 0.0) for j in jobs)

    # ---------------------------------------------------------------- steps

    def clothes(self, outfit: Outfit, view: View) -> bytes:
        """The clothes photo on plain white. Cached: a <name>-white.png next to the photo, or
        the copy saved in the store by an earlier run."""
        st = self.state(outfit.id)
        key = self.key(outfit.id, f"clothes-{view}.png")
        if view in st["clothes"] and self.store.exists(key):
            return self.store.get(key)
        photo = outfit.front_photo if view == "front" else outfit.back_photo
        start = time.perf_counter()
        cached = photo.with_name(f"{photo.stem}-white.png")
        if self.cutout == "none":
            data, how = png(Image.open(photo).convert("RGB")), "none"
        elif cached.is_file():
            data, how = cached.read_bytes(), "cached"
        else:
            data, how = cut_out(photo), "rembg"
        self.store.put(key, data, "image/png")
        st["clothes"][view] = key
        self.event(outfit.id, f"cutout-{view}", "done", how=how,
                   s=round(time.perf_counter() - start, 3))
        self.save(outfit.id)
        return data

    def still(self, outfit: Outfit, view: View) -> bool:
        """Render, judge, and retry with the judge's fix until a PASS or the attempt limit."""
        st = self.state(outfit.id)
        still = st["stills"].setdefault(view, {"verdict": None, "key": None, "attempts": []})
        if still["verdict"] == "PASS":
            self.event(outfit.id, f"still-{view}", "skip", reason="already PASS")
            return True
        if len(still["attempts"]) >= self.s.max_still_attempts:
            return False
        clothes = self.clothes(outfit, view)
        human = (self.s.human_front if view == "front" else self.s.human_back).read_bytes()
        base_seed = outfit.front_seed if view == "front" else outfit.back_seed
        brief = judge_brief(outfit, view)
        while len(still["attempts"]) < self.s.max_still_attempts:
            n = len(still["attempts"]) + 1
            if self.crash_after is not None and self.renders >= self.crash_after:
                raise Interrupted(f"simulated crash after {self.renders} renders")
            if self.spent_usd() > self.s.budget_usd:
                raise RuntimeError(f"budget ${self.s.budget_usd} reached before {outfit.id}")
            fix = still["attempts"][-1].get("fix", "") if still["attempts"] else ""
            prompt = dress_prompt(outfit, view, fix)
            seed = base_seed + n - 1
            attempt: dict[str, Any] = {"n": n, "seed": seed, "prompt": prompt}
            try:
                image, render_s = self.models.render(human, clothes, prompt, seed)
                self.renders += 1
                key = self.key(outfit.id, f"still-{view}-a{n}.png")
                self.store.put(key, image, "image/png")
                attempt |= {"key": key, "render_s": round(render_s, 2),
                            "sha256": hashlib.sha256(image).hexdigest()}
                usd = render_s / 3600 * self.s.qwen_usd_per_hour
                self.event(outfit.id, f"render-{view}", "done", attempt=n, s=round(render_s, 2),
                           usd=usd)
                result = self.models.judge(image, clothes, brief, record_id=outfit.id, view=view)
                judge_usd = (result.tokens_in * self.s.judge_usd_in_per_m
                             + result.tokens_out * self.s.judge_usd_out_per_m) / 1e6
                attempt |= {"verdict": result.verdict, "judge_s": round(result.seconds, 2),
                            "tokens_in": result.tokens_in, "tokens_out": result.tokens_out}
                if result.review:
                    attempt |= {"problems": result.review.problems, "fix": result.review.fix}
                self.event(outfit.id, f"judge-{view}", result.verdict, attempt=n,
                           s=round(result.seconds, 2), usd=judge_usd)
            except Interrupted:
                raise
            except Exception as e:  # one failed call costs an attempt, not the run
                attempt |= {"verdict": "ERROR", "error": f"{type(e).__name__}: {e}"[:300]}
                self.event(outfit.id, f"still-{view}", "error", attempt=n, error=attempt["error"])
            still["attempts"].append(attempt)
            if attempt["verdict"] == "PASS":
                still["verdict"], still["key"] = "PASS", attempt["key"]
            self.save(outfit.id)
            if still["verdict"] == "PASS":
                return True
        still["verdict"] = "RETRY"
        self.save(outfit.id)
        return False

    def stills(self, outfit: Outfit) -> None:
        st = self.state(outfit.id)
        if st["status"] in {"done", "rejected", "failed"}:
            self.event(outfit.id, "record", "skip", reason=st["status"])
            return
        ok = all([self.still(outfit, view) for view in VIEWS])  # noqa: C419 (run both views)
        if not ok:
            st["status"], st["finished_at"] = "rejected", now()
            st["reason"] = "a still got no PASS within the attempt limit"
        elif st["status"] == "pending":
            st["status"] = "stills_passed"
        self.save(outfit.id)

    # ---------------------------------------------------------------- video Job

    def videos(self) -> None:
        jobs_key = f"{self.prefix}/video/jobs.json"
        jobs: list[dict] = get_json(self.store, jobs_key) or []
        for job in jobs:  # resume: wait for a Job an earlier run started
            if job["state"] not in TERMINAL:
                self.wait(job, jobs, jobs_key)
        self.collect_clips(jobs)
        while True:
            ready = [o for o in self.outfits if self.state(o.id)["status"] == "stills_passed"
                     and gate(self.state(o.id)) is None]
            if not ready:
                return
            if len(jobs) >= MAX_VIDEO_JOBS:
                for o in ready:
                    self.fail(o.id, f"no clips after {MAX_VIDEO_JOBS} video Jobs")
                return
            estimate = (15 * 60 + len(ready) * 80) / 3600 * self.s.job_usd_per_hour
            if self.spent_usd() + estimate > self.s.budget_usd:
                for o in ready:
                    self.fail(o.id, f"budget: video Job ~${estimate:.2f} would pass the budget")
                return
            label = f"v{len(jobs) + 1}"
            items = [{"id": o.id, "front": self.state(o.id)["stills"]["front"]["key"],
                      "back": self.state(o.id)["stills"]["back"]["key"]} for o in ready]
            job_id = self.models.submit_video(self.prefix, label, items, SEED_A, SEED_B)
            job = {"label": label, "job_id": job_id, "items": [i["id"] for i in items],
                   "state": "SUBMITTED", "submitted_at": now()}
            jobs.append(job)
            put_json(self.store, jobs_key, jobs)  # the receipt, before any waiting
            for o in ready:
                self.event(o.id, "video", "submitted", job=job_id, label=label)
                self.save(o.id)
            self.wait(job, jobs, jobs_key)
            self.collect_clips(jobs)

    def wait(self, job: dict, jobs: list[dict], jobs_key: str) -> None:
        print(f"video Job {job['label']} {job['job_id']}: waiting", flush=True)
        while (state := self.models.video_state(job["job_id"])) not in TERMINAL:
            if state != job["state"]:
                print(f"  {state}", flush=True)
                job["state"] = state
                put_json(self.store, jobs_key, jobs)
            time.sleep(POLL_S)
        job["state"] = state
        job["seconds"] = round(self.models.video_seconds(job["job_id"]), 1)
        job["usd"] = job["seconds"] / 3600 * self.s.job_usd_per_hour
        job["finished_seen_at"] = now()
        put_json(self.store, jobs_key, jobs)
        print(f"video Job {job['label']}: {state}, {job['seconds']:.0f} s", flush=True)

    def collect_clips(self, jobs: list[dict]) -> None:
        """Mark the clips each finished Job wrote, and charge each record its share of the Job."""
        for job in jobs:
            if job["state"] not in TERMINAL:
                continue
            share = job.get("usd", 0.0) / max(len(job["items"]), 1)
            for record_id in job["items"]:
                st = self.state(record_id)
                if st["clips"] or any(e.get("job") == job["job_id"] and e["status"] != "submitted"
                                      for e in st["events"]):
                    continue
                a, b = self.key(record_id, "clipA.mp4"), self.key(record_id, "clipB.mp4")
                got = self.store.exists(a) and self.store.exists(b)
                if got:
                    st["clips"] = {"A": a, "B": b}
                    st["status"] = "clips_ready"
                self.event(record_id, "video", "done" if got else "missing", job=job["job_id"],
                           s=job.get("seconds", 0) / max(len(job["items"]), 1), usd=share)
                self.save(record_id)

    def fail(self, record_id: str, reason: str) -> None:
        st = self.state(record_id)
        st["status"], st["reason"], st["finished_at"] = "failed", reason, now()
        self.event(record_id, "record", "failed", reason=reason)
        self.save(record_id)

    # ---------------------------------------------------------------- turnaround

    def finish(self, outfit: Outfit) -> None:
        st = self.state(outfit.id)
        if st["status"] == "done":
            return
        if st["status"] != "clips_ready":
            return
        start = time.perf_counter()
        try:
            clip_a, clip_b = (self.store.get(st["clips"][c]) for c in ("A", "B"))
            frames = video.stitch(clip_a, clip_b)
            mp4, dropped = video.smooth(frames)
        except Exception as e:
            self.fail(outfit.id, f"stitch: {type(e).__name__}: {e}"[:300])
            return
        self.store.put(self.key(outfit.id, "turnaround.mp4"), mp4, "video/mp4")
        self.store.put(self.key(outfit.id, "turnaround-frames.png"), video.contact_sheet(frames),
                       "image/png")
        self.store.put(self.key(outfit.id, "collage.png"), collage(
            self.store.get(st["stills"]["front"]["key"]),
            self.store.get(st["stills"]["back"]["key"])), "image/png")
        st["turnaround"] = self.key(outfit.id, "turnaround.mp4")
        st["status"], st["finished_at"] = "done", now()
        self.event(outfit.id, "turnaround", "done", frames=len(frames), dropped=len(dropped),
                   s=round(time.perf_counter() - start, 2))
        self.save(outfit.id)

    # ---------------------------------------------------------------- the whole run

    def run(self) -> dict:
        put_json(self.store, f"{self.prefix}/run.json", {
            "run_id": self.run_id, "backend": self.models.name, "updated_at": now(),
            "records": [o.model_dump(mode="json") for o in self.outfits],
        })
        for outfit in self.outfits:
            print(f"{outfit.id}: stills", flush=True)
            self.stills(outfit)
        self.videos()
        for outfit in self.outfits:
            self.finish(outfit)
        from tryon_pipeline.report import build_report

        report = build_report(self.store, self.prefix, [o.id for o in self.outfits], self.s)
        put_json(self.store, f"{self.prefix}/report.json", report)
        return report


def collage(front: bytes, back: bytes) -> bytes:
    a, b = (Image.open(io.BytesIO(x)).convert("RGB") for x in (front, back))
    out = Image.new("RGB", (a.width + b.width, max(a.height, b.height)), "white")
    out.paste(a, (0, 0))
    out.paste(b, (a.width, 0))
    return png(out)


def cut_out(photo: Path) -> bytes:
    """rembg (BiRefNet) cutout on white, cropped to the clothes: week 1's cutout.py."""
    try:
        from rembg import new_session, remove
    except ImportError as e:
        raise RuntimeError(
            f"{photo.name} has no {photo.stem}-white.png next to it and rembg isn't installed: "
            "uv sync --extra cutout, or run with --cutout none"
        ) from e
    from PIL import ImageOps

    img = ImageOps.exif_transpose(Image.open(photo)).convert("RGB")
    img.thumbnail((2048, 2048))
    cut = remove(img, session=new_session("birefnet-general"))
    box = cut.getchannel("A").point(lambda a: 255 if a > 16 else 0).getbbox()
    if box is None:
        raise ValueError(f"{photo.name}: nothing found to cut out")
    pad = int(0.04 * max(box[2] - box[0], box[3] - box[1]))
    box = (max(box[0] - pad, 0), max(box[1] - pad, 0), min(box[2] + pad, cut.width),
           min(box[3] + pad, cut.height))
    white = Image.new("RGBA", cut.size, (255, 255, 255, 255))
    return png(Image.alpha_composite(white, cut).convert("RGB").crop(box))

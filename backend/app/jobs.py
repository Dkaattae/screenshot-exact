"""Generation jobs: created by POST .../generate, run in the background after the response.

The run is a fixed sequence of stages. Code decides the order and the limits; each model
answers only the one call it gets (see app/generation.py):

    for view in front, side, back:                       # one view at a time
        for attempt in 1..MAX_STILL_ATTEMPTS:
            reserve budget -> render -> file check -> judge (app/review.py)
            PASS -> next view | RETRY -> apply the judge's fix, try again | WEAK -> stop
    every view PASS -> reserve budget -> submit video (ticket) -> poll -> video file check

A view that never passes ends the job as failed, before any later GPU work. A video that
fails or times out leaves the job done: the stills are the result. Every step writes one
event to the job's trace (app/trace.py); `uv run python -m app.check_trace <job_id>` checks it.
"""

import io
import logging
import time
from dataclasses import dataclass
from typing import Any

from PIL import Image
from sqlalchemy.orm import Session, sessionmaker

from app import generation
from app.config import Settings
from app.generation import (
    GenerationNotImplemented,
    Models,
    Piece,
    TryOnRequest,
    uploaded_photo_key,
)
from app.models import Background, BodyProfile, DefaultBody, Item, Job, Outfit
from app.review import Rubric, UnparseableReply, Verdict, default_rubric, judge_prompt, map_verdict
from app.review import parse_reply as parse_judge_reply
from app.rules import outfit_item_ids, reused_layers
from app.schemas import VIEWS, View
from app.storage import FallbackStorage, StorageFolder
from app.trace import Tracer

logger = logging.getLogger(__name__)

# Caps live in code, not in a prompt.
MAX_STILL_ATTEMPTS = 3
MAX_VIDEO_ATTEMPTS = 2
JUDGE_PARSE_RETRIES = 2  # one format slip plus one more; a third points to a prompt problem
BASE_SEED = 7


class StopRun(Exception):
    """End the run early with a stop reason and a message for the user."""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason
        self.message = message


@dataclass
class Run:
    """Everything one job run needs."""

    db: Session
    job: Job
    models: Models
    storage: FallbackStorage
    settings: Settings
    tracer: Tracer
    guard: "BudgetGuard"
    rubric: Rubric
    outputs: StorageFolder


# ---------------------------------------------------------------------------
# Budget guard: reserve the estimate before each paid step, settle it after
# ---------------------------------------------------------------------------


class BudgetGuard:
    """An application guard on GPU spend per job, not a billing ceiling.

    Starts from what the job's trace has already spent, so a re-run keeps counting.
    """

    def __init__(self, tracer: Tracer, limit_usd: float) -> None:
        self.tracer = tracer
        self.limit_usd = limit_usd
        self.committed_usd = sum(
            e.cost_usd for e in tracer.events() if e.kind in ("tool_call", "ticket")
        )

    def reserve(self, step: str, estimate_usd: float, view: str | None = None) -> bool:
        if self.committed_usd + estimate_usd > self.limit_usd:
            self.tracer.emit(
                "budget",
                f"refuse:{step}",
                view=view,
                reasons=[
                    f"committed {self.committed_usd:.4f} + estimate {estimate_usd:.4f} "
                    f"> limit {self.limit_usd:.4f} USD"
                ],
            )
            return False
        self.committed_usd += estimate_usd
        self.tracer.emit(
            "budget", f"reserve:{step}", view=view, reasons=[f"estimate {estimate_usd:.4f} USD"]
        )
        return True

    def settle(self, step: str, estimate_usd: float, actual_usd: float, view: str | None = None):
        self.committed_usd += actual_usd - estimate_usd
        self.tracer.emit(
            "budget", f"settle:{step}", view=view, reasons=[f"actual {actual_usd:.4f} USD"]
        )


# ---------------------------------------------------------------------------
# Job creation
# ---------------------------------------------------------------------------


def _outfit_items(db: Session, user_id: str, state: dict) -> list[Item]:
    items = [db.get(Item, item_id) for item_id in outfit_item_ids(state)]
    # Items deleted since the outfit was saved are left out.
    return [item for item in items if item is not None and item.user_id == user_id]


def create_job(db: Session, outfit: Outfit) -> Job:
    previous = (
        db.query(Job)
        .filter_by(outfit_id=outfit.id, status="done")
        .order_by(Job.created_at.desc())
        .first()
    )
    items = _outfit_items(db, outfit.user_id, outfit.state)
    views = {
        view: {
            "status": "queued",
            "key": None,
            "inferred_item_ids": [i.id for i in items if uploaded_photo_key(i, view) is None],
            "attempts": 0,
            "verdict": None,
        }
        for view in VIEWS
    }
    job = Job(
        user_id=outfit.user_id,
        outfit_id=outfit.id,
        outfit_version=outfit.version,
        status="queued",
        views=views,
        layers=reused_layers(previous.state if previous else None, outfit.state),
        state=outfit.state,
        video={"status": "queued", "request_id": None, "key": None, "attempts": 0, "error": None},
    )
    db.add(job)
    db.commit()
    return job


# ---------------------------------------------------------------------------
# Inputs
# ---------------------------------------------------------------------------


def _body_key(db: Session, user_id: str, state: dict, view: str) -> str:
    body = state["body"]
    if body["kind"] == "user":
        source = db.query(BodyProfile).filter_by(user_id=user_id).one_or_none()
    else:
        source = db.get(DefaultBody, body["id"])
    if source is None:
        raise StopRun("error", "The outfit's body no longer exists.")
    return getattr(source, f"{view}_key")


def _background(db: Session, job: Job) -> Background:
    background = db.get(Background, job.state["background_id"])
    if background is None:
        raise StopRun("error", "The outfit's background no longer exists.")
    return background


def _set_view(run: Run, view: View, **changes: Any) -> None:
    views = dict(run.job.views)
    views[view] = {**views[view], **changes}
    run.job.views = views
    run.db.commit()


def _set_video(run: Run, **changes: Any) -> None:
    run.job.video = {**(run.job.video or {}), **changes}
    run.db.commit()


def _pieces(run: Run, items: list[Item], view: View) -> list[Piece]:
    """Each worn item's photo for this view, generating the ones the user didn't upload."""
    pieces = []
    for item in items:
        key = uploaded_photo_key(item, view)
        if key is None:
            estimate = run.settings.render_estimate_usd
            if not run.guard.reserve("infer_view", estimate, view):
                raise StopRun("budget_exhausted", _budget_message(run))
            started = time.monotonic()
            out = run.models.infer_item_view(item, view)
            key = run.outputs.write(f"{run.job.id}-{item.id}-{view}{out.extension}", out.data)
            run.tracer.emit(
                "tool_call",
                "infer_view",
                view=view,
                workload=out.workload,
                workload_id=out.model,
                t_gen_s=out.t_gen_s,
                wall_s=time.monotonic() - started,
                cost_usd=out.cost_usd,
                asset_key=key,
            )
            run.guard.settle("infer_view", estimate, out.cost_usd, view)
        pieces.append(Piece(item.id, item.slot, key, uploaded_photo_key(item, view) is None))
    return pieces


def judge_context(
    view: View, state: dict[str, Any], items: list[Item], background: Background
) -> dict[str, Any]:
    """What the rubric's `reads` fields refer to."""
    return {
        "view": view,
        "items": [{"slot": item.slot, "name": item.name} for item in items],
        "tucked": state["base"].get("tucked"),
        "outer_open": (state.get("outer") or {}).get("open"),
        "background": background.name,
    }


def _budget_message(run: Run) -> str:
    return f"The job would go over its budget of ${run.settings.job_budget_usd:.2f}."


# ---------------------------------------------------------------------------
# Stage 1: one still per view, judged, regenerated on RETRY
# ---------------------------------------------------------------------------


def still_file_ok(data: bytes) -> list[str]:
    """Reasons the still can't be used; empty if it's a readable image."""
    if not data:
        return ["empty file"]
    try:
        with Image.open(io.BytesIO(data)) as image:
            image.verify()
    except Exception as exc:  # Pillow raises several types for a broken image
        return [f"not a readable image: {exc}"]
    return []


def judge_still(
    run: Run, view: View, attempt: int, still: bytes, refs: list[bytes], context: dict, key: str
) -> Verdict | None:
    """Judge one still. Re-asks on an unparseable reply; None if it never parses."""
    prompt = judge_prompt(run.rubric, context)
    for i in range(1 + JUDGE_PARSE_RETRIES):
        ask = (
            prompt
            if i == 0
            else prompt + "\n\nYour last reply was not valid JSON for the "
            "schema. Reply with the JSON object only."
        )
        started = time.monotonic()
        call = run.models.judge(ask, [still, *refs])
        event = {
            "view": view,
            "attempt": attempt,
            "workload": "llm",
            "workload_id": call.model,
            "rubric_version": run.rubric.version,
            "judge_model": call.model,
            "tokens_in": call.tokens_in,
            "tokens_out": call.tokens_out,
            "cost_usd": call.cost_usd,
            "wall_s": time.monotonic() - started,
            "asset_key": key,
        }
        try:
            reply = parse_judge_reply(call.text)
        except UnparseableReply as exc:
            run.tracer.emit("judge", "judge", reasons=[f"unparseable: {exc}"], **event)
            continue
        verdict = map_verdict(reply, run.rubric)
        run.tracer.emit("judge", "judge", verdict=verdict.verdict, reasons=verdict.reasons, **event)
        return verdict
    return None


def make_still(run: Run, view: View, items: list[Item], background: Background) -> str:
    """Render, check and judge one view until it passes. Returns the passing still's key."""
    pieces = _pieces(run, items, view)
    refs = [run.storage.read(p.photo_key) for p in pieces]
    context = judge_context(view, run.job.state, items, background)
    body_key = _body_key(run.db, run.job.user_id, run.job.state, view)
    seed, suffix, key = BASE_SEED, "", None
    reasons: list[str] = []
    for attempt in range(1, MAX_STILL_ATTEMPTS + 1):
        _set_view(run, view, status="running", attempts=attempt)
        estimate = run.settings.render_estimate_usd
        if not run.guard.reserve("render", estimate, view):
            _set_view(run, view, status="failed")
            raise StopRun("budget_exhausted", _budget_message(run))
        started = time.monotonic()
        out = run.models.render(
            TryOnRequest(view, run.job.state, body_key, background.key, pieces, seed, suffix)
        )
        key = run.outputs.write(f"{run.job.id}-{view}-a{attempt}{out.extension}", out.data)
        run.tracer.emit(
            "tool_call",
            "render",
            view=view,
            attempt=attempt,
            workload=out.workload,
            workload_id=out.model,
            t_gen_s=out.t_gen_s,
            wall_s=time.monotonic() - started,
            cost_usd=out.cost_usd,
            asset_key=key,
        )
        run.guard.settle("render", estimate, out.cost_usd, view)
        _set_view(run, view, key=key)

        problems = still_file_ok(out.data)
        run.tracer.emit(
            "check", "still_file", view=view, attempt=attempt, asset_key=key, reasons=problems
        )
        if problems:
            reasons, seed = problems, seed + 1
            continue

        verdict = judge_still(run, view, attempt, out.data, refs, context, key)
        if verdict is None:
            _set_view(run, view, status="failed")
            raise StopRun("judge_unparseable", f"The {view} view couldn't be reviewed.")
        _set_view(run, view, verdict=verdict.verdict)
        if verdict.verdict == "PASS":
            _set_view(run, view, status="done")
            return key
        if verdict.verdict == "WEAK":
            _set_view(run, view, status="failed")
            raise StopRun(
                "weak", f"The {view} view couldn't be checked automatically; review it by hand."
            )
        # RETRY: apply the judge's fix. A retry always changes something: rendering the same
        # seed and prompt again would pay for the same image twice.
        reasons = verdict.reasons
        new_seed = seed + 1 if verdict.fix.change_seed else seed
        new_suffix = verdict.fix.prompt_suffix or suffix
        if (new_seed, new_suffix) == (seed, suffix):
            new_seed += 1
        seed, suffix = new_seed, new_suffix
    _set_view(run, view, status="failed")
    detail = f": {'; '.join(reasons)}" if reasons else ""
    raise StopRun(
        "attempts_exhausted",
        f"The {view} view didn't pass review after {MAX_STILL_ATTEMPTS} attempts{detail}",
    )


# ---------------------------------------------------------------------------
# Stage 2: the video, as a long-running request with a ticket
# ---------------------------------------------------------------------------


def video_file_ok(data: bytes) -> list[str]:
    """Reasons the video can't be used; empty if it looks like an MP4."""
    if not data:
        return ["empty file"]
    if data[4:8] != b"ftyp":
        return ["not an MP4 (no ftyp box)"]
    return []


def _wait_for_video(run: Run, request_id: str, estimate: float) -> str:
    """Poll until the request ends. Returns "completed", "failed" or "timeout"."""
    deadline = time.monotonic() + run.settings.video_max_wait_s
    started = time.monotonic()
    while True:
        status = run.models.video_status(request_id)
        if status.status != "pending":
            break
        if time.monotonic() >= deadline:
            # Don't resubmit: the request may still be running and billing.
            run.tracer.emit(
                "ticket",
                "timeout",
                request_id=request_id,
                workload_id=run.models.video_model,
                wall_s=time.monotonic() - started,
                reasons=[f"still pending after {run.settings.video_max_wait_s:.0f} s"],
            )
            _set_video(run, status="timeout", error="The video took too long.")
            return "timeout"
        generation.wait(run.settings.video_poll_s)
    common = {
        "request_id": request_id,
        "workload": "endpoint",
        "workload_id": run.models.video_model,
        "t_gen_s": status.t_gen_s,
        "wall_s": time.monotonic() - started,
        "cost_usd": status.cost_usd,
    }
    run.guard.settle("video", estimate, status.cost_usd)
    if status.status == "failed":
        run.tracer.emit("ticket", "failed", reasons=[status.error or "failed"], **common)
        _set_video(run, status="failed", error=status.error or "The video failed.")
        return "failed"
    data = run.models.video_content(request_id)
    key = run.outputs.write(f"{run.job.id}-video-{request_id}.mp4", data)
    run.tracer.emit("ticket", "completed", asset_key=key, **common)
    problems = video_file_ok(data)
    run.tracer.emit("check", "video_file", asset_key=key, reasons=problems)
    if problems:
        _set_video(run, status="failed", error="; ".join(problems))
        return "failed"
    _set_video(run, status="done", key=key, error=None)
    return "completed"


def make_video(run: Run) -> str:
    """Turn the three passing stills into the turnaround video. Returns the stop reason."""
    video = run.job.video or {}
    if video.get("status") == "done":
        return "done"
    if video.get("status") == "submitting":
        # A crash between saving the intent and saving the request id: the request may exist.
        # Don't pay for it twice; a person checks the video server.
        _set_video(run, status="failed", error="Lost track of the video request.")
        return "video_failed"
    stills = {view: run.storage.read(run.job.views[view]["key"]) for view in VIEWS}
    estimate = run.settings.video_estimate_usd
    while True:
        video = run.job.video or {}
        if video.get("status") == "pending" and video.get("request_id"):
            request_id = video["request_id"]  # resume: poll the request we already paid for
        else:
            if video.get("attempts", 0) >= MAX_VIDEO_ATTEMPTS:
                return "video_failed"
            if not run.guard.reserve("video", estimate):
                _set_video(run, status="skipped", error=_budget_message(run))
                return "budget_exhausted"
            _set_video(run, status="submitting", attempts=video.get("attempts", 0) + 1)
            started = time.monotonic()
            request_id = run.models.submit_video(stills, user=run.job.id)
            _set_video(run, status="pending", request_id=request_id)
            run.tracer.emit(
                "tool_call",
                "video_submit",
                workload="endpoint",
                workload_id=run.models.video_model,
                request_id=request_id,
                wall_s=time.monotonic() - started,
            )
            run.tracer.emit("ticket", "pending", request_id=request_id)
        outcome = _wait_for_video(run, request_id, estimate)
        if outcome == "completed":
            return "done"
        if outcome == "timeout":
            return "video_failed"


# ---------------------------------------------------------------------------
# The run
# ---------------------------------------------------------------------------


def run_job(
    make_session: sessionmaker,
    job_id: str,
    models: Models,
    storage: FallbackStorage,
    settings: Settings,
    rubric: Rubric | None = None,
) -> None:
    with make_session() as db:
        job = db.get(Job, job_id)
        if job is None:
            return
        tracer = Tracer(db, job.id)
        run = Run(
            db=db,
            job=job,
            models=models,
            storage=storage,
            settings=settings,
            tracer=tracer,
            guard=BudgetGuard(tracer, settings.job_budget_usd),
            rubric=rubric or default_rubric(),
            outputs=storage.output_folder(job.user_id),
        )
        job.status = "running"
        db.commit()
        started = time.monotonic()
        try:
            background = _background(db, job)
            items = _outfit_items(db, job.user_id, job.state)
            for view in VIEWS:
                if job.views[view]["status"] != "done":
                    make_still(run, view, items, background)
            reason = make_video(run)
            job.status = "done"
        except StopRun as stop:
            reason = stop.reason
            _fail(job, stop.message)
        except GenerationNotImplemented as exc:
            reason = "error"
            _fail(job, str(exc))
        except Exception:
            logger.exception("Generation job %s failed", job_id)
            db.rollback()
            reason = "error"
            _fail(job, "The try-on could not be generated. Please try again.")
        job.total_ms = int((time.monotonic() - started) * 1000)
        job.stop_reason = reason
        job.cost_usd = round(sum(e.cost_usd for e in tracer.events()), 6)
        db.commit()
        tracer.stop(reason, reasons=[job.error] if job.error else [])


def _fail(job: Job, message: str) -> None:
    job.status = "failed"
    job.error = message
    job.views = {
        view: result if result["status"] == "done" else {**result, "status": "failed"}
        for view, result in job.views.items()
    }
    if (job.video or {}).get("status") in ("queued", None):
        job.video = {**(job.video or {}), "status": "skipped"}

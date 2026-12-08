"""The job trace: one JobEvent row per step, the contract every trace must meet, and totals.

Event kinds:

    tool_call  a paid or potentially paid model call: infer_view, render, video_submit
    judge      one judge verdict on one still (carries verdict, rubric_version, judge_model)
    check      a deterministic gate (still_file, video_file) or the run's end (run_end)
    ticket     the video request's life: pending, completed, failed, timeout
    budget     reserve, settle or refuse an estimated GPU cost

`check()` is what app/check_trace.py runs; tests run it on every job they finish.
"""

import json
from collections import Counter, defaultdict
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from app.models import JobEvent, new_id

Kind = Literal["tool_call", "judge", "check", "ticket", "budget"]
PAID_KINDS = ("tool_call", "judge", "ticket")

STOP_REASONS = (
    "done",  # every still passed and the video was made
    "video_failed",  # every still passed; the video failed or timed out (stills are the result)
    "attempts_exhausted",  # a still never passed within the attempt cap
    "budget_exhausted",  # the next paid step would go over the job's budget
    "judge_unparseable",  # the judge never returned valid JSON
    "weak",  # the judge couldn't assess a still; a person has to look
    "error",  # an exception: not implemented, a model error, a missing input
)


class Event(BaseModel):
    """One trace event. Same fields as the JobEvent row."""

    model_config = ConfigDict(extra="forbid", from_attributes=True)

    id: str = Field(default_factory=new_id)
    job_id: str
    seq: int
    ts: datetime = Field(default_factory=lambda: datetime.now(UTC))
    kind: Kind
    name: str
    view: str | None = None
    attempt: int | None = None
    workload: Literal["endpoint", "job", "llm", "none"] = "none"
    workload_id: str | None = None
    request_id: str | None = None
    verdict: Literal["PASS", "RETRY", "WEAK"] | None = None
    rubric_version: str | None = None
    judge_model: str | None = None
    reasons: list[str] | None = None
    stop_reason: str | None = None
    t_gen_s: float | None = None
    wall_s: float = 0.0
    tokens_in: int | None = None
    tokens_out: int | None = None
    cost_usd: float = 0.0
    asset_key: str | None = None


class Tracer:
    """Writes a job's events to the job_events table, one commit each."""

    def __init__(self, db: Session, job_id: str) -> None:
        self.db = db
        self.job_id = job_id
        last = db.query(JobEvent.seq).filter_by(job_id=job_id).order_by(JobEvent.seq.desc()).first()
        self._seq = last[0] if last else 0

    def emit(self, kind: Kind, name: str, **fields: Any) -> Event:
        self._seq += 1
        event = Event(job_id=self.job_id, seq=self._seq, kind=kind, name=name, **fields)
        self.db.add(JobEvent(**event.model_dump()))
        self.db.commit()
        return event

    def stop(self, reason: str, **fields: Any) -> Event:
        assert reason in STOP_REASONS, reason
        return self.emit("check", "run_end", stop_reason=reason, **fields)

    def events(self) -> list[Event]:
        return load_events(self.db, self.job_id)


def load_events(db: Session, job_id: str) -> list[Event]:
    rows = db.query(JobEvent).filter_by(job_id=job_id).order_by(JobEvent.seq).all()
    return [Event.model_validate(row) for row in rows]


def check(events: list[Event], max_still_attempts: int, max_video_attempts: int) -> list[str]:
    """Every contract violation in a trace; an empty list means it passes."""
    problems: list[str] = []
    seen_ids: set[str] = set()
    passed_views: set[str] = set()
    attempts: dict[str, set[int]] = defaultdict(set)
    submits = 0
    last_seq = 0
    for e in events:
        where = f"#{e.seq} {e.kind} {e.name}"
        if e.id in seen_ids:
            problems.append(f"{where}: duplicate id")
        if e.seq <= last_seq:
            problems.append(f"{where}: seq does not increase")
        if e.cost_usd < 0:
            problems.append(f"{where}: negative cost")
        if e.cost_usd and e.kind not in PAID_KINDS:
            problems.append(f"{where}: {e.kind} events cost nothing")
        if e.kind == "ticket" and e.cost_usd and e.name not in ("completed", "failed"):
            problems.append(f"{where}: a video is charged once, on completed or failed")
        if e.stop_reason and e.stop_reason not in STOP_REASONS:
            problems.append(f"{where}: unknown stop_reason {e.stop_reason!r}")
        if e.stop_reason and e.name != "run_end":
            problems.append(f"{where}: stop_reason is for the run_end event")
        if e.kind == "judge":
            if e.rubric_version is None or e.judge_model is None or e.reasons is None:
                problems.append(f"{where}: judge needs rubric_version, judge_model, reasons")
            if e.view is None or e.attempt is None:
                problems.append(f"{where}: judge needs view and attempt")
            if e.verdict == "PASS" and e.view:
                passed_views.add(e.view)
        elif e.verdict or e.rubric_version:
            problems.append(f"{where}: verdict and rubric_version are for judge events")
        if e.kind == "tool_call" and e.name == "render":
            if e.view is None or e.attempt is None:
                problems.append(f"{where}: render needs view and attempt")
            else:
                attempts[e.view].add(e.attempt)
                if e.view in passed_views:
                    problems.append(f"{where}: rendered {e.view} again after it passed")
        if e.kind == "tool_call" and e.name == "video_submit":
            submits += 1
            missing = {"front", "side", "back"} - passed_views
            if missing:
                problems.append(f"{where}: video submitted before {sorted(missing)} passed")
        seen_ids.add(e.id)
        last_seq = e.seq
    for view, tried in attempts.items():
        if max(tried) > max_still_attempts:
            problems.append(f"{view}: {max(tried)} attempts, cap is {max_still_attempts}")
    if submits > max_video_attempts:
        problems.append(f"video: {submits} submits, cap is {max_video_attempts}")
    ends = [e for e in events if e.name == "run_end"]
    if len(ends) != 1:
        problems.append(f"expected exactly one run_end, found {len(ends)}")
    elif events[-1].name != "run_end":
        problems.append("run_end is not the last event")
    return problems


def summarize(events: list[Event]) -> dict[str, Any]:
    """Totals for one job: cost by step and by view, attempts, verdicts, wall time."""
    cost_by_step: dict[str, float] = defaultdict(float)
    cost_by_view: dict[str, float] = defaultdict(float)
    attempts: dict[str, int] = {}
    for e in events:
        if e.cost_usd:
            cost_by_step[f"{e.kind}:{e.name}"] += e.cost_usd
            cost_by_view[e.view or ("video" if e.kind == "ticket" else "-")] += e.cost_usd
        if e.kind == "tool_call" and e.name == "render" and e.view and e.attempt:
            attempts[e.view] = max(attempts.get(e.view, 0), e.attempt)
    end = next((e for e in reversed(events) if e.name == "run_end"), None)
    return {
        "job_id": events[0].job_id if events else None,
        "stop_reason": end.stop_reason if end else None,
        "events": len(events),
        "cost_usd": round(sum(e.cost_usd for e in events), 6),
        "cost_by_step": {k: round(v, 6) for k, v in sorted(cost_by_step.items())},
        "cost_by_view": {k: round(v, 6) for k, v in sorted(cost_by_view.items())},
        "still_attempts": attempts,
        "verdicts": dict(Counter(e.verdict for e in events if e.verdict)),
        "tokens_in": sum(e.tokens_in or 0 for e in events),
        "tokens_out": sum(e.tokens_out or 0 for e in events),
        "wall_s": round(sum(e.wall_s for e in events), 3),
    }


def to_jsonl(events: list[Event]) -> str:
    return "".join(json.dumps(e.model_dump(mode="json")) + "\n" for e in events)

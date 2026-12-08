"""The reviewer: judge one try-on still against a versioned rubric.

The judge model only scores criteria and suggests a fix. Code decides the verdict
(`map_verdict`), so a reply like "everything fails, verdict PASS" can't open the video gate.

    PASS   every still criterion is met          -> keep this still
    RETRY  a must-have criterion scored below 1  -> render again with the judge's fix
    WEAK   the judge couldn't assess a criterion -> stop; a person has to look
"""

import json
from functools import cache
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, Field, ValidationError

RUBRIC_PATH = Path(__file__).with_name("rubric.yaml")

VerdictName = Literal["PASS", "RETRY", "WEAK"]


class Criterion(BaseModel):
    id: str
    reads: list[str]  # the job-context fields this criterion needs
    question: str
    must_have: bool
    scope: Literal["still", "video_only"]
    pass_example: str
    fail_example: str


class Rubric(BaseModel):
    version: str
    criteria: list[Criterion]

    @property
    def still_criteria(self) -> list[Criterion]:
        return [c for c in self.criteria if c.scope == "still"]

    @classmethod
    def from_yaml(cls, path: Path) -> "Rubric":
        return cls.model_validate(yaml.safe_load(path.read_text()))


@cache
def default_rubric() -> Rubric:
    return Rubric.from_yaml(RUBRIC_PATH)


class CriterionResult(BaseModel):
    id: str
    score: Literal[0, 0.5, 1]
    assessable: bool  # false when the still can't show it
    note: str = ""


class Fix(BaseModel):
    change_seed: bool = True
    prompt_suffix: str | None = None


class JudgeReply(BaseModel):
    """What the judge model must return, as JSON."""

    criteria: list[CriterionResult]
    reasons: list[str] = Field(default_factory=list)
    fix: Fix = Field(default_factory=Fix)


class Verdict(BaseModel):
    verdict: VerdictName
    score: float
    criteria: list[CriterionResult]
    reasons: list[str]
    fix: Fix
    rubric_version: str


def map_verdict(reply: JudgeReply, rubric: Rubric) -> Verdict:
    """Missing or unassessable criterion -> WEAK; a must-have below 1 -> RETRY; else PASS."""
    wanted = {c.id: c for c in rubric.still_criteria}
    results = [r for r in reply.criteria if r.id in wanted]
    if {r.id for r in results} != set(wanted) or not all(r.assessable for r in results):
        verdict: VerdictName = "WEAK"
    elif any(wanted[r.id].must_have and r.score < 1 for r in results):
        verdict = "RETRY"
    else:
        verdict = "PASS"
    return Verdict(
        verdict=verdict,
        score=sum(r.score for r in results) / max(len(results), 1),
        criteria=results,
        reasons=reply.reasons,
        fix=reply.fix,
        rubric_version=rubric.version,
    )


def judge_prompt(rubric: Rubric, context: dict[str, Any]) -> str:
    """The judge's instructions: the job context, the still criteria and the reply schema.

    The first image sent with this prompt is the still; any later images are the garment
    reference photos, in the order of `context["items"]`.
    """
    lines = [
        "You review one generated try-on photo against what was asked. Be strict.",
        "The first image is the generated photo. Any later images are the reference photos "
        "of the garments, in the order listed under items.",
        f"Context: {json.dumps(context, sort_keys=True)}",
        "Criteria:",
    ]
    for c in rubric.still_criteria:
        fields = ", ".join(f"{f}={json.dumps(context.get(f))}" for f in c.reads) or "none"
        lines.append(
            f"- {c.id}: {c.question} (reads: {fields}). "
            f"Pass: {c.pass_example}. Fail: {c.fail_example}."
        )
    lines += [
        "Score each criterion 0, 0.5 or 1. Set assessable=false if the photo can't show it.",
        "In fix, say whether to change the seed and give a short prompt_suffix that would "
        "correct the failures, or null.",
        "Reply with JSON only, matching this schema:",
        json.dumps(JudgeReply.model_json_schema()),
    ]
    return "\n".join(lines)


class UnparseableReply(ValueError):
    pass


def parse_reply(text: str) -> JudgeReply:
    """Parse the judge's JSON, tolerating a ```json fence around it."""
    body = text.strip().removeprefix("```json").removeprefix("```").removesuffix("```")
    try:
        return JudgeReply.model_validate_json(body.strip())
    except ValidationError as exc:
        raise UnparseableReply(exc.errors()[0]["msg"]) from exc

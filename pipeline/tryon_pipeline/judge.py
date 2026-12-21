"""The still judge (week 2, lesson 2.4) and the gate in front of the video (no PASS, no video)."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, model_validator

INSTRUCTIONS = (
    "You review try-on photos against a brief. Image 1 is the try-on, image 2 the clothes it must "
    "match. PASS only if everything under Must show is clearly visible and nothing under Must "
    "not show appears. Otherwise RETRY, list the problems and say how to change the prompt."
)


class Review(BaseModel):
    verdict: Literal["PASS", "RETRY"]
    problems: list[str]
    fix: str

    @model_validator(mode="after")
    def retry_says_what_to_change(self):
        if self.verdict == "RETRY" and not (self.problems and self.fix.strip()):
            raise ValueError("A RETRY needs at least one problem and a fix for the prompt.")
        return self


class JudgeResult(BaseModel):
    review: Review | None  # None: the judge's answer couldn't be parsed
    tokens_in: int = 0
    tokens_out: int = 0
    seconds: float = 0.0
    error: str | None = None

    @property
    def verdict(self) -> str:
        return self.review.verdict if self.review else "UNPARSEABLE"


def gate(state: dict) -> str | None:
    """Why this record can't go to the video Job, or None if it can.

    Plain code over the saved state, so the rule doesn't depend on any model's word: both
    stills must have a PASS from the judge, and the record must not have its clips yet.
    """
    if state.get("clips"):
        return "already has its clips"
    for view in ("front", "back"):
        still = state.get("stills", {}).get(view)
        if not still or still.get("verdict") != "PASS":
            return f"the {view} still has no PASS"
    return None


def make_live_judge(api_key: str, base_url: str, model: str):
    """A PydanticAI agent on Token Factory that returns a Review (week 3's Gemma fix included)."""
    from pydantic_ai import Agent, PromptedOutput
    from pydantic_ai.models.openai import OpenAIChatModel
    from pydantic_ai.providers.openai import OpenAIProvider

    llm = OpenAIChatModel(model, provider=OpenAIProvider(base_url=base_url, api_key=api_key))
    response_format = {
        "type": "json_schema",
        "json_schema": {"name": "review", "schema": Review.model_json_schema()},
    }
    # Gemma 3 on Token Factory refuses two system messages, so one template carries both.
    template = (
        f"{INSTRUCTIONS}\n\nAlways respond with a JSON object that's compatible with this schema:"
        "\n\n{schema}\n\nDon't include any text or Markdown fencing before or after."
    )
    return Agent(
        llm,
        name="still_judge",
        output_type=PromptedOutput(Review, template=template),
        model_settings={"temperature": 0, "extra_body": {"response_format": response_format}},
    )

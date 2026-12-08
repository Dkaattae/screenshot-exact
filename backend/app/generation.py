"""The models a job calls, behind one interface.

`Models` is what app/jobs.py calls. Which models sit behind it is chosen once, at startup,
by `make_models(settings)`:

    TRYON_GENERATION_BACKEND=none  (default) every model raises GenerationNotImplemented
    TRYON_GENERATION_BACKEND=fake  placeholder images and video, a judge that passes, no network

With TRYON_JUDGE_API_KEY set, the judge is a vision model on Nebius Token Factory (any
OpenAI-compatible API), whatever the backend. The render and video models plug in here once
the experiments in roadmap.md pick them: implement `Models` and add it to `make_models`.

Models never decide what runs next. app/jobs.py fixes the order (render, judge, video) and
the limits; a model only answers the one call it gets.
"""

import base64
import io
import json
import time
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

from PIL import Image, ImageDraw

from app.config import Settings
from app.models import Item
from app.review import Rubric, default_rubric
from app.schemas import View


class GenerationNotImplemented(NotImplementedError):
    pass


@dataclass(frozen=True)
class Piece:
    item_id: str
    slot: str
    photo_key: str
    inferred: bool


@dataclass(frozen=True)
class TryOnRequest:
    view: View
    state: dict[str, Any]
    body_key: str
    background_key: str
    pieces: list[Piece]
    seed: int = 7
    # Added by the judge's fix on a retry, e.g. "keep the stripes on the shirt".
    prompt_suffix: str = ""


@dataclass(frozen=True)
class Generated:
    """One generated file and what it took to make it."""

    data: bytes
    extension: str  # ".png", ".jpg" or ".mp4"
    model: str
    workload: Literal["endpoint", "job", "llm", "none"] = "endpoint"
    t_gen_s: float | None = None
    cost_usd: float = 0.0


@dataclass(frozen=True)
class JudgeCall:
    text: str  # the raw reply; app/review.py parses it
    model: str
    tokens_in: int | None = None
    tokens_out: int | None = None
    cost_usd: float = 0.0


@dataclass(frozen=True)
class VideoStatus:
    status: Literal["pending", "completed", "failed"]
    error: str | None = None
    t_gen_s: float | None = None
    cost_usd: float = 0.0  # charged once, when completed or failed


class Models(Protocol):
    video_model: str

    def infer_item_view(self, item: Item, view: View) -> Generated:
        """Generate the unseen view of an item from its uploaded photos."""
        ...

    def render(self, request: TryOnRequest) -> Generated:
        """Render the outfit on the body for one view."""
        ...

    def judge(self, prompt: str, images: list[bytes]) -> JudgeCall:
        """Score a still. images[0] is the still; the rest are garment references."""
        ...

    def submit_video(self, stills: dict[View, bytes], user: str) -> str:
        """Start the turnaround video. Returns the model server's request id.

        `user` is the job id: the server stores it with the request, so a lost request id
        can be found again instead of submitting twice.
        """
        ...

    def video_status(self, request_id: str) -> VideoStatus: ...

    def video_content(self, request_id: str) -> bytes: ...


# ---------------------------------------------------------------------------
# Not implemented: the default until the experiments pick the models
# ---------------------------------------------------------------------------


class NotImplementedModels:
    video_model = "none"

    def infer_item_view(self, item: Item, view: View) -> Generated:
        raise GenerationNotImplemented("Inferring item views is not implemented yet.")

    def render(self, request: TryOnRequest) -> Generated:
        raise GenerationNotImplemented("Image generation is not implemented yet.")

    def judge(self, prompt: str, images: list[bytes]) -> JudgeCall:
        raise GenerationNotImplemented("The judge is not configured. Set TRYON_JUDGE_API_KEY.")

    def submit_video(self, stills: dict[View, bytes], user: str) -> str:
        raise GenerationNotImplemented("Video generation is not implemented yet.")

    def video_status(self, request_id: str) -> VideoStatus:
        raise GenerationNotImplemented("Video generation is not implemented yet.")

    def video_content(self, request_id: str) -> bytes:
        raise GenerationNotImplemented("Video generation is not implemented yet.")


# ---------------------------------------------------------------------------
# Fake: placeholder files and a scripted judge, for local runs and tests
# ---------------------------------------------------------------------------

# The smallest bytes that pass the video file check: an MP4 `ftyp` box.
FAKE_MP4 = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + b"\x00" * 32
STILL_SIZE = (768, 1152)  # 2:3 portrait, the collage's panel shape


def placeholder_png(text: str, size: tuple[int, int] = STILL_SIZE) -> bytes:
    image = Image.new("RGB", size, (236, 232, 226))
    ImageDraw.Draw(image).text((24, 24), text, fill=(40, 40, 40))
    out = io.BytesIO()
    image.save(out, "PNG")
    return out.getvalue()


def judge_reply(
    rubric: Rubric,
    score: float = 1,
    *,
    assessable: bool = True,
    change_seed: bool = True,
    suffix: str | None = None,
) -> str:
    """A judge reply scoring every still criterion the same. For the fake judge and tests."""
    return json.dumps(
        {
            "criteria": [
                {"id": c.id, "score": score, "assessable": assessable, "note": "scripted"}
                for c in rubric.still_criteria
            ],
            "reasons": [] if score == 1 else ["scripted: a garment detail is wrong"],
            "fix": {"change_seed": change_seed, "prompt_suffix": suffix},
        }
    )


@dataclass
class FakeModels:
    """No network. `judge_replies` are returned in order; once used up, the judge passes.

    `video_outcomes` are the final statuses of successive video requests ("completed",
    "failed" or "pending" for one that never finishes); once used up, videos complete.
    """

    judge_replies: list[str] = field(default_factory=list)
    video_outcomes: list[str] = field(default_factory=list)
    render_cost_usd: float = 0.0
    video_cost_usd: float = 0.0
    video_model: str = "fake-video"
    calls: list[str] = field(default_factory=list)
    _videos: dict[str, str] = field(default_factory=dict)

    def infer_item_view(self, item: Item, view: View) -> Generated:
        self.calls.append(f"infer_item_view:{item.name}:{view}")
        return Generated(placeholder_png(f"{item.name} {view}"), ".png", "fake-image", "none")

    def render(self, request: TryOnRequest) -> Generated:
        self.calls.append(f"render:{request.view}:seed{request.seed}")
        text = f"{request.view} seed={request.seed} {request.prompt_suffix}".strip()
        return Generated(
            placeholder_png(text), ".png", "fake-image", "none", 0.0, self.render_cost_usd
        )

    def judge(self, prompt: str, images: list[bytes]) -> JudgeCall:
        self.calls.append("judge")
        text = self.judge_replies.pop(0) if self.judge_replies else judge_reply(default_rubric())
        return JudgeCall(text, "fake-judge", tokens_in=0, tokens_out=0)

    def submit_video(self, stills: dict[View, bytes], user: str) -> str:
        self.calls.append("submit_video")
        request_id = f"video-{len(self._videos) + 1}"
        self._videos[request_id] = (
            self.video_outcomes.pop(0) if self.video_outcomes else ("completed")
        )
        return request_id

    def video_status(self, request_id: str) -> VideoStatus:
        outcome = self._videos[request_id]
        if outcome == "completed":
            return VideoStatus("completed", t_gen_s=0.0, cost_usd=self.video_cost_usd)
        if outcome == "failed":
            return VideoStatus("failed", error="scripted failure", cost_usd=self.video_cost_usd)
        return VideoStatus("pending")

    def video_content(self, request_id: str) -> bytes:
        return FAKE_MP4


# ---------------------------------------------------------------------------
# The judge on Token Factory: an OpenAI-compatible vision model
# ---------------------------------------------------------------------------


def _media_type(data: bytes) -> str:
    if data.startswith(b"\x89PNG"):
        return "image/png"
    if data.startswith(b"RIFF"):
        return "image/webp"
    return "image/jpeg"


@dataclass
class TokenFactoryJudge:
    base_url: str
    api_key: str
    model: str
    price_in_per_m: float = 0.0  # USD per 1M tokens, from the pricing page on the day
    price_out_per_m: float = 0.0
    timeout_s: float = 120.0

    def judge(self, prompt: str, images: list[bytes]) -> JudgeCall:
        content: list[dict[str, Any]] = [{"type": "text", "text": prompt}]
        for data in images:
            url = f"data:{_media_type(data)};base64,{base64.b64encode(data).decode()}"
            content.append({"type": "image_url", "image_url": {"url": url}})
        body = {
            "model": self.model,
            "temperature": 0,
            "messages": [{"role": "user", "content": content}],
        }
        reply = self._post(body)
        usage = reply.get("usage") or {}
        tokens_in, tokens_out = usage.get("prompt_tokens"), usage.get("completion_tokens")
        cost = (
            (tokens_in or 0) * self.price_in_per_m + (tokens_out or 0) * self.price_out_per_m
        ) / 1e6
        return JudgeCall(
            text=reply["choices"][0]["message"]["content"] or "",
            model=reply.get("model", self.model),
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            cost_usd=cost,
        )

    def _post(self, body: dict[str, Any]) -> dict[str, Any]:
        request = urllib.request.Request(
            self.base_url.rstrip("/") + "/chat/completions",
            data=json.dumps(body).encode(),
            headers={"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=self.timeout_s) as response:
            return json.loads(response.read())


class WithJudge:
    """Any Models, with its judge replaced."""

    def __init__(self, models: Models, judge: TokenFactoryJudge) -> None:
        self._models = models
        self._judge = judge

    def judge(self, prompt: str, images: list[bytes]) -> JudgeCall:
        return self._judge.judge(prompt, images)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._models, name)


def make_models(settings: Settings) -> Models:
    models: Models = (
        FakeModels() if settings.generation_backend == "fake" else (NotImplementedModels())
    )
    if settings.judge_api_key:
        judge = TokenFactoryJudge(
            settings.judge_base_url,
            settings.judge_api_key,
            settings.judge_model,
            settings.judge_price_in_per_m,
            settings.judge_price_out_per_m,
        )
        return WithJudge(models, judge)  # type: ignore[return-value]
    return models


def uploaded_photo_key(item: Item, view: View) -> str | None:
    """The photo the user uploaded for this view. Items never have a side photo."""
    if view == "front":
        return item.front_key
    if view == "back":
        return item.back_key
    return None


def wait(seconds: float) -> None:
    """time.sleep, as a seam tests can replace."""
    time.sleep(seconds)

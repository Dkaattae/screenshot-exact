"""The ordered loop: render -> judge -> retry within caps -> video, and its trace."""

import json

import pytest

from app import check_trace, generation
from app.generation import FakeModels, TokenFactoryJudge, judge_reply
from app.jobs import MAX_STILL_ATTEMPTS, MAX_VIDEO_ATTEMPTS
from app.models import Job
from app.review import CriterionResult, Fix, JudgeReply, default_rubric, map_verdict
from app.trace import Event, check, load_events, to_jsonl

RUBRIC = default_rubric()
PASS = judge_reply(RUBRIC, 1)
RETRY = judge_reply(RUBRIC, 0, suffix="keep the stripes on the shirt")
WEAK = judge_reply(RUBRIC, 0.5, assessable=False)


def run(client, auth, outfit, models: FakeModels) -> tuple[Job, list[Event]]:
    client.app.state.models = models
    response = client.post(f"/users/me/outfits/{outfit['id']}/generate", headers=auth)
    assert response.status_code == 202, response.text
    with client.app.state.sessionmaker() as db:
        job = db.get(Job, response.json()["job_id"])
        events = load_events(db, job.id)
    assert check(events, MAX_STILL_ATTEMPTS, MAX_VIDEO_ATTEMPTS) == []
    return job, events


def renders(models: FakeModels) -> list[str]:
    return [c for c in models.calls if c.startswith("render") or c == "submit_video"]


def test_happy_path_runs_in_order_and_makes_the_video(client, auth, outfit):
    models = FakeModels()
    job, events = run(client, auth, outfit, models)
    assert job.status == "done" and job.stop_reason == "done"
    assert renders(models) == [
        "render:front:seed7",
        "render:side:seed7",
        "render:back:seed7",
        "submit_video",
    ]
    assert job.video["status"] == "done" and job.video["key"].endswith(".mp4")
    assert [v["verdict"] for v in job.views.values()] == ["PASS"] * 3
    assert events[-1].name == "run_end"
    assert {e.rubric_version for e in events if e.kind == "judge"} == {RUBRIC.version}


def test_retry_applies_the_judges_fix_and_recovers(client, auth, outfit):
    models = FakeModels(judge_replies=[RETRY, PASS])
    job, _ = run(client, auth, outfit, models)
    assert job.status == "done"
    assert renders(models)[:2] == ["render:front:seed7", "render:front:seed8"]
    assert job.views["front"]["attempts"] == 2


def test_a_view_that_never_passes_stops_before_later_gpu_work(client, auth, outfit):
    models = FakeModels(judge_replies=[RETRY] * MAX_STILL_ATTEMPTS)
    job, events = run(client, auth, outfit, models)
    assert job.status == "failed" and job.stop_reason == "attempts_exhausted"
    assert "front view didn't pass review after 3 attempts" in job.error
    assert renders(models) == [f"render:front:seed{s}" for s in (7, 8, 9)]
    assert job.video["status"] == "skipped"
    assert sum(e.name == "render" for e in events) == MAX_STILL_ATTEMPTS


def test_a_retry_that_changes_nothing_still_moves_the_seed(client, auth, outfit):
    unchanged = judge_reply(RUBRIC, 0, change_seed=False)
    models = FakeModels(judge_replies=[unchanged, PASS])
    run(client, auth, outfit, models)
    assert renders(models)[:2] == ["render:front:seed7", "render:front:seed8"]


def test_weak_stops_for_a_person(client, auth, outfit):
    job, _ = run(client, auth, outfit, FakeModels(judge_replies=[WEAK]))
    assert job.status == "failed" and job.stop_reason == "weak"


def test_unparseable_judge_is_asked_again_then_gives_up(client, auth, outfit):
    job, _ = run(client, auth, outfit, FakeModels(judge_replies=["looks great!", PASS]))
    assert job.status == "done"
    job, events = run(client, auth, outfit, FakeModels(judge_replies=["nope"] * 3))
    assert job.stop_reason == "judge_unparseable"
    assert sum(e.kind == "judge" for e in events) == 3


def test_budget_refuses_before_the_gpu_call(client, auth, outfit):
    client.app.state.settings.job_budget_usd = 0.001
    models = FakeModels()
    job, events = run(client, auth, outfit, models)
    assert job.stop_reason == "budget_exhausted" and job.status == "failed"
    assert renders(models) == []
    assert any(e.name == "refuse:render" for e in events)


def test_budget_for_stills_but_not_video_keeps_the_stills(client, auth, outfit):
    settings = client.app.state.settings
    settings.job_budget_usd = 0.4  # 3 stills plus 3 inferred views at 0.02, but no video
    job, _ = run(client, auth, outfit, FakeModels())
    assert job.status == "done" and job.stop_reason == "budget_exhausted"
    assert job.video["status"] == "skipped"
    assert all(v["status"] == "done" for v in job.views.values())


def test_a_failed_video_is_retried_up_to_the_cap(client, auth, outfit):
    job, events = run(client, auth, outfit, FakeModels(video_outcomes=["failed"]))
    assert job.video["status"] == "done" and job.video["attempts"] == 2
    job, _ = run(client, auth, outfit, FakeModels(video_outcomes=["failed"] * 2))
    assert job.status == "done" and job.stop_reason == "video_failed"
    assert job.video["attempts"] == MAX_VIDEO_ATTEMPTS


def test_a_video_that_times_out_is_not_submitted_again(client, auth, outfit, monkeypatch):
    monkeypatch.setattr(generation, "wait", lambda s: None)
    client.app.state.settings.video_max_wait_s = 0
    models = FakeModels(video_outcomes=["pending"])
    job, events = run(client, auth, outfit, models)
    assert job.stop_reason == "video_failed" and job.video["status"] == "timeout"
    assert models.calls.count("submit_video") == 1
    assert any(e.kind == "ticket" and e.name == "timeout" for e in events)


def test_costs_are_summed_from_the_trace(client, auth, outfit):
    job, _ = run(client, auth, outfit, FakeModels(render_cost_usd=0.01, video_cost_usd=0.3))
    assert job.cost_usd == pytest.approx(3 * 0.01 + 0.3)


# Verdicts are decided by code


def reply(*scores: float, assessable: bool = True) -> JudgeReply:
    ids = [c.id for c in RUBRIC.still_criteria]
    return JudgeReply(
        criteria=[
            CriterionResult(id=i, score=s, assessable=assessable)
            for i, s in zip(ids, scores, strict=False)
        ],
        fix=Fix(),
    )


def test_map_verdict():
    n = len(RUBRIC.still_criteria)
    must = [c.must_have for c in RUBRIC.still_criteria]
    optional = must.index(False)
    scores = [1] * n
    scores[optional] = 0
    assert map_verdict(reply(*[1] * n), RUBRIC).verdict == "PASS"
    assert map_verdict(reply(*scores), RUBRIC).verdict == "PASS"
    assert map_verdict(reply(0, *[1] * (n - 1)), RUBRIC).verdict == "RETRY"
    assert map_verdict(reply(*[1] * (n - 1)), RUBRIC).verdict == "WEAK"  # one missing
    assert map_verdict(reply(*[1] * n, assessable=False), RUBRIC).verdict == "WEAK"


# The trace contract


def test_check_catches_a_video_before_every_view_passed():
    events = [
        Event(job_id="j", seq=1, kind="tool_call", name="render", view="front", attempt=1),
        Event(job_id="j", seq=2, kind="tool_call", name="video_submit"),
        Event(job_id="j", seq=3, kind="check", name="run_end", stop_reason="done"),
    ]
    problems = check(events, MAX_STILL_ATTEMPTS, MAX_VIDEO_ATTEMPTS)
    assert any("video submitted before" in p for p in problems)


def test_check_trace_cli_reads_a_saved_trace(client, auth, outfit, tmp_path, capsys):
    _, events = run(client, auth, outfit, FakeModels(judge_replies=[RETRY, PASS]))
    path = tmp_path / "events.jsonl"
    path.write_text(to_jsonl(events))
    assert check_trace.main(["--file", str(path)]) == 0
    out = capsys.readouterr().out
    assert '"stop_reason": "done"' in out and '"front": 2' in out


# The Token Factory judge, without the network


def test_token_factory_judge_sends_images_and_counts_tokens(monkeypatch):
    sent = {}

    def fake_post(self, body):
        sent.update(body)
        return {
            "model": "judge-model",
            "choices": [{"message": {"content": PASS}}],
            "usage": {"prompt_tokens": 1000, "completion_tokens": 200},
        }

    monkeypatch.setattr(TokenFactoryJudge, "_post", fake_post)
    judge = TokenFactoryJudge("https://example.invalid/v1/", "key", "judge-model", 1.0, 2.0)
    call = judge.judge("prompt", [b"\x89PNG still", b"\xff\xd8 ref"])
    content = sent["messages"][0]["content"]
    assert [part["type"] for part in content] == ["text", "image_url", "image_url"]
    assert content[1]["image_url"]["url"].startswith("data:image/png;base64,")
    assert content[2]["image_url"]["url"].startswith("data:image/jpeg;base64,")
    assert call.cost_usd == pytest.approx((1000 * 1.0 + 200 * 2.0) / 1e6)
    assert json.loads(call.text)["criteria"]

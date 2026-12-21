"""End to end on the fake models and a local store: no network, no GPU, no cost."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from tryon_pipeline.config import PIPELINE_DIR, Settings
from tryon_pipeline.judge import Review, gate
from tryon_pipeline.models import FakeModels
from tryon_pipeline.pipeline import Interrupted, Run
from tryon_pipeline.records import load_outfits
from tryon_pipeline.store import LocalStore, get_json

INPUTS = PIPELINE_DIR / "inputs"


@pytest.fixture
def outfits(tmp_path: Path):
    """outfit-01 from the repo, and a copy as outfit-02 so the batch has two records."""
    folder = tmp_path / "inputs"
    shutil.copytree(INPUTS, folder)
    csv = folder / "outfits.csv"
    lines = csv.read_text().splitlines()
    csv.write_text("\n".join([*lines, lines[1].replace("outfit-01", "outfit-02", 1)]) + "\n")
    return load_outfits(csv)


@pytest.fixture
def store(tmp_path: Path) -> LocalStore:
    return LocalStore(tmp_path / "store")


def settings(tmp_path: Path, **kw) -> Settings:
    return Settings(bucket=None, local_dir=tmp_path / "store", qwen_usd_per_hour=3.0, **kw)


def test_full_run_with_a_retry(tmp_path, outfits, store):
    models = FakeModels(store, retry={("outfit-02", "back")})
    report = Run("t1", outfits, models, store, settings(tmp_path)).run()

    assert report["accepted_assets"] == 2
    assert report["still_attempts"]["outfit-02"] == {"front": 1, "back": 2}
    st = get_json(store, "runs/t1/outfit-02/state.json")
    # The retry used the judge's fix in its prompt and the next seed.
    second = st["stills"]["back"]["attempts"][1]
    assert "light blue crossbody bag" in second["prompt"] and second["seed"] == 8
    for name in ("turnaround.mp4", "turnaround-frames.png", "collage.png", "clipA.mp4"):
        assert store.exists(f"runs/t1/outfit-01/{name}")
    assert models.video_items == ["outfit-01", "outfit-02"]  # one Job for the whole batch
    assert report["slo"]["success_rate"]["met"]


def test_turnaround_has_81_frames(tmp_path, outfits, store):
    Run("t2", outfits[:1], FakeModels(store), store, settings(tmp_path)).run()
    st = get_json(store, "runs/t2/outfit-01/state.json")
    done = next(e for e in st["events"] if e["step"] == "turnaround")
    assert done["frames"] == 81  # 41 + 41 - the shared back frame


def test_crash_then_resume_redoes_nothing(tmp_path, outfits, store):
    s = settings(tmp_path)
    first = FakeModels(store)
    with pytest.raises(Interrupted):
        Run("t3", outfits, first, store, s, crash_after=3).run()
    assert first.render_calls == 3  # outfit-01 front + back, outfit-02 front
    before = get_json(store, "runs/t3/outfit-01/state.json")["stills"]["front"]["attempts"][0]

    second = FakeModels(store)
    report = Run("t3", outfits, second, store, s).run()
    assert second.render_calls == 1  # only outfit-02's back still was missing
    after = get_json(store, "runs/t3/outfit-01/state.json")["stills"]["front"]["attempts"]
    assert after == [before]  # the saved still was not drawn again
    assert report["accepted_assets"] == 2 and report["resumed_skips"] >= 3


def test_rerun_after_done_makes_nothing(tmp_path, outfits, store):
    s = settings(tmp_path)
    Run("t4", outfits, FakeModels(store), store, s).run()
    again = FakeModels(store)
    report = Run("t4", outfits, again, store, s).run()
    assert again.render_calls == 0 and again.video_items == []
    assert report["accepted_assets"] == 2


def test_no_pass_no_video(tmp_path, outfits, store):
    class NeverPass(FakeModels):
        def judge(self, still, clothes, brief, *, record_id, view):
            r = super().judge(still, clothes, brief, record_id=record_id, view=view)
            if record_id == "outfit-01" and view == "front":
                r.review = Review(verdict="RETRY", problems=["no"], fix="try again")
            return r

    models = NeverPass(store)
    report = Run("t5", outfits, models, store, settings(tmp_path)).run()
    assert report["status"]["outfit-01"] == "rejected"
    assert report["still_attempts"]["outfit-01"]["front"] == 3  # the attempt limit
    assert "outfit-01" not in models.video_items
    assert report["status"]["outfit-02"] == "done"


def test_missing_clips_retry_then_fail(tmp_path, outfits, store):
    models = FakeModels(store, fail_video={"outfit-02"})
    report = Run("t6", outfits, models, store, settings(tmp_path)).run()
    assert report["status"] == {"outfit-01": "done", "outfit-02": "failed"}
    assert len(report["video_jobs"]) == 3  # v1 for both, then v2 and v3 for outfit-02 only
    assert [j["items"] for j in report["video_jobs"]][1:] == [["outfit-02"], ["outfit-02"]]


def test_gate():
    passed = {"verdict": "PASS"}
    assert gate({"stills": {"front": passed}}) == "the back still has no PASS"
    assert gate({"stills": {"front": passed, "back": {"verdict": "RETRY"}}})
    assert gate({"stills": {"front": passed, "back": passed}}) is None
    assert gate({"stills": {"front": passed, "back": passed}, "clips": {"A": "x"}})


def test_retry_needs_a_fix():
    with pytest.raises(ValueError):
        Review(verdict="RETRY", problems=[], fix="")


def test_bad_inputs(tmp_path):
    csv = tmp_path / "o.csv"
    csv.write_text("id,front_photo,back_photo,description\nx1,nope.jpg,nope.jpg,a shirt\n")
    with pytest.raises(FileNotFoundError):
        load_outfits(csv)
    csv.write_text("id,front_photo,back_photo,description\nBad Id,a,b,c\n")
    with pytest.raises(ValueError):
        load_outfits(csv)

"""Judge vs human labels: run the judge on eval/labels.csv and report agreement.

labels.csv: image (relative to the CSV), record (an id in the outfits CSV), view, label
(PASS or RETRY), note. Add rows by labelling stills from a real run yourself.
"""

from __future__ import annotations

import asyncio
import csv
from pathlib import Path
from typing import Any

from tryon_pipeline.config import Settings
from tryon_pipeline.judge import make_live_judge
from tryon_pipeline.models import _judge_once
from tryon_pipeline.prompts import judge_brief
from tryon_pipeline.records import Outfit


async def evaluate(labels: Path, outfits: dict[str, Outfit], s: Settings,
                   models: list[str]) -> dict[str, Any]:
    with labels.open(newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))

    async def one(model: str, row: dict) -> dict:
        outfit = outfits[row["record"]]
        clothes = outfit.front_photo if row["view"] == "front" else outfit.back_photo
        agent = make_live_judge(s.judge_api_key, s.judge_base_url, model)
        try:
            r = await _judge_once(agent, (labels.parent / row["image"]).read_bytes(),
                                  clothes.read_bytes(), judge_brief(outfit, row["view"]))
            verdict, tokens = r.verdict, (r.tokens_in, r.tokens_out)
            problems = r.review.problems if r.review else [r.error]
        except Exception as e:  # an overloaded model is an ERROR, not a RETRY
            verdict, tokens, problems = "ERROR", (0, 0), [str(e)[:200]]
        return {"model": model, **row, "verdict": verdict, "tokens": tokens,
                "problems": problems}

    results = await asyncio.gather(*[one(m, r) for m in models for r in rows])
    summary = {}
    for m in models:
        mine = [r for r in results if r["model"] == m]
        tp = sum(r["label"] == "RETRY" and r["verdict"] == "RETRY" for r in mine)
        fp = sum(r["label"] == "PASS" and r["verdict"] == "RETRY" for r in mine)
        fn = sum(r["label"] == "RETRY" and r["verdict"] == "PASS" for r in mine)
        summary[m] = {
            "n": len(mine),
            "agreement": sum(r["label"] == r["verdict"] for r in mine) / len(mine),
            # RETRY is the positive class: catching a bad still is the judge's job.
            "retry_precision": tp / (tp + fp) if tp + fp else None,
            "retry_recall": tp / (tp + fn) if tp + fn else None,
            "false_accepts": fn,  # a bad still let through to the paid video Job
            "false_rejects": fp,  # a good still sent back: one more render
            "errors": sum(r["verdict"] == "ERROR" for r in mine),
            "tokens": sum(sum(r["tokens"]) for r in mine),
        }
    return {"summary": summary, "rows": results}

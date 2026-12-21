"""tryon run / tryon report: the command line.

    uv run tryon run --input inputs/outfits.csv --run-id dry1 --backend fake --local
    uv run tryon run --input inputs/outfits.csv --run-id cap1 --backend nebius
    uv run tryon report --input inputs/outfits.csv --run-id cap1
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import typer

from tryon_pipeline.config import PIPELINE_DIR, Settings
from tryon_pipeline.models import make_models
from tryon_pipeline.pipeline import Interrupted, Run
from tryon_pipeline.records import load_outfits
from tryon_pipeline.report import build_report, print_report
from tryon_pipeline.store import make_store

app = typer.Typer(add_completion=False, no_args_is_help=True)
DEFAULT_INPUT = PIPELINE_DIR / "inputs" / "outfits.csv"


def check_run_id(run_id: str) -> str:
    if not re.fullmatch(r"[a-z][a-z0-9-]{1,40}", run_id):
        raise typer.BadParameter("2-41 lowercase letters, digits or hyphens, starting with a letter")
    return run_id


@app.command()
def run(
    run_id: str = typer.Option(..., callback=check_run_id, help="Same ID again = resume."),
    input: Path = typer.Option(DEFAULT_INPUT, help="CSV of outfits."),
    backend: str = typer.Option("nebius", help="nebius (paid) or fake (no network)."),
    local: bool = typer.Option(False, help="Store in a local folder even if TRYON_BUCKET is set."),
    crash_after: int = typer.Option(None, help="Stop after N renders, to demo the resume."),
    cutout: str = typer.Option("auto", help="auto (cached -white.png, else rembg) or none."),
    limit: int = typer.Option(None, help="Only the first N records."),
) -> None:
    """Run (or resume) a batch."""
    settings = Settings()
    outfits = load_outfits(input)[:limit]
    store = make_store(settings, local=local)
    models = make_models(backend, settings, store)
    print(f"run {run_id}: {len(outfits)} records, backend {backend}, store {store.where('')}")
    try:
        report = Run(run_id, outfits, models, store, settings, crash_after=crash_after,
                     cutout=cutout).run()
    except Interrupted as e:
        print(f"\nInterrupted: {e}. Run the same command without --crash-after to resume.")
        raise typer.Exit(3) from e
    print_report(report)
    print(f"\nreport: {store.where(f'runs/{run_id}/report.json')}")


@app.command()
def report(
    run_id: str = typer.Option(..., callback=check_run_id),
    input: Path = typer.Option(DEFAULT_INPUT),
    local: bool = typer.Option(False),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """Print the report of a run from its saved state, without running anything."""
    settings = Settings()
    store = make_store(settings, local=local)
    r = build_report(store, f"runs/{run_id}", [o.id for o in load_outfits(input)], settings)
    print(json.dumps(r, indent=2, default=str)) if as_json else print_report(r)


@app.command("eval")
def eval_judge(
    labels: Path = typer.Option(PIPELINE_DIR / "eval" / "labels.csv"),
    input: Path = typer.Option(DEFAULT_INPUT),
    model: list[str] = typer.Option(None, help="Judge model(s); default: the configured one."),
) -> None:
    """Compare the judge's verdicts with your labels (Token Factory calls, cents)."""
    import asyncio

    from tryon_pipeline.evaluate import evaluate

    settings = Settings()
    outfits = {o.id: o for o in load_outfits(input)}
    result = asyncio.run(evaluate(labels, outfits, settings, model or [settings.judge_model]))
    for m, s in result["summary"].items():
        print(f"{m}: agreement {s['agreement']:.0%} on {s['n']}, false accepts "
              f"{s['false_accepts']}, false rejects {s['false_rejects']}, errors {s['errors']}")
        for r in (r for r in result["rows"] if r["model"] == m and r["verdict"] != r["label"]):
            print(f"   {r['image']}: label {r['label']}, judge {r['verdict']}: {r['problems'][:2]}")
    out = labels.with_name("results.json")
    out.write_text(json.dumps(result, indent=2, default=str))
    print(f"saved {out}")


if __name__ == "__main__":
    app()

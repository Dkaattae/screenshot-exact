# Try-on pipeline (capstone, Standard track)

Photos of clothes in, try-on stills and a 360° turnaround video out, in batches on Nebius
Serverless AI. Built from course weeks 1–3.

```
outfits.csv: id, front photo, back photo, description
   │
   ├─ cutout ............... rembg (CPU), clothes on white
   ├─ still front / back ... Qwen-Image-Edit-2511 Endpoint      GPU model 1
   │     └─ judge .......... Nemotron 3.5 Super VL (Token Factory): PASS, or RETRY + fix
   │                         RETRY -> render again with the fix and the next seed (max 3)
   ├─ gate ................. both stills PASS, or no video (plain code, not the model's word)
   ├─ video Job ............ Wan2.2-I2V-A14B first-and-last-frame   GPU model 2
   │                         one Job for the whole batch; clip A front->back, clip B back->front
   └─ turnaround ........... stitch A+B (81 frames, ~5 s), smooth held frames, collage
```

The human wearing the clothes is fixed: `assets/human-front.png` (Sana, from measurements) and
`assets/human-back.png` (a Wan frame of the same human from behind), made in week 1.

## Requirements → where

| Requirement | Where |
|---|---|
| Two GPU media models, more than one tool | Qwen-Image-Edit (Endpoint), Wan2.2 (Job), plus the judge, cutout and stitch steps |
| Async GPU jobs with IDs and saved state; resume | `pipeline.py`: `state.json` per record after every step, Job receipts in `video/jobs.json`. Demo: `--crash-after`, then the same command again |
| Batch of 10 video records, media in object storage | `inputs/outfits.csv`; outputs under `s3://$TRYON_BUCKET/runs/<run-id>/` |
| Judge against human labels | `eval/labels.csv`, `tryon eval` |
| Trace, success rate, p95, cost per accepted asset, SLO | `events` in each `state.json`; `report.json`; `tryon report` |
| MIT, how to configure the model API and the store | `../LICENSE`, `.env.example` |

## Run

```bash
cd pipeline
uv sync --extra dev
uv run pytest                     # fake models, no network: run, retry, crash + resume, Job worker

# Dry run on fake models, local folder, with a crash and a resume
uv run tryon run --run-id demo --backend fake --local --crash-after 1
uv run tryon run --run-id demo --backend fake --local
```

Real run (paid): copy `.env.example` to `.env` and fill it in, then

1. Start the Qwen-Image-Edit-2511 Endpoint from the cookbook template (H100) and set
   `TRYON_QWEN_EDIT_BASE_URL` / `_TOKEN`. **It bills while RUNNING: stop it after the stills.**
2. `uv run tryon run --run-id cap1 --backend nebius`
   Renders and judges every still, then submits one Wan Job for every record that passed,
   waits for it, and stitches the turnarounds. Interrupt it at any point and run the same
   command again: finished stills, clips and Jobs are reused.
3. `uv run tryon report --run-id cap1`

## Judge vs labels

```bash
uv run tryon eval                                        # the pinned judge
uv run tryon eval --model google/gemma-3-27b-it --model nvidia/Nemotron-3.5-Super-VL
```

2026-12-20, 6 labelled stills from week 1 (`eval/results.json`):

| Judge | Agreement | False accepts | Tokens (6 calls) |
|---|---|---|---|
| nvidia/Nemotron-3.5-Super-VL (pinned) | 6/6 | 0 | ~19.8k |
| moonshotai/Kimi-K3 | 6/6 | 0 | ~20.4k |
| google/gemma-3-27b-it | 5/6 | 1 (passed a sitting side view as a front still) | ~6.0k |

Six labels are too few to trust: add labelled stills from a real run.

## Notes

- The back view of the fixed human cuts off the top of the head, so the back-view brief only
  requires the shoulders to the shoes (`prompts.py`). Shoes are ignored: the clothes photos
  have none and the human keeps white sneakers.
- Costs: renders are priced at `TRYON_QWEN_USD_PER_HOUR` × request time (Endpoint boot and
  idle time are not counted: take them from the console); the Job at
  `TRYON_JOB_USD_PER_HOUR` × created-to-finished; the judge at Token Factory list price.
- `jobs/download_weights.py` copies the Wan weights into the bucket (then set
  `TRYON_WAN_WEIGHTS`), so a Job stops spending ~14 min downloading them.

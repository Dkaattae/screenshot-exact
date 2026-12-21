"""Settings from the environment (or pipeline/.env). Every name starts with TRYON_."""

from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv
from pydantic import BaseModel

PIPELINE_DIR = Path(__file__).resolve().parents[1]
load_dotenv(PIPELINE_DIR / ".env")


def env(name: str, default: str | None = None) -> str | None:
    return os.getenv(f"TRYON_{name}", default)


class Settings(BaseModel):
    # Where results go: an S3 bucket (Nebius Object Storage) or, without one, a local folder.
    bucket: str | None = env("BUCKET")
    s3_endpoint: str | None = env("S3_ENDPOINT_URL")
    s3_region: str | None = env("S3_REGION")
    local_dir: Path = Path(env("LOCAL_DIR", str(PIPELINE_DIR)))  # keys start with runs/

    # The fixed human, front and back (576x1024), made once in week 1.
    human_front: Path = Path(env("HUMAN_FRONT", str(PIPELINE_DIR / "assets/human-front.png")))
    human_back: Path = Path(env("HUMAN_BACK", str(PIPELINE_DIR / "assets/human-back.png")))

    # Model 1: Qwen-Image-Edit-2511 on a Nebius Endpoint (cookbook template, OpenAI-style API).
    qwen_base_url: str | None = env("QWEN_EDIT_BASE_URL")
    qwen_token: str | None = env("QWEN_EDIT_TOKEN")
    # Not known yet: set it from the Nebius price list before a real run (the report warns at 0).
    qwen_usd_per_hour: float = float(env("QWEN_USD_PER_HOUR", "0"))

    # The judge: a vision LLM on Nebius Token Factory (OpenAI-compatible).
    judge_api_key: str | None = env("JUDGE_API_KEY") or os.getenv("NEBIUS_API_KEY")
    judge_base_url: str = env("JUDGE_BASE_URL", "https://api.tokenfactory.nebius.com/v1/")
    # Pinned 2026-12-20: 6/6 on eval/labels.csv; Gemma 3 27B passed a sitting side view (5/6).
    judge_model: str = env("JUDGE_MODEL", "nvidia/Nemotron-3.5-Super-VL")
    judge_usd_in_per_m: float = float(env("JUDGE_USD_IN_PER_M", "0.30"))  # list price 2026-12-20
    judge_usd_out_per_m: float = float(env("JUDGE_USD_OUT_PER_M", "0.90"))

    # Model 2: Wan2.2-I2V-A14B first-and-last-frame, as a Nebius Job with the bucket at /data.
    job_image: str = env("JOB_IMAGE", "docker.io/mnrozhkov/santa-worker:v0.1.0")
    job_platform: str = env("JOB_PLATFORM", "gpu-h200-sxm")
    job_preset: str = env("JOB_PRESET", "1gpu-16vcpu-200gb")
    job_disk: str = env("JOB_DISK", "300Gi")  # 100 GiB was too small for the Wan weights
    job_timeout: str = env("JOB_TIMEOUT", "3h")
    job_usd_per_hour: float = float(env("JOB_USD_PER_HOUR", "3.88"))  # H200 Spot, 2026-12-19
    job_subnet: str | None = env("JOB_SUBNET_ID")
    # Weights copied into the bucket (jobs/download_weights.py). Empty: download from HF.
    wan_weights: str | None = env("WAN_WEIGHTS")  # e.g. /data/weights/Wan2.2-I2V-A14B-Diffusers

    # Limits per still and per run.
    max_still_attempts: int = int(env("MAX_STILL_ATTEMPTS", "3"))
    budget_usd: float = float(env("BUDGET_USD", "15"))

    # Service level objective, checked by the report.
    slo_success_rate: float = float(env("SLO_SUCCESS_RATE", "0.8"))
    slo_p95_minutes: float = float(env("SLO_P95_MINUTES", "10"))
    slo_usd_per_accepted: float = float(env("SLO_USD_PER_ACCEPTED", "1.50"))

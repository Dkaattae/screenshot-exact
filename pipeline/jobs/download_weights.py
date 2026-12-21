"""Copy model weights into the bucket once, so video Jobs load them instead of downloading.

Run as a CPU Nebius Job with the bucket at /data (no GPU needed), when the model choice is
settled. Then set TRYON_WAN_WEIGHTS=/data/weights/Wan2.2-I2V-A14B-Diffusers.

    python download_weights.py --repo Wan-AI/Wan2.2-I2V-A14B-Diffusers --revision <commit>

Downloads to the Job's local disk first, then copies: a bucket mount can't take files written
in place. Needs a disk larger than the weights (300 GiB for Wan2.2-I2V-A14B).
"""

import argparse
import json
import shutil
import tempfile
import time
from pathlib import Path

from huggingface_hub import snapshot_download

parser = argparse.ArgumentParser()
parser.add_argument("--repo", required=True)
parser.add_argument("--revision", required=True, help="Pin a commit hash, not main.")
parser.add_argument("--out", type=Path, default=Path("/data/weights"))
args = parser.parse_args()

target = args.out / args.repo.split("/")[-1]
t0 = time.time()
local = Path(snapshot_download(args.repo, revision=args.revision,
                               local_dir=Path(tempfile.gettempdir()) / "weights"))
print(f"downloaded in {time.time() - t0:.0f} s", flush=True)
shutil.copytree(local, target, dirs_exist_ok=True, ignore=shutil.ignore_patterns(".cache"))
(Path(tempfile.gettempdir()) / "weights.json").write_text(
    json.dumps({"repo": args.repo, "revision": args.revision}, indent=2))
shutil.copyfile(Path(tempfile.gettempdir()) / "weights.json", target / "weights.json")
print(f"copied to {target} in {time.time() - t0:.0f} s total", flush=True)

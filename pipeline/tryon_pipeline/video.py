"""Join the two clips into one 360 turnaround and smooth Wan's held frames (week 1, CPU only)."""

from __future__ import annotations

import subprocess
import tempfile
from pathlib import Path

import imageio.v3 as iio
import numpy as np
from PIL import Image

FPS = 16
HELD = 2.5  # mean abs pixel difference under which a frame counts as held (a stutter)


def read_frames(mp4: bytes) -> list[np.ndarray]:
    return list(iio.imread(mp4, extension=".mp4", plugin="pyav"))


def write_mp4(frames: list[np.ndarray]) -> bytes:
    return iio.imwrite("<bytes>", np.stack(frames), extension=".mp4", fps=FPS, codec="libx264",
                       plugin="pyav")


def stitch(clip_a: bytes, clip_b: bytes) -> list[np.ndarray]:
    """A (front -> back) + B (back -> front) without B's first frame, which is A's last."""
    return read_frames(clip_a) + read_frames(clip_b)[1:]


def smooth(frames: list[np.ndarray]) -> tuple[bytes, list[int]]:
    """Drop held frames and motion-interpolate the gaps, keeping the length and fps.

    Returns the MP4 and the indexes of the dropped frames."""
    import imageio_ffmpeg

    keep = [0]
    for i in range(1, len(frames)):
        diff = np.abs(frames[i].astype(np.float32) - frames[keep[-1]].astype(np.float32)).mean()
        if diff >= HELD or i == len(frames) - 1:
            keep.append(i)
    dropped = sorted(set(range(len(frames))) - set(keep))
    with tempfile.TemporaryDirectory() as tmp_name:
        tmp = Path(tmp_name)
        lines = []
        for n, i in enumerate(keep):
            Image.fromarray(frames[i]).save(tmp / f"{n:03d}.png")
            lines.append(f"file '{tmp}/{n:03d}.png'")
            if n + 1 < len(keep):
                lines.append(f"duration {(keep[n + 1] - i) / FPS}")
        lines.append(f"file '{tmp}/{len(keep) - 1:03d}.png'")
        (tmp / "list.txt").write_text("\n".join(lines) + "\n")
        out = tmp / "out.mp4"
        subprocess.run([
            imageio_ffmpeg.get_ffmpeg_exe(), "-y", "-loglevel", "error", "-f", "concat",
            "-safe", "0", "-i", str(tmp / "list.txt"), "-vf",
            f"minterpolate=fps={FPS}:mi_mode=mci:mc_mode=aobmc:me_mode=bidir:vsbmc=1",
            "-frames:v", str(len(frames)), "-c:v", "libx264", "-pix_fmt", "yuv420p", str(out),
        ], check=True)
        return out.read_bytes(), dropped


def turnaround(clip_a: bytes, clip_b: bytes) -> tuple[bytes, int, list[int]]:
    """The smoothed one-way 360: MP4 bytes, its frame count and the dropped frames."""
    frames = stitch(clip_a, clip_b)
    mp4, dropped = smooth(frames)
    return mp4, len(frames), dropped


def contact_sheet(frames: list[np.ndarray], n: int = 12) -> bytes:
    """n frames side by side, to check the turn at a glance."""
    import io

    idx = np.linspace(0, len(frames) - 1, n).round().astype(int)
    w = 120
    h = round(w * frames[0].shape[0] / frames[0].shape[1])
    sheet = Image.new("RGB", (w * n, h), "white")
    for k, i in enumerate(idx):
        sheet.paste(Image.fromarray(frames[i]).resize((w, h)), (k * w, 0))
    buf = io.BytesIO()
    sheet.save(buf, format="PNG")
    return buf.getvalue()

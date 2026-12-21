"""Prompts for the try-on stills, the judge and the turnaround clips (from weeks 1 and 2)."""

from __future__ import annotations

from typing import Literal

from tryon_pipeline.records import Outfit

View = Literal["front", "back"]

KEEP = (
    "Remove the tank top and shorts. Keep the person's face, hair, skin tone, body shape and pose "
    "exactly the same, and keep the plain light grey studio background and the framing of "
    "image 1. Photorealistic fashion photo."
)


def dress_prompt(outfit: Outfit, view: View, fix: str = "") -> str:
    """Qwen-Image-Edit: image 1 is the human (front or back view), image 2 the clothes."""
    if view == "front":
        text = (
            f"Dress the person in image 1 in the outfit shown in image 2, seen from the front: "
            f"{outfit.description}. {outfit.front_notes} Same colors, fabric and fit as in image 2."
        )
    else:
        text = (
            f"Dress the person in image 1, who is seen from behind, in the outfit shown from the "
            f"back in image 2: {outfit.description}. {outfit.back_notes} Same colors, fabric and "
            f"fit as in image 2."
        )
    text = f"{text} {KEEP}"
    if fix:
        text += f" Also: {fix}"
    return " ".join(text.split())


def judge_brief(outfit: Outfit, view: View) -> str:
    """The judge's checklist for one still. Image 1 is the still, image 2 the clothes photo."""
    notes = outfit.front_notes if view == "front" else outfit.back_notes
    if view == "front":
        seen = "facing the camera, the whole body from head to shoes"
        cropped = "a cropped head or feet"
    else:
        # The fixed human's back view (a Wan frame) cuts off the top of the head, and the
        # accepted week 1 back still has the same framing: only the feet must be in frame.
        seen = ("seen from behind, facing away, the body from the shoulders to the shoes (the top "
                "of the head may be cut off by the frame)")
        cropped = "cropped feet"
    return (
        f"Image 1 is a try-on photo; image 2 is the clothes photo it must match.\n"
        f"Outfit: {outfit.description}. {notes}\n"
        f"Must show: one adult person, {seen}, wearing every garment and accessory from image 2 "
        f"with the same colors, prints and fit; a plain studio background (a soft gradient is "
        f"fine).\n"
        f"Must not show: the plain white tank top or grey shorts, garments that are not in image 2, "
        f"a missing garment or accessory, {cropped}, a second person, text, logos or watermarks.\n"
        f"Ignore the shoes: image 2 has none, and the person keeps their own white sneakers."
    )


VIDEO_STYLE = (
    "The camera is static, the whole body stays in frame from head to shoes, plain light grey "
    "studio background, smooth natural motion, the clothes, bag and hair stay the same."
)
# Word for word from the accepted week 1 run (flf_turnaround.py): the fixed human is a woman.
CLIP_PROMPTS = {
    "A": "The woman slowly turns in place to her left, like on a turntable: from facing the camera, "
    "her right side turns toward the camera, then her back faces the camera. " + VIDEO_STYLE,
    "B": "The woman keeps slowly turning in place to her left, in the same direction, like on a "
    "turntable, never turning back: from her back facing the camera, her left side turns toward "
    "the camera, then she faces the camera. " + VIDEO_STYLE,
}
VIDEO_NEGATIVE = (
    "turning back, reversing direction, walking away, camera movement, blurry, distorted body"
)

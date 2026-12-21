"""Input records: one outfit per row, with a front and a back photo of the clothes."""

from __future__ import annotations

import csv
import re
from pathlib import Path

from pydantic import BaseModel, field_validator

ID = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")


class Outfit(BaseModel):
    id: str
    front_photo: Path  # the clothes laid out, seen from the front
    back_photo: Path  # the same clothes, seen from the back
    description: str  # what the outfit is: used by the prompts and by the judge
    front_notes: str = ""  # extra detail for the front view, e.g. which sleeve is which color
    back_notes: str = ""
    front_seed: int = 7
    back_seed: int = 7

    @field_validator("id")
    @classmethod
    def plain_id(cls, value: str) -> str:
        if not ID.fullmatch(value):
            raise ValueError("ids are lowercase letters, digits and hyphens")
        return value


def load_outfits(path: Path) -> list[Outfit]:
    """Read the CSV. Photo paths are relative to the CSV. Fails on a missing photo or a repeat id."""
    path = Path(path)
    with path.open(newline="", encoding="utf-8") as f:
        rows = [{k: v for k, v in row.items() if v not in (None, "")} for row in csv.DictReader(f)]
    outfits = []
    for row in rows:
        outfit = Outfit(**row)
        for field in ("front_photo", "back_photo"):
            photo = getattr(outfit, field)
            if not photo.is_absolute():
                photo = (path.parent / photo).resolve()
            if not photo.is_file():
                raise FileNotFoundError(f"{outfit.id}: {field} {photo} does not exist")
            setattr(outfit, field, photo)
        outfits.append(outfit)
    ids = [o.id for o in outfits]
    if len(set(ids)) != len(ids):
        raise ValueError(f"repeated ids in {path}")
    return outfits

"""Validate, seed and query the Examify-managed exam center catalog."""

import sqlite3
import unicodedata
from enum import StrEnum
from pathlib import Path
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, TypeAdapter

from core.errors import ConflictError


class LocationBatch(StrEnum):
    FIRST = "1"
    SECOND = "2"
    THIRD = "3"


class LocationInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    lat: Annotated[float, Field(strict=True, ge=-90, le=90, allow_inf_nan=False)]
    lng: Annotated[float, Field(strict=True, ge=-180, le=180, allow_inf_nan=False)]
    label: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]


class Location(LocationInput):
    id: int
    batch: LocationBatch


SEED_DIRECTORY = Path(__file__).with_name("seed")
POINTS = TypeAdapter(list[LocationInput])
PERSIAN_LETTERS = str.maketrans({"ي": "ی", "ى": "ی", "ك": "ک", "\u200c": " "})


def normalize_label(value: str) -> str:
    value = unicodedata.normalize("NFKC", value).translate(PERSIAN_LETTERS)
    return " ".join(value.casefold().split())


def initialize_locations(connection: sqlite3.Connection) -> None:
    connection.execute("""
        CREATE TABLE IF NOT EXISTS exam_center_locations (
            id INTEGER PRIMARY KEY,
            batch TEXT NOT NULL CHECK (batch IN ('1', '2', '3')),
            lat REAL NOT NULL CHECK (lat BETWEEN -90 AND 90),
            lng REAL NOT NULL CHECK (lng BETWEEN -180 AND 180),
            label TEXT NOT NULL,
            UNIQUE (batch, lat, lng, label)
        )
    """)
    for batch in LocationBatch:
        path = SEED_DIRECTORY / f"points-batch-{batch}.json"
        points = POINTS.validate_json(path.read_bytes())
        connection.executemany(
            """INSERT INTO exam_center_locations (batch, lat, lng, label) VALUES (?, ?, ?, ?)
               ON CONFLICT (batch, lat, lng, label) DO NOTHING""",
            [(batch, point.lat, point.lng, point.label) for point in points],
        )


def list_locations(
    connection: sqlite3.Connection, batches: list[LocationBatch], query: str
) -> list[Location]:
    rows = connection.execute(
        "SELECT id, batch, lat, lng, label FROM exam_center_locations ORDER BY batch, id"
    )
    needle = normalize_label(query)
    return [
        Location.model_validate(dict(row))
        for row in rows
        if row["batch"] in batches and needle in normalize_label(row["label"])
    ]


def add_location(
    connection: sqlite3.Connection, batch: LocationBatch, point: LocationInput
) -> Location:
    row = connection.execute(
        """INSERT INTO exam_center_locations (batch, lat, lng, label) VALUES (?, ?, ?, ?)
           ON CONFLICT (batch, lat, lng, label) DO NOTHING RETURNING id""",
        (batch, point.lat, point.lng, point.label),
    ).fetchone()
    if row is None:
        raise ConflictError("This point already exists in the batch.")
    return Location(id=row["id"], batch=batch, **point.model_dump())

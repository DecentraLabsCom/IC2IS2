"""Shared schema validation and reading of normalized observations."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from datetime import datetime, timedelta
from functools import cache
from pathlib import Path
from typing import Any, BinaryIO

from jsonschema import Draft202012Validator, FormatChecker, ValidationError

OBSERVATION_SCHEMA = "observation-v1"
MAX_OBSERVATION_LINE_BYTES = 64 * 1024


@cache
def schema(name: str) -> Draft202012Validator:
    schema_path = Path(__file__).with_name("schemas") / f"{name}.schema.json"
    spec = json.loads(schema_path.read_text(encoding="utf-8"))
    Draft202012Validator.check_schema(spec)
    return Draft202012Validator(spec, format_checker=FormatChecker())


def validate_record(name: str, record: dict) -> None:
    try:
        json.dumps(record, allow_nan=False)
    except ValueError as exc:
        raise ValueError(f"{name} contains a non-finite number") from exc
    try:
        schema(name).validate(record)
    except ValidationError as exc:
        path = ".".join(map(str, exc.absolute_path))
        raise ValueError(f"{name} {path}: {exc.message}") from exc


def as_utc(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    if parsed.utcoffset() != timedelta(0):
        raise ValueError("Expected a UTC timestamp")
    return parsed


def validate_observation(record: dict[str, Any]) -> None:
    """Validate the record shape and parse the calendar dates independently of format extras."""
    validate_record(OBSERVATION_SCHEMA, record)
    as_utc(record["receivedAt"])
    source_time = record["sourceTime"]
    if source_time is not None and source_time["basis"] == "utc":
        as_utc(source_time["at"])


def unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON member")
        result[key] = value
    return result


def read_observations(
    stream: BinaryIO, *, on_line: Callable[[bytes], None] | None = None,
) -> Iterator[dict[str, Any]]:
    """Read one validated UTF-8 JSON object per line without buffering the file."""
    lines = iter(lambda: stream.readline(MAX_OBSERVATION_LINE_BYTES + 1), b"")
    for line_number, line in enumerate(lines, start=1):
        if len(line) > MAX_OBSERVATION_LINE_BYTES:
            raise ValueError(f"Observation at line {line_number} exceeds 64 KiB")
        try:
            record = json.loads(line.decode("utf-8"), object_pairs_hook=unique_object)
        except (ValueError, RecursionError):
            raise ValueError(f"Invalid observation JSON at line {line_number}") from None
        try:
            validate_observation(record)
        except (ValueError, RecursionError):
            # The input may include fields that a provider should have filtered out.
            raise ValueError(f"Observation at line {line_number} does not match the schema") from None
        if on_line is not None:
            on_line(line)
        yield record

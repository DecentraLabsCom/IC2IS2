"""Write normalized provider telemetry to a bounded, exclusive local JSONL file."""

from __future__ import annotations

import json
import os
import re
from collections.abc import Iterable, Iterator
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from types import TracebackType
from uuid import uuid4

from .evidence import (
    MAX_OBSERVATION_LINE_BYTES,
    OBSERVATION_SCHEMA,
    schema,
    validate_observation,
)

DEFAULT_MAX_BYTES = 64 * 1024 * 1024


def validate_identifier(value: object) -> str:
    """Check a configured pseudonym against the identifier rule in observation-v1."""
    spec = schema(OBSERVATION_SCHEMA).schema
    if not isinstance(spec, dict):
        raise RuntimeError("Expected the bundled observation schema to be an object")
    pattern = spec["$defs"]["identifier"]["pattern"]
    if not isinstance(value, str) or not re.fullmatch(pattern, value):
        raise ValueError("Expected a valid observation identifier")
    return value


@dataclass(frozen=True, kw_only=True)
class Measurement:
    """One approved measurement from a feed, before assigning its collector identity."""

    stream_id: str
    subject_type: str
    subject_id: str
    origin: str
    domain: str
    name: str
    value: int | float | bool
    unit: str
    source_at: str | None
    clock_id: str
    quality: str = "good"


class JsonlCollector(AbstractContextManager["JsonlCollector"]):
    """A single writer with one new epoch per invocation and sequences per stream."""

    def __init__(
        self, path: Path, provider_id: str, source_id: str, *, max_bytes: int = DEFAULT_MAX_BYTES
    ):
        if max_bytes < 1:
            raise ValueError("The output byte limit must be positive")
        self._provider_id = validate_identifier(provider_id)
        self._source_id = validate_identifier(source_id)
        self._epoch = str(uuid4())
        self._sequences: dict[str, int] = {}
        self._max_bytes = max_bytes
        self._output = open(
            path, "xb", buffering=0, opener=lambda name, flags: os.open(name, flags, 0o600)
        )

    def write_batch(
        self, measurements: Iterable[Measurement], *, received_at: str | None = None
    ) -> int:
        """Append one source row as a batch, or reject it without advancing any stream."""
        received_at = (
            datetime.now(UTC).isoformat(timespec="microseconds")
            if received_at is None else received_at
        )
        pending: dict[str, int] = {}
        count = self.write_observations(self._measurements(measurements, received_at, pending))
        self._sequences.update(pending)
        return count

    def _measurements(
        self, measurements: Iterable[Measurement], received_at: str, pending: dict[str, int],
    ) -> Iterator[dict]:
        for sample in measurements:
            stream_id = sample.stream_id
            sequence = pending.get(stream_id, self._sequences.get(stream_id, 0))
            source_time = (
                None if sample.source_at is None
                else {"basis": "utc", "clockId": sample.clock_id, "at": sample.source_at}
            )
            pending[stream_id] = sequence + 1
            yield {
                "schemaVersion": "1.0.0",
                "providerId": self._provider_id,
                "subject": {"type": sample.subject_type, "id": sample.subject_id},
                "source": {
                    "id": self._source_id, "streamId": stream_id,
                    "epochId": self._epoch, "sequence": sequence,
                },
                "origin": sample.origin,
                "domain": sample.domain,
                "sourceTime": source_time,
                "receivedAt": received_at,
                "quality": sample.quality,
                "data": {
                    "kind": "measurement", "name": sample.name,
                    "value": sample.value, "unit": sample.unit,
                },
            }
    def write_observations(self, records: Iterable[dict]) -> int:
        """Append normalized records from the registered producer, retaining native identity."""
        start = self._output.tell()
        batch = bytearray()
        count = 0
        for record in records:
            try:
                validate_observation(record)
            except ValueError:
                raise ValueError("Invalid normalized observation") from None
            if record["providerId"] != self._provider_id or record["source"]["id"] != self._source_id:
                raise ValueError("Observation does not belong to the registered producer")
            encoded = json.dumps(record, separators=(",", ":"), allow_nan=False).encode() + b"\n"
            if len(encoded) > MAX_OBSERVATION_LINE_BYTES:
                raise ValueError("Normalized observation exceeds the JSONL line limit")
            if start + len(batch) + len(encoded) > self._max_bytes:
                raise ValueError("Collector output would exceed its byte limit")
            batch.extend(encoded)
            count += 1
        if batch:
            try:
                if self._output.write(batch) != len(batch):
                    raise OSError("Incomplete write to the collector output")
            except OSError:
                self._output.seek(start)
                self._output.truncate()
                raise
        return count

    def __exit__(
        self, exc_type: type[BaseException] | None,
        exc_value: BaseException | None, traceback: TracebackType | None,
    ) -> None:
        self._output.close()

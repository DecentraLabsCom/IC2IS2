"""Project a provider-selected Telegraf JSON metric onto its registered measurements."""

from __future__ import annotations

import json
import math
import re
from datetime import UTC, datetime, timedelta
from typing import Any

from .collector import Measurement, validate_identifier
from .evidence import MAX_OBSERVATION_LINE_BYTES, as_utc, unique_object

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_UA_STATUS = re.compile(r"(?:\((0x[0-9a-fA-F]{1,8})\)|^(0x[0-9a-fA-F]{1,8}))$")
_UTC_STAMP = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,9})?Z")


def _poll_time(timestamp: object) -> str:
    # The registered Telegraf exporter uses integer Unix nanoseconds (Go int64).
    if type(timestamp) is not int or not -(2**63) <= timestamp < 2**63:
        raise ValueError("Expected a Telegraf integer timestamp in nanoseconds")
    seconds, nanos = divmod(timestamp, 10**9)
    instant = _EPOCH + timedelta(seconds=seconds)
    return f"{instant:%Y-%m-%dT%H:%M:%S}.{nanos:09d}Z"


def _opcua_time(timestamp: object) -> str | None:
    # RFC3339Nano preserves missing source clocks without Go's UnixNano overflow.
    if timestamp is None or timestamp in ("0001-01-01T00:00:00Z", "1601-01-01T00:00:00Z"):
        return None
    if not isinstance(timestamp, str) or not _UTC_STAMP.fullmatch(timestamp):
        raise ValueError("Expected an OPC UA timestamp in UTC")
    as_utc(timestamp)
    return timestamp


def _opcua_status(value: object) -> int | None:
    # Telegraf's Quality field includes gopcua's hexadecimal StatusCode.
    if isinstance(value, str):
        match = _UA_STATUS.search(value)
        if match is None:
            return None
        value = int(match.group(1) or match.group(2), 16)
    if type(value) is not int or not 0 <= value <= 0xffffffff:
        return None
    return value


class TelegrafAdapter:
    """Match one measurement and tag set from a dedicated local Telegraf export."""

    def __init__(self, config: dict[str, Any]) -> None:
        keys = {"adapter", "providerId", "sourceId", "mode", "origin", "clockId", "subjectId",
                "streamId", "measurement", "tags", "fields"}
        if config.keys() != keys or config["adapter"] != "telegraf":
            raise ValueError("Expected a complete Telegraf source registration")
        validate_identifier(config["providerId"])
        validate_identifier(config["sourceId"])
        mode = config["mode"]
        if not isinstance(mode, str) or mode not in ("snmp", "opcua"):
            raise ValueError("Telegraf mode must be snmp or opcua")
        self.mode = mode
        origins = ("infrastructure", "synthetic") if mode == "snmp" else (
            "physical", "simulated", "synthetic",
        )
        origin = config["origin"]
        if not isinstance(origin, str) or origin not in origins:
            raise ValueError("Invalid origin for this Telegraf mode")
        self.origin = origin
        self.clock_id = validate_identifier(config.get("clockId"))
        self.subject_id = validate_identifier(config.get("subjectId"))
        self.stream_id = validate_identifier(config.get("streamId"))
        self.measurement = validate_identifier(config.get("measurement"))
        tags = config.get("tags")
        if not isinstance(tags, dict) or not tags or not all(
            isinstance(k, str) and k and isinstance(v, str) and v for k, v in tags.items()
        ):
            raise ValueError("Telegraf requires at least one exact tag selector")
        self.tags: dict[str, str] = dict(tags)

        fields = config.get("fields")
        if not isinstance(fields, dict) or not fields:
            raise ValueError("Telegraf requires a nonempty field map")
        self.fields: dict[str, tuple[str, str]] = {}
        for field, binding in fields.items():
            if not isinstance(field, str) or not field or field == "Quality":
                raise ValueError("Invalid Telegraf measurement field")
            if not isinstance(binding, dict) or binding.keys() != {"name", "unit"}:
                raise ValueError("Each Telegraf field requires a measurement name and unit")
            name = validate_identifier(binding["name"])
            if name == "opcua.statusCode" and self.mode == "opcua":
                raise ValueError("Reserved OPC UA status measurement name")
            unit = binding["unit"]
            if not isinstance(unit, str) or not unit.strip() or len(unit) > 32:
                raise ValueError("Invalid Telegraf measurement unit")
            self.fields[field] = (name, unit)
        if len({name for name, _ in self.fields.values()}) != len(self.fields):
            raise ValueError("Duplicate Telegraf output measurement name")

    def parse(self, line: bytes) -> list[Measurement]:
        """Normalize one unbatched JSON line. Unregistered metrics produce no observations."""
        if len(line) > MAX_OBSERVATION_LINE_BYTES:
            raise ValueError("Telegraf metric exceeds 64 KiB")
        try:
            metric = json.loads(line.decode("utf-8"), object_pairs_hook=unique_object)
        except (ValueError, RecursionError):
            raise ValueError("Invalid Telegraf JSON metric") from None
        if not isinstance(metric, dict) or not isinstance(metric.get("name"), str):
            raise ValueError("Expected one Telegraf metric per line")
        tags = metric.get("tags")
        if not isinstance(tags, dict):
            raise ValueError("Invalid Telegraf tags")
        if metric["name"] != self.measurement or any(tags.get(k) != v for k, v in self.tags.items()):
            return []
        fields = metric.get("fields")
        if not isinstance(fields, dict):
            raise ValueError("Invalid Telegraf fields")

        is_switch = self.mode == "snmp"
        bindings = self.fields
        if is_switch:
            at = _poll_time(metric.get("timestamp"))
            quality = "good"
        else:
            code = _opcua_status(fields.get("Quality"))
            quality = "uncertain" if code is None else ("good", "uncertain", "bad", "bad")[code >> 30]
            if fields.keys() == {"Quality"}:
                if code is None:
                    raise ValueError("Unrecognized OPC UA status code")
                # The listener can retain the previous sample time on a quality change.
                at = None
                bindings = {"Quality": ("opcua.statusCode", "1")}
                fields = {"Quality": code}
            else:
                at = _opcua_time(metric.get("timestamp"))
        result = []
        for field, (name, unit) in bindings.items():
            if field not in fields:
                continue
            value = fields[field]
            if is_switch:
                if type(value) is not int or not 0 <= value < 2**64:
                    raise ValueError("Invalid Telegraf interface counter or status")
            elif not isinstance(value, (int, float)) or (
                isinstance(value, float) and not math.isfinite(value)
            ):
                raise ValueError("Invalid Telegraf process measurement")
            result.append(Measurement(
                stream_id=self.stream_id, subject_id=self.subject_id,
                subject_type="link" if is_switch else "asset",
                origin=self.origin, domain="network" if is_switch else "process",
                source_at=at, clock_id=self.clock_id, quality=quality,
                name=name, unit=unit, value=value,
            ))
        return result

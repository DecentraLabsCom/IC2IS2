"""Normalize TShark field output for one enrolled direction of an industrial link."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta

from .collector import Measurement, validate_identifier

_MAC = re.compile(r"(?:[0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}")
_TIMESTAMP = re.compile(r"([0-9]{1,12})(?:\.([0-9]{1,9}))?")
_UNSIGNED = re.compile(r"(?:0[xX][0-9a-fA-F]{1,8}|[0-9]{1,10})")
_UNIX_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_COMMON_FIELDS = ("frame.time_epoch", "eth.src", "eth.dst")
# Each tuple gives the TShark field, public measurement name, and field width.
_PROFILES = {
    "profinet-rt": (
        "frameId",
        (
            ("pn_rt.frame_id", "profinet.frame_id", 16),
            ("pn_rt.cycle_counter", "profinet.cycle_counter", 16),
            ("pn_rt.ds", "profinet.data_status", 8),
        ),
    ),
    "ethernet-ip-io": (
        "connectionId",
        (
            ("enip.cpf.sai.connid", "enip.connection_id", 32),
            ("enip.cpf.sai.seq", "enip.sequence", 32),
        ),
    ),
}


def _mac(value: object) -> str:
    if not isinstance(value, str) or not _MAC.fullmatch(value):
        raise ValueError("Expected a six-octet Ethernet address")
    return value.lower()


def _uint(text: str, bits: int) -> int:
    if not _UNSIGNED.fullmatch(text):
        raise ValueError("Expected one unsigned integer per TShark field")
    value = int(text, 16 if text.lower().startswith("0x") else 10)
    if value >= 1 << bits:
        raise ValueError("TShark field exceeds its protocol width")
    return value


def _capture_time(text: str) -> tuple[str, int]:
    match = _TIMESTAMP.fullmatch(text)
    if match is None:
        raise ValueError("Invalid TShark epoch timestamp")
    whole, fraction = match.groups()
    seconds = int(whole)
    try:
        utc = (_UNIX_EPOCH + timedelta(seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%S")
    except OverflowError:
        raise ValueError("TShark epoch timestamp is out of range") from None
    suffix = "." + fraction if fraction else ""
    return utc + suffix + "Z", seconds * 1_000_000_000 + int((fraction or "").ljust(9, "0"))


class TsharkAdapter:
    """Map a provider-local Ethernet direction and frame/connection ID to one link."""

    def __init__(self, config: dict):
        protocol = config.get("protocol")
        if not isinstance(protocol, str) or protocol not in _PROFILES:
            raise ValueError("Expected a supported cyclic TShark protocol")
        selector, self._fields = _PROFILES[protocol]
        required = {
            "adapter", "providerId", "sourceId", "streamId", "subjectId", "clockId",
            "origin", "sourceMac", "destinationMac", "protocol", selector,
        }
        if set(config) != required or config["adapter"] != "tshark":
            raise ValueError("Invalid TShark registration fields")
        validate_identifier(config["providerId"])
        validate_identifier(config["sourceId"])
        self._stream = validate_identifier(config["streamId"])
        self._subject = validate_identifier(config["subjectId"])
        self._clock = validate_identifier(config["clockId"])
        self._origin = config["origin"]
        if self._origin not in ("synthetic", "infrastructure"):
            raise ValueError("Invalid network telemetry origin")
        self._src = _mac(config["sourceMac"])
        self._dst = _mac(config["destinationMac"])
        self._selector = config[selector]
        if type(self._selector) is not int or not 0 <= self._selector < 1 << self._fields[0][2]:
            raise ValueError("Invalid TShark frame or connection identifier")
        self._previous_ns: int | None = None

    def capture_command(self, interface: str) -> list[str]:
        """Stream matching frames into the decoder over a local binary pipe."""
        if not interface:
            raise ValueError("Select the authorized capture interface")
        return [
            "dumpcap", "-q", "-i", interface, "-f",
            f"ether src {self._src} and ether dst {self._dst}", "-w", "-",
        ]

    def command(self, *, pcap: str) -> list[str]:
        """Decode an approved capture or stdin ('-') without saving raw packets."""
        if not pcap:
            raise ValueError("Select a capture file or the capture pipe")
        selector_field = self._fields[0][0]
        display = (
            f"eth.src == {self._src} && eth.dst == {self._dst} && "
            f"{selector_field} == {self._selector}"
        )
        fields = [*_COMMON_FIELDS, *(field for field, _, _ in self._fields)]
        return [
            "tshark", "-n", "-l", "-r", pcap, "-Y", display, "-T", "fields",
            "-E", "separator=/t", "-E", "header=n", "-E", "quote=n", "-E", "occurrence=a",
            *(arg for field in fields for arg in ("-e", field)),
        ]

    def parse(self, line: bytes) -> list[Measurement]:
        """Accept a single TSV frame. Raw addresses and payloads are never measurements."""
        try:
            columns = line.rstrip(b"\r\n").decode("ascii").split("\t")
        except UnicodeDecodeError:
            raise ValueError("Invalid TShark field encoding") from None
        if len(columns) != len(_COMMON_FIELDS) + len(self._fields):
            raise ValueError("Unexpected TShark field count")
        timestamp, src, dst, *values = columns
        if (_mac(src), _mac(dst)) != (self._src, self._dst):
            return []
        if _uint(values[0], self._fields[0][2]) != self._selector:
            return []
        source_at, timestamp_ns = _capture_time(timestamp)
        measurements = [
            (name, _uint(value, bits), "1")
            for (_, name, bits), value in zip(self._fields, values, strict=True)
        ]
        quality = "good"
        if self._previous_ns is not None:
            interval = timestamp_ns - self._previous_ns
            if interval < 0:
                quality = "uncertain"
            else:
                measurements.append(("network.interarrival", interval, "ns"))
        # After a clock reversal the next frame starts a fresh interval baseline.
        self._previous_ns = timestamp_ns if quality == "good" else None
        return [
            Measurement(
                stream_id=self._stream, subject_type="link", subject_id=self._subject,
                origin=self._origin, domain="network", name=name, value=value, unit=unit,
                source_at=source_at, clock_id=self._clock, quality=quality,
            )
            for name, value, unit in measurements
        ]

"""Offline acceptance checks for locally installed provider tools."""

import json
import os
import re
import shutil
import struct
import subprocess
import sys
from pathlib import Path

import pytest

from ic2is2.evidence import read_observations

EXAMPLES = Path(__file__).resolve().parents[2] / "examples"


def _collect(config: Path, output: Path, *source: str, stdin: bytes | None = None) -> list[dict]:
    subprocess.run(
        [sys.executable, "-m", "ic2is2", "collect", "--config", str(config),
         "--output", str(output), *source],
        check=True, input=stdin, capture_output=True, timeout=30,
    )
    with output.open("rb") as stream:
        return list(read_observations(stream))


def _write_ethernet_pcap(path: Path, packets: list[tuple[int, bytes]]) -> None:
    with path.open("wb") as stream:
        stream.write(struct.pack("<IHHIIII", 0xA1B2C3D4, 2, 4, 0, 0, 65535, 1))
        for microseconds, frame in packets:
            stream.write(struct.pack("<IIII", 1704067200, microseconds, len(frame), len(frame)))
            stream.write(frame)


@pytest.mark.skipif(shutil.which("tshark") is None, reason="requires TShark on PATH")
def test_offline_profinet_capture_matches_metadata_fixture(tmp_path):
    # Each synthetic frame has a zero-filled process image.
    header = bytes.fromhex("020000000002 020000000001 8892 8000")
    pcap = tmp_path / "synthetic.pcap"
    _write_ethernet_pcap(pcap, [
        (at, header + bytes(40) + struct.pack("!HBB", cycle, 0x35, 0))
        for at, cycle in [(0, 1000), (1000, 1032)]
    ])
    fixtures = EXAMPLES / "network-monitoring"
    registration = fixtures / "profinet-source.json"
    capture = _collect(registration, tmp_path / "capture.jsonl", "--pcap", str(pcap))
    replay = _collect(registration, tmp_path / "replay.jsonl", "--input", str(fixtures / "profinet.tsv"))
    assert [(obs["sourceTime"], obs["data"]) for obs in capture] == [
        (obs["sourceTime"], obs["data"]) for obs in replay
    ]
    data = [o["data"] for o in capture]
    assert [d["value"] for d in data if d["name"] == "profinet.cycle_counter"] == [1000, 1032]
    assert [d["value"] for d in data if d["name"] == "network.interarrival"] == [1_000_000]


@pytest.mark.skipif(shutil.which("tshark") is None, reason="requires TShark on PATH")
def test_offline_ethernet_ip_io_exposes_connection_and_sequence(tmp_path):
    # Synthetic Ethernet, IPv4, UDP, then two CPF items (Sequenced Address and Connected Data).
    frame = bytes.fromhex(
        "020000000002 020000000001 0800 "
        "4500 0032 0001 0000 4011 f6b6 c0000201 c0000202 "
        "08ae 08ae 001e 0000 "
        "0200 0280 0800 78563412 01000000 b100 0400 0100 0000"
    )
    pcap = tmp_path / "synthetic-io.pcap"
    _write_ethernet_pcap(pcap, [(0, frame)])
    fixture = EXAMPLES / "network-monitoring" / "profinet-source.json"
    source = json.loads(fixture.read_text(encoding="utf-8"))
    del source["frameId"]
    source.update(protocol="ethernet-ip-io", connectionId=0x12345678)
    registration = tmp_path / "enip.json"
    registration.write_text(json.dumps(source), encoding="utf-8")
    records = _collect(registration, tmp_path / "enip.jsonl", "--pcap", str(pcap))
    assert {obs["data"]["name"]: obs["data"]["value"] for obs in records} == {
        "enip.connection_id": 0x12345678, "enip.sequence": 1,
    }


@pytest.mark.skipif(shutil.which("telegraf") is None, reason="requires Telegraf on PATH")
@pytest.mark.parametrize(("profile", "input_metric", "expected"), [
    ("snmp", "switch_interface,feed=port-a if_in_discards=7i", {"interface.inDiscards": 7}),
    ("opcua", 'tank_process,feed=tank-a level_mm=37.5,Quality="OK (0x0)"', {"tank.level": 37.5}),
])
def test_telegraf_file_output_preserves_source_timestamp_and_filters(tmp_path, profile, input_metric, expected):
    fixtures = EXAMPLES / "telegraf"
    template = fixtures / f"{profile}.conf"
    fixture_env = {
        "IC2IS2_SNMP_AGENT": "udp://127.0.0.1:161",
        "IC2IS2_IF_INDEX": "2",
        "IC2IS2_SNMP_USER": "fixture-reader",
        "IC2IS2_SNMP_AUTH_PASSWORD": "fixture-auth",
        "IC2IS2_SNMP_PRIV_PASSWORD": "fixture-priv",
        "IC2IS2_OPCUA_ENDPOINT": "opc.tcp://127.0.0.1:4840",
        "IC2IS2_OPCUA_SERVER_CERT": str(tmp_path / "server.pem"),
        "IC2IS2_OPCUA_CLIENT_CERT": str(tmp_path / "client.pem"),
        "IC2IS2_OPCUA_CLIENT_KEY": str(tmp_path / "key.pem"),
        "IC2IS2_OPCUA_USER": "fixture-reader",
        "IC2IS2_OPCUA_PASSWORD": "fixture-auth",
        "IC2IS2_OPCUA_LEVEL_NODE": "ns=2;s=tank-level",
    }
    example = template.read_text(encoding="utf-8")
    placeholders = set(re.findall(r"\$\{([^}]+)\}", example))
    assert placeholders <= fixture_env.keys()
    # config check initializes the complete template without starting its network input.
    subprocess.run(
        ["telegraf", "config", "check", "--strict-env-handling", "--config", str(template)],
        env={**os.environ, **fixture_env}, capture_output=True, check=True, timeout=30,
    )
    # Exercise the shipped output settings with a local file in place of a provider connection.
    output_config = "[[outputs.file]]" + example.split("[[outputs.file]]", 1)[1]
    metrics = tmp_path / "metrics.lp"
    metrics.write_text(
        input_metric.replace("feed=", "internal_tag=private,feed=")
        + ',internal_field="private" 1700000000123456789\n', encoding="utf-8",
    )
    config = tmp_path / "telegraf.conf"
    config.write_text(
        '[agent]\n  omit_hostname=true\n  precision="1ns"\n'
        '[[inputs.file]]\n  data_format="influx"\n'
        f"  files=[{json.dumps(metrics.as_posix())}]\n{output_config}", encoding="utf-8",
    )
    tool = subprocess.run(
        ["telegraf", "--config", str(config), "--once"], capture_output=True, check=True, timeout=30
    )
    assert b"private" not in tool.stdout
    records = _collect(fixtures / f"{profile}-source.json", tmp_path / "observations.jsonl", stdin=tool.stdout)
    assert {o["data"]["name"]: o["data"]["value"] for o in records} == expected
    assert all(o["sourceTime"]["at"] == "2023-11-14T22:13:20.123456789Z" for o in records)
    assert all(o["quality"] == "good" for o in records)

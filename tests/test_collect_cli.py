import json
import sys
from contextlib import contextmanager
from io import BytesIO
from pathlib import Path

import pytest

from ic2is2 import __main__ as cli
from ic2is2 import acquisition
from ic2is2.acquisition import _producer
from ic2is2.evidence import read_observations


@pytest.fixture
def registration(tmp_path):
    path = tmp_path / "registration.json"
    path.write_text(json.dumps({
        "adapter": "telegraf", "mode": "snmp", "providerId": "lab",
        "sourceId": "switch-a", "streamId": "port-a", "subjectId": "link-a",
        "origin": "synthetic", "clockId": "poller", "measurement": "port",
        "tags": {"feed": "port-a"}, "fields": {"errors": {"name": "rx.errors", "unit": "1"}},
    }), encoding="utf-8")
    return path


def run(monkeypatch, config, output, *options):
    monkeypatch.setattr(sys, "argv", ["ic2is2", "collect", "--config", str(config),
                                      "--output", str(output), *map(str, options)])
    return cli.main()


def test_import_filters_sources_and_preserves_evidence_on_bad_row(monkeypatch, tmp_path, registration):
    metric = {"name": "port", "tags": {"feed": "port-b"}, "fields": {"errors": 1},
              "timestamp": 1700000000000000123}
    ignored = json.dumps(metric)
    metric["tags"]["feed"] = "port-a"
    path = tmp_path / "metrics.jsonl"
    path.write_text(ignored + "\n" + json.dumps(metric) + "\n" + "private-invalid-input\n")
    output = tmp_path / "observations.jsonl"
    with pytest.raises(ValueError, match="line 3") as exc:
        run(monkeypatch, registration, output, "--input", path)
    assert "private-invalid-input" not in str(exc.value)
    with output.open("rb") as stream:
        observation, = read_observations(stream)
    assert observation["source"]["sequence"] == 0
    assert observation["data"]["name"] == "rx.errors"
    assert observation["sourceTime"]["at"].endswith("000000123Z")
    assert observation["origin"] == "synthetic" and "context" not in observation


def test_collect_stdin_and_report_counts(monkeypatch, tmp_path, registration, capsys):
    class Stdin:
        buffer = BytesIO(b'{"name":"port","tags":{"feed":"port-a"},"fields":{"errors":0},'
                         b'"timestamp":1700000000000000123}\n')

    monkeypatch.setattr(sys, "stdin", Stdin())
    assert run(monkeypatch, registration, tmp_path / "out.jsonl") == 0
    assert "1 observations" in capsys.readouterr().out


def test_rejects_wrong_input_type_before_starting_capture(monkeypatch, tmp_path, registration):
    output = tmp_path / "out"
    with pytest.raises(ValueError, match="TShark"):
        run(monkeypatch, registration, output, "--interface", "never-open")
    assert not output.exists()


def test_bounded_input_rejects_oversize_row(monkeypatch, tmp_path, registration):
    path = tmp_path / "metric"
    path.write_bytes(b"x" * 65537)
    with pytest.raises(ValueError, match="64 KiB"):
        run(monkeypatch, registration, tmp_path / "out", "--input", path)


def test_decoder_receives_unmodified_binary_bytes():
    producer = [sys.executable, "-c", "import sys;sys.stdout.buffer.write(bytes(range(256)))"]
    decoder = [sys.executable, "-c", "import sys;sys.stdout.buffer.write(sys.stdin.buffer.read())"]
    with _producer(decoder, producer) as stream:
        assert stream.read() == bytes(range(256))


@pytest.mark.parametrize("stage", ["upstream", "decoder"])
def test_collector_reports_subprocess_exit_after_output(stage):
    eof = [sys.executable, "-c", "pass"]
    fail = [sys.executable, "-c", "raise SystemExit(12)"]
    with pytest.raises(RuntimeError, match="status 12"):
        with _producer(fail if stage == "decoder" else eof,
                       fail if stage == "upstream" else None) as stream:
            assert stream.read() == b""


@pytest.mark.parametrize("content", [
    b"{}", b'{"adapter":"tshark","adapter":"telegraf"}', b"[]", b"z" * 65537,
], ids=["missing-keys", "duplicate-key", "array", "over-limit"])
def test_rejects_invalid_registration_before_creating_output(monkeypatch, tmp_path, content):
    path, output = tmp_path / "source", tmp_path / "output"
    path.write_bytes(content)
    with pytest.raises(ValueError):
        run(monkeypatch, path, output)
    assert not output.exists()


@pytest.mark.parametrize("option, adapter", [
    ("--interface", "profinet"), ("--pcap", "profinet"), ("--telegraf-config", "snmp"),
])
def test_collect_dispatches_provider_tools(monkeypatch, tmp_path, option, adapter):
    examples = Path(__file__).resolve().parents[1] / "examples"
    folder = examples / ("network-monitoring" if adapter == "profinet" else "telegraf")
    config = folder / f"{adapter}-source.json"
    input_file = folder / ("profinet.tsv" if adapter == "profinet" else "snmp.jsonl")
    output = tmp_path / "observations.jsonl"
    local_path = tmp_path / "approved-source"
    local_path.touch()
    commands = []

    @contextmanager
    def producer(command, capture):
        commands.append((command, capture))
        yield BytesIO(input_file.read_bytes())

    monkeypatch.setattr(acquisition, "_producer", producer)
    assert run(monkeypatch, config, output, option,
               "selected-mirror" if option == "--interface" else local_path) == 0
    [(decoder, capture)] = commands
    if option == "--interface":
        assert capture[0] == "dumpcap" and capture[capture.index("-i") + 1] == "selected-mirror"
        assert decoder[decoder.index("-r") + 1] == "-"
    elif option == "--pcap":
        assert capture is None and decoder[decoder.index("-r") + 1] == str(local_path)
    else:
        assert capture is None and decoder == ["telegraf", "--config", str(local_path)]
    with output.open("rb") as stream:
        assert len(list(read_observations(stream))) == (7 if adapter == "profinet" else 9)

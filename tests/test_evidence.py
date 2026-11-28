import json
import sys
from io import BytesIO

import pytest

from ic2is2 import __main__ as cli
from ic2is2.evidence import MAX_OBSERVATION_LINE_BYTES, read_observations


@pytest.fixture
def access_event():
    return {
        "schemaVersion": "1.0.0",
        "providerId": "test-provider",
        "subject": {"type": "gateway", "id": "gateway-a"},
        "source": {"id": "collector-a", "streamId": "access", "epochId": "boot-1", "sequence": 4},
        "origin": "infrastructure",
        "domain": "access",
        "sourceTime": {"basis": "utc", "clockId": "gateway-utc", "at": "2026-11-28T12:00:00Z"},
        "receivedAt": "2026-11-28T12:00:00.250+00:00",
        "quality": "good",
        "data": {"kind": "event", "name": "access.denied", "reasonCode": "reservation_required"},
    }


def encode_record(record):
    return json.dumps(record).encode("utf-8")


def test_mixed_observations_preserve_clock_precision_and_optional_context(access_event):
    sample = {
        **access_event,
        "subject": {"type": "asset", "id": "station-model"},
        "source": {"id": "collector-a", "streamId": "response", "epochId": "run-1", "sequence": 0},
        "origin": "simulated",
        "domain": "process",
        "sourceTime": {"basis": "model", "clockId": "model-1", "seconds": 0.125},
        "quality": "uncertain",
        "context": {
            "runId": "1c9204d2-f448-4759-86cb-06ef7bfaaced",
            "reservationRef": "reservation-ref-a",
        },
        "data": {"kind": "measurement", "name": "plant.output", "value": [0.5, 0.25], "unit": "1"},
    }
    link_event = {
        **access_event,
        "subject": {"type": "link", "id": "link-a"},
        "source": {"id": "collector-a", "streamId": "link", "epochId": "boot-1", "sequence": 0},
        "domain": "network",
        "sourceTime": {
            "basis": "monotonic", "clockId": "collector-a.boot-1",
            "nanoseconds": "9007199254740993",
        },
        "data": {"kind": "event", "name": "link.unavailable"},
    }
    records = [access_event, sample, link_event]
    assert list(read_observations(BytesIO(b"\r\n".join(map(encode_record, records))))) == records


@pytest.mark.parametrize(
    "bad_line",
    [
        b"\xff",
        b'{"schemaVersion":"1.0.0","schemaVersion":"2.0.0"}',
    ],
    ids=["invalid-utf8", "ambiguous-json"],
)
def test_reader_reports_the_line_without_reading_ahead(access_event, bad_line):
    first_line = encode_record(access_event) + b"\n"
    stream = BytesIO(first_line + bad_line + b"\n")
    observations = read_observations(stream)

    assert next(observations) == access_event
    assert stream.tell() == len(first_line)
    with pytest.raises(ValueError, match="Invalid observation JSON at line 2"):
        next(observations)


@pytest.mark.parametrize(
    "override",
    [
        {"receivedAt": "2026-11-28T13:00:00+01:00"},
        {"sourceTime": {"basis": "utc", "clockId": "clock-1", "at": "2026-02-30T12:00:00Z"}},
        {"sourceTime": {"basis": "monotonic", "clockId": "clock-1", "nanoseconds": 9007199254740993}},
        {"data": {"kind": "measurement", "name": "plant.output", "value": [float("nan")], "unit": "1"}},
        {"schemaVersion": "2.0.0"},
    ],
    ids=["non-utc-receipt", "invalid-calendar-date", "imprecise-clock", "nonfinite-output", "unknown-version"],
)
def test_reader_rejects_observations_it_cannot_interpret(access_event, override):
    record = {**access_event, **override}
    with pytest.raises(ValueError, match="Observation at line 1 does not match the schema"):
        list(read_observations(BytesIO(encode_record(record))))


def test_observation_context_disallows_credentials_without_echoing_the_value(access_event):
    access_event["context"] = {"sessionTicket": "fixture-ticket-value"}

    with pytest.raises(ValueError, match="Observation at line 1 does not match the schema") as error:
        list(read_observations(BytesIO(encode_record(access_event))))

    assert "fixture-ticket-value" not in str(error.value)


def test_reader_enforces_the_line_size_limit(access_event):
    record = encode_record(access_event)
    at_limit = record.ljust(MAX_OBSERVATION_LINE_BYTES - 1) + b"\n"
    assert list(read_observations(BytesIO(at_limit))) == [access_event]
    with pytest.raises(ValueError, match="Observation at line 2 exceeds 64 KiB"):
        list(read_observations(BytesIO(at_limit + b" " + at_limit)))


def test_cli_verifies_an_event_feed_without_experiment_inputs(access_event, monkeypatch, tmp_path, capsys):
    path = tmp_path / "observations.jsonl"
    event_without_timestamp = {**access_event, "sourceTime": None}
    path.write_bytes(encode_record(event_without_timestamp) + b"\n")
    monkeypatch.setattr(sys, "argv", ["ic2is2", "verify-observations", str(path)])

    assert cli.main() == 0
    assert "1 observations match the schema" in capsys.readouterr().out


def test_cli_rejects_an_empty_observation_feed(monkeypatch, tmp_path):
    path = tmp_path / "observations.jsonl"
    path.touch()
    monkeypatch.setattr(sys, "argv", ["ic2is2", "verify-observations", str(path)])

    with pytest.raises(ValueError, match="The file contains no observations"):
        cli.main()

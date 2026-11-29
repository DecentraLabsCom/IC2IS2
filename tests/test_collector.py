from dataclasses import replace
from unittest.mock import Mock

import pytest

from ic2is2.collector import JsonlCollector, Measurement
from ic2is2.evidence import read_observations

RECEIPT = "2026-11-28T10:30:42.123456Z"
FRAME = Measurement(
    stream_id="field-a", subject_type="link", subject_id="loop-a", origin="infrastructure",
    domain="network", name="frame.sequence", value=108, unit="1",
    source_at="2026-11-28T10:30:40.123456789Z", clock_id="capture-clock",
)


def read_file(path):
    with path.open("rb") as stream:
        return list(read_observations(stream))


def test_streams_share_a_receipt_time_and_restart_with_a_new_epoch(tmp_path):
    other = replace(FRAME, stream_id="state", quality="uncertain", source_at=None)
    path = tmp_path / "first.jsonl"
    with JsonlCollector(path, "provider-a", "collector-a") as collector:
        assert collector.write_batch([FRAME, other, FRAME], received_at=RECEIPT) == 3
        # A completed batch is readable while the collector is running.
        records = read_file(path)
        assert [r["source"]["sequence"] for r in records] == [0, 0, 1]
        assert {r["receivedAt"] for r in records} == {RECEIPT}
        assert records[0]["sourceTime"]["at"] == FRAME.source_at
        assert records[1]["sourceTime"] is None
        assert records[1]["quality"] == "uncertain"
        assert records[0]["data"]["value"] == 108
        assert all(r["providerId"] == "provider-a" and "context" not in r for r in records)
    with pytest.raises(FileExistsError):
        JsonlCollector(path, "provider-a", "collector-a")
    second = tmp_path / "second.jsonl"
    with JsonlCollector(second, "provider-a", "collector-a") as collector:
        collector.write_batch([FRAME])
    restarted = read_file(second)[0]
    assert restarted["source"]["sequence"] == 0
    assert restarted["source"]["epochId"] != records[0]["source"]["epochId"]
    assert read_file(path) == records


def test_full_spool_refuses_entire_batch_without_losing_capacity_or_sequence(tmp_path):
    reference = tmp_path / "reference.jsonl"
    with JsonlCollector(reference, "provider-a", "collector-a") as collector:
        collector.write_batch([FRAME, FRAME], received_at=RECEIPT)
    limit = reference.stat().st_size
    path = tmp_path / "bounded.jsonl"
    with JsonlCollector(path, "provider-a", "collector-a", max_bytes=limit) as collector:
        collector.write_batch([FRAME], received_at=RECEIPT)
        first_batch = path.read_bytes()
        with pytest.raises(ValueError, match="byte limit"):
            collector.write_batch([FRAME, FRAME], received_at=RECEIPT)
        assert path.read_bytes() == first_batch
        collector.write_batch([FRAME], received_at=RECEIPT)
    assert path.stat().st_size == limit
    assert [r["source"]["sequence"] for r in read_file(path)] == [0, 1]


def test_invalid_adapter_output_is_not_partially_saved_or_echoed(tmp_path):
    path = tmp_path / "evidence.jsonl"
    with JsonlCollector(path, "provider-a", "collector-a") as collector:
        bad = replace(FRAME, source_at="unapproved/raw/input")
        with pytest.raises(ValueError) as error:
            collector.write_batch([FRAME, bad])
        assert "unapproved" not in str(error.value)
        assert path.read_bytes() == b""
        assert collector.write_batch([]) == 0
        collector.write_batch([FRAME])
    assert read_file(path)[0]["source"]["sequence"] == 0


def test_short_disk_write_rolls_back_partial_json_and_preserves_sequence(tmp_path):
    path = tmp_path / "short-write.jsonl"
    with JsonlCollector(path, "provider-a", "collector-a") as collector:
        collector.write_batch([FRAME])
        before = path.read_bytes()
        file = collector._output
        short = Mock(wraps=file)
        short.write.side_effect = lambda batch: file.write(batch[:7])
        collector._output = short
        with pytest.raises(OSError, match="Incomplete write"):
            collector.write_batch([FRAME, FRAME])
        assert path.read_bytes() == before
        collector._output = file
        collector.write_batch([FRAME])
    assert [r["source"]["sequence"] for r in read_file(path)] == [0, 1]


@pytest.mark.parametrize("provider,source,limit", [("a b", "feed", 10), ("a", "feed?", 10),
                                                   ("a", "feed", 0)])
def test_invalid_enrollment_does_not_create_output(tmp_path, provider, source, limit):
    path = tmp_path / "invalid.jsonl"
    with pytest.raises(ValueError):
        JsonlCollector(path, provider, source, max_bytes=limit)
    assert not path.exists()

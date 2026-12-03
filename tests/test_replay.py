import copy
import json
import sys
from pathlib import Path

import pytest

from ic2is2.__main__ import main
from ic2is2.collector import JsonlCollector
from ic2is2.evidence import read_observations, validate_observation
from ic2is2.replay import evaluate, replay
from ic2is2.replay_report import render_replay
from ic2is2.replay_timing import elapsed

RUN_ID = "e68e3090-a1b0-4bdb-b6b0-57d037924461"


def observation(source, stream, sequence, ms, *, epoch="boot-a", value=None, reference=None):
    data = {"kind": "event", "name": stream}
    if value is not None:
        data = {"kind": "measurement", "name": stream, "value": value, "unit": "deg"}
    if reference is not None:
        data["reference"] = reference["source"]
    return {
        "schemaVersion": "1.1.0" if reference else "1.0.0",
        "providerId": "bench",
        "subject": {"type": "asset", "id": "testbed"},
        "source": {"id": source, "streamId": stream, "epochId": epoch, "sequence": sequence},
        "sourceTime": {"basis": "monotonic", "clockId": source, "nanoseconds": str(ms * 1_000_000)},
        "receivedAt": "2026-12-03T10:00:00Z",
        "origin": "synthetic",
        "domain": "process",
        "quality": "good",
        "data": data,
        "context": {"runId": RUN_ID},
    }


def signal(source, stream):
    return {"sourceId": source, "streamId": stream, "name": stream}


def profile(producer="camera", consumer="vision"):
    return {
        "schemaVersion": "1.0.0",
        "id": "testbed",
        "providerId": "bench",
        "flows": [{
            "id": "feedback",
            "producer": signal(producer, "capture"),
            "consumer": signal(consumer, "use"),
            "deadlineMs": 27,
        }],
        "tracking": [{
            "id": "attitude",
            "reference": signal("board", "setpoint"),
            "measured": signal("board", "angle"),
            "actuation": signal("board", "drive"),
            "unit": "deg",
            "maxGapMs": 20,
        }],
    }


def test_flow_preserves_source_epoch_reuse_and_clock_uncertainty():
    first = observation("camera", "capture", 0, 100)
    rebooted = observation("camera", "capture", 0, 200, epoch="boot-b")
    uses = [
        observation("vision", "use", 1, 115, reference=first),
        observation("vision", "use", 2, 132, reference=first),
        observation("vision", "use", 3, 210, reference=rebooted),
    ]
    records = [first, rebooted, *uses, first]
    config = profile()
    unaligned = evaluate(config, records)["flows"]["feedback"]
    assert [row["status"] for row in unaligned["uses"]] == ["incomparableClock"] * 3
    config["clocks"] = {
        "vision": {"basis": "monotonic", "offsetNs": 10_000_000, "uncertaintyNs": 1_000_000},
        "camera": {"basis": "monotonic", "offsetNs": 0, "uncertaintyNs": 2_000_000},
    }
    report = evaluate(config, records)
    flow = report["flows"]["feedback"]
    assert report["duplicates"] == 1
    assert flow["producerCount"] == 2
    assert flow["reusedUses"] == 1
    assert [row["ageMs"] for row in flow["uses"]] == [25, 42, 20]
    assert [row["deadline"] for row in flow["uses"]] == ["uncertain", "late", "onTime"]
    assert flow["uses"][2]["producer"]["epochId"] == "boot-b"
    assert report == evaluate(config, reversed(records))


def test_tracking_aligns_snapshots_and_excludes_gaps_and_bad_measurements():
    samples = []
    for sequence, ms in enumerate((0, 10, 20, 90, 100)):
        samples += [
            observation("board", "setpoint", sequence, ms, value=2),
            observation("board", "angle", sequence, ms, value=1),
            observation("board", "drive", sequence, ms, value=3),
        ]
    samples[10]["quality"] = "bad"
    tracking = evaluate(profile(), samples)["tracking"]["attitude"]
    assert tracking["validSamples"] == 4
    assert tracking["observedSamples"] == 5
    assert tracking["gapCount"] == 1
    assert tracking["observedIntervalMedianMs"] == 10
    assert tracking["validDurationS"] == pytest.approx(0.02)
    assert tracking["iae"] == pytest.approx(0.02)
    assert tracking["rmse"] == 1
    assert tracking["samples"][0]["actuation"] == {"value": 3, "unit": "deg"}
    assert tracking["samples"][3]["measured"] is None


def test_plc_feedback_and_unreferenced_or_missing_uses():
    cfg = profile("remote-io", "plc")
    sample = observation("remote-io", "capture", 4, 10)
    missing = observation("remote-io", "capture", 99, 20)
    plc_rows = [
        observation("plc", "use", 1, 11),
        observation("plc", "use", 2, 20, reference=missing),
        observation("plc", "use", 3, 24, reference=sample),
    ]
    plc_rows[2]["sourceTime"]["clockId"] = "remote-io"
    flow = evaluate(cfg, [sample, *plc_rows])["flows"]["feedback"]
    assert [row["status"] for row in flow["uses"]] == ["missingReference", "missingProducer", "ok"]
    assert flow["uses"][2]["ageMs"] == 14
    assert flow["durationCoverage"] == pytest.approx(1 / 3)


def test_conflicting_duplicates_and_multiple_runs_are_rejected():
    row = observation("app", "send", 0, 1)
    altered = copy.deepcopy(row)
    altered["quality"] = "uncertain"
    with pytest.raises(ValueError, match="Conflicting"):
        evaluate(profile(), [row, altered])
    altered["context"]["runId"] = "7da28c09-4fac-4405-a37a-aa749cd66199"
    with pytest.raises(ValueError, match="multiple runs"):
        evaluate(profile(), [row, altered])
    row["context"]["runId"] = RUN_ID.upper()
    assert evaluate(profile(), [row, altered], run_id=RUN_ID)["observationCount"] == 1


def test_writer_and_cli_replay_use_native_observation_identity(tmp_path, monkeypatch, capsys):
    origin = observation("camera", "capture", 55, 10)
    used = observation("vision", "use", 0, 20, reference=origin)
    sample = observation("board", "angle", 0, 20, value=1)
    legacy = {**used, "schemaVersion": "1.0.0"}
    with pytest.raises(ValueError):
        validate_observation(legacy)
    first, second = tmp_path / "origin.jsonl", tmp_path / "used.jsonl"
    for path, rows in ((first, [origin]), (second, [used])):
        row = rows[0]
        with JsonlCollector(path, "bench", row["source"]["id"]) as writer:
            with pytest.raises(ValueError, match="registered producer"):
                writer.write_observations([row, sample])
            assert writer.write_observations(rows) == 1
        with path.open("rb") as stream:
            assert list(read_observations(stream)) == rows
    tracking_path = tmp_path / "tracking.jsonl"
    tracking_path.write_text(json.dumps(sample) + "\n", encoding="utf-8")

    config_path = tmp_path / "profile.json"
    config_path.write_text(json.dumps(profile()), encoding="utf-8")
    html = tmp_path / "report.html"
    args = ["ic2is2", "replay", "--profile", str(config_path), "--html", str(html),
            str(first), str(second), str(tracking_path)]
    monkeypatch.setattr(sys, "argv", args)
    assert main() == 0
    output = json.loads(capsys.readouterr().out)
    assert output["flows"]["feedback"]["uses"][0]["producer"]["sequence"] == 55
    assert len(output["inputsSha256"]) == 3
    assert "data:image/png;base64," in html.read_text(encoding="utf-8")
    with pytest.raises(FileExistsError):
        main()


def test_snapshot_does_not_integrate_across_boots_or_join_ambiguous_values():
    rows = []
    for sequence, ms, epoch in ((0, 0, "a"), (1, 10, "a"), (0, 12, "b")):
        rows += [
            observation("board", "setpoint", sequence, ms, epoch=epoch, value=2),
            observation("board", "angle", sequence, ms, epoch=epoch, value=1),
        ]
    assert evaluate(profile(), rows)["tracking"]["attitude"]["validDurationS"] == 0.01
    rows.append(observation("board", "setpoint", 2, 10, value=3))
    result = evaluate(profile(), rows)["tracking"]["attitude"]
    assert result["validSamples"] == 2
    assert result["iae"] is None


def test_submicrosecond_utc_difference_and_native_model_clock():
    first = {"basis": "utc", "clockId": "clock", "at": "2026-12-03T10:00:00.999999999+00:00"}
    last = {**first, "at": "2026-12-03T10:00:01.000000001Z"}
    assert elapsed(first, last, {}) == (2, 0)
    model = {"basis": "model", "clockId": "model", "seconds": 0.11}
    assert elapsed(model, {**model, "seconds": 0.12}, {}) == (10_000_000, 0)
    assert elapsed(first, None, {}) is None


def test_negative_age_and_mismatched_clocks_are_not_used_as_durations():
    produced = observation("camera", "capture", 0, 100)
    used = observation("vision", "use", 0, 99, reference=produced)
    cfg = profile()
    cfg["clocks"] = {
        "vision": {"basis": "monotonic", "offsetNs": 0, "uncertaintyNs": 1_000_000},
        "camera": {"basis": "monotonic", "offsetNs": 0, "uncertaintyNs": 0},
    }
    assert evaluate(cfg, [produced, used])["flows"]["feedback"]["uses"][0]["status"] == "clockUncertain"
    cfg["clocks"]["vision"]["uncertaintyNs"] = 0
    assert evaluate(cfg, [produced, used])["flows"]["feedback"]["uses"][0]["status"] == "useBeforeOrigin"
    cfg["clocks"]["vision"]["basis"] = "utc"
    assert evaluate(cfg, [produced, used])["flows"]["feedback"]["uses"][0]["status"] == "incomparableClock"


@pytest.mark.parametrize(("bank", "flow", "ages"), [
    ("drone", "camera-to-vision", [18, 41]),
    ("plc", "remote-input-to-plc-task", [11, 25, 10]),
])
def test_documented_replay_examples(bank, flow, ages):
    examples = Path(__file__).resolve().parents[1] / "examples" / "replay"
    result = replay(examples / f"{bank}.profile.json", [examples / f"{bank}.jsonl"])
    assert [row["ageMs"] for row in result["flows"][flow]["uses"]] == ages
    html = render_replay(result)
    assert f"Replay · {bank}" in html
    assert "data:image/png;base64," in html
    if bank == "drone":
        assert result["tracking"]["app-telemetry"]["gapCount"] == 1
        assert result["tracking"]["pitch"]["gapCount"] == 0


def test_profile_rejects_misspelled_flow_references():
    spec = profile()
    spec["tracking"][0]["eventFlows"] = ["missing"]
    with pytest.raises(ValueError, match="unknown event flow"):
        evaluate(spec, [])

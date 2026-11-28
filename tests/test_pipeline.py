from __future__ import annotations

import copy
import math

import pytest

from ic2is2.analyzer import analyze
from ic2is2.capture import select_execution_interface, validate_signal
from ic2is2.executor_lock import load_source_lock
from ic2is2.profiles import load_profile
from ic2is2.report import comparison_report, run_report
from ic2is2.store import load_run, save_run, validate_profile


@pytest.fixture
def capture():
    timestamp = "2026-11-27T19:00:00+00:00"
    experiment = load_profile("statespace")
    experiment["durationS"] = 0.3
    return {
        "startedAt": timestamp,
        "endedAt": timestamp,
        "experiment": experiment,
        "model": {
            "fmuFile": "StateSpace.fmu",
            "fmuSha256": "a" * 64,
            "fmiVersion": "3.0",
            "modelName": "StateSpace",
            "initialOutput": 0.0,
            "executionInterface": "CoSimulation",
        },
        "softwareVersions": {"executor": "0.3.11", "fmpy": "0.3.32", "websockets": "17.1"},
        "samples": [
            {
                "sequence": index + 1,
                "source_timestamp_utc": None,
                "received_timestamp_utc": timestamp,
                "sent_monotonic_ns": 100_000_000 * index + 5_000_000,
                "received_monotonic_ns": 100_000_000 * index + 10_000_000,
                "command_model_time": index / 10,
                "model_time": (index + 1) / 10,
                "reference": 0.6,
                "commanded_input": 0.0,
                "control_input": 0.0,
                "process_output": 0.0,
                "feedback_sequence": index or None,
                "feedback_model_time": index / 10,
                "feedback_output": 0.0,
                "input_events_applied": 1,
                "executor_compute_ms": 1.0,
                "stop_reason": "target_reached",
            }
            for index in range(3)
        ],
        "probes": [
            {"sequence": 1, "timestamp_utc": timestamp, "monotonic_ns": 3_000_000, "rtt_ms": 2.0},
            {"sequence": 2, "timestamp_utc": timestamp, "monotonic_ns": 200_000_000, "rtt_ms": 4.0},
        ],
    }


@pytest.fixture
def image_identity():
    return {
        "imageId": "sha256:" + "b" * 64,
        "sourceCommit": "c" * 40,
        "sourceDirty": False,
        "sourceLockMatched": False,
        "releaseLock": load_source_lock(),
    }


def test_nominal_run_is_self_contained(tmp_path, capture, image_identity):
    run_dir = save_run(tmp_path, capture, image_identity, delay_steps=0)
    manifest, rows, probes = load_run(run_dir)

    assert manifest["runId"] == run_dir.name
    assert manifest["sourceKind"] == "SYNTHETIC_FIXTURE"
    assert manifest["reservationKey"] is None
    assert manifest["executorBuild"] == image_identity
    assert manifest["experiment"] == capture["experiment"]
    assert rows == capture["samples"]
    assert probes == capture["probes"]
    metrics, residuals = analyze(manifest, rows, probes)

    assert metrics["control"]["iae"] == pytest.approx(0.18)
    assert metrics["control"]["ise"] == pytest.approx(0.108)
    assert metrics["control"]["itae"] == pytest.approx(0.027)
    assert metrics["residual"]["rmse"] == 0.0
    assert metrics["network"]["rtt_median_ms"] == 3.0
    assert all(row["estimated_output"] == 0.0 for row in residuals)


def test_profile_with_physical_units_and_no_predictor(tmp_path, capture, image_identity):
    experiment = load_profile("smart-warehouse")
    experiment["durationS"] = 0.3
    capture["experiment"] = experiment
    capture["model"].update(modelName="Warehouse", fmuFile="SmartWarehouseCell-linux64.fmu", fmiVersion="2.0")
    capture["model"]["initialOutput"] = 1.5
    for row in capture["samples"]:
        row.update(reference=experiment["controller"]["reference"], process_output=1.5, feedback_output=1.5)
        row.update(commanded_input=1.3, control_input=1.3)

    run_dir = save_run(tmp_path, capture, image_identity, delay_steps=0)
    metrics, residuals = analyze(*load_run(run_dir))
    assert metrics["control"]["final_output"] == 1.5
    assert metrics["residual"] is None
    assert residuals == []
    report = run_report(tmp_path, run_dir)
    assert "m_per_s" in report.read_text(encoding="utf-8")
    assert not (tmp_path / "processed" / run_dir.name / "residuals.csv").exists()

    capture["samples"][0].update(commanded_input=1.5, control_input=1.5)
    with pytest.raises(ValueError, match="input limits"):
        save_run(tmp_path, capture, image_identity, delay_steps=0)


def test_profile_rejects_ambiguous_limits_and_shapes():
    profile = load_profile("statespace")
    profile["controller"]["initialInput"] = -1
    with pytest.raises(ValueError, match="input limits"):
        validate_profile(profile)
    with pytest.raises(ValueError, match="shape"):
        validate_signal(
            {"variable": "u", "unit": "1", "representation": "singleton-vector"},
            {"u": {"type": "Float64", "causality": "input", "dimensions": [{"start": 2}]}},
            "input",
            {},
        )


def test_model_exchange_profile_is_supported_without_cosimulation():
    profile = load_profile("statespace")
    profile["executionInterface"] = "ModelExchange"

    assert select_execution_interface(
        profile, {"supportsModelExchange": True, "supportsCoSimulation": False}
    ) == "ModelExchange"


def test_legacy_profile_defaults_to_cosimulation():
    profile = load_profile("statespace")
    profile.pop("executionInterface", None)

    validate_profile(profile)
    assert select_execution_interface(profile, {"supportsCoSimulation": True}) == "CoSimulation"


def test_profile_rejects_model_exchange_when_not_declared():
    profile = load_profile("statespace")
    profile["executionInterface"] = "ModelExchange"

    with pytest.raises(ValueError, match="does not declare.*ModelExchange"):
        select_execution_interface(profile, {"supportsModelExchange": False, "supportsCoSimulation": True})


def test_profile_rejects_unknown_execution_interface():
    profile = load_profile("statespace")
    profile["executionInterface"] = "ScheduledExecution"

    with pytest.raises(ValueError, match="is not one of"):
        validate_profile(profile)


def test_run_manifest_and_report_record_model_exchange(tmp_path, capture, image_identity):
    capture["experiment"]["executionInterface"] = "ModelExchange"
    capture["model"]["executionInterface"] = "ModelExchange"

    run_dir = save_run(tmp_path, capture, image_identity, delay_steps=0)
    manifest, _, _ = load_run(run_dir)
    report = run_report(tmp_path, run_dir)

    assert manifest["model"]["executionInterface"] == "ModelExchange"
    assert "ModelExchange" in report.read_text(encoding="utf-8")


def test_run_rejects_execution_interface_mismatch(tmp_path, capture, image_identity):
    capture["experiment"]["executionInterface"] = "ModelExchange"

    with pytest.raises(ValueError, match="execution interface"):
        save_run(tmp_path, capture, image_identity, delay_steps=0)


def test_signal_bounds_and_units_match_model_description():
    signal = {"variable": "speed", "unit": "rad/s", "representation": "scalar"}
    metadata = {"speed": {"type": "Real", "causality": "output", "unit": "rpm"}}
    with pytest.raises(ValueError, match="unit"):
        validate_signal(signal, metadata, "output", {})


def test_delayed_feedback_is_aligned_to_the_command_time(tmp_path, capture, image_identity):
    for index in range(1, 3):
        capture["samples"][index]["feedback_sequence"] = index - 1 or None
        capture["samples"][index]["feedback_model_time"] = (index - 1) / 10

    run_dir = save_run(tmp_path, capture, image_identity, delay_steps=1)
    manifest, rows, probes = load_run(run_dir)
    metrics, _ = analyze(manifest, rows, probes)

    assert metrics["network"]["feedback_age_model_ms_max"] == pytest.approx(100.0)
    assert metrics["network"]["feedback_age_model_ms_mean_at_control_tick"] == pytest.approx(200 / 3)


def test_prediction_aligns_the_step_output_with_the_effective_input(tmp_path, capture, image_identity):
    for row in capture["samples"]:
        row["process_output"] = -0.5 * math.expm1(-0.2 * row["model_time"])
        row["commanded_input"] = row["control_input"] = 0.5
        row["feedback_output"] = -0.5 * math.expm1(-0.2 * row["feedback_model_time"])
    run_dir = save_run(tmp_path, capture, image_identity, delay_steps=0)
    metrics, residuals = analyze(*load_run(run_dir))

    assert metrics["residual"]["rmse"] < 1e-12
    assert residuals[0]["estimated_output"] == pytest.approx(0.00990066334662)


@pytest.mark.parametrize(
    ("field", "value", "error"),
    [
        ("sequence", 7, "sequence"),
        ("input_events_applied", 0, "input_events_applied"),
        ("process_output", float("nan"), "finite"),
        ("feedback_sequence", None, "feedback"),
        ("command_model_time", 0.15, "model time"),
    ],
)
def test_capture_rejects_inconsistent_evidence(tmp_path, capture, image_identity, field, value, error):
    capture["samples"][1][field] = value
    with pytest.raises(ValueError, match=error):
        save_run(tmp_path, capture, image_identity, delay_steps=0)
    assert list((tmp_path / "raw").glob("*")) == []


def test_tampering_and_incomplete_runs_are_detected(tmp_path, capture, image_identity):
    incomplete = copy.deepcopy(capture)
    incomplete["samples"].pop()
    with pytest.raises(ValueError, match="horizon"):
        save_run(tmp_path, incomplete, image_identity, delay_steps=0)

    run_dir = save_run(tmp_path, capture, image_identity, delay_steps=0)
    with (run_dir / "control.csv").open("a", encoding="utf-8") as stream:
        stream.write("tampered\n")
    with pytest.raises(ValueError, match="checksums"):
        load_run(run_dir)


def test_reports_are_rebuilt_without_running_the_fixture(tmp_path, capture, image_identity):
    nominal = save_run(tmp_path, capture, image_identity, delay_steps=0)
    report = run_report(tmp_path, nominal)
    checksums = (nominal / "checksums.txt").read_bytes()
    original_report = report.read_bytes()
    assert run_report(tmp_path, nominal).read_bytes() == original_report
    assert (nominal / "checksums.txt").read_bytes() == checksums
    assert (report.parent / "series.png").stat().st_size > 0

    capture["samples"][1]["feedback_sequence"] = None
    capture["samples"][1]["feedback_model_time"] = 0.0
    capture["samples"][2]["feedback_sequence"] = 1
    capture["samples"][2]["feedback_model_time"] = 0.1
    delayed = save_run(tmp_path, capture, image_identity, delay_steps=1)
    comparison = comparison_report(tmp_path, nominal, delayed)
    assert nominal.name in comparison.read_text(encoding="utf-8")
    assert delayed.name in comparison.read_text(encoding="utf-8")
    assert (comparison.parent / "comparison.json").is_file()
    with pytest.raises(ValueError, match="one nominal and one delayed"):
        comparison_report(tmp_path, nominal, nominal)

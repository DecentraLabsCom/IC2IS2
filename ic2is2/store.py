"""Validate and publish the raw evidence for one fixture execution."""

from __future__ import annotations

import csv
import hashlib
import json
import math
import tempfile
from datetime import datetime, timedelta
from functools import cache
from pathlib import Path
from uuid import uuid4

from jsonschema import Draft202012Validator, FormatChecker, ValidationError

from . import __version__

RAW_FILES = ("manifest.json", "control.csv", "network.csv")
SCHEMA_VERSION = "0.3.0"
RUN_SCHEMAS = {
    "0.1.0": ("experiment-run", "control-sample"),
    "0.2.0": ("experiment-run-v2", "control-sample-v2"),
    SCHEMA_VERSION: ("experiment-run-v3", "control-sample-v2"),
}
EXPERIMENT_SCHEMA_VERSIONS = frozenset({"0.2.0", SCHEMA_VERSION})


@cache
def schema(name: str) -> Draft202012Validator:
    schema_path = Path(__file__).with_name("schemas") / f"{name}.schema.json"
    spec = json.loads(schema_path.read_text(encoding="utf-8"))
    Draft202012Validator.check_schema(spec)
    return Draft202012Validator(spec, format_checker=FormatChecker())


def schema_columns(name: str) -> dict[str, frozenset[str]]:
    document = schema(name).schema
    if not isinstance(document, dict):
        raise ValueError(f"Schema '{name}' must be an object")
    properties = document.get("properties")
    if not isinstance(properties, dict):
        raise ValueError(f"Schema '{name}' must define object properties")

    columns: dict[str, frozenset[str]] = {}
    for field, property_schema in properties.items():
        if not isinstance(field, str) or not isinstance(property_schema, dict):
            raise ValueError(f"Schema '{name}' contains an invalid property definition")
        raw_types = property_schema.get("type")
        if isinstance(raw_types, str):
            types = [raw_types]
        elif isinstance(raw_types, list):
            types = [value for value in raw_types if isinstance(value, str)]
            if len(types) != len(raw_types):
                raise ValueError(f"Schema '{name}' contains an invalid property type")
        else:
            raise ValueError(f"Schema '{name}' contains an invalid property type")
        if not types:
            raise ValueError(f"Schema '{name}' contains an empty property type")
        columns[field] = frozenset(types)
    return columns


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


def write_json(path: Path, value: dict) -> None:
    path.write_text(json.dumps(value, indent=2, allow_nan=False) + "\n", encoding="utf-8")


def write_rows(path: Path, columns: list[str], rows: list[dict]) -> None:
    with path.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=columns)
        writer.writeheader()
        writer.writerows(rows)


def read_rows(path: Path, name: str) -> list[dict]:
    columns = schema_columns(name)
    rows = []
    with path.open(newline="", encoding="utf-8") as stream:
        reader = csv.DictReader(stream)
        if reader.fieldnames != list(columns):
            raise ValueError(f"Unexpected columns in {path.name}")
        for line_number, row in enumerate(reader, start=2):
            if len(row) != len(columns) or any(value is None for value in row.values()):
                raise ValueError(f"Invalid row {line_number} in {path.name}")
            converted = {}
            for field, types in columns.items():
                value = row[field]
                if value == "" and "null" in types:
                    converted[field] = None
                elif "integer" in types:
                    converted[field] = int(value)
                elif types == {"number"}:
                    converted[field] = float(value)
                else:
                    converted[field] = value
            rows.append(converted)
    return rows


def checksum_text(directory: Path, names: tuple[str, ...]) -> str:
    lines = []
    for name in names:
        with (directory / name).open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        lines.append(f"{digest}  {name}\n")
    return "".join(lines)


def as_utc(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    if parsed.utcoffset() != timedelta(0):
        raise ValueError("Expected a UTC timestamp")
    return parsed


def check_timing(actual: float, expected: float) -> bool:
    return math.isclose(actual, expected, abs_tol=1e-9, rel_tol=0)


def validate_profile(profile: dict) -> None:
    validate_record("experiment-profile", profile)
    controller = profile["controller"]
    lower = controller["inputMin"]
    upper = controller["inputMax"]
    if lower >= upper or not lower <= controller["initialInput"] <= upper:
        raise ValueError("Invalid controller input limits or initial input")
    count = profile["durationS"] / profile["stepSizeS"]
    if not math.isfinite(count) or count < 1 or not check_timing(count, round(count)):
        raise ValueError("The experiment horizon must contain a whole number of steps")
    input_name = profile["signals"]["input"]["variable"]
    if input_name in profile["initialInputs"] or input_name in profile["parameters"]:
        raise ValueError("Set the controlled input's initial value in the controller configuration")


def experiment_config(manifest: dict) -> dict:
    """Read an experiment from an archived or current manifest."""
    if manifest["schemaVersion"] in EXPERIMENT_SCHEMA_VERSIONS:
        return manifest["experiment"]
    model = manifest["model"]
    mapping = manifest["signalMap"]
    return {
        "id": manifest["experimentDefinition"],
        "title": Path(model["fmuFile"]).stem,
        "stepSizeS": manifest["stepSizeS"],
        "durationS": manifest["durationS"],
        "controller": {**manifest["controller"], "inputMin": 0.0, "inputMax": 1.0},
        "signals": {
            "input": {"variable": mapping["controlInput"], "unit": mapping["unit"]},
            "output": {"variable": mapping["processOutput"], "unit": mapping["unit"]},
        },
        "predictor": {"kind": "first-order", "a": model["a"], "b": model["b"]},
    }


def run_schemas(manifest: dict) -> tuple[str, str]:
    version = manifest.get("schemaVersion")
    if not isinstance(version, str) or version not in RUN_SCHEMAS:
        raise ValueError(f"Unsupported run schema version: {version}")
    return RUN_SCHEMAS[version]


def validate_feedback(row: dict, previous: dict | None, initial_output: float) -> None:
    expected = (
        (None, 0.0, initial_output)
        if previous is None
        else (previous["sequence"], previous["model_time"], previous["process_output"])
    )
    observed = (row["feedback_sequence"], row["feedback_model_time"], row["feedback_output"])
    if observed != expected:
        raise ValueError(f"Unexpected feedback for sequence {row['sequence']}")


def validate_run(manifest: dict, samples: list[dict], probes: list[dict]) -> None:
    manifest_schema, sample_schema = run_schemas(manifest)
    validate_record(manifest_schema, manifest)
    if manifest["schemaVersion"] == SCHEMA_VERSION:
        executor_build = manifest["executorBuild"]
        release_lock = executor_build["releaseLock"]
        image = release_lock["containerImage"]
        expected_reference = (
            f"{image['repository']}:{release_lock['version']}@{image['digest']}"
        )
        if image["reference"] != expected_reference:
            raise ValueError("FMU-Executor release lock has an inconsistent container reference")
        if executor_build["sourceLockMatched"] and (
            executor_build["sourceDirty"] or executor_build["sourceCommit"] != release_lock["commit"]
        ):
            raise ValueError("Executor source cannot match the release lock when dirty or at another commit")
    experiment = experiment_config(manifest)
    if manifest["schemaVersion"] in EXPERIMENT_SCHEMA_VERSIONS:
        validate_profile(experiment)
    expected_interface = experiment.get("executionInterface", "CoSimulation")
    if manifest["model"]["executionInterface"] != expected_interface:
        raise ValueError("Manifest execution interface does not match the experiment profile")
    started_at = as_utc(manifest["startedAt"])
    ended_at = as_utc(manifest["endedAt"])
    if ended_at < started_at:
        raise ValueError("Execution UTC interval is inverted")
    if not samples or not probes:
        raise ValueError("Execution must contain control samples and RTT probes")

    step = experiment["stepSizeS"]
    duration = experiment["durationS"]
    controller = experiment["controller"]
    profile = manifest["networkProfile"]
    delay = profile["delaySteps"]
    expected_profile = f"feedback_delay_{delay}_steps" if delay else "nominal"
    if delay >= len(samples) or profile["name"] != expected_profile or not check_timing(
        profile["delayModelSeconds"], step * delay
    ):
        raise ValueError("Invalid feedback delay profile")

    previous_time = 0.0
    previous_sequence = None
    previous_receive = 0
    for index, row in enumerate(samples):
        validate_record(sample_schema, row)
        if previous_sequence is not None and row["sequence"] != previous_sequence + 1:
            raise ValueError(f"Non-consecutive control sequence at row {index + 1}")
        target = min(duration, previous_time + step)
        if not (
            row["model_time"] > previous_time
            and check_timing(row["command_model_time"], previous_time)
            and check_timing(row["model_time"], target)
        ):
            raise ValueError(f"Inconsistent model time at sequence {row['sequence']}")
        if not previous_receive <= row["sent_monotonic_ns"] <= row["received_monotonic_ns"]:
            raise ValueError(f"Inconsistent monotonic timestamps at sequence {row['sequence']}")
        if not started_at <= as_utc(row["received_timestamp_utc"]) <= ended_at:
            raise ValueError(f"Reception outside run UTC interval at sequence {row['sequence']}")
        if row["reference"] != controller["reference"]:
            raise ValueError(f"Reference changed at sequence {row['sequence']}")
        if not controller["inputMin"] <= row["commanded_input"] <= controller["inputMax"]:
            raise ValueError(f"Command outside input limits at sequence {row['sequence']}")
        if row["control_input"] != row["commanded_input"]:
            raise ValueError(f"Applied input differs from request at sequence {row['sequence']}")
        if row["stop_reason"] == "simulation_finished" and index != len(samples) - 1:
            raise ValueError("Simulation reported finish before the end of capture")
        previous_index = index - 1 - delay
        previous = samples[previous_index] if previous_index >= 0 else None
        validate_feedback(row, previous, manifest["model"]["initialOutput"])
        previous_time = row["model_time"]
        previous_sequence = row["sequence"]
        previous_receive = row["received_monotonic_ns"]
    if not check_timing(previous_time, duration):
        raise ValueError("Control samples do not cover the full experiment horizon")

    last_probe = -1
    for index, probe in enumerate(probes, start=1):
        validate_record("network-sample", probe)
        if probe["sequence"] != index or not last_probe < probe["monotonic_ns"] <= previous_receive:
            raise ValueError("RTT probe order does not match capture")
        if not started_at <= as_utc(probe["timestamp_utc"]) <= ended_at:
            raise ValueError("RTT probe outside run UTC interval")
        last_probe = probe["monotonic_ns"]


def save_run(data_root: Path, capture: dict, image: dict, *, delay_steps: int) -> Path:
    run_id = str(uuid4())
    manifest = {
        "startedAt": capture["startedAt"],
        "endedAt": capture["endedAt"],
        "schemaVersion": SCHEMA_VERSION,
        "runId": run_id,
        "sourceKind": "SYNTHETIC_FIXTURE",
        "status": "COMPLETED_VALID",
        "reservationKey": None,
        "reservationId": None,
        "reservationWindow": None,
        "sessionAnchor": None,
        "experiment": capture["experiment"],
        "model": {**capture["model"], "timeMode": "external"},
        "clock": {"model": "FMU_SECONDS", "receiver": "MONOTONIC_NS_AND_UTC", "sourceUtcAvailable": False},
        "networkProfile": {
            "name": f"feedback_delay_{delay_steps}_steps" if delay_steps else "nominal",
            "linkId": "plant-to-pi",
            "method": "model_clock_feedback_buffer",
            "delaySteps": delay_steps,
            "delayModelSeconds": delay_steps * capture["experiment"]["stepSizeS"],
        },
        "networkMeasurement": {
            "source": "WEBSOCKET_PING_PONG",
            "linkId": "controller-executor-loopback",
            "measurementLayer": "WEBSOCKET_CONTROL_FRAME",
            "measurementStatus": "AVAILABLE",
        },
        "executorBuild": image,
        "softwareVersions": {**capture["softwareVersions"], "collector": __version__},
    }
    samples = capture["samples"]
    probes = capture["probes"]
    validate_run(manifest, samples, probes)

    raw = data_root / "raw"
    raw.mkdir(parents=True, exist_ok=True)
    run_dir = raw / run_id
    with tempfile.TemporaryDirectory(prefix=".capture-", dir=raw) as temporary:
        staging = Path(temporary) / run_id
        staging.mkdir()
        write_json(staging / "manifest.json", manifest)
        sample_schema = run_schemas(manifest)[1]
        write_rows(staging / "control.csv", list(schema_columns(sample_schema)), samples)
        write_rows(staging / "network.csv", list(schema_columns("network-sample")), probes)
        (staging / "checksums.txt").write_text(checksum_text(staging, RAW_FILES), encoding="utf-8", newline="\n")
        staging.rename(run_dir)
    return run_dir


def load_run(run_dir: Path) -> tuple[dict, list[dict], list[dict]]:
    stored_checksum = (run_dir / "checksums.txt").read_text(encoding="utf-8")
    if stored_checksum != checksum_text(run_dir, RAW_FILES):
        raise ValueError("Raw files do not match the recorded checksums")
    manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
    if manifest["runId"] != run_dir.name:
        raise ValueError("Manifest runId does not match the directory")
    samples = read_rows(run_dir / "control.csv", run_schemas(manifest)[1])
    probes = read_rows(run_dir / "network.csv", "network-sample")
    validate_run(manifest, samples, probes)
    return manifest, samples, probes

"""Offline analysis of declared producer/consumer flows and control snapshots."""

from __future__ import annotations

import json
import math
from collections import Counter, defaultdict
from collections.abc import Iterable
from hashlib import sha256
from pathlib import Path
from statistics import median

from . import __version__
from .evidence import read_observations, unique_object, validate_record
from .replay_timing import NS_PER_MS, NS_PER_SECOND, elapsed, stamp


def source_key(source: dict) -> tuple[str, str, str, int]:
    return source["id"], source["streamId"], source["epochId"], source["sequence"]


def select(records: Iterable[dict], selector: dict) -> list[dict]:
    return [
        row for row in records
        if row["source"]["id"] == selector["sourceId"]
        and row["source"]["streamId"] == selector["streamId"]
        and row["data"]["name"] == selector["name"]
        and ("subjectId" not in selector or row["subject"]["id"] == selector["subjectId"])
    ]


def evidence_window(records: Iterable[dict], provider: str, run_id: str | None) -> tuple[dict, int]:
    unique = {}
    duplicates = 0
    tagged_runs = set()
    for row in records:
        context_run = row.get("context", {}).get("runId")
        if context_run is not None:
            context_run = context_run.lower()
        if row["providerId"] != provider or (run_id is not None and context_run != run_id):
            continue
        if context_run is not None:
            tagged_runs.add(context_run)
            if len(tagged_runs) > 1:
                raise ValueError("Observations span multiple runs. Select one with --run-id.")
        key = source_key(row["source"])
        if key in unique:
            if unique[key] != row:
                raise ValueError(f"Conflicting observations for source {key}")
            duplicates += 1
        else:
            unique[key] = row
    return dict(sorted(unique.items())), duplicates


def deadline_result(age: float, uncertainty: float, deadline: float | None) -> str | None:
    if deadline is None:
        return None
    if age - uncertainty > deadline:
        return "late"
    if age + uncertainty <= deadline:
        return "onTime"
    return "uncertain"


def use_duration(consumer: dict, producer: dict | None, clocks: dict) -> tuple[str, float | None, float | None]:
    if consumer["quality"] != "good":
        return "invalidConsumer", None, None
    if "reference" not in consumer["data"]:
        return "missingReference", None, None
    if producer is None:
        return "missingProducer", None, None
    if producer["quality"] != "good":
        return "invalidProducer", None, None
    timing = elapsed(producer["sourceTime"], consumer["sourceTime"], clocks)
    if timing is None:
        return "incomparableClock", None, None
    age, uncertainty = timing
    if age < 0:
        status = "clockUncertain" if age + uncertainty >= 0 else "useBeforeOrigin"
        return status, None, uncertainty / NS_PER_MS
    return "ok", age / NS_PER_MS, uncertainty / NS_PER_MS


def evaluate_flow(flow: dict, records: dict, clocks: dict) -> dict:
    producers = {source_key(row["source"]): row for row in select(records.values(), flow["producer"])}
    uses = []
    matched = Counter()
    for consumer in select(records.values(), flow["consumer"]):
        reference = consumer["data"].get("reference")
        key = source_key(reference) if reference is not None else None
        producer = producers.get(key) if key is not None else None
        status, age, uncertainty = use_duration(consumer, producer, clocks)
        if key is not None and producer is not None and consumer["quality"] == "good":
            matched[key] += 1
        uses.append({
            "consumer": consumer["source"],
            "consumerTime": consumer["sourceTime"],
            "producer": reference,
            "producerTime": producer["sourceTime"] if producer is not None else None,
            "status": status,
            "ageMs": age,
            "uncertaintyMs": uncertainty,
            "deadline": (
                None if age is None or uncertainty is None
                else deadline_result(age, uncertainty, flow.get("deadlineMs"))
            ),
        })
    ages = sorted(row["ageMs"] for row in uses if row["ageMs"] is not None)
    return {
        "producerCount": len(producers),
        "unusedProducerCount": len(producers) - len(matched),
        "reusedUses": sum(count - 1 for count in matched.values()),
        "statusCounts": dict(Counter(row["status"] for row in uses)),
        "durationCoverage": len(ages) / len(uses) if uses else None,
        "medianMs": median(ages) if ages else None,
        "p95Ms": ages[math.ceil(0.95 * len(ages)) - 1] if ages else None,
        "uses": uses,
    }


def snapshot_key(row: dict) -> tuple | None:
    if row["sourceTime"] is None:
        return None
    return stamp(row["sourceTime"])


def index_snapshots(records: Iterable[dict]) -> dict:
    snapshots = {}
    for row in records:
        key = snapshot_key(row)
        if key is not None:
            # A second record for the same signal and instant makes the join ambiguous.
            snapshots[key] = None if key in snapshots else row
    return snapshots


def numeric_measurement(row: dict | None, unit: str | None = None) -> dict | None:
    if row is None or row["quality"] != "good" or row["data"]["kind"] != "measurement":
        return None
    data = row["data"]
    if type(data["value"]) not in (int, float) or (unit is not None and unit != data["unit"]):
        return None
    return {"value": data["value"], "unit": data["unit"]}


def evaluate_tracking(spec: dict, records: dict) -> dict:
    references = index_snapshots(select(records.values(), spec["reference"]))
    actuation = index_snapshots(select(records.values(), spec["actuation"])) if "actuation" in spec else {}
    measurements = select(records.values(), spec["measured"])
    measured_index = index_snapshots(measurements)
    grouped = defaultdict(list)
    samples = []
    for row in measurements:
        key = snapshot_key(row)
        reference = numeric_measurement(references.get(key), spec["unit"])
        measured = numeric_measurement(measured_index.get(key), spec["unit"])
        error = reference["value"] - measured["value"] if reference and measured else None
        samples.append({
            "source": row["source"], "time": row["sourceTime"],
            "reference": reference["value"] if reference else None,
            "measured": measured["value"] if measured else None,
            "actuation": numeric_measurement(actuation.get(key)),
            "error": error,
        })
        if key is not None:
            grouped[(*source_key(row["source"])[:3], *key[:2])].append((key[2], error))

    segments, observed_intervals, gaps = [], [], 0
    for points in grouped.values():
        points.sort(key=lambda point: point[0])
        for (start, left), (end, right) in zip(points, points[1:]):
            interval = end - start
            if interval > 0:
                observed_intervals.append(interval / NS_PER_MS)
            if interval > spec["maxGapMs"] * NS_PER_MS:
                gaps += 1
            elif interval > 0 and left is not None and right is not None:
                seconds = interval / NS_PER_SECOND
                segments.append((seconds, seconds * (abs(left) + abs(right)) / 2))
    errors = [row["error"] for row in samples if row["error"] is not None]
    return {
        "unit": spec["unit"],
        "maxGapMs": spec["maxGapMs"],
        "eventFlows": spec.get("eventFlows", []),
        "observedSamples": len(samples),
        "validSamples": len(errors),
        "gapCount": gaps,
        "observedIntervalMedianMs": median(observed_intervals) if observed_intervals else None,
        "validDurationS": math.fsum(seconds for seconds, _ in segments),
        "iae": math.fsum(area for _, area in segments) if segments else None,
        "rmse": math.hypot(*errors) / math.sqrt(len(errors)) if errors else None,
        "samples": samples,
    }


def evaluate(profile: dict, records: Iterable[dict], *, run_id: str | None = None) -> dict:
    """Evaluate validated observations from a closed window."""
    validate_record("replay-profile", profile)
    for group in ("flows", "tracking"):
        ids = [item["id"] for item in profile.get(group, ())]
        if len(set(ids)) != len(ids):
            raise ValueError(f"Duplicate IDs in replay profile {group}")
    flow_ids = {flow["id"] for flow in profile.get("flows", ())}
    for spec in profile.get("tracking", ()):
        if set(spec.get("eventFlows", ())) - flow_ids:
            raise ValueError(f"Tracking {spec['id']} names an unknown event flow")
    provider = profile["providerId"]
    window, duplicates = evidence_window(records, provider, run_id)
    if not window:
        raise ValueError("No observations match the replay provider and run")
    return {
        "schemaVersion": "1.0.0",
        "analyzerVersion": __version__,
        "profileId": profile["id"],
        "providerId": provider,
        "runIds": sorted({
            row["context"]["runId"].lower() for row in window.values()
            if "runId" in row.get("context", {})
        }),
        "observationCount": len(window),
        "duplicates": duplicates,
        "origins": dict(Counter(row["origin"] for row in window.values())),
        "flows": {
            spec["id"]: evaluate_flow(spec, window, profile.get("clocks", {}))
            for spec in profile.get("flows", ())
        },
        "tracking": {
            spec["id"]: evaluate_tracking(spec, window) for spec in profile.get("tracking", ())
        },
    }


def replay(profile_path: Path, inputs: list[Path], *, run_id: str | None = None) -> dict:
    """Read and hash exactly the evidence bytes used for a report."""
    profile_bytes = profile_path.read_bytes()
    profile = json.loads(profile_bytes.decode("utf-8"), object_pairs_hook=unique_object)
    digests = []

    def observations():
        for path in inputs:
            digest = sha256()
            with path.open("rb") as stream:
                yield from read_observations(stream, on_line=digest.update)
            digests.append(digest.hexdigest())

    report = evaluate(profile, observations(), run_id=run_id)
    return {**report, "profileSha256": sha256(profile_bytes).hexdigest(), "inputsSha256": sorted(digests)}

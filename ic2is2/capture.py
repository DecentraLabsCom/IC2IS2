"""Collect the StateSpace experiment inside the isolated Executor demo image."""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import sys
import time
from collections import deque
from dataclasses import dataclass
from datetime import UTC, datetime
from importlib.metadata import version


@dataclass(frozen=True)
class Measurement:
    sequence: int | None
    model_time: float
    value: float


def utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="microseconds")


async def measure_ping(websocket, sequence: int) -> dict:
    async with asyncio.timeout(5):
        pong = await websocket.ping()
        round_trip_seconds = await pong
    return {
        "sequence": sequence,
        "timestamp_utc": utc_now(),
        "monotonic_ns": time.monotonic_ns(),
        "rtt_ms": round_trip_seconds * 1000,
    }


async def capture_session(port: int, token: str, delay_steps: int) -> dict:
    # This module is mounted in the demo image. These helpers are used by
    # both the standalone smoke test and the instrumented experiment.
    from run_demo import (
        DEFAULT_DURATION,
        DEFAULT_KI,
        DEFAULT_KP,
        DEFAULT_SETPOINT,
        DEFAULT_STEP_SIZE,
        REFERENCE_FMUS,
        REPO_ROOT,
        STATE_SPACE_A,
        STATE_SPACE_B,
        STATE_SPACE_INITIAL_OUTPUT,
        ExecutorClient,
        PIController,
        advance_state_space,
        connect_local_executor,
        create_session,
        initialize_state_space,
        output_interval_seconds,
        terminate_session,
    )

    duration = DEFAULT_DURATION
    step_size = DEFAULT_STEP_SIZE
    if not 0 <= delay_steps < math.ceil(duration / step_size):
        raise ValueError("Feedback delay must be smaller than the experiment horizon")

    controller = PIController(setpoint=DEFAULT_SETPOINT, kp=DEFAULT_KP, ki=DEFAULT_KI)
    initial = Measurement(None, 0.0, STATE_SPACE_INITIAL_OUTPUT)
    history = deque([initial], maxlen=delay_steps + 1)
    samples: list[dict] = []
    probes: list[dict] = []
    async with connect_local_executor(port, token) as websocket:
        client = ExecutorClient(websocket)
        session_id = await create_session(client, "StateSpace.fmu")
        try:
            description = await client.request({"type": "model.describe"}, "model.description")
            variables = {variable["name"]: variable for variable in description["modelVariables"]}
            for name, direction in (("u", "input"), ("y", "output")):
                variable = variables[name]
                if variable.get("causality") != direction or variable.get("type") != "Float64":
                    raise ValueError(f"Unexpected StateSpace variable {name}")
            initialized = await initialize_state_space(client, duration=duration, step_size=step_size)
            interval = output_interval_seconds(initialized)
            started_at = utc_now()
            last_rx = None
            model_time = 0.0

            while model_time < duration - 1e-12:
                if len(samples) % 10 == 0:
                    probes.append(await measure_ping(websocket, len(probes) + 1))
                if last_rx is not None:
                    await asyncio.sleep(max(0.0, interval - (time.monotonic_ns() - last_rx) / 1e9))
                # At t(k) the controller sees the latest eligible output.
                # Before the first delayed sample arrives it holds y(0).
                feedback = history[0]
                target_time = min(model_time + step_size, duration)
                command = controller.update(feedback.value, target_time - model_time)
                sent = time.monotonic_ns()
                response = await advance_state_space(
                    client,
                    model_time=model_time,
                    target_time=target_time,
                    step_size=step_size,
                    control_u=command,
                )
                last_rx = time.monotonic_ns()
                received_at = utc_now()
                if len(response["samples"]) != 1 or response["stepsExecuted"] != 1:
                    raise ValueError("StateSpace must yield one sample per advance")
                if response["inputEventsApplied"] != 1:
                    raise ValueError("Executor did not confirm the input write")
                sample = response["samples"][0]
                if not math.isclose(sample["time"], target_time, rel_tol=0, abs_tol=1e-9):
                    raise ValueError("StateSpace did not reach the requested model time")
                output = sample["outputs"]["y"]
                if len(output) != 1 or not math.isfinite(output[0]):
                    raise ValueError("Expected a finite scalar output in the StateSpace vector")
                if not samples and command > 0.0 and output[0] <= initial.value:
                    raise ValueError("The first StateSpace sample must reflect the completed step")
                samples.append(
                    {
                        "sequence": sample["sequence"],
                        "source_timestamp_utc": None,
                        "received_timestamp_utc": received_at,
                        "sent_monotonic_ns": sent,
                        "received_monotonic_ns": last_rx,
                        "command_model_time": model_time,
                        "model_time": sample["time"],
                        "reference": controller.setpoint,
                        "commanded_input": command,
                        "control_input": command,
                        "process_output": output[0],
                        "feedback_sequence": feedback.sequence,
                        "feedback_model_time": feedback.model_time,
                        "feedback_output": feedback.value,
                        "input_events_applied": response["inputEventsApplied"],
                        "executor_compute_ms": response["computeMs"],
                        "stop_reason": response["stopReason"],
                    }
                )
                model_time = sample["time"]
                history.append(Measurement(sample["sequence"], model_time, output[0]))
            ended_at = utc_now()
        finally:
            await asyncio.wait_for(terminate_session(client, session_id), timeout=5)

    with (REFERENCE_FMUS / "StateSpace.fmu").open("rb") as fmu:
        fmu_hash = hashlib.file_digest(fmu, "sha256").hexdigest()
    return {
        "startedAt": started_at,
        "endedAt": ended_at,
        "stepSizeS": step_size,
        "durationS": duration,
        "controller": {"reference": controller.setpoint, "kp": controller.kp, "ki": controller.ki},
        "model": {
            "fmuFile": "StateSpace.fmu",
            "fmuSha256": fmu_hash,
            "fmiVersion": description["fmiVersion"],
            "a": STATE_SPACE_A,
            "b": STATE_SPACE_B,
            "initialOutput": initial.value,
        },
        "softwareVersions": {
            "executor": (REPO_ROOT / "VERSION").read_text(encoding="utf-8").strip(),
            "fmpy": version("FMPy"),
            "websockets": version("websockets"),
        },
        "samples": samples,
        "probes": probes,
    }


async def capture_with_timeout(port: int, token: str, delay_steps: int) -> dict:
    async with asyncio.timeout(45):
        return await capture_session(port, token, delay_steps)


if __name__ == "__main__":
    from run_demo import local_executor

    with local_executor() as (listen_port, secret):
        trace = asyncio.run(capture_with_timeout(listen_port, secret, int(sys.argv[1])))
    print(json.dumps(trace, allow_nan=False))

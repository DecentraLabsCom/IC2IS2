"""Capture a configured FMU experiment inside the isolated Executor image."""

from __future__ import annotations

import asyncio
import hashlib
import importlib
import json
import math
import sys
import time
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from importlib.metadata import version
from pathlib import Path
from typing import Any, AsyncContextManager, ContextManager, Protocol, cast


@dataclass(frozen=True)
class Measurement:
    sequence: int | None
    model_time: float
    value: float


class ExecutorClientApi(Protocol):
    async def request(self, request: dict[str, Any], expected_type: str) -> dict[str, Any]: ...


class PIControllerApi(Protocol):
    setpoint: float

    def update(self, feedback: float, step_size: float) -> float: ...


class ExecutorDemoApi(Protocol):
    REPO_ROOT: Path
    ExecutorClient: Callable[[object], ExecutorClientApi]
    PIController: Callable[..., PIControllerApi]
    connect_local_executor: Callable[[int, str], AsyncContextManager[object]]
    create_session: Callable[[ExecutorClientApi, str], Awaitable[str]]
    output_interval_seconds: Callable[[dict[str, Any]], float]
    terminate_session: Callable[[ExecutorClientApi, str | None], Awaitable[None]]
    local_executor: Callable[[Path], ContextManager[tuple[int, str]]]


def load_executor_demo() -> ExecutorDemoApi:
    """Load the Executor example module supplied by the runtime image."""
    return cast(ExecutorDemoApi, importlib.import_module("run_demo"))


def select_execution_interface(experiment: dict, description: dict) -> str:
    execution_interface = experiment.get("executionInterface", "CoSimulation")
    capability = {
        "CoSimulation": "supportsCoSimulation",
        "ModelExchange": "supportsModelExchange",
    }.get(execution_interface)
    if capability is None:
        raise ValueError("The experiment requires CoSimulation or ModelExchange")
    if description.get(capability) is not True:
        raise ValueError(f"The FMU does not declare {execution_interface} execution")
    return execution_interface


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


def validate_signal(signal: dict, variables: dict, causality: str, parameters: dict) -> dict:
    name = signal["variable"]
    metadata = variables.get(name, {})
    if metadata.get("causality") != causality or metadata.get("type") not in {"Real", "Float32", "Float64"}:
        raise ValueError(f"Expected a real-valued FMU {causality} named {name!r}")
    declared_unit = metadata.get("unit")
    if declared_unit is not None and declared_unit != signal["unit"]:
        raise ValueError(f"FMU variable {name!r} has unit {declared_unit!r}, expected {signal['unit']!r}")
    dimensions = metadata.get("dimensions", [])
    if signal["representation"] == "scalar" and not dimensions:
        return metadata
    if signal["representation"] == "singleton-vector" and len(dimensions) == 1:
        dimension = dimensions[0]
        size = dimension.get("start")
        if size is None and "valueReference" in dimension:
            setting = next(
                (var for var in variables.values() if var.get("valueReference") == dimension["valueReference"]),
                {},
            )
            size = parameters.get(dimension.get("variableName", setting.get("name")), setting.get("start"))
        if not isinstance(size, bool) and size in (1, "1"):
            return metadata
    raise ValueError(f"FMU variable {name!r} has a shape that does not match {signal['representation']}")


def encode_input(value: float, signal: dict) -> float | list[float]:
    return [value] if signal["representation"] == "singleton-vector" else value


def read_output(outputs: dict, signal: dict) -> float:
    name = signal["variable"]
    value = outputs.get(name)
    if signal["representation"] == "singleton-vector":
        if not isinstance(value, list) or len(value) != 1:
            raise ValueError(f"Expected a singleton vector for FMU output {name!r}")
        value = value[0]
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"Expected a finite value with the configured shape for FMU output {name!r}")
    return float(value)


async def capture_session(
    port: int, token: str, fmu: Path, source_name: str, experiment: dict, delay_steps: int
) -> dict:
    # Reuse the client, PI, and process setup from the Executor example.
    demo = load_executor_demo()

    duration = experiment["durationS"]
    step_size = experiment["stepSizeS"]
    steps = round(duration / step_size)
    if not 0 <= delay_steps < steps:
        raise ValueError("Feedback delay must be smaller than the experiment horizon")
    setup = experiment["controller"]
    controller = demo.PIController(
        setpoint=setup["reference"], kp=setup["kp"], ki=setup["ki"],
        lower=setup["inputMin"], upper=setup["inputMax"],
        initial_input=setup["initialInput"], direction=setup["direction"],
    )
    input_signal = experiment["signals"]["input"]
    output_signal = experiment["signals"]["output"]
    input_name = input_signal["variable"]
    output_name = output_signal["variable"]
    parameters = experiment["parameters"]
    samples: list[dict] = []
    probes: list[dict] = []
    async with demo.connect_local_executor(port, token) as websocket:
        client = demo.ExecutorClient(websocket)
        session_id = await demo.create_session(client, fmu.name)
        try:
            description = await client.request({"type": "model.describe"}, "model.description")
            if description["fmiVersion"] not in ("2.0", "3.0"):
                raise ValueError("The experiment requires an FMI 2 or 3 model")
            execution_interface = select_execution_interface(experiment, description)
            variables = {variable["name"]: variable for variable in description["modelVariables"]}
            input_metadata = validate_signal(input_signal, variables, "input", parameters)
            validate_signal(output_signal, variables, "output", parameters)
            declared_min = input_metadata.get("min")
            declared_max = input_metadata.get("max")
            if (declared_min is not None and setup["inputMin"] < declared_min) or (
                declared_max is not None and setup["inputMax"] > declared_max
            ):
                raise ValueError(f"Configured input limits exceed the declared bounds of {input_name!r}")

            initialized = await client.request(
                {
                    "type": "sim.initialize",
                    "options": {
                        "executionInterface": execution_interface,
                        "timeMode": "external",
                        "startTime": 0.0,
                        "stopTime": duration,
                        "stepSize": step_size,
                        "inputs": {
                            **experiment["initialInputs"],
                            input_name: encode_input(setup["initialInput"], input_signal),
                        },
                    },
                    "parameters": parameters,
                },
                "sim.state",
            )
            if initialized.get("executionInterface") != execution_interface:
                raise ValueError("Executor initialized a different FMI execution interface than requested")
            interval = demo.output_interval_seconds(initialized)
            initial_response = await client.request(
                {"type": "sim.getOutputs", "variables": [output_name]}, "sim.outputs"
            )
            initial = Measurement(None, 0.0, read_output(initial_response["values"], output_signal))
            history = deque([initial], maxlen=delay_steps + 1)
            started_at = utc_now()
            last_rx = time.monotonic_ns()
            model_time = 0.0

            for index in range(steps):
                if index % 10 == 0:
                    probes.append(await measure_ping(websocket, len(probes) + 1))
                await asyncio.sleep(max(0.0, interval - (time.monotonic_ns() - last_rx) / 1e9))
                # At t(k) the controller sees the latest eligible output.
                # Before the first delayed sample arrives it holds y(0).
                feedback = history[0]
                target_time = duration if index + 1 == steps else (index + 1) * step_size
                command = controller.update(feedback.value, target_time - model_time)
                sent = time.monotonic_ns()
                response = await client.request(
                    {
                        "type": "sim.advance",
                        "currentCommunicationPoint": model_time,
                        "targetTime": target_time,
                        "stepSize": step_size,
                        "inputValues": {input_name: encode_input(command, input_signal)},
                        "outputVariables": [output_name],
                        "maxSamples": 1,
                    },
                    "sim.samples",
                )
                last_rx = time.monotonic_ns()
                received_at = utc_now()
                if len(response["samples"]) != 1 or response["stepsExecuted"] != 1:
                    raise ValueError("The FMU must yield one sample per advance")
                if response["inputEventsApplied"] != 1:
                    raise ValueError("Executor did not confirm the input write")
                sample = response["samples"][0]
                if not math.isclose(sample["time"], target_time, rel_tol=0, abs_tol=1e-9):
                    raise ValueError("The FMU did not reach the requested model time")
                output = read_output(sample["outputs"], output_signal)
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
                        "process_output": output,
                        "feedback_sequence": feedback.sequence,
                        "feedback_model_time": feedback.model_time,
                        "feedback_output": feedback.value,
                        "input_events_applied": response["inputEventsApplied"],
                        "executor_compute_ms": response["computeMs"],
                        "stop_reason": response["stopReason"],
                    }
                )
                model_time = sample["time"]
                history.append(Measurement(sample["sequence"], model_time, output))
            ended_at = utc_now()
        finally:
            await asyncio.wait_for(demo.terminate_session(client, session_id), timeout=5)

    with fmu.open("rb") as stream:
        fmu_hash = hashlib.file_digest(stream, "sha256").hexdigest()
    return {
        "startedAt": started_at,
        "endedAt": ended_at,
        "experiment": experiment,
        "model": {
            "fmuFile": source_name,
            "fmuSha256": fmu_hash,
            "fmiVersion": description["fmiVersion"],
            "modelName": description["modelName"],
            "initialOutput": initial.value,
            "executionInterface": initialized["executionInterface"],
        },
        "softwareVersions": {
            "executor": (demo.REPO_ROOT / "VERSION").read_text(encoding="utf-8").strip(),
            "fmpy": version("FMPy"),
            "websockets": version("websockets"),
        },
        "samples": samples,
        "probes": probes,
    }


async def capture_with_timeout(
    port: int, token: str, fmu: Path, source_name: str, experiment: dict, delay_steps: int
) -> dict:
    async with asyncio.timeout(45):
        return await capture_session(port, token, fmu, source_name, experiment, delay_steps)


if __name__ == "__main__":
    demo = load_executor_demo()
    source = Path("/opt/experiment/plant.fmu")
    profile = json.loads(source.with_name("profile.json").read_text(encoding="utf-8"))
    with demo.local_executor(source) as (listen_port, secret):
        trace = asyncio.run(capture_with_timeout(listen_port, secret, source, sys.argv[1], profile, int(sys.argv[2])))
    print(json.dumps(trace, allow_nan=False))

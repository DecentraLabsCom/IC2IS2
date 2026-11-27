import asyncio
import sys
from contextlib import asynccontextmanager
from types import ModuleType

import pytest

from ic2is2 import capture
from ic2is2.profiles import load_profile


class FakeWebSocket:
    async def ping(self):
        pong = asyncio.get_running_loop().create_future()
        pong.set_result(0.002)
        return pong


class FakeExecutorClient:
    def __init__(self, websocket, behavior, requests):
        self.behavior = behavior
        self.requests = requests
        self.advance_count = 0

    async def request(self, request, expected_type):
        self.requests.append((request, expected_type))
        request_type = request["type"]
        if request_type == "model.describe":
            return {
                "fmiVersion": self.behavior.get("fmiVersion", "3.0"),
                "modelName": "StateSpace",
                "supportsCoSimulation": True,
                "supportsModelExchange": True,
                "modelVariables": [
                    {"name": "u", "type": "Float64", "causality": "input", "unit": "1", "dimensions": [{"start": 1}]},
                    {"name": "y", "type": "Float64", "causality": "output", "unit": "1", "dimensions": [{"start": 1}]},
                ],
            }
        if request_type == "sim.initialize":
            self.behavior["initialize_request"] = request
            return {
                "executionInterface": self.behavior.get(
                    "initialize_interface", request["options"]["executionInterface"]
                )
            }
        if request_type == "sim.getOutputs":
            return {"values": {"y": [0.25]}}
        if request_type == "sim.advance":
            self.advance_count += 1
            samples_count = self.behavior.get("samples_count", 1)
            samples = [
                {
                    "sequence": self.advance_count,
                    "time": request["targetTime"] + self.behavior.get("time_delta", 0.0),
                    "outputs": {"y": [0.25 + self.advance_count / 100]},
                }
                for _ in range(samples_count)
            ]
            return {
                "samples": samples,
                "stepsExecuted": self.behavior.get("steps_executed", 1),
                "inputEventsApplied": self.behavior.get("input_events_applied", 1),
                "computeMs": 1.5,
                "stopReason": "target_reached",
            }
        raise AssertionError(f"Unexpected request: {request_type}")


def install_fake_executor(monkeypatch, tmp_path, behavior=None):
    behavior = {} if behavior is None else behavior
    requests = []
    terminated = []
    websocket = FakeWebSocket()
    repo_root = tmp_path / "executor"
    repo_root.mkdir()
    (repo_root / "VERSION").write_text("0.3.10\n", encoding="utf-8")

    @asynccontextmanager
    async def connect_local_executor(port, token):
        assert port == 9001
        assert token == "secret"
        yield websocket

    async def create_session(client, fmu_name):
        assert fmu_name == "plant.fmu"
        return "session-1"

    async def terminate_session(client, session_id):
        terminated.append(session_id)

    run_demo = ModuleType("run_demo")
    run_demo.__dict__.update(
        {
            "REPO_ROOT": repo_root,
            "ExecutorClient": lambda ws: FakeExecutorClient(ws, behavior, requests),
            "PIController": lambda **kwargs: type(
                "FakePIController",
                (),
                {"setpoint": kwargs["setpoint"], "update": lambda self, feedback, dt: kwargs["initial_input"]},
            )(),
            "connect_local_executor": connect_local_executor,
            "create_session": create_session,
            "output_interval_seconds": lambda initialized: 0.0,
            "terminate_session": terminate_session,
        }
    )
    monkeypatch.setitem(sys.modules, "run_demo", run_demo)
    monkeypatch.setattr(capture, "version", lambda name: "17.1" if name == "websockets" else "0.3.32")
    return requests, terminated


def test_capture_helpers_cover_interface_shapes_and_finite_outputs():
    assert capture.select_execution_interface({}, {"supportsCoSimulation": True}) == "CoSimulation"
    assert capture.select_execution_interface(
        {"executionInterface": "ModelExchange"}, {"supportsModelExchange": True}
    ) == "ModelExchange"
    with pytest.raises(ValueError, match="requires CoSimulation or ModelExchange"):
        capture.select_execution_interface({"executionInterface": "ScheduledExecution"}, {})
    with pytest.raises(ValueError, match="does not declare ModelExchange"):
        capture.select_execution_interface({"executionInterface": "ModelExchange"}, {})

    scalar = {"variable": "u", "unit": "1", "representation": "scalar"}
    vector = {"variable": "u", "unit": "1", "representation": "singleton-vector"}
    assert capture.validate_signal(scalar, {"u": {"type": "Real", "causality": "input"}}, "input", {})
    assert capture.encode_input(0.5, scalar) == 0.5
    assert capture.encode_input(0.5, vector) == [0.5]
    assert capture.read_output({"y": [2]}, {"variable": "y", "representation": "singleton-vector"}) == 2.0
    assert capture.read_output({"y": 2}, {"variable": "y", "representation": "scalar"}) == 2.0


def test_capture_signal_validation_resolves_dynamic_singleton_size():
    variables = {
        "u": {
            "type": "Float64",
            "causality": "input",
            "dimensions": [{"valueReference": 4, "variableName": "n"}],
        },
        "n": {"type": "Int64", "causality": "structuralParameter", "valueReference": 4, "start": 1},
    }
    signal = {"variable": "u", "unit": "1", "representation": "singleton-vector"}

    assert capture.validate_signal(signal, variables, "input", {}) == variables["u"]
    with pytest.raises(ValueError, match="real-valued"):
        capture.validate_signal(signal, {"u": {"type": "Int64", "causality": "input"}}, "input", {})


@pytest.mark.parametrize(
    ("outputs", "signal", "message"),
    [
        ({}, {"variable": "y", "representation": "scalar"}, "finite value"),
        ({"y": True}, {"variable": "y", "representation": "scalar"}, "finite value"),
        ({"y": float("nan")}, {"variable": "y", "representation": "scalar"}, "finite value"),
        ({"y": [1, 2]}, {"variable": "y", "representation": "singleton-vector"}, "singleton vector"),
    ],
)
def test_read_output_rejects_invalid_shape_or_non_finite_value(outputs, signal, message):
    with pytest.raises(ValueError, match=message):
        capture.read_output(outputs, signal)


def test_measure_ping_returns_rtt_and_sequence():
    result = asyncio.run(capture.measure_ping(FakeWebSocket(), 3))

    assert result["sequence"] == 3
    assert result["rtt_ms"] == pytest.approx(2.0)
    assert result["monotonic_ns"] > 0
    assert result["timestamp_utc"].endswith("+00:00")


def test_capture_session_records_model_exchange_run(tmp_path, monkeypatch):
    requests, terminated = install_fake_executor(monkeypatch, tmp_path)
    fmu = tmp_path / "plant.fmu"
    fmu.write_bytes(b"sample-fmu")
    experiment = load_profile("statespace-me")
    experiment.update(durationS=0.3, stepSizeS=0.1)

    trace = asyncio.run(capture.capture_session(9001, "secret", fmu, "plant.fmu", experiment, 1))

    assert trace["model"]["executionInterface"] == "ModelExchange"
    assert trace["model"]["fmuSha256"]
    assert len(trace["samples"]) == 3
    assert trace["samples"][0]["feedback_sequence"] is None
    assert trace["samples"][1]["feedback_sequence"] is None
    assert trace["samples"][2]["feedback_sequence"] == 1
    assert trace["probes"][0]["rtt_ms"] == pytest.approx(2.0)
    initialize = next(request for request, _ in requests if request["type"] == "sim.initialize")
    assert initialize["options"]["executionInterface"] == "ModelExchange"
    assert initialize["options"]["inputs"]["u"] == [0.0]
    assert terminated == ["session-1"]


@pytest.mark.parametrize(
    ("behavior", "message"),
    [
        ({"fmiVersion": "1.0"}, "requires an FMI 2 or 3 model"),
        ({"initialize_interface": "ModelExchange"}, "different FMI execution interface"),
        ({"samples_count": 0}, "one sample per advance"),
        ({"steps_executed": 0}, "one sample per advance"),
        ({"input_events_applied": 0}, "did not confirm the input write"),
        ({"time_delta": 0.01}, "did not reach the requested model time"),
    ],
)
def test_capture_session_rejects_invalid_executor_evidence_and_closes_session(
    tmp_path, monkeypatch, behavior, message
):
    _, terminated = install_fake_executor(monkeypatch, tmp_path, behavior)
    fmu = tmp_path / "plant.fmu"
    fmu.write_bytes(b"sample-fmu")
    experiment = load_profile("statespace")
    experiment.update(durationS=0.1, stepSizeS=0.1)

    with pytest.raises(ValueError, match=message):
        asyncio.run(capture.capture_session(9001, "secret", fmu, "plant.fmu", experiment, 0))

    assert terminated == ["session-1"]


def test_capture_with_timeout_delegates_to_session(tmp_path, monkeypatch):
    fmu = tmp_path / "plant.fmu"
    experiment = load_profile("statespace")
    expected = {"samples": []}

    async def fake_capture(*args):
        return expected

    monkeypatch.setattr(capture, "capture_session", fake_capture)

    assert asyncio.run(capture.capture_with_timeout(9001, "secret", fmu, "plant.fmu", experiment, 0)) == expected

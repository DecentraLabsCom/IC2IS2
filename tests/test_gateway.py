import asyncio
import json
import sys
from collections import deque
from contextlib import asynccontextmanager
from hashlib import sha256
from typing import Any
from unittest.mock import Mock

import pytest

from ic2is2 import __main__ as cli
from ic2is2 import gateway
from ic2is2.profiles import load_profile
from ic2is2.store import load_run

MARKETPLACE_ORIGIN = "https://marketplace.example"
GATEWAY_URL = "wss://gateway.example/fmu/api/v1/fmu/sessions"
SESSION_ID = "private-gateway-session-test"
TICKET = "single-use-gateway-ticket-test"


class ScriptedWebSocket:
    def __init__(self, *replies: dict[str, Any] | str | bytes | Exception):
        self.replies = deque(replies)
        self.sent: list[dict[str, Any]] = []
        self.closed = False

    async def send(self, frame):
        self.sent.append(json.loads(frame))

    async def recv(self):
        assert self.replies, "Gateway client read beyond the scripted replies"
        reply = self.replies.popleft()
        if isinstance(reply, Exception):
            raise reply
        if isinstance(reply, dict):
            return json.dumps({"requestId": self.sent[-1]["requestId"], **reply})
        return reply

    async def ping(self):
        pong = asyncio.get_running_loop().create_future()
        pong.set_result(0.002)
        return pong


@pytest.fixture
def grant():
    return {
        "gatewayWsUrl": GATEWAY_URL,
        "labId": "42",
        "reservationKey": "test-reservation",
        "sessionTicket": TICKET,
    }


def gateway_frame(frame_type, **payload):
    return {"type": frame_type, "sessionId": SESSION_ID, **payload}


def stub_gateway_connection(monkeypatch, websocket):
    @asynccontextmanager
    async def connect(url, **options):
        assert url == GATEWAY_URL
        try:
            yield websocket
        finally:
            websocket.closed = True

    monkeypatch.setattr(gateway, "connect", connect)


def test_session_correlates_responses_and_binds_every_command_after_create(grant):
    websocket = ScriptedWebSocket(
        gateway_frame("session.created"),
        gateway_frame("sim.state", requestId="reply-to-another-command", state="stale"),
        gateway_frame("sim.state", state="initialized"),
        gateway_frame("session.closed"),
    )
    client = gateway.GatewaySessionClient(websocket)

    async def exercise_session():
        assert client.session_id_sha256 is None
        await client.create_session(grant)
        assert client.session_id_sha256 == sha256(SESSION_ID.encode()).hexdigest()
        state = await client.request({"type": "sim.getState"}, "sim.state")
        assert state["state"] == "initialized"
        await client.terminate_session()

    asyncio.run(exercise_session())

    create, state_request, terminate = websocket.sent
    assert create["type"] == "session.create"
    assert create["sessionTicket"] == TICKET
    assert create["labId"] == grant["labId"]
    assert create["reservationKey"] == grant["reservationKey"]
    assert "sessionId" not in create
    assert [state_request["type"], terminate["type"]] == ["sim.getState", "session.terminate"]
    assert all(frame["sessionId"] == SESSION_ID for frame in (state_request, terminate))
    assert all("sessionTicket" not in frame for frame in (state_request, terminate))
    assert len({frame["requestId"] for frame in websocket.sent}) == len(websocket.sent)


@pytest.mark.parametrize(
    ("reply", "message"),
    [
        (b'{"type":"sim.state"}', "invalid or oversized FMU frame"),
        ("x" * (2 * 1024 * 1024 + 1), "invalid or oversized FMU frame"),
        ("not-json", "invalid JSON"),
        ("[]", "invalid FMU response"),
        ({"type": "sim.state", "sessionId": "unrelated-session"}, "different FMU session"),
        (gateway_frame("session.closed", requestId=None), "closed the authorized FMU session"),
        (gateway_frame("sim.outputs"), "sim.outputs while waiting for sim.state"),
        (TimeoutError(), "did not answer sim.getState"),
    ],
    ids=[
        "binary", "oversized", "non-json", "non-object", "wrong-session",
        "server-closed", "wrong-command-response", "timeout",
    ],
)
def test_invalid_or_missing_gateway_reply_stops_the_request(grant, reply, message):
    websocket = ScriptedWebSocket(gateway_frame("session.created"), reply)
    client = gateway.GatewaySessionClient(websocket)

    async def exercise_session():
        await client.create_session(grant)
        with pytest.raises(gateway.GatewayProtocolError, match=message):
            await client.request({"type": "sim.getState"}, "sim.state")

    asyncio.run(exercise_session())


def test_creation_without_session_identifier_cannot_start_a_session(grant):
    websocket = ScriptedWebSocket({"type": "session.created"})
    client = gateway.GatewaySessionClient(websocket)

    async def exercise_session():
        with pytest.raises(gateway.GatewayProtocolError, match="valid FMU session identifier"):
            await client.create_session(grant)
        assert client.session_id_sha256 is None
        await client.terminate_session()

    asyncio.run(exercise_session())
    assert [frame["type"] for frame in websocket.sent] == ["session.create"]


def configure_gateway_cli(monkeypatch, tmp_path, grant, websocket):
    profile = load_profile("feedthrough")
    profile["durationS"] = profile["stepSizeS"]
    profile_path = tmp_path / "profile.json"
    profile_path.write_text(json.dumps(profile), encoding="utf-8")
    data_root = tmp_path / "data"
    monkeypatch.setattr(sys, "argv", [
        "ic2is2", "--data-root", str(data_root),
        "run", "--target", "gateway", "--profile", str(profile_path),
    ])
    monkeypatch.setenv("IC2IS2_MARKETPLACE_URL", MARKETPLACE_ORIGIN)
    monkeypatch.setenv("IC2IS2_LAB_ID", grant["labId"])
    monkeypatch.setenv("IC2IS2_RESERVATION_KEY", grant["reservationKey"])

    def authorize(url, lab_id, reservation_key, *, on_verification):
        assert (url, lab_id, reservation_key) == (
            MARKETPLACE_ORIGIN, grant["labId"], grant["reservationKey"]
        )
        on_verification(f"{MARKETPLACE_ORIGIN}/ic2is2/authorize", "HJKM-T9ZA", 60)
        return grant

    monkeypatch.setattr(cli, "authorize_gateway_session", authorize)
    monkeypatch.setattr(cli, "executor_source", Mock(side_effect=AssertionError("Opened local Executor")))
    stub_gateway_connection(monkeypatch, websocket)
    return data_root, profile


def test_gateway_cli_stores_verifiable_evidence_with_no_ticket_or_raw_session_id(
    monkeypatch, tmp_path, grant, capsys
):
    in_name = "Float64_continuous_input"
    out_name = "Float64_continuous_output"
    websocket = ScriptedWebSocket(
        gateway_frame("session.created"),
        gateway_frame(
            "model.description", fmiVersion="2.0", modelName="Feedthrough", supportsCoSimulation=True,
            modelVariables=[
                {"name": in_name, "type": "Real", "causality": "input"},
                {"name": out_name, "type": "Real", "causality": "output"},
            ],
        ),
        gateway_frame("sim.state", executionInterface="CoSimulation"),
        gateway_frame("sim.outputs", values={out_name: 0.0}),
        gateway_frame(
            "sim.samples",
            samples=[{"sequence": 1, "time": 0.1, "outputs": {out_name: 0.231}}],
            stepsExecuted=1, inputEventsApplied=1, computeMs=0.25, stopReason="target_reached",
        ),
        gateway_frame("session.closed"),
    )
    data_root, profile = configure_gateway_cli(monkeypatch, tmp_path, grant, websocket)

    assert cli.main() == 0
    assert websocket.closed
    assert "sessionTicket" not in grant
    assert [frame["type"] for frame in websocket.sent] == [
        "session.create", "model.describe", "sim.initialize", "sim.getOutputs",
        "sim.advance", "session.terminate",
    ]
    assert websocket.sent[4]["inputValues"][in_name] == pytest.approx(0.231)

    run_dir, = (data_root / "raw").iterdir()
    manifest, samples, probes = load_run(run_dir)
    assert manifest["sourceKind"] == "RESERVATION_BACKED_GATEWAY"
    assert manifest["reservationKey"] == grant["reservationKey"]
    assert manifest["sessionAnchor"]["gatewaySessionIdSha256"] == sha256(SESSION_ID.encode()).hexdigest()
    assert manifest["model"]["fmuSha256"] is None
    assert manifest["softwareVersions"]["executor"] is None
    assert manifest["networkMeasurement"]["linkId"] == "ic2is2-to-gateway"
    assert samples[0]["model_time"] == profile["durationS"]
    assert samples[0]["process_output"] == pytest.approx(samples[0]["control_input"])
    assert probes[0]["rtt_ms"] == pytest.approx(2.0)
    report = data_root / "reports" / run_dir.name / "report.html"
    assert "ic2is2-to-gateway" in report.read_text(encoding="utf-8")

    output = capsys.readouterr().out
    assert "HJKM-T9ZA" in output
    assert TICKET not in output and SESSION_ID not in output
    for artifact in data_root.rglob("*"):
        if artifact.is_file():
            content = artifact.read_bytes()
            assert TICKET.encode() not in content and SESSION_ID.encode() not in content


def test_failed_capture_preserves_the_error_and_leaves_no_completed_artifact(
    monkeypatch, tmp_path, grant, capsys
):
    websocket = ScriptedWebSocket(
        gateway_frame("session.created"),
        gateway_frame("error", code="MODEL_UNAVAILABLE", message="internal-response-fixture"),
        gateway_frame("error", code="SESSION_ALREADY_CLOSED"),
    )
    data_root, _ = configure_gateway_cli(monkeypatch, tmp_path, grant, websocket)

    with pytest.raises(gateway.GatewayProtocolError, match=r"model.describe \(MODEL_UNAVAILABLE\)") as error:
        cli.main()

    assert "internal-response-fixture" not in str(error.value)
    assert [frame["type"] for frame in websocket.sent] == [
        "session.create", "model.describe", "session.terminate",
    ]
    assert websocket.closed
    assert "sessionTicket" not in grant
    assert TICKET not in capsys.readouterr().out
    assert not data_root.exists()


def test_cancelled_capture_terminates_the_authorized_session(monkeypatch, grant):
    websocket = ScriptedWebSocket(gateway_frame("session.created"), gateway_frame("session.closed"))
    stub_gateway_connection(monkeypatch, websocket)

    async def cancel_during_capture():
        capture_started = asyncio.Event()

        async def interrupted_capture(*args, **kwargs):
            capture_started.set()
            await asyncio.Event().wait()

        monkeypatch.setattr(cli, "capture_connected_session", interrupted_capture)
        task = asyncio.create_task(cli.capture_gateway(grant, load_profile("feedthrough"), 0))
        await asyncio.wait_for(capture_started.wait(), timeout=5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(cancel_during_capture())
    assert [frame["type"] for frame in websocket.sent] == ["session.create", "session.terminate"]
    assert websocket.closed


@pytest.mark.parametrize(
    ("options", "message"),
    [
        ([], "Gateway capture requires"),
        (
            ["--marketplace-url", MARKETPLACE_ORIGIN, "--lab-id", "42",
             "--reservation-key", "test-reservation", "--fmu", "local.fmu"],
            "apply only to fixture capture",
        ),
    ],
    ids=["missing-authorization-context", "incompatible-local-model"],
)
def test_cli_checks_gateway_configuration_before_authorizing(monkeypatch, options, message):
    for name in ("IC2IS2_MARKETPLACE_URL", "IC2IS2_LAB_ID", "IC2IS2_RESERVATION_KEY"):
        monkeypatch.delenv(name, raising=False)
    authorize = Mock(side_effect=AssertionError("Started device authorization"))
    monkeypatch.setattr(cli, "authorize_gateway_session", authorize)
    monkeypatch.setattr(sys, "argv", ["ic2is2", "run", "--target", "gateway", *options])

    with pytest.raises(ValueError, match=message):
        cli.main()

    authorize.assert_not_called()

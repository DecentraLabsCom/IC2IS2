"""Native WSS client for reservation-scoped Lab Gateway FMU sessions."""

from __future__ import annotations

import asyncio
import hashlib
import json
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator
from uuid import uuid4

from websockets.asyncio.client import connect


class GatewayProtocolError(RuntimeError):
    """The provider Gateway returned an invalid or unsuccessful FMU response."""


class GatewaySessionClient:
    def __init__(self, websocket):
        self.websocket = websocket
        self._session_id: str | None = None

    @property
    def session_id_sha256(self) -> str | None:
        if self._session_id is None:
            return None
        return hashlib.sha256(self._session_id.encode("utf-8")).hexdigest()

    async def request(self, message: dict[str, Any], expected_type: str) -> dict[str, Any]:
        request_id = uuid4().hex
        request = {**message, "requestId": request_id}
        if self._session_id is not None and message.get("type") != "session.create":
            request["sessionId"] = self._session_id
        try:
            payload = json.dumps(request, allow_nan=False, separators=(",", ":"))
            async with asyncio.timeout(30):
                await self.websocket.send(payload)
                while True:
                    raw = await self.websocket.recv()
                    if not isinstance(raw, str) or len(raw.encode("utf-8")) > 2 * 1024 * 1024:
                        raise GatewayProtocolError("Gateway returned an invalid or oversized FMU frame.")
                    try:
                        response = json.loads(raw)
                    except json.JSONDecodeError as error:
                        raise GatewayProtocolError("Gateway returned invalid JSON for an FMU request.") from error
                    if not isinstance(response, dict) or not isinstance(response.get("type"), str):
                        raise GatewayProtocolError("Gateway returned an invalid FMU response.")
                    if response.get("type") == "session.closed" and expected_type != "session.closed":
                        raise GatewayProtocolError("The Gateway closed the authorized FMU session.")
                    if response.get("requestId") != request_id:
                        continue
                    response_session = response.get("sessionId")
                    if (
                        self._session_id is not None
                        and response_session is not None
                        and response_session != self._session_id
                    ):
                        raise GatewayProtocolError("Gateway returned a response for a different FMU session.")
                    if response["type"] == "error":
                        code = response.get("code")
                        suffix = f" ({code})" if isinstance(code, str) and code else ""
                        raise GatewayProtocolError(f"Gateway rejected {message.get('type')}{suffix}.")
                    if response["type"] != expected_type:
                        raise GatewayProtocolError(
                            f"Gateway returned {response['type']} while waiting for {expected_type}."
                        )
                    if expected_type == "session.created":
                        session_id = response.get("sessionId")
                        if not isinstance(session_id, str) or not session_id or len(session_id) > 512:
                            raise GatewayProtocolError("Gateway did not return a valid FMU session identifier.")
                        self._session_id = session_id
                    return response
        except TimeoutError as error:
            raise GatewayProtocolError(
                f"Gateway did not answer {message.get('type')} within 30 seconds."
            ) from error

    async def create_session(self, grant: dict[str, Any]) -> dict[str, Any]:
        return await self.request(
            {
                "type": "session.create",
                "labId": grant["labId"],
                "reservationKey": grant["reservationKey"],
                "sessionTicket": grant["sessionTicket"],
            },
            "session.created",
        )

    async def terminate_session(self) -> None:
        if self._session_id is not None:
            await self.request({"type": "session.terminate"}, "session.closed")


@asynccontextmanager
async def connect_gateway(grant: dict[str, Any]) -> AsyncIterator[tuple[Any, GatewaySessionClient]]:
    """Open an outbound WSS connection to the URL returned in the validated grant."""
    async with connect(
        grant["gatewayWsUrl"],
        open_timeout=15,
        close_timeout=5,
        max_size=2 * 1024 * 1024,
        compression=None,
        ping_interval=20,
        ping_timeout=20,
    ) as websocket:
        yield websocket, GatewaySessionClient(websocket)

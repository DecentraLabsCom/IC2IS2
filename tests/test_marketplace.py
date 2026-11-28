import base64
import hashlib
import json
import re
from collections import deque
from dataclasses import dataclass, field
from email.message import Message
from http import HTTPStatus
from io import BytesIO
from unittest.mock import Mock
from urllib.error import URLError
from urllib.request import BaseHandler, ProxyHandler, Request, build_opener
from urllib.response import addinfourl

import pytest

from ic2is2 import marketplace

ORIGIN = "https://marketplace.example"
DEVICE_PATH = "/api/ic2is2/device"
GATEWAY_URL = "wss://gateway.example/fmu/api/v1/fmu/sessions"
LAB_ID = "42"
RESERVATION_KEY = "test-reservation"
EPOCH = 1_900_000_000


@dataclass
class Clock:
    elapsed: float = 0
    waits: list[float] = field(default_factory=list)

    def monotonic(self):
        return self.elapsed

    def time(self):
        return EPOCH + self.elapsed

    def sleep(self, seconds):
        self.waits.append(seconds)
        self.elapsed += seconds


@dataclass
class HttpReply:
    status: int
    body: bytes
    location: str | None = None


class Response(addinfourl):
    def __init__(self, url, reply):
        headers = Message()
        if reply.location:
            headers["Location"] = reply.location
        super().__init__(BytesIO(reply.body), headers, url, reply.status)
        self.msg = HTTPStatus(reply.status).phrase


class StubTransport:
    def __init__(self):
        self.requests: list[Request] = []
        self.replies: deque[HttpReply | Exception] = deque()

    def open(self, request):
        self.requests.append(request)
        if not self.replies:
            pytest.fail(f"Unexpected Marketplace request to {request.full_url}")
        reply = self.replies.popleft()
        if isinstance(reply, Exception):
            raise reply
        return Response(request.full_url, reply)

    def reply_json(self, status, body, *, location=None):
        self.replies.append(HttpReply(status, json.dumps(body).encode("utf-8"), location))


@pytest.fixture
def clock(monkeypatch):
    clock = Clock()
    monkeypatch.setattr(marketplace, "time", clock)
    return clock


@pytest.fixture
def transport(monkeypatch, clock):
    transport = StubTransport()

    class StubHTTP(BaseHandler):
        handler_order = 100  # Use the scripted responses before urllib opens a network connection.

        def http_open(self, req):
            return transport.open(req)

        https_open = http_open

    def opener(*handlers):
        return build_opener(ProxyHandler({}), StubHTTP(), *handlers)

    monkeypatch.setattr(marketplace, "build_opener", opener)
    return transport


@pytest.fixture
def device_reply():
    return {
        "userCode": "HJKM-T9ZA",
        "deviceCode": "D" * 43,
        "verificationUri": f"{ORIGIN}/ic2is2/authorize",
        "expiresIn": 60,
        "interval": 3,
    }


@pytest.fixture
def grant_reply():
    return {
        "grantType": "gateway_fmu_session",
        "protocolVersion": "1.0",
        "gatewayWsUrl": GATEWAY_URL,
        "labId": LAB_ID,
        "reservationKey": RESERVATION_KEY,
        "sessionTicket": "fixture-gateway-ticket",
        "ticketExpiresAt": EPOCH + 60,
        "grantedAt": EPOCH,
        "expiresAt": EPOCH + 50,
    }


def request_json(request):
    assert isinstance(request.data, bytes)
    assert request.get_method() == "POST"
    assert request.get_header("Content-type") == "application/json"
    return json.loads(request.data)


def test_device_flow_uses_the_same_pkce_verifier_and_respects_poll_interval(
    transport, clock, device_reply, grant_reply
):
    transport.reply_json(200, device_reply)
    transport.reply_json(202, {"error": "authorization_pending", "interval": 7})
    transport.reply_json(200, grant_reply)
    prompt = Mock()

    grant = marketplace.authorize_gateway_session(
        ORIGIN, LAB_ID, RESERVATION_KEY, on_verification=prompt
    )

    prompt.assert_called_once_with(device_reply["verificationUri"], device_reply["userCode"], 60)
    assert [req.full_url for req in transport.requests] == [
        ORIGIN + DEVICE_PATH,
        ORIGIN + DEVICE_PATH + "/token",
        ORIGIN + DEVICE_PATH + "/token",
    ]
    initiation, first_poll, second_poll = map(request_json, transport.requests)
    verifier = first_poll["codeVerifier"]
    assert re.fullmatch(r"[A-Za-z0-9_-]{43}", verifier)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest())
    assert initiation == {
        "capability": "gateway_fmu_session",
        "labId": LAB_ID,
        "reservationKey": RESERVATION_KEY,
        "codeChallenge": challenge.decode("ascii").rstrip("="),
    }
    assert first_poll == second_poll == {"deviceCode": device_reply["deviceCode"], "codeVerifier": verifier}
    assert clock.waits == [3, 7]
    assert grant["sessionTicket"] == grant_reply["sessionTicket"]
    assert grant["gatewayWsUrl"] == GATEWAY_URL


def test_loopback_configuration_can_complete_the_development_flow(transport, device_reply, grant_reply):
    origin = "http://localhost:3000"
    transport.reply_json(200, {**device_reply, "verificationUri": f"{origin}/ic2is2/authorize"})
    gateway_url = "ws://127.0.0.1:8443/fmu/api/v1/fmu/sessions"
    transport.reply_json(200, {**grant_reply, "gatewayWsUrl": gateway_url})

    grant = marketplace.authorize_gateway_session(
        origin, LAB_ID, RESERVATION_KEY, on_verification=Mock()
    )

    assert grant["gatewayWsUrl"] == gateway_url
    assert transport.requests[0].full_url == origin + DEVICE_PATH


@pytest.mark.parametrize(
    ("origin", "lab_id", "reservation_key", "message"),
    [
        ("http://marketplace.example", LAB_ID, RESERVATION_KEY, "HTTPS origin"),
        (ORIGIN + "/labs", LAB_ID, RESERVATION_KEY, "HTTPS origin"),
        (ORIGIN, "not-a-lab-id", RESERVATION_KEY, "decimal digits"),
        (ORIGIN, LAB_ID, "", "reservationKey"),
    ],
    ids=["plaintext-remote", "non-origin", "invalid-lab", "missing-reservation"],
)
def test_device_flow_rejects_invalid_input_before_contacting_marketplace(
    transport, origin, lab_id, reservation_key, message
):
    with pytest.raises(marketplace.MarketplaceAuthorizationError, match=message):
        marketplace.authorize_gateway_session(origin, lab_id, reservation_key, on_verification=Mock())

    assert transport.requests == []


@pytest.mark.parametrize(
    "override",
    [
        {"verificationUri": None},
        {"verificationUri": "https://other.example/ic2is2/authorize"},
        {"userCode": "not-a-display-code"},
        {"interval": 0},
    ],
    ids=["no-consent-url", "different-consent-origin", "invalid-code", "invalid-cadence"],
)
def test_invalid_device_reply_stops_before_prompting_or_polling(transport, device_reply, override):
    transport.reply_json(200, {**device_reply, **override})
    prompt = Mock()

    with pytest.raises(marketplace.MarketplaceAuthorizationError, match="invalid device authorization"):
        marketplace.authorize_gateway_session(ORIGIN, LAB_ID, RESERVATION_KEY, on_verification=prompt)

    prompt.assert_not_called()
    assert len(transport.requests) == 1


@pytest.mark.parametrize(
    ("reply", "message"),
    [
        (HttpReply(200, b"<html>server error</html>"), "invalid response"),
        (HttpReply(200, b"[]"), "invalid response"),
        (HttpReply(200, b" " * (64 * 1024 + 1)), "oversized response"),
        (URLError("test transport unavailable"), "could not be reached"),
        (HttpReply(503, b'{"error":"unavailable"}'), "start authorization.*503"),
    ],
    ids=["non-json", "non-object", "body-too-large", "transport-failure", "http-error"],
)
def test_device_flow_reports_transport_or_response_errors(transport, reply, message):
    transport.replies.append(reply)
    prompt = Mock()

    with pytest.raises(marketplace.MarketplaceAuthorizationError, match=message):
        marketplace.authorize_gateway_session(ORIGIN, LAB_ID, RESERVATION_KEY, on_verification=prompt)

    prompt.assert_not_called()


def test_token_endpoint_redirect_is_not_followed(transport, device_reply):
    transport.reply_json(200, device_reply)
    transport.reply_json(307, {}, location="https://unexpected.example/redeem")

    with pytest.raises(marketplace.MarketplaceAuthorizationError, match="redeem.*307"):
        marketplace.authorize_gateway_session(ORIGIN, LAB_ID, RESERVATION_KEY, on_verification=Mock())

    assert [req.full_url for req in transport.requests] == [
        ORIGIN + DEVICE_PATH,
        ORIGIN + DEVICE_PATH + "/token",
    ]


@pytest.mark.parametrize(
    ("status", "error", "message"),
    [
        (400, "access_denied", "denied or expired"),
        (400, "expired_token", "denied or expired"),
        (429, "rate_limited", "redeem.*429"),
        (400, {"code": "invalid_grant"}, "redeem.*400"),
    ],
    ids=["user-denied", "server-expired", "rate-limited", "unexpected-error-shape"],
)
def test_terminal_poll_response_is_not_retried(transport, clock, device_reply, status, error, message):
    transport.reply_json(200, device_reply)
    transport.reply_json(status, {"error": error})

    with pytest.raises(marketplace.MarketplaceAuthorizationError, match=message):
        marketplace.authorize_gateway_session(ORIGIN, LAB_ID, RESERVATION_KEY, on_verification=Mock())

    assert clock.waits == [3]
    assert len(transport.requests) == 2


@pytest.mark.parametrize("prompt_delay, polls", [(0, 1), (5, 0)], ids=["while-polling", "while-prompting"])
def test_polling_stops_at_device_expiry(transport, clock, device_reply, prompt_delay, polls):
    transport.reply_json(200, {**device_reply, "expiresIn": 5})
    if polls:
        transport.reply_json(202, {"error": "authorization_pending"})

    def display_prompt(uri, code, expires_in):
        clock.elapsed += prompt_delay

    with pytest.raises(marketplace.MarketplaceAuthorizationError, match="expired before approval"):
        marketplace.authorize_gateway_session(
            ORIGIN, LAB_ID, RESERVATION_KEY, on_verification=display_prompt
        )

    assert clock.elapsed <= 5
    assert len(transport.requests) == 1 + polls


@pytest.mark.parametrize(
    ("override", "message"),
    [
        ({"grantType": "different_capability"}, "different capability"),
        ({"labId": "43"}, "does not match"),
        ({"reservationKey": "different-reservation"}, "does not match"),
        ({"protocolVersion": "2.0"}, "does not match"),
        ({"ticketExpiresAt": EPOCH + 3, "expiresAt": EPOCH + 3}, "does not match"),
        ({"expiresAt": EPOCH + 61}, "does not match"),
        ({"gatewayWsUrl": GATEWAY_URL.replace("wss:", "ws:")}, "invalid Gateway WebSocket URL"),
        ({"gatewayWsUrl": GATEWAY_URL + "?debug=1"}, "invalid Gateway WebSocket URL"),
        ({"gatewayWsUrl": "wss://gateway.example/other"}, "invalid Gateway WebSocket URL"),
    ],
    ids=[
        "different-capability", "another-lab", "another-reservation", "unsupported-protocol", "expired-ticket",
        "expiry-beyond-ticket", "plaintext-remote", "query-string", "different-wss-path",
    ],
)
def test_exchange_rejects_grants_outside_the_requested_scope(
    transport, device_reply, grant_reply, override, message
):
    transport.reply_json(200, device_reply)
    transport.reply_json(200, {**grant_reply, **override})

    with pytest.raises(marketplace.MarketplaceAuthorizationError, match=message):
        marketplace.authorize_gateway_session(ORIGIN, LAB_ID, RESERVATION_KEY, on_verification=Mock())

    assert len(transport.requests) == 2

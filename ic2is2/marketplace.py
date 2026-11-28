"""PKCE device authorization client for reserved experiments."""

from __future__ import annotations

import base64
import hashlib
import json
import re
import secrets
import time
from collections.abc import Callable
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

_DEVICE_PATH = "api/ic2is2/device"
_FMU_SESSION_CAPABILITY = "gateway_fmu_session"


class MarketplaceAuthorizationError(RuntimeError):
    """A device authorization could not be completed safely."""


class _RejectRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _is_loopback(hostname: str | None) -> bool:
    return hostname in {"localhost", "127.0.0.1", "::1"}


def _marketplace_origin(value: str) -> str:
    endpoint = urlsplit(value)
    if (
        endpoint.scheme not in {"https", "http"}
        or not endpoint.hostname
        or endpoint.username
        or endpoint.password
        or endpoint.path not in {"", "/"}
        or endpoint.query
        or endpoint.fragment
        or (endpoint.scheme != "https" and not (endpoint.scheme == "http" and _is_loopback(endpoint.hostname)))
    ):
        raise MarketplaceAuthorizationError(
            "Marketplace URL must be an HTTPS origin (HTTP is allowed on localhost for development)."
        )
    return f"{endpoint.scheme}://{endpoint.netloc}/"


def _post_json(url: str, payload: dict) -> tuple[int, dict]:
    request = Request(
        url,
        data=json.dumps(payload, allow_nan=False).encode("utf-8"),
        headers={"Accept": "application/json", "Content-Type": "application/json"},
        method="POST",
    )
    opener = build_opener(_RejectRedirects())
    try:
        with opener.open(request, timeout=10) as response:
            status = response.status
            raw = response.read(64 * 1024 + 1)
    except HTTPError as error:
        status = error.code
        raw = error.read(64 * 1024 + 1)
    except (OSError, URLError) as error:
        raise MarketplaceAuthorizationError("Marketplace could not be reached.") from error

    if len(raw) > 64 * 1024:
        raise MarketplaceAuthorizationError("Marketplace returned an oversized response.")
    try:
        body = json.loads(raw)
    except (json.JSONDecodeError, UnicodeDecodeError) as error:
        raise MarketplaceAuthorizationError("Marketplace returned an invalid response.") from error
    if not isinstance(body, dict):
        raise MarketplaceAuthorizationError("Marketplace returned an invalid response.")
    return status, body


def _code_challenge(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")


def _validate_gateway_grant(
    grant: dict, *, requested_lab_id: str, requested_reservation_key: str
) -> dict:
    now = int(time.time())
    if (
        grant.get("protocolVersion") != "1.0"
        or str(grant.get("labId")) != requested_lab_id
        or grant.get("reservationKey") != requested_reservation_key
        or not isinstance(grant.get("sessionTicket"), str)
        or not grant["sessionTicket"]
        or len(grant["sessionTicket"]) > 4096
        or not isinstance(grant.get("ticketExpiresAt"), int)
        or isinstance(grant.get("ticketExpiresAt"), bool)
        or grant["ticketExpiresAt"] <= now + 5
        or not isinstance(grant.get("expiresAt"), int)
        or isinstance(grant.get("expiresAt"), bool)
        or grant["expiresAt"] <= now
        or grant["expiresAt"] > grant["ticketExpiresAt"]
    ):
        raise MarketplaceAuthorizationError(
            "Marketplace returned a grant that does not match the requested reservation."
        )

    websocket = urlsplit(str(grant.get("gatewayWsUrl") or ""))
    if (
        websocket.scheme not in {"wss", "ws"}
        or not websocket.hostname
        or websocket.username
        or websocket.password
        or websocket.query
        or websocket.fragment
        or websocket.path != "/fmu/api/v1/fmu/sessions"
        or (websocket.scheme != "wss" and not _is_loopback(websocket.hostname))
    ):
        raise MarketplaceAuthorizationError("Marketplace returned an invalid Gateway WebSocket URL.")

    return {
        "protocolVersion": grant["protocolVersion"],
        "gatewayWsUrl": grant["gatewayWsUrl"],
        "labId": requested_lab_id,
        "reservationKey": requested_reservation_key,
        "sessionTicket": grant["sessionTicket"],
        "ticketExpiresAt": grant["ticketExpiresAt"],
        "grantedAt": grant.get("grantedAt"),
        "expiresAt": grant["expiresAt"],
    }


def authorize_gateway_session(
    marketplace_url: str,
    lab_id: str,
    reservation_key: str,
    *,
    on_verification: Callable[[str, str, int], None],
) -> dict:
    """Authorize a reserved FMU experiment and validate its one-use Gateway grant."""
    grant = _authorize_reservation_capability(
        marketplace_url,
        lab_id,
        reservation_key,
        capability=_FMU_SESSION_CAPABILITY,
        on_verification=on_verification,
    )
    return _validate_gateway_grant(
        grant, requested_lab_id=str(lab_id), requested_reservation_key=reservation_key
    )


def _authorize_reservation_capability(
    marketplace_url: str,
    lab_id: str,
    reservation_key: str,
    *,
    capability: str,
    on_verification: Callable[[str, str, int], None],
) -> dict:
    if not re.fullmatch(r"[0-9]{1,78}", str(lab_id)):
        raise MarketplaceAuthorizationError("labId must contain 1 to 78 decimal digits.")
    if not isinstance(reservation_key, str) or not reservation_key.strip() or len(reservation_key) > 256:
        raise MarketplaceAuthorizationError("A reservationKey of at most 256 characters is required.")

    origin = _marketplace_origin(marketplace_url)
    verifier = base64.urlsafe_b64encode(secrets.token_bytes(32)).decode("ascii").rstrip("=")
    challenge = _code_challenge(verifier)
    device_url = urljoin(origin, _DEVICE_PATH)
    status, device = _post_json(
        device_url,
        {
            "capability": capability,
            "labId": str(lab_id),
            "reservationKey": reservation_key,
            "codeChallenge": challenge,
        },
    )
    if status != 200:
        raise MarketplaceAuthorizationError(f"Marketplace could not start authorization (HTTP {status}).")

    device_code = device.get("deviceCode")
    user_code = device.get("userCode")
    verification_uri = device.get("verificationUri")
    expires_in = device.get("expiresIn")
    interval = device.get("interval")
    if not isinstance(verification_uri, str):
        raise MarketplaceAuthorizationError("Marketplace returned an invalid device authorization response.")
    verification = urlsplit(verification_uri)
    marketplace = urlsplit(origin)
    if (
        not isinstance(device_code, str)
        or not re.fullmatch(r"[A-Za-z0-9_-]{43}", device_code)
        or not isinstance(user_code, str)
        or not re.fullmatch(r"[A-HJ-NP-Z2-9]{4}-[A-HJ-NP-Z2-9]{4}", user_code)
        or verification.scheme not in {"https", "http"}
        or not verification.hostname
        or verification.username
        or verification.password
        or verification.scheme != marketplace.scheme
        or verification.netloc.lower() != marketplace.netloc.lower()
        or verification.path != "/ic2is2/authorize"
        or verification.query
        or verification.fragment
        or (verification.scheme != "https" and not (verification.scheme == "http" and _is_loopback(verification.hostname)))
        or not isinstance(expires_in, int)
        or isinstance(expires_in, bool)
        or not 1 <= expires_in <= 900
        or not isinstance(interval, int)
        or isinstance(interval, bool)
        or not 1 <= interval <= 30
    ):
        raise MarketplaceAuthorizationError("Marketplace returned an invalid device authorization response.")

    deadline = time.monotonic() + expires_in
    on_verification(verification_uri, user_code, expires_in)
    token_url = urljoin(origin, f"{_DEVICE_PATH}/token")
    while (remaining := deadline - time.monotonic()) > 0:
        time.sleep(min(interval, remaining))
        if time.monotonic() >= deadline:
            break
        status, response = _post_json(
            token_url,
            {"deviceCode": device_code, "codeVerifier": verifier},
        )
        error_code = response.get("error")
        if status == 202 and error_code == "authorization_pending":
            next_interval = response.get("interval", interval)
            if isinstance(next_interval, int) and not isinstance(next_interval, bool):
                interval = min(30, max(1, next_interval))
            continue
        if status == 400 and error_code in ("access_denied", "expired_token"):
            raise MarketplaceAuthorizationError(
                "Marketplace authorization was denied or expired. Start the command again."
            )
        if status != 200:
            raise MarketplaceAuthorizationError(
                f"Marketplace could not redeem the authorization (HTTP {status})."
            )
        if response.get("grantType") != capability:
            raise MarketplaceAuthorizationError("Marketplace returned a grant for a different capability.")
        return response

    raise MarketplaceAuthorizationError("Marketplace authorization expired before approval completed.")

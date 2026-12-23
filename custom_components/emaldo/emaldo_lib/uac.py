"""UAC (OAuth2) authentication calls for the Emaldo cloud API (app 3.0.1+).

Thin JSON client for ``uac.emaldo.com`` (smali ``mr3`` / ``OAuthApi``):

* ``POST /api/v1/auth/login-protected`` — body ``{account, password,
  client_id}``; optional ``CF-Turnstile-Response`` header; returns the token
  pair (and ``user``).
* ``POST /api/v1/auth/refresh`` — body ``{refresh_token, client_id}``; rotates
  the pair (persist the new ``refresh_token``).
* ``POST /api/v1/auth/logout`` — body ``{refresh_token, client_id}``.

Errors are JSON ``{"code": int, "message": str}`` with a 4xx HTTP status.
No Home Assistant imports; the caller supplies a ``requests.Session``.
"""

from __future__ import annotations

from typing import Any

import requests

from .const import UAC_BASE_URL, UAC_CLIENT_ID


class UacError(Exception):
    """UAC returned an error response (or an unusable success body)."""

    def __init__(
        self, message: str, *, code: int | None = None, status: int | None = None
    ) -> None:
        super().__init__(message)
        self.code = code
        self.status = status


def _post_json(
    http: requests.Session,
    path: str,
    body: dict[str, Any],
    *,
    headers: dict[str, str] | None = None,
    timeout: float = 30,
) -> dict[str, Any]:
    """POST *body* as JSON to ``uac.emaldo.com`` and return the parsed answer."""
    request_headers = {"Content-Type": "application/json"}
    if headers:
        request_headers.update(headers)
    try:
        resp = http.post(
            f"{UAC_BASE_URL}{path}",
            data=_json_bytes(body),
            headers=request_headers,
            timeout=timeout,
        )
    except requests.exceptions.RequestException:
        raise
    try:
        payload = resp.json()
    except ValueError:
        payload = None
    if not isinstance(payload, dict):
        raise UacError(
            f"UAC {path} returned non-JSON response (HTTP {resp.status_code})",
            status=resp.status_code,
        )
    if not (200 <= resp.status_code < 300):
        raise UacError(
            str(payload.get("message") or f"HTTP {resp.status_code}"),
            code=_as_int(payload.get("code")),
            status=resp.status_code,
        )
    return payload


def _json_bytes(body: dict[str, Any]) -> bytes:
    import json

    return json.dumps(body, separators=(",", ":")).encode("utf-8")


def _as_int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _token_data(payload: dict[str, Any], *, path: str) -> dict[str, Any]:
    data = payload.get("data")
    if not isinstance(data, dict):
        raise UacError(
            f"UAC {path} returned no token data: {payload.get('message', '')}".strip()
        )
    # Gate on the token itself: the numeric ``code`` is not a contract and
    # the server has answered success without a useful code.
    if not data.get("access_token") or not data.get("refresh_token"):
        raise UacError(
            f"UAC {path} returned no access_token/refresh_token: "
            f"{payload.get('message', '')}".strip()
        )
    return data


def login_protected(
    http: requests.Session,
    account: str,
    password: str,
    *,
    turnstile_response: str | None = None,
    timeout: float = 30,
) -> dict[str, Any]:
    """Log in with account/password; returns ``data`` from the UAC response.

    ``turnstile_response`` is sent as the ``CF-Turnstile-Response`` header
    only when non-empty (server requires it only while ``captcha_required``).
    """
    headers = (
        {"CF-Turnstile-Response": turnstile_response}
        if turnstile_response
        else None
    )
    payload = _post_json(
        http,
        "/api/v1/auth/login-protected",
        {"account": account, "password": password, "client_id": UAC_CLIENT_ID},
        headers=headers,
        timeout=timeout,
    )
    return _token_data(payload, path="/api/v1/auth/login-protected")


def refresh(
    http: requests.Session, refresh_token: str, *, timeout: float = 30
) -> dict[str, Any]:
    """Rotate the token pair using *refresh_token*; returns ``data``."""
    payload = _post_json(
        http,
        "/api/v1/auth/refresh",
        {"refresh_token": refresh_token, "client_id": UAC_CLIENT_ID},
        timeout=timeout,
    )
    return _token_data(payload, path="/api/v1/auth/refresh")


def logout(
    http: requests.Session, refresh_token: str, *, timeout: float = 30
) -> None:
    """Best-effort logout of a refresh token."""
    _post_json(
        http,
        "/api/v1/auth/logout",
        {"refresh_token": refresh_token, "client_id": UAC_CLIENT_ID},
        timeout=timeout,
    )

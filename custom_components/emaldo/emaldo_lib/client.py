"""Emaldo API client.

Provides a high-level Python interface to the Emaldo battery system API.
All methods return plain dicts/lists and raise exceptions on errors.

Usage::

    from emaldo import EmaldoClient

    client = EmaldoClient()
    client.login("user@example.com", "password123")
    homes = client.list_homes()
    devices = client.list_devices(homes[0]["home_id"])
    battery = client.get_battery(home_id, device_id, model)
"""

import json
import logging
import os
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable

_LOGGER = logging.getLogger(__name__)

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from .const import (
    API_HOST,
    APP_SHORT,
    DEFAULT_E2E_HOST,
    DEFAULT_E2E_PORT,
    DEFAULT_MARKER_HIGH,
    DEFAULT_MARKER_LOW,
    DP_ENDPOINTS,
    DP_HOST,
    RESOURCE_JWE_KID,
    RESOURCE_JWE_PUBLIC_KEY_B64,
    SLOT_NO_OVERRIDE,
    get_app_id,
    get_app_secret,
    get_default_app_version,
)
from .crypto import (
    decrypt_response_with_secret,
    encrypt_field_with_secret,
    make_gmtime,
)
from .exceptions import (
    EmaldoAPIError,
    EmaldoAuthError,
    EmaldoConnectionError,
    EmaldoE2EError,
    EmaldoE2EDecryptError,
    EmaldoE2EProtocolError,
    EmaldoE2ESessionExpired,
    EmaldoUndecodableReply,
)
from . import e2e as _e2e
from . import jwe as _jwe
from . import uac as _uac


def _short_error(exc: Exception) -> str:
    """Extract a short, human-readable message from a requests exception."""
    # Walk the cause chain to find the innermost message
    cause = exc
    while cause.__cause__:
        cause = cause.__cause__
    msg = str(cause)
    # Extract quoted message like SSLEOFError(8, 'EOF occurred ...')
    if "'" in msg:
        parts = msg.split("'")
        if len(parts) >= 2 and len(parts[1]) > 5:
            return parts[1][:200]
    # For things like "too many 502 error responses", use as-is
    return msg[:200]


@dataclass
class E2ECredentialCacheEntry:
    """Cached E2E credentials for one home/device/model tuple."""

    creds: dict
    created_at: float
    last_used_at: float
    generation: int = 0


# 21204 storm guard (Phase 2.2): minimum spacing between forced device-level
# E2E rotations for the same home, enforced per process AND via the shared
# per-home storm-state holder (when one is injected). Dual-unit ping-pong
# happens when two coordinators re-key out from under each other on every
# forced refresh; the 90 s cooldown breaks that loop.
MIN_DEVICE_ROTATION_INTERVAL = 90.0


# TTL for the cached master-BMT lookup and the home-level dual-power probe.
# The client instance is shared by every device of a home, so these caches
# collapse N per-device polls into one request per home per TTL.
MASTER_BMT_CACHE_TTL = 300.0
HOME_DUAL_POWER_CACHE_TTL = 300.0


def _is_no_master_error(err: Exception) -> bool:
    """Return True when the backend answered "this home has no master unit".

    The master-BMT endpoint reports a domain-level error for homes that have
    no master assigned: status -86 with a message naming ``masterBmtId is
    null``. That is a valid answer, not a transport failure, and must not be
    surfaced as an error.
    """
    if not isinstance(err, EmaldoAPIError):
        return False
    msg = str(err).lower()
    return "masterbmtid" in msg and "null" in msg


# Per-unit daily-stats paths -> home-aggregated master equivalents. The app
# (r60.a / BmtDevice.g) switches to ``/bmt/master/stats/...`` for the master
# unit of a multi-unit home; the request body (home_id/id/model) is unchanged.
_MASTER_STATS_PATHS: dict[str, str] = {
    "/bmt/stats/load/usage-v2/day/": "/bmt/master/stats/usage/day/",
    "/bmt/stats/battery-v2/day/": "/bmt/master/stats/battery/day/",
    "/bmt/stats/mppt-v2/day/": "/bmt/master/stats/mppt/day/",
    "/bmt/stats/grid/day/": "/bmt/master/stats/grid/day/",
    "/bmt/stats/battery/power-level/day/": (
        "/bmt/master/stats/battery/power-level/day/"
    ),
    "/bmt/stats/revenue-v2/day/": "/bmt/master/stats/revenue/day/",
}


def _stats_path(path: str, master: bool) -> str:
    """Return *path*, or its home-aggregated master variant when *master*."""
    return _MASTER_STATS_PATHS.get(path, path) if master else path


class EmaldoClient:
    """Client for the Emaldo battery system API.

    The client maintains session state (token, user info) in memory.
    Use :meth:`export_session` / :meth:`import_session` to persist
    across restarts.

    Args:
        session: Optional previously-exported session dict.
        app_version: App version string to report. Defaults to the
            latest known version. The server may reject requests
            from outdated versions.
        storm_state_provider: Optional callable ``(home_id) -> holder``
            resolving the per-home storm-state holder (21204 storm guard,
            Phase 2). Pure callable — the emaldo_lib package itself stays
            free of Home Assistant imports.
    """

    def __init__(
        self,
        session: dict | None = None,
        *,
        app_id: str = None,
        app_secret: str | bytes | None = None,
        app_version: str = None,
        storm_state_provider: Callable[[str], Any] | None = None,
        on_session_change: Callable[[dict], None] | None = None,
    ):
        self._session: dict = session or {}
        # UAC token refresh is serialised across threads (one shared client
        # serves every coordinator/executor worker); refresh tokens rotate.
        self._uac_lock = threading.RLock()
        self._on_session_change = on_session_change
        self._app_id = app_id if app_id is not None else get_app_id()
        resolved_secret = app_secret if app_secret is not None else get_app_secret()
        self._app_secret = (
            resolved_secret.encode("utf-8")
            if isinstance(resolved_secret, str)
            else resolved_secret
        )
        self._app_version = app_version if app_version is not None else get_default_app_version()
        self._http = requests.Session()
        self._http_closed = False
        self._storm_state_provider = storm_state_provider
        self._device_rotation_last_attempt: dict[str, float] = {}
        # Per-home caches for the master-BMT lookup and the home-level
        # dual-power probe. Value is (expiry_monotonic, payload).
        # (expiry_monotonic, payload_or_None, status)
        self._master_bmt_cache: dict[str, tuple[float, dict | None, str]] = {}
        self._home_dual_power_cache: dict[str, tuple[float, bool]] = {}
        # Per-home outcome of the last master-BMT lookup. Values:
        #   "pending"  - not looked up yet
        #   "ok"       - the backend reported a master unit
        #   "no_master" - the backend answered that this home has no master
        #   "failed"   - the lookup could not be completed
        self._master_bmt_status: dict[str, str] = {}
        self._master_bmt_error: dict[str, str | None] = {}
        # Retry only on transient HTTP errors (502/503/504), not on
        # read timeouts or connection failures — those block the executor
        # thread for up to total*timeout seconds if retried.
        retry_kwargs = {
            "total": 3,
            "backoff_factor": 0.5,
            "status_forcelist": [502, 503, 504],
            "allowed_methods": ["POST", "GET"],
            "read": 0,
            "connect": 0,
            # Do not retry opaque transport/protocol errors (including TLS EOF)
            # here. The coordinator already performs one explicit retry with a
            # client reset, which is easier to reason about and less noisy.
            "other": 0,
        }
        try:
            retry = Retry(**retry_kwargs)
        except TypeError:
            # Backward compatibility for urllib3 versions without "other".
            retry_kwargs.pop("other", None)
            retry = Retry(**retry_kwargs)
        adapter = HTTPAdapter(max_retries=retry)
        self._http.mount("https://", adapter)
        self._http.mount("http://", adapter)
        # Use the same header set as the official app (okhttp/4.9.0).
        self._http.headers.clear()
        self._http.headers.update({
            "Content-Type": "application/x-www-form-urlencoded",
            "User-Agent": "okhttp/4.9.0",
            "Accept-Encoding": "gzip",
        })

        # -- E2E concurrency + credential caching --
        # A re-entrant per-device lock serializes all E2E operations against a
        # single device, preventing competing UDP sessions and lost-update
        # races in read-modify-write override flows. RLock (not Lock) so a
        # service that holds the device lock can call get_overrides()/
        # set_override() — which acquire the same lock — without deadlocking.
        self._e2e_lock = threading.RLock()
        self._e2e_device_locks: dict[tuple[str, str, str], threading.RLock] = {}
        self._e2e_creds_cache: dict[tuple[str, str, str], E2ECredentialCacheEntry] = {}
        # Cache E2E login credentials to avoid the 3 REST round-trips that
        # e2e_login() performs on every single E2E operation.
        self._e2e_credential_ttl = 10 * 60  # seconds; tune after field testing
        # Account-level /home/e2e-login/ result, cached per home_id. That
        # endpoint rotates the shared home end_secret server-side, so running
        # it inside every per-device e2e_login rotates it out from under the
        # OTHER device's live session on a multi-device account — a mutual
        # 21204 storm that stalls both stream and poll mode (#47). Caching it
        # per account keeps one home generation valid for all device sessions.
        self._home_e2e_cache: dict[str, tuple[dict, float]] = {}
        self._home_e2e_ttl = 30 * 60  # seconds
        # Per-home serialization lock: prevents concurrent /home/e2e-login/
        # calls for the same home_id from racing and each rotating the shared
        # home end_secret server-side, which would kill the OTHER device's
        # live session on multi-device accounts (#47).
        self._home_e2e_locks: dict[str, threading.Lock] = {}
        # Home secret rotation callbacks: registered by live
        # PersistentE2ESession instances so they can re-key their home-level
        # credentials (home_end_id/group_id/end_secret) when the shared home
        # secret is rotated, instead of having the relay force-logout them.
        self._home_secret_callbacks: dict[str, list[Callable[[dict], None]]] = {}
        # 21204 storm guard: monotonic timestamp of the last home-level secret
        # rotation (force_home_refresh escalation). Home rotation is only
        # attempted once per _home_e2e_ttl window, so a backend-wide 21204
        # window (where the relay rejects every secret, rotated or not) cannot
        # keep churning server-side rotations every <60s. The home TTL's
        # natural rotation then handles re-keying once the backend recovers.
        self._home_refresh_last_attempt: dict[str, float] = {}
        self._home_refresh_suppress_logged: dict[str, float] = {}

    # ------------------------------------------------------------------
    # Session management
    # ------------------------------------------------------------------

    def export_session(self) -> dict:
        """Return the current session state as a serialisable dict."""
        return dict(self._session)

    def import_session(self, session: dict) -> None:
        """Restore a previously exported session."""
        self._session = dict(session)

    def invalidate_auth(self) -> None:
        """Drop the session (token + home/user identity) without clearing the
        E2E credential caches.

        21204 storm fix (plan 1.2): a mid-stream 21204 must force a fresh
        login, but the cached E2E credentials (``_e2e_creds_cache`` /
        ``_home_e2e_cache``) stay warm so the next login can reuse the
        still-valid secret. The backend rotation throttle
        (``_home_refresh_last_attempt`` / ``_home_refresh_suppress_logged``)
        is also kept so a backend-wide storm cannot churn home rotations.

        UAC (OAuth) sessions keep the rotating ``uac_refresh_token``: it is
        the seed for a headless re-auth, and an invalidated access token is
        renewed from it on the next request.
        """
        if self._session.get("uac_refresh_token"):
            self._session = {
                key: self._session[key]
                for key in (
                    "auth_mode",
                    "uac_refresh_token",
                    "uac_unsupported",
                    "email",
                    "phone",
                    "user_id",
                )
                if key in self._session
            }
            self._session.pop("uac_access_token", None)
            self._session.pop("uac_expires_at", None)
            self._session.pop("token", None)
            return
        self._session = {}

    @staticmethod
    def _force_legacy() -> bool:
        """Whether ``EMALDO_FORCE_LEGACY`` asks for the legacy login only."""
        return os.environ.get("EMALDO_FORCE_LEGACY", "").strip().lower() in (
            "1",
            "true",
            "yes",
        )

    def _legacy_only(self) -> bool:
        """Whether to stay off UAC: forced by the environment, or because
        this server answered a gm=6 request in the gm=1 encoding (#88)."""
        return self._force_legacy() or bool(self._session.get("uac_unsupported"))

    @property
    def is_authenticated(self) -> bool:
        """Whether we have a valid token (legacy token or UAC refresh token).

        In legacy-only mode a stored UAC session does not count, so the
        caller logs in again and lands on the legacy login.
        """
        if self._legacy_only():
            return bool(self._session.get("token"))
        return bool(
            self._session.get("token")
            or self._session.get("uac_refresh_token")
            or self._session.get("uac_access_token")
        )

    def _notify_session_change(self) -> None:
        """Persist the session through the injected callback, never raising."""
        callback = self._on_session_change
        if callback is None:
            return
        try:
            callback(dict(self._session))
        except Exception as err:  # noqa: BLE001 - persistence is best-effort
            _LOGGER.warning("Session persistence callback failed: %s", err)

    def get_app_tuple(self) -> tuple[str, str | bytes, str]:
        """Return this client's app identity ``(app_id, app_secret, app_version)``.

        The instance always stores ``_app_secret`` as bytes (``__init__``
        encodes a str for the crypto paths), but the str form is what the
        module-global ``set_params`` / ``get_app_secret`` pair expects, so a
        utf-8 secret is decoded back here. A secret supplied as raw bytes and
        not decodable as utf-8 is returned unchanged as bytes.
        """
        secret: str | bytes = self._app_secret
        if isinstance(secret, bytes):
            try:
                secret = secret.decode("utf-8")
            except UnicodeDecodeError:
                pass
        return (self._app_id, secret, self._app_version)

    def close(self) -> None:
        """Close the HTTP session and release its urllib3 connection pool.

        Idempotent — the first call closes the pool, every later call is a
        no-op. The client may still be *used* afterwards: a closed
        ``requests.Session`` transparently reopens its adapters, so the only
        reason to call this is to stop leaking the pool while the client is
        being discarded (see ``SharedEmaldoClient.reset`` / release). This is
        not a logout — call :meth:`invalidate_auth` to drop the token while
        keeping the E2E credential caches.
        """
        if getattr(self, "_http_closed", False):
            return
        self._http_closed = True
        try:
            self._http.close()
        except Exception:  # noqa: BLE001 - close must never raise at teardown
            pass

    # ------------------------------------------------------------------
    # Low-level API
    # ------------------------------------------------------------------

    def _get_base_url(self, path: str) -> tuple[str, str]:
        """Return ``(base_url, host)`` for a given API path."""
        for prefix in DP_ENDPOINTS:
            if path.startswith(prefix):
                return f"https://{DP_HOST}", DP_HOST
        return f"https://{API_HOST}", API_HOST

    def _uac_api_request(
        self,
        url: str,
        host: str,
        path: str,
        json_data: dict | None,
    ) -> dict:
        """POST one resource request in UAC mode (gm=6 + JWE + Bearer).

        Request body: form ``gm=6&json=<JWE>``; the JWE plaintext is the usual
        JSON payload (with ``gmtime``) plus ``resp_key`` (base64url of the
        per-request CEK). The reply's ``Result`` is a JWE encrypted under that
        CEK. Mirrors app 3.0.1 ``OAuthApi`` + ``ww8`` + ``sr6`` + ``vb4``.
        """
        for attempt in range(2):
            access = self._session.get("uac_access_token")
            expires_at = self._session.get("uac_expires_at") or 0
            if not access or expires_at - time.time() <= 30:
                access = self._uac_refresh()["access_token"]

            payload: dict[str, Any] = dict(json_data or {})
            payload["gmtime"] = make_gmtime()
            resp_key = _jwe.response_key()
            payload["resp_key"] = _jwe.b64url_encode(resp_key)
            try:
                token = _jwe.encrypt_request(
                    json.dumps(payload, separators=(",", ":")),
                    kid=RESOURCE_JWE_KID,
                    public_key_b64=RESOURCE_JWE_PUBLIC_KEY_B64,
                    resp_key=resp_key,
                )
            except Exception as exc:  # noqa: BLE001 - crypto failure is fatal
                raise EmaldoAPIError(
                    f"Resource payload encryption failed: {exc}"
                ) from exc

            try:
                resp = self._http.post(
                    url,
                    data={"gm": "6", "json": token},
                    headers={"Authorization": f"Bearer {access}"},
                    timeout=30,
                )
            except requests.exceptions.ConnectionError as exc:
                raise EmaldoConnectionError(
                    f"Connection failed: {host}{path} — {_short_error(exc)}"
                ) from exc
            except requests.exceptions.Timeout as exc:
                raise EmaldoConnectionError(
                    f"Request timed out: {host}{path}"
                ) from exc
            except requests.exceptions.RequestException as exc:
                raise EmaldoConnectionError(
                    f"Request failed: {host}{path} — {_short_error(exc)}"
                ) from exc

            if resp.status_code == 401:
                if attempt == 0:
                    try:
                        self._uac_refresh(force=True)
                    except EmaldoAuthError:
                        raise
                    continue
                raise EmaldoAuthError("UAC access token rejected (HTTP 401)")
            if resp.status_code >= 500:
                raise EmaldoConnectionError(
                    f"Server error {resp.status_code}: {host}{path}"
                )
            resp.raise_for_status()
            try:
                resp_json = resp.json()
            except ValueError as exc:
                raise EmaldoAPIError(
                    f"Non-JSON response from {host}{path}"
                ) from exc

            status = resp_json.get("Status", 0)
            if status == -12:
                if attempt == 0:
                    self._uac_refresh(force=True)
                    continue
                raise EmaldoAuthError("Session expired. Call login() again.")
            if status != 1:
                raise EmaldoAPIError(
                    f"API error (status={status}): "
                    f"{resp_json.get('ErrorMessage', 'Unknown error')}",
                    status=status,
                    response=resp_json,
                )

            result = resp_json.get("Result", "")
            if result and isinstance(result, str):
                resp_json["Result"] = self._decode_uac_result(
                    result, resp_key, host, path
                )
            return resp_json

        raise EmaldoAuthError("UAC authentication failed after refresh retry")

    def _decode_uac_result(
        self, result: str, resp_key: bytes, host: str, path: str
    ) -> Any:
        """Decode the ``Result`` of a gm=6 reply, or raise.

        The reply is normally a JWE under the per-request key. A live
        two-unit home got replies that are not a compact JWE at all (#88), so
        the two other shapes the backend is known to use are tried as well:
        plain JSON and the gm=1 encoding under the app secret.

        A reply that none of them decodes raises instead of being handed on
        as an error string: callers index the result as a dict, and the
        string took out the schedule, the master lookup and the E2E login
        with ``'str' object has no attribute 'get'``.
        """
        try:
            return json.loads(_jwe.decrypt_response(result, resp_key))
        except Exception as exc:  # noqa: BLE001
            jwe_error = exc

        decoded_as = None
        value: Any = None
        try:
            value = json.loads(result)
            if isinstance(value, (dict, list)):
                decoded_as = "plain JSON"
        except ValueError:
            pass
        if decoded_as is None:
            try:
                value = json.loads(
                    decrypt_response_with_secret(self._app_secret, result)
                )
                if isinstance(value, (dict, list)):
                    decoded_as = "gm=1 encoding"
            except Exception:  # noqa: BLE001
                pass

        # Describe the reply without logging its content.
        if all(c in "0123456789abcdefABCDEF" for c in result):
            charset = "hex"
        elif all(c.isalnum() or c in "+/=-_." for c in result):
            charset = "base64"
        else:
            charset = "other"
        shape = f"{len(result)} chars, {result.count('.')} dots, {charset}"

        logged = self.__dict__.setdefault("_uac_result_shapes_logged", set())
        if path not in logged:
            logged.add(path)
            _LOGGER.warning(
                "Reply from %s%s is not a JWE (%s; %s) — %s",
                host, path, jwe_error, shape,
                f"read as {decoded_as}" if decoded_as else "could not be decoded",
            )
        if decoded_as == "gm=1 encoding":
            # The server answered in the legacy encoding, so it did not read
            # the gm=6 request either: the live replies were empty results or
            # a different shape (#88). Remember it, so this and every later
            # client logs in the legacy way, and make the caller re-login.
            if not self._session.get("uac_unsupported"):
                _LOGGER.warning(
                    "%s answers gm=6 (UAC) requests in the gm=1 encoding; "
                    "switching to the legacy login",
                    host,
                )
                self._session["uac_unsupported"] = True
                self._notify_session_change()
            raise EmaldoAuthError(
                f"{host} does not accept gm=6 requests; legacy login required"
            )
        if decoded_as is not None:
            return value
        raise EmaldoUndecodableReply(
            f"Undecodable reply from {host}{path}: {jwe_error} ({shape})"
        )

    def _e2e_api_request(self, what: str, path: str, json_data: dict) -> dict:
        """`api_request` for the E2E login steps.

        An undecodable reply is reported as an E2E error, which is what the
        realtime and schedule code already handles for a failed E2E login.
        """
        try:
            return self.api_request(path, json_data=json_data)
        except EmaldoUndecodableReply as exc:
            raise EmaldoE2EError(f"{what} failed: {exc}") from exc

    def api_request(
        self,
        path: str,
        json_data: dict | None = None,
        *,
        need_token: bool = True,
    ) -> dict:
        """Make an encrypted API request and return the decrypted result.

        Args:
            path: API endpoint path (e.g. ``/home/list-homes/``).
            json_data: Optional body dict to encrypt.
            need_token: Include the session token (default *True*).

        Returns:
            Full response dict with decrypted ``Result`` field.

        Raises:
            EmaldoAuthError: Session expired or not logged in.
            EmaldoAPIError: API returned a non-success status.
        """
        base, host = self._get_base_url(path)
        url = f"{base}{path}{self._app_id}"

        if (
            need_token
            and self._session.get("auth_mode") == "uac"
            and not self._legacy_only()
        ):
            return self._uac_api_request(url, host, path, json_data)

        form_data: dict[str, str] = {}

        if json_data is not None:
            json_data["gmtime"] = make_gmtime()
            json_str = json.dumps(json_data, separators=(",", ":"))
            form_data["json"] = encrypt_field_with_secret(self._app_secret, json_str)

        if need_token:
            token = self._session.get("token", "")
            if not token:
                raise EmaldoAuthError("Not logged in. Call login() first.")
            token_with_ts = f"{token}_{make_gmtime()}"
            form_data["token"] = encrypt_field_with_secret(
                self._app_secret, token_with_ts
            )

        form_data["gm"] = "1"

        headers = {"X-Online-Host": host}
        try:
            resp = self._http.post(url, data=form_data, headers=headers, timeout=30)
        except requests.exceptions.ConnectionError as exc:
            raise EmaldoConnectionError(
                f"Connection failed: {host}{path} — {_short_error(exc)}"
            ) from exc
        except requests.exceptions.Timeout as exc:
            raise EmaldoConnectionError(
                f"Request timed out: {host}{path}"
            ) from exc
        except requests.exceptions.RetryError as exc:
            raise EmaldoConnectionError(
                f"Request failed after retries: {host}{path} — {_short_error(exc)}"
            ) from exc
        except requests.exceptions.RequestException as exc:
            raise EmaldoConnectionError(
                f"Request failed: {host}{path} — {_short_error(exc)}"
            ) from exc

        if resp.status_code >= 500:
            raise EmaldoConnectionError(
                f"Server error {resp.status_code}: {host}{path}"
            )
        resp.raise_for_status()

        resp_json = resp.json()
        status = resp_json.get("Status", 0)

        if status == -12:
            raise EmaldoAuthError("Session expired. Call login() again.")

        if status != 1:
            error_msg = resp_json.get("ErrorMessage", "Unknown error")
            raise EmaldoAPIError(
                f"API error (status={status}): {error_msg}",
                status=status,
                response=resp_json,
            )

        # Decrypt the Result field
        result_hex = resp_json.get("Result", "")
        if result_hex and isinstance(result_hex, str):
            try:
                decrypted = decrypt_response_with_secret(
                    self._app_secret, result_hex
                )
                resp_json["Result"] = json.loads(decrypted)
            except Exception as exc:
                resp_json["Result"] = f"[Decryption failed: {exc}]"

        return resp_json

    # ------------------------------------------------------------------
    # Version check
    # ------------------------------------------------------------------

    def check_version(self) -> dict:
        """Check if the current app version is up to date.

        Calls ``/domain/getappversionstate/`` to query the server for
        the latest required version.

        Returns:
            A dict with keys:

            - ``version`` (str): The latest version string (e.g. ``"2.8.3"``).
            - ``must`` (int): ``1`` if the update is mandatory, ``0`` if optional.
            - ``url`` (str): Download URL for the update.
            - ``up_to_date`` (bool): Whether the current ``app_version`` meets
              the requirement.
        """
        result = self.api_request(
            "/domain/getappversionstate/",
            json_data={"short": APP_SHORT},
            need_token=False,
        )
        data = result.get("Result", {})
        # The server wraps version info as a JSON string inside "version"
        version_info: dict = {}
        if isinstance(data, dict):
            raw = data.get("version", "{}")
            if isinstance(raw, str):
                version_info = json.loads(raw)
            elif isinstance(raw, dict):
                version_info = raw

        # Compare versions
        server_version = version_info.get("version", "0.0.0")
        up_to_date = self._compare_versions(self._app_version, server_version)

        return {
            "version": server_version,
            "must": version_info.get("must", 0),
            "url": version_info.get("url", ""),
            "up_to_date": up_to_date,
        }

    @staticmethod
    def _compare_versions(current: str, required: str) -> bool:
        """Return True if *current* >= *required* (simple tuple comparison)."""
        def _parse(v: str) -> tuple[int, ...]:
            return tuple(int(x) for x in v.split(".") if x.isdigit())
        return _parse(current) >= _parse(required)

    # ------------------------------------------------------------------
    # Authentication
    # ------------------------------------------------------------------

    def _store_uac_tokens(
        self, data: dict, *, identifier: str | None = None, use_phone: bool = False
    ) -> None:
        """Store a UAC token pair (rotating refresh token) and persist it."""
        try:
            ttl = int(data.get("expires_in") or 3600)
        except (TypeError, ValueError):
            ttl = 3600
        session = dict(self._session)
        session.update(
            {
                "auth_mode": "uac",
                "uac_access_token": data.get("access_token", ""),
                "uac_refresh_token": data.get("refresh_token", ""),
                # Refresh a minute early so a request never starts expired.
                "uac_expires_at": time.time() + max(ttl - 60, 60),
                "login_time": time.time(),
            }
        )
        session.pop("token", None)
        if identifier is not None:
            session["email"] = "" if use_phone else identifier
            session["phone"] = identifier if use_phone else ""
        user = data.get("user")
        if isinstance(user, dict):
            for key in ("user_id", "nickname", "avatar", "uid"):
                if key in user:
                    session[key] = user[key]
        self._session = session
        self._notify_session_change()

    def _uac_refresh(self, *, force: bool = False) -> dict:
        """Return live UAC token data, refreshing (and persisting) if needed."""
        with self._uac_lock:
            refresh_token = self._session.get("uac_refresh_token")
            if not refresh_token:
                raise EmaldoAuthError("No UAC refresh token; log in again.")
            access = self._session.get("uac_access_token")
            expires_at = self._session.get("uac_expires_at") or 0
            remaining = expires_at - time.time()
            if not force and access and remaining > 30:
                return {
                    "access_token": access,
                    "refresh_token": refresh_token,
                    "expires_in": int(remaining) + 60,
                }
            try:
                data = _uac.refresh(self._http, refresh_token)
            except _uac.UacError as err:
                # Refresh token no longer accepted: drop the pair so the next
                # login() falls back to password/UAC login.
                for key in ("uac_refresh_token", "uac_access_token", "uac_expires_at"):
                    self._session.pop(key, None)
                self._notify_session_change()
                raise EmaldoAuthError(f"UAC refresh failed: {err}") from err
            except requests.exceptions.RequestException as exc:
                raise EmaldoConnectionError(
                    f"UAC refresh connection failed: {_short_error(exc)}"
                ) from exc
            self._store_uac_tokens(data)
            return data

    def login(
        self,
        identifier: str,
        password: str,
        *,
        use_phone: bool = False,
        turnstile_response: str | None = None,
    ) -> dict:
        """Log in with email (or phone) and password.

        Order: stored UAC refresh token → UAC ``login-protected`` (app
        3.0.1, preferred; legacy API is being retired, #95) → legacy
        ``/user/login/`` fallback while the vendor still serves it.
        """
        force_legacy = self._legacy_only()

        # 1. Headless UAC renewal from a persisted refresh token.
        if self._session.get("uac_refresh_token") and not force_legacy:
            try:
                return self._uac_refresh()
            except EmaldoAuthError as err:
                _LOGGER.info(
                    "Stored UAC refresh token rejected (%s); trying password login",
                    err,
                )

        # 2. UAC password login (app 3.0.1+). Preferred: the legacy API is
        #    being retired (#95); legacy /user/login/ stays as a fallback
        #    while it still answers. EMALDO_FORCE_LEGACY=1 skips UAC.
        uac_error: Exception | None = None
        try:
            if force_legacy:
                raise _uac.UacError(
                    "UAC login skipped (EMALDO_FORCE_LEGACY)"
                    if self._force_legacy()
                    else "UAC login skipped (server answers gm=6 in gm=1)"
                )
            data = _uac.login_protected(
                self._http,
                identifier,
                password,
                turnstile_response=turnstile_response,
            )
        except _uac.UacError as err:
            uac_error = err
            _LOGGER.info("UAC login failed (%s); trying legacy login", err)
        except requests.exceptions.RequestException as exc:
            uac_error = exc
            _LOGGER.info(
                "UAC login connection failed (%s); trying legacy login",
                _short_error(exc),
            )
        else:
            self._store_uac_tokens(
                data, identifier=identifier, use_phone=use_phone
            )
            _LOGGER.info("UAC login succeeded; using gm=6/JWE resource calls")
            return data

        # 3. Legacy /user/login/ fallback while the vendor still serves it.
        legacy_error: Exception | None = None
        try:
            json_data: dict[str, Any] = {"password": password}
            if use_phone:
                json_data["phone"] = identifier
            else:
                json_data["email"] = identifier

            result = self.api_request(
                "/user/login/", json_data=json_data, need_token=False
            )
            session_data = result.get("Result", {})
            if not isinstance(session_data, dict) or "token" not in session_data:
                raise EmaldoAuthError(f"Login failed: {result}")

            self._session = {
                "token": session_data["token"],
                "user_id": session_data.get("user_id", ""),
                "email": identifier if not use_phone else "",
                "phone": identifier if use_phone else "",
                "login_time": time.time(),
            }
            for key in ("nickname", "avatar", "uid"):
                if key in session_data:
                    self._session[key] = session_data[key]
            _LOGGER.info("Legacy login succeeded")
            return session_data
        except (
            EmaldoAuthError,
            EmaldoAPIError,
            EmaldoConnectionError,
            requests.exceptions.HTTPError,
            ValueError,
        ) as err:
            legacy_error = err

        if self._session.pop("uac_unsupported", None):
            # Legacy is gone here too; let the next attempt try UAC again.
            self._notify_session_change()

        detail = str(uac_error)
        if "captcha" in detail.lower() or "turnstile" in detail.lower():
            detail += " — UAC requires a Cloudflare Turnstile token"
        raise EmaldoAuthError(
            f"Login failed. UAC login: {detail}. Legacy login: {legacy_error}"
        )

    # ------------------------------------------------------------------
    # Homes & devices
    # ------------------------------------------------------------------

    def list_homes(self) -> list[dict]:
        """Return a list of homes associated with the account."""
        result = self.api_request("/home/list-homes/")
        data = result.get("Result", {})
        if isinstance(data, dict):
            return data.get("list_homes", [])
        return []

    def list_devices(self, home_id: str) -> list[dict]:
        """Return battery devices in a home.

        Args:
            home_id: Home identifier.
        """
        json_data = {
            "home_id": home_id,
            "models": [],
            "page_size": 30,
            "addtime": 1,
            "order": "asc",
        }
        result = self.api_request("/bmt/list-bmt/", json_data=json_data)
        data = result.get("Result", {})
        if isinstance(data, dict):
            return data.get("bmts", [])
        return []

    def get_manual_selling_history(
        self,
        home_id: str,
        device_id: str,
        *,
        page_size: int = 20,
        before_unix: int | None = None,
    ) -> dict:
        """List past manual-selling (grid-export) sessions.

        REST endpoint, not MSCT. Response::

            {
              "total": 4, "page": 0, "page_size": N, "total_pages": 1,
              "records": [
                {"power": 0.3, "end_time": 1776504071},   # kWh sold, unix seconds
                ...
              ]
            }

        ``power`` is energy in kWh despite the misleading field name
        (inherited from the APK).

        Args:
            home_id: Home identifier.
            device_id: BMT device id.
            page_size: How many records to fetch (1..100).
            before_unix: Cursor — fetch sessions that ended strictly before
                this unix timestamp. None ⇒ now.
        """
        import time as _time
        end = before_unix if before_unix is not None else int(_time.time())
        result = self.api_request(
            "/bmt/get-manual-selling-history/",
            json_data={
                "home_id": home_id,
                "bmt_id": device_id,
                "end_time": end,
                "page_size": page_size,
            },
        )
        data = result.get("Result", {})
        return data if isinstance(data, dict) else {}

    def search_device(self, home_id: str, device_id: str, model: str) -> dict:
        """Search for a specific device and return detailed info."""
        json_data = {
            "home_id": home_id,
            "ids": [{"id": device_id, "model": model}],
        }
        result = self.api_request("/bmt/search-bmt/", json_data=json_data)
        return result.get("Result", {})

    def find_home(self) -> tuple[str, str]:
        """Auto-discover the first home that contains devices.

        Returns:
            ``(home_id, home_name)``

        Raises:
            EmaldoAPIError: No homes found.
        """
        homes = self.list_homes()
        if not homes:
            raise EmaldoAPIError("No homes found.")
        for h in homes:
            hid = h["home_id"]
            devices = self.list_devices(hid)
            if devices:
                return hid, h.get("home_name", hid)
        # Fall back to first home
        return homes[0]["home_id"], homes[0].get("home_name", homes[0]["home_id"])

    def find_device(self, home_id: str) -> tuple[str, str, str]:
        """Auto-discover the first battery device in a home.

        Returns:
            ``(device_id, model, name)``

        Raises:
            EmaldoAPIError: No devices found.
        """
        devices = self.list_devices(home_id)
        if not devices:
            raise EmaldoAPIError("No battery devices found.")
        d = devices[0]
        return d["id"], d["model"], d.get("name", d["id"])

    # ------------------------------------------------------------------
    # Battery data
    # ------------------------------------------------------------------

    def get_battery(
        self, home_id: str, device_id: str, model: str, *, master: bool = False
    ) -> dict:
        """Get battery overview (SoC, capacity, sensor, dual power).

        Returns a dict with keys: ``sensor``, ``power_level``, ``battery``, ``dual_power``.
        """
        base = {"home_id": home_id, "id": device_id, "model": model}

        r_sensor = self.api_request("/bmt/stats/b-sensor/", json_data=dict(base))
        r_level = self.api_request(
            _stats_path("/bmt/stats/battery/power-level/day/", master),
            json_data={**base, "offset": 0},
        )
        r_bat = self.api_request(
            _stats_path("/bmt/stats/battery-v2/day/", master),
            json_data={**base, "offset": 0},
        )
        try:
            r_dual = self.api_request(
                "/bmt/is-dual-power-open/",
                json_data={"home_id": home_id, "bmt_id": device_id},
            )
            dual_power: dict | None = r_dual.get("Result") or {}
        except Exception:
            dual_power = None  # best-effort; coordinator logs if persistent

        return {
            "sensor": r_sensor.get("Result") or {},
            "power_level": r_level.get("Result") or {},
            "battery": r_bat.get("Result") or {},
            "dual_power": dual_power,
        }

    def get_usage(
        self,
        home_id: str,
        device_id: str,
        model: str,
        offset: int = 0,
        *,
        master: bool = False,
    ) -> dict:
        """Get comprehensive daily usage data.

        Args:
            offset: Day offset. 0 = today, negative = past days
                (-1 = yesterday, -2 = day before, etc.).

        Returns a dict with keys: ``usage``, ``battery``, ``solar``, ``grid``, ``power_level``.
        """
        base = {"home_id": home_id, "id": device_id, "model": model, "offset": offset}

        r_usage = self.api_request(
            _stats_path("/bmt/stats/load/usage-v2/day/", master),
            json_data=dict(base),
        )
        r_bat = self.api_request(
            _stats_path("/bmt/stats/battery-v2/day/", master),
            json_data=dict(base),
        )
        r_solar = self.api_request(
            _stats_path("/bmt/stats/mppt-v2/day/", master),
            json_data=dict(base),
        )
        r_grid = self.api_request(
            _stats_path("/bmt/stats/grid/day/", master),
            json_data={**base, "get_real": True, "query_interval": 5},
        )
        r_level = self.api_request(
            _stats_path("/bmt/stats/battery/power-level/day/", master),
            json_data=dict(base),
        )

        return {
            "usage": r_usage.get("Result") or {},
            "battery": r_bat.get("Result") or {},
            "solar": r_solar.get("Result") or {},
            "grid": r_grid.get("Result") or {},
            "power_level": r_level.get("Result") or {},
        }

    def get_revenue(
        self,
        home_id: str,
        device_id: str,
        model: str,
        offset: int = 0,
        *,
        master: bool = False,
    ) -> dict:
        """Get daily revenue data.

        Args:
            offset: Day offset. 0 = today, negative = past days
                (-1 = yesterday, -2 = day before, etc.).
        """
        json_data = {
            "home_id": home_id,
            "id": device_id,
            "model": model,
            "offset": offset,
        }
        result = self.api_request(
            _stats_path("/bmt/stats/revenue-v2/day/", master), json_data=json_data
        )
        return result.get("Result") or {}

    def get_fcr(self, home_id: str) -> dict:
        """Get FCR predicted revenue summary."""
        result = self.api_request(
            "/home/get-home-fcr-predict-revenue-summary/",
            json_data={"home_id": home_id},
        )
        return result.get("Result") or {}

    def get_fcr_daily(self, home_id: str) -> dict:
        """Get FCR predicted revenue by day."""
        result = self.api_request(
            "/home/get-home-fcr-predict-revenue-daily/",
            json_data={"home_id": home_id},
        )
        return result.get("Result") or {}

    def get_schedule(self, home_id: str, device_id: str, model: str) -> dict:
        """Get the current charge/discharge schedule.

        Returns a dict with keys including ``hope_charge_discharges`` (list of
        96 or 192 slot values), ``market_prices``, ``forecast_solars``,
        ``smart``, ``emergency``, ``start_time``, ``timezone``, ``gap``.
        """
        json_data = {"home_id": home_id, "id": device_id, "model": model}
        result = self.api_request(
            "/bmt/stats/get-charging-discharging-plans-v2-minute/",
            json_data=json_data,
        )
        return result.get("Result") or {}

    def get_power(
        self, home_id: str, device_id: str, model: str, *, master: bool = False
    ) -> dict:
        """Get current realtime power readings.

        Returns a dict with keys: ``usage``, ``battery``, ``grid``, ``dual_power``.
        """
        base = {"home_id": home_id, "id": device_id, "model": model, "offset": 0}

        r_usage = self.api_request(
            _stats_path("/bmt/stats/load/usage-v2/day/", master),
            json_data=dict(base),
        )
        r_bat = self.api_request(
            _stats_path("/bmt/stats/battery-v2/day/", master),
            json_data=dict(base),
        )
        r_grid = self.api_request(
            _stats_path("/bmt/stats/grid/day/", master),
            json_data={**base, "get_real": True, "query_interval": 5},
        )
        try:
            r_dual = self.api_request(
                "/bmt/is-dual-power-open/",
                json_data={"home_id": home_id, "bmt_id": device_id},
            )
            dual_power: dict | None = r_dual.get("Result") or {}
        except Exception:
            dual_power = None  # best-effort; coordinator logs if persistent

        return {
            "usage": r_usage.get("Result") or {},
            "battery": r_bat.get("Result") or {},
            "grid": r_grid.get("Result") or {},
            "dual_power": dual_power,
        }

    def get_master_bmt(self, home_id: str) -> dict | None:
        """Return the master BMT of a home, or *None* when unavailable.

        Identifies which unit is the master of a multi-unit ("parallel")
        installation. Cached per home for :data:`MASTER_BMT_CACHE_TTL` seconds,
        because the client instance is shared by every device of a home and
        each device polls independently.

        Args:
            home_id: Home whose master unit to look up.

        Returns:
            Dict with keys ``id``, ``model``, ``name``, ``group_id``,
            ``bmt_models`` (list of str) and ``unit_count`` (int, the length
            of ``bmt_models``), or *None* when the endpoint is unreachable or
            returns no master.
        """
        now = time.monotonic()
        cached = self._master_bmt_cache.get(home_id)
        if cached is not None and now < cached[0]:
            _, cached_payload, status = cached
            self._master_bmt_status[home_id] = status
            self._master_bmt_error[home_id] = None
            return dict(cached_payload) if cached_payload is not None else None

        try:
            resp = self.api_request(
                "/bmt/get-master-bmt/",
                json_data={"home_id": home_id},
            )
            result = resp.get("Result") or {}
            master = result.get("master") or {}
            if not master.get("id"):
                # Backend answered, but this home has no master unit.
                self._master_bmt_status[home_id] = "no_master"
                self._master_bmt_error[home_id] = None
                self._master_bmt_cache[home_id] = (
                    now + MASTER_BMT_CACHE_TTL,
                    None,
                    "no_master",
                )
                _LOGGER.debug(
                    "No master BMT for home %s: backend reported no master",
                    home_id,
                )
                return None
            bmt_models = list(result.get("bmt_models") or [])
            payload = {
                "id": master.get("id"),
                "model": master.get("model"),
                "name": master.get("name"),
                "group_id": master.get("group_id"),
                "bmt_models": bmt_models,
                "unit_count": len(bmt_models),
            }
        except Exception as err:  # noqa: BLE001 - best-effort lookup
            if _is_no_master_error(err):
                # Backend answered "this home has no master unit" with a
                # domain error. That is a valid answer, not a failure.
                self._master_bmt_status[home_id] = "no_master"
                self._master_bmt_error[home_id] = None
                self._master_bmt_cache[home_id] = (
                    now + MASTER_BMT_CACHE_TTL,
                    None,
                    "no_master",
                )
                _LOGGER.debug(
                    "No master BMT for home %s: backend reported no master (%s)",
                    home_id,
                    err,
                )
                return None
            self._master_bmt_status[home_id] = "failed"
            self._master_bmt_error[home_id] = str(err)
            _LOGGER.warning(
                "Master BMT lookup failed for home %s: %s", home_id, err
            )
            return None

        self._master_bmt_status[home_id] = "ok"
        self._master_bmt_error[home_id] = None
        self._master_bmt_cache[home_id] = (now + MASTER_BMT_CACHE_TTL, payload, "ok")
        return dict(payload)

    def master_bmt_status(self, home_id: str) -> str:
        """Return the outcome of the last master-BMT lookup for a home.

        One of ``"pending"`` (not looked up yet), ``"ok"`` (the backend
        reported a master unit), ``"no_master"`` (the backend answered that
        this home has no master unit) or ``"failed"`` (the lookup could not
        be completed).
        """
        return self._master_bmt_status.get(home_id, "pending")

    def master_bmt_error(self, home_id: str) -> str | None:
        """Return the failure text of the last master-BMT lookup, or None.

        Only populated when :meth:`master_bmt_status` reports ``"failed"``.
        """
        return self._master_bmt_error.get(home_id)

    def get_is_home_dual_power_open(
        self, home_id: str, device_id: str
    ) -> bool | None:
        """Return the home-level dual-power state, or *None* when unavailable.

        Asks whether the home's combined household+solar ("dual power")
        measurement channel is open. This is the multi-unit counterpart of
        the per-device ``/bmt/is-dual-power-open/`` probe and uses the ``id``
        request field (not ``bmt_id``).

        Cached per home for :data:`HOME_DUAL_POWER_CACHE_TTL` seconds.

        Args:
            home_id: Home to probe.
            device_id: Device the probe is made on behalf of.

        Returns:
            *True* / *False* from the endpoint's ``is_open`` flag, or *None*
            when the endpoint is unreachable or does not report a value.
        """
        now = time.monotonic()
        cached = self._home_dual_power_cache.get(home_id)
        if cached is not None and now < cached[0]:
            return cached[1]

        try:
            resp = self.api_request(
                "/bmt/is-home-dual-power-open/",
                json_data={"home_id": home_id, "id": device_id},
            )
            result = resp.get("Result") or {}
            value = result.get("is_open")
        except Exception as err:  # noqa: BLE001 - best-effort probe
            _LOGGER.debug("Home dual-power probe failed for home %s: %s", home_id, err)
            return None

        if not isinstance(value, bool):
            return None

        self._home_dual_power_cache[home_id] = (
            now + HOME_DUAL_POWER_CACHE_TTL,
            value,
        )
        return value

    def get_solar(
        self, home_id: str, device_id: str, model: str, offset: int = 0
    ) -> dict:
        """Get solar/MPPT generation data (5-min intervals, 288 points/day).

        Args:
            offset: Day offset. 0 = today, negative = past days
                (-1 = yesterday, -2 = day before, etc.).
                At least 30 days of history available.
        """
        json_data = {
            "home_id": home_id,
            "id": device_id,
            "model": model,
            "offset": offset,
        }
        result = self.api_request("/bmt/stats/mppt-v2/day/", json_data=json_data)
        return result.get("Result") or {}

    def get_grid(
        self, home_id: str, device_id: str, model: str, offset: int = 0
    ) -> dict:
        """Get grid import/export data (5-min intervals).

        Args:
            offset: Day offset. 0 = today, negative = past days
                (-1 = yesterday, -2 = day before, etc.).
        """
        json_data = {
            "home_id": home_id,
            "id": device_id,
            "model": model,
            "offset": offset,
            "get_real": True,
            "query_interval": 5,
        }
        result = self.api_request("/bmt/stats/grid/day/", json_data=json_data)
        return result.get("Result") or {}

    def get_region(self, home_id: str, device_id: str, model: str) -> dict:
        """Get device region/country info."""
        json_data = {"home_id": home_id, "id": device_id, "model": model}
        result = self.api_request("/bmt/get-region/", json_data=json_data)
        return result.get("Result") or {}

    def get_contract(self, home_id: str) -> dict:
        """Get balance contract info."""
        result = self.api_request(
            "/bmt/get-family-balance-contract-info/",
            json_data={"home_id": home_id},
        )
        return result.get("Result") or {}

    def get_features(self, home_id: str, device_id: str, model: str) -> dict:
        """Get device feature flags."""
        json_data = {"home_id": home_id, "id": device_id, "model": model}
        result = self.api_request("/bmt/get-feature/", json_data=json_data)
        return result.get("Result") or {}

    def get_price_thresholds(self, home_id: str, device_id: str, model: str) -> dict:
        """Get default price percent thresholds."""
        json_data = {"home_id": home_id, "id": device_id, "model": model}
        result = self.api_request("/bmt/get-default-price-percent/", json_data=json_data)
        return result.get("Result") or {}

    def get_strategy(self, home_id: str, device_id: str, model: str) -> dict:
        """Get composite AI strategy info (FCR + schedule + revenue + thresholds).

        Returns a dict with keys: ``fcr_summary``, ``fcr_daily``, ``schedule``,
        ``price_thresholds``, ``revenue``.
        """
        return {
            "fcr_summary": self.get_fcr(home_id),
            "fcr_daily": self.get_fcr_daily(home_id),
            "schedule": self.get_schedule(home_id, device_id, model),
            "price_thresholds": self.get_price_thresholds(home_id, device_id, model),
            "revenue": self.get_revenue(home_id, device_id, model),
        }

    # ------------------------------------------------------------------
    # E2E override protocol
    # ------------------------------------------------------------------

    def _get_home_e2e(self, home_id: str, *, force_refresh: bool = False) -> dict:
        """Return the account-level ``/home/e2e-login/`` result, cached per home.

        This endpoint is per-account (``home_id``) and rotates the shared home
        ``end_secret`` server-side on every call. Because that secret is baked
        into the ``home_alive`` keepalive/handshake packets of *every* device
        session on the account, re-running it inside each per-device
        ``e2e_login`` expires the other device's live session (mutual 21204
        storm — #47). Caching it per account keeps a single home generation
        valid for all of the account's device sessions; only the device-level
        login (which rotates the per-device ``chat_secret``) stays per-call.
        """
        now = time.monotonic()

        # Fast path: check cache brief under global e2e_lock.
        with self._e2e_lock:
            cached = self._home_e2e_cache.get(home_id)
            if (
                not force_refresh
                and cached is not None
                and now - cached[1] <= self._home_e2e_ttl
            ):
                return dict(cached[0])

        # Slow path: acquire per-home lock to serialize concurrent
        # /home/e2e-login/ calls for the same home_id across
        # threads/coordinator instances (#47).
        home_lock = self._home_e2e_locks.setdefault(home_id, threading.Lock())
        with home_lock:
            # Double-check cache: another thread may have refreshed while we
            # were waiting on the per-home lock.  If the cache was updated
            # within the home TTL (and this is NOT an escalation force) we
            # reuse it — this prevents back-to-back /home/e2e-login/ rotations
            # when two devices on the same account both escalate (#47).
            #
            # CRITICAL: when *force_refresh* is set we MUST fall through to the
            # API call below. The only caller that passes force_refresh=True
            # here is e2e_login(force_home_refresh=_do_home_refresh), i.e. a
            # genuine escalation (>=3 generations within 60s, see
            # _get_e2e_credentials). If we short-circuited on the 5s grace we
            # would replay the STALE home secret and the home-level rotation
            # would never fire — leaving the stream wedged in a 21204 loop
            # (#47, observed: 1128 "Stream saw 21204" over ~2h, force_home_refresh
            # never emitted). Routine (non-escalation) forces keep force_refresh
            # False here, so RC5's 5s dedupe still protects dual-unit ping-pong.
            with self._e2e_lock:
                cached = self._home_e2e_cache.get(home_id)
                if cached is not None:
                    age = time.monotonic() - cached[1]
                    if (
                        not force_refresh
                        and age <= self._home_e2e_ttl
                    ):
                        _LOGGER.info(
                            "home e2e cache reused: age=%.0fs ttl=%.0fs "
                            "force_refresh=%s home_id=%s",
                            age,
                            self._home_e2e_ttl,
                            force_refresh,
                            home_id,
                        )
                        return dict(cached[0])

            home_result = self._e2e_api_request(
                "Home e2e-login", "/home/e2e-login/", {"home_id": home_id}
            )
            home_data = home_result.get("Result", {})
            if not isinstance(home_data, dict) or "end_id" not in home_data \
               or not home_data.get("end_secret") or not home_data.get("chat_secret"):
                raise EmaldoE2EError(f"Home e2e-login failed: {home_result}")

            with self._e2e_lock:
                self._home_e2e_cache[home_id] = (dict(home_data), time.monotonic())

            # Collect callbacks while still holding per-home lock so a
            # concurrent re-register cannot mutate the list mid-iteration.
            callbacks = list(self._home_secret_callbacks.get(home_id, []))

        # Fire callbacks outside the `with home_lock:` block (but still
        # inside the slow-path block — same indentation level) to avoid
        # deadlock (callbacks may acquire e2e locks themselves).
        for cb in callbacks:
            try:
                cb(dict(home_data))
            except Exception:
                _LOGGER.exception(
                    "Home secret callback failed for home_id=%s", home_id
                )

        return dict(home_data)

    def invalidate_home_e2e(self, home_id: str) -> None:
        """Drop the cached account-level home login (forces a fresh fetch)."""
        with self._e2e_lock:
            self._home_e2e_cache.pop(home_id, None)

    def register_home_secret_callback(
        self, home_id: str, callback: Callable[[dict], None]
    ) -> Callable[[], None]:
        """Register a callback invoked when the home secret is rotated.

        The callback receives the fresh ``/home/e2e-login/`` result dict.
        Returns an unregister callable.
        """
        self._home_secret_callbacks.setdefault(home_id, []).append(callback)
        _LOGGER.debug(
            "Home secret callback registered for home_id=%s (%d total)",
            home_id, len(self._home_secret_callbacks[home_id]),
        )

        def _unregister():
            try:
                self._home_secret_callbacks[home_id].remove(callback)
                if not self._home_secret_callbacks[home_id]:
                    del self._home_secret_callbacks[home_id]
            except (KeyError, ValueError):
                pass

        return _unregister

    def e2e_login(
        self,
        home_id: str,
        device_id: str,
        model: str,
        *,
        force_home_refresh: bool = False,
    ) -> dict:
        """Perform E2E login to obtain UDP session credentials.

        Calls three API endpoints (home e2e-login, device e2e-user-login,
        search-bmt) and returns a credentials dict for E2E operations.

        The account-level home e2e-login is cached per ``home_id`` (see
        :meth:`_get_home_e2e`) so a per-device login does not rotate the shared
        home secret out from under another device's live session. Pass
        ``force_home_refresh=True`` only for a deliberate account-level refresh.

        Raises:
            EmaldoAuthError: Auth issue during E2E login.
            EmaldoE2EError: Missing fields in API response.
        """
        # Step 1: Home E2E login (cached per account).
        home_data = self._get_home_e2e(home_id, force_refresh=force_home_refresh)

        # Step 2: Device E2E login
        dev_result = self._e2e_api_request(
            "Device e2e-user-login",
            "/bmt/e2e-user-login/",
            {
                "home_id": home_id,
                "models": [model],
                "page_size": 0,
                "ids": [{"id": device_id, "model": model}],
                "addtime": 0,
            },
        )
        dev_data = dev_result.get("Result", {})
        if not isinstance(dev_data, dict) or "e2es" not in dev_data:
            raise EmaldoE2EError(f"Device e2e-user-login failed: {dev_result}")
        device_e2e = dev_data["e2es"][0]

        # Step 3: Get battery end_id
        search_result = self._e2e_api_request(
            "search-bmt",
            "/bmt/search-bmt/",
            {
                "home_id": home_id,
                "ids": [{"id": device_id, "model": model}],
            },
        )
        search_data = search_result.get("Result", {})
        bmts = search_data.get("bmts", []) if isinstance(search_data, dict) else []
        if not bmts or "end_id" not in bmts[0]:
            raise EmaldoE2EError(f"search-bmt missing end_id: {search_result}")
        battery = bmts[0]

        return {
            "sender_end_id": device_e2e["end_id"],
            "sender_group_id": device_e2e["group_id"],
            "chat_secret": device_e2e["chat_secret"],
            "sender_end_secret": device_e2e.get("end_secret", ""),
            "recipient_end_id": battery["end_id"],
            "recipient_group_id": battery["group_id"],
            "home_end_id": home_data["end_id"],
            "home_group_id": home_data["group_id"],
            "home_end_secret": home_data.get("end_secret", ""),
            "home_chat_secret": home_data.get("chat_secret", ""),
            "host": device_e2e.get("host", f"{DEFAULT_E2E_HOST}:{DEFAULT_E2E_PORT}"),
            # Included so e2e commands that require user authorisation (e.g.
            # set_virtualpowerplant / 0x05) can embed the account user-id in
            # their payload.
            "user_id": self._session.get("user_id", "") if self._session else "",
        }

    # ------------------------------------------------------------------
    # E2E concurrency + credential cache helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _e2e_key(home_id: str, device_id: str, model: str) -> tuple[str, str, str]:
        return home_id, device_id, model

    def e2e_device_lock(
        self, home_id: str, device_id: str, model: str
    ) -> "threading.RLock":
        """Return a re-entrant lock guarding all E2E operations for one device.

        Hold this around a read-modify-write override transaction so the read
        and the subsequent write cannot interleave with another writer.
        """
        key = self._e2e_key(home_id, device_id, model)
        with self._e2e_lock:
            lock = self._e2e_device_locks.get(key)
            if lock is None:
                lock = threading.RLock()
                self._e2e_device_locks[key] = lock
            return lock

    def invalidate_e2e_session(
        self, home_id: str, device_id: str, model: str
    ) -> None:
        """Drop cached E2E credentials for one device (forces re-login)."""
        key = self._e2e_key(home_id, device_id, model)
        with self._e2e_lock:
            self._e2e_creds_cache.pop(key, None)

    def get_e2e_credentials(
        self,
        home_id: str,
        device_id: str,
        model: str,
        *,
        force_refresh: bool = False,
        allow_home_refresh: bool = True,
    ) -> dict:
        """Public accessor for the shared, cached E2E credentials.

        All E2E consumers (the realtime stream session and the periodic REST/EV
        reads) MUST use this rather than calling :meth:`e2e_login` directly:
        ``e2e_login`` rotates the device ``chat_secret`` server-side, which
        expires any other live UDP session and triggers a 21204 storm. Sharing
        one cached credential generation keeps a single ``chat_secret`` valid
        for all consumers (refreshed only on the TTL or an explicit
        ``force_refresh`` after a confirmed session expiry).

        If *allow_home_refresh* is ``False`` (secondary device), the escalation
        to ``force_home_refresh=True`` is suppressed — the secondary must never
        rotate the shared home secret independently (#47 Phase 4).
        """
        return self._get_e2e_credentials(
            home_id, device_id, model,
            force_refresh=force_refresh, allow_home_refresh=allow_home_refresh,
        )

    def _storm_holder(self, home_id: str) -> Any | None:
        """Resolve the per-home storm-state holder (None when standalone).

        The provider is a plain callable injected by the HA coordinator;
        client.py must never crash when it is absent or fails.
        """
        if self._storm_state_provider is None:
            return None
        try:
            return self._storm_state_provider(home_id)
        except Exception:  # noqa: BLE001 — guard must never break auth
            return None

    def _may_rotate_device(self, home_id: str, now: float) -> bool:
        """21204 storm guard: hold forced rotation during the cooldown window.

        Both latches must agree — the per-process rotation map and the shared
        per-home holder (injected). A holder that was never seeded (no storm
        state yet) does not block.
        """
        holder = self._storm_holder(home_id)
        if (
            holder is not None
            and not holder.may_rotate(MIN_DEVICE_ROTATION_INTERVAL, now)
        ):
            _LOGGER.debug(
                "Forced E2E rotation held by storm-state holder for %s "
                "(%.0f s interval)",
                home_id,
                MIN_DEVICE_ROTATION_INTERVAL,
            )
            return False
        last = self._device_rotation_last_attempt.get(home_id, 0.0)
        if now - last < MIN_DEVICE_ROTATION_INTERVAL:
            _LOGGER.debug(
                "Forced E2E rotation held for %s (%.0f s since last attempt)",
                home_id,
                now - last,
            )
            return False
        return True

    def _note_device_rotation(self, home_id: str, now: float) -> None:
        """Latch a device-level rotation in the client and the holder."""
        self._device_rotation_last_attempt[home_id] = now
        holder = self._storm_holder(home_id)
        if holder is not None:
            holder.note_rotation(now)
            holder.note_forced_refresh(now)

    def _forced_refresh_count(self, home_id: str, now: float, entry) -> int:
        """Forced refreshes in the 60 s storm window (holder-backed).

        Falls back to the cached entry's generation when no holder is
        injected (standalone/CLI use, legacy behavior preserved).
        """
        holder = self._storm_holder(home_id)
        if holder is not None:
            return holder.forced_refresh_count(now)
        return entry.generation if entry is not None else 0

    def _get_e2e_credentials(
        self,
        home_id: str,
        device_id: str,
        model: str,
        *,
        force_refresh: bool = False,
        allow_home_refresh: bool = True,
    ) -> dict:
        """Return cached E2E credentials, refreshing them when needed."""
        now = time.monotonic()

        with self._e2e_lock:
            key = self._e2e_key(home_id, device_id, model)
            entry = self._e2e_creds_cache.get(key)
            expired = (
                entry is None
                or now - entry.created_at > self._e2e_credential_ttl
            )

            if force_refresh or expired:
                # A forced refresh fires after a confirmed session expiry or
                # decrypt failure for THIS device. The home-level secret is
                # shared across ALL device sessions on the account; propagating
                # force_home_refresh=True here would rotate it out from under
                # the OTHER device's live session, triggering a reciprocal 21204
                # on the next keepalive. That creates a mutual ping-pong that
                # neither device can escape (#47 follow-up).
                # Let the home TTL (30 min) handle natural rotation; a device-
                # only credential refresh is sufficient to recover from a
                # transient 21204.
                #
                # Escalation (#47 dual-unit): if force_refresh keeps being
                # called (N+ generations in <60s), the home secret was likely
                # rotated by another device's e2e_login.  Device-only refreshes
                # will keep returning a chat_secret the relay rejects (21204).
                # After N consecutive urgent refreshes, escalate to home-level
                # so this device can re-join the home.
                #
                # allow_home_refresh=False (secondary device, #47 Phase 4):
                # the secondary must never rotate the shared home secret
                # independently — it always uses the primary's published value.

                # 21204 storm guard (Phase 2.2): hold forced rotations while a
                # fresh device rotation is still cooling down (90 s). A logout
                # storm re-enters this branch repeatedly; each held rotation
                # would re-key the device session without fixing the wedge.
                # TTL-driven refreshes (expired) are never held.
                if (
                    force_refresh
                    and not expired
                    and entry is not None
                    and not self._may_rotate_device(home_id, now)
                ):
                    # Defensive tripwire only — the storm self-heals and the
                    # hold re-fires on every re-entrant forced refresh, so it
                    # is noise in HA's error-log panel. Keep it at DEBUG so a
                    # genuine storm is still visible with debug logging on.
                    _LOGGER.debug(
                        "Forced E2E refresh held for %s (%.0f s rotation "
                        "interval) — reusing cached credentials",
                        home_id,
                        MIN_DEVICE_ROTATION_INTERVAL,
                    )
                    entry.last_used_at = now
                    return dict(entry.creds)

                _home_quiet_until = self._home_refresh_last_attempt.get(
                    home_id, 0.0
                ) + self._home_e2e_ttl
                _home_refresh_quiet = now < _home_quiet_until
                _do_home_refresh = (
                    force_refresh
                    and entry is not None
                    and self._forced_refresh_count(home_id, now, entry) >= 3
                    and (now - entry.created_at) < 60
                    and allow_home_refresh
                    and not _home_refresh_quiet
                )
                if _home_refresh_quiet and (
                    now - self._home_refresh_suppress_logged.get(home_id, 0.0)
                    > self._home_e2e_ttl
                ):
                    _LOGGER.warning(
                        "Home secret rotation held %d s after last rotation "
                        "(21204 storm guard) — device-level retry only",
                        int(_home_quiet_until - now),
                    )
                    self._home_refresh_suppress_logged[home_id] = now
                # 2.2/3.2: latch the rotation in both the client and the
                # shared storm-state holder BEFORE attempting e2e_login.
                # The latch fires on every forced refresh that passes the
                # 2.2 cooldown gate; TTL-driven refreshes are excluded.
                if force_refresh:
                    self._note_device_rotation(home_id, now)
                creds = self.e2e_login(
                    home_id, device_id, model,
                    force_home_refresh=_do_home_refresh,
                )
                # After a successful home-level escalation, reset generation
                # so the 60s escalation window does not re-trigger immediately
                # on the next forced refresh (permanent 21204 storm).
                if _do_home_refresh:
                    generation = 1
                    # 21204 storm guard: latch the rotation time so the next
                    # escalation cannot fire within the home-TTL window.
                    self._home_refresh_last_attempt[home_id] = now
                else:
                    generation = entry.generation + 1 if entry else 1
                entry = E2ECredentialCacheEntry(
                    creds=creds,
                    created_at=now,
                    last_used_at=now,
                    generation=generation,
                )
                self._e2e_creds_cache[key] = entry
            else:
                entry.last_used_at = now

            return dict(entry.creds)

    def _run_e2e_with_refresh_retry(
        self,
        home_id: str,
        device_id: str,
        model: str,
        operation: Callable[[dict], Any],
    ) -> Any:
        """Run an E2E operation under the device lock with one refresh-retry.

        On a session/protocol/decrypt failure the cached credentials are
        invalidated and the operation is retried once with fresh credentials.
        Reads and idempotent writes are safe to retry this way.
        """
        lock = self.e2e_device_lock(home_id, device_id, model)
        with lock:
            creds = self._get_e2e_credentials(home_id, device_id, model)
            try:
                return operation(creds)
            except (
                EmaldoE2ESessionExpired,
                EmaldoE2EDecryptError,
                EmaldoE2EProtocolError,
            ):
                self.invalidate_e2e_session(home_id, device_id, model)
                refreshed = self._get_e2e_credentials(
                    home_id, device_id, model, force_refresh=True
                )
                return operation(refreshed)

    def get_overrides(
        self,
        home_id: str,
        device_id: str,
        model: str,
        *,
        log: Callable[..., None] | None = None,
    ) -> dict | None:
        """Read current E2E override state.

        Returns a dict with ``slots`` (96 ints), ``high_marker``,
        and ``low_marker``; or *None* if reading fails.
        """
        return self._run_e2e_with_refresh_retry(
            home_id, device_id, model,
            lambda creds: _e2e.read_overrides(creds, log=log),
        )

    def get_battery_info(
        self,
        home_id: str,
        device_id: str,
        model: str,
        *,
        log: Callable[..., None] | None = None,
    ) -> list[dict]:
        """Read battery cell info via E2E (type 0x06).

        Returns a list of dicts, one per battery cell.
        """
        creds = self.e2e_login(home_id, device_id, model)
        return _e2e.read_battery_info(creds, log=log)

    def get_power_flow(
        self,
        home_id: str,
        device_id: str,
        model: str,
        *,
        log: Callable[..., None] | None = None,
    ) -> dict | None:
        """Read realtime power flow via E2E (type 0x30)."""
        creds = self.e2e_login(home_id, device_id, model)
        return _e2e.read_power_flow(creds, log=log)

    def get_regulate_frequency_state(
        self,
        home_id: str,
        device_id: str,
        model: str,
        *,
        log: Callable[..., None] | None = None,
    ) -> dict | None:
        """Read FCR/mFRR grid frequency regulation state via E2E (type 0x45)."""
        creds = self.e2e_login(home_id, device_id, model)
        return _e2e.read_regulate_frequency_state(creds, log=log)

    def set_override(
        self,
        home_id: str,
        device_id: str,
        model: str,
        slot_values: bytes,
        *,
        high_marker: int = DEFAULT_MARKER_HIGH,
        low_marker: int = DEFAULT_MARKER_LOW,
        battery_range_override: bool = False,
        log: Callable[..., None] | None = None,
    ) -> bool:
        """Send override values to the device.

        The device override function is day-scoped: only 96 slots (today)
        are meaningful.  Tomorrow's schedule must be pushed fresh after
        midnight.

        Args:
            home_id: Home identifier.
            device_id: Device identifier.
            model: Device model string.
            slot_values: 96 bytes of override values.
            high_marker: High battery marker percentage.
            low_marker: Low battery marker percentage.
            battery_range_override: When ``True`` activates the app's
                "Battery Range = override" mode (byte 2 of payload = 0x01).
                ``False`` writes byte 2 = 0x00, which disables Battery Range
                Override and reverts to AI-chosen range.
            log: Optional log callback ``log(message: str)``.

        Returns:
            *True* if the server acknowledged the override.
        """
        if len(slot_values) not in (96, 192):
            raise ValueError(f"Expected 96 or 192 slot bytes, got {len(slot_values)}")
        return self._run_e2e_with_refresh_retry(
            home_id, device_id, model,
            lambda creds: _e2e.send_override(
                creds, slot_values,
                high_marker=high_marker, low_marker=low_marker,
                battery_range_override=battery_range_override, log=log,
            ),
        )

    def reset_overrides(
        self,
        home_id: str,
        device_id: str,
        model: str,
        *,
        high_marker: int = DEFAULT_MARKER_HIGH,
        low_marker: int = DEFAULT_MARKER_LOW,
        battery_range_override: bool = False,
        log: Callable[..., None] | None = None,
    ) -> bool:
        """Clear all overrides (all slots → follow base schedule)."""
        slot_values = bytes([SLOT_NO_OVERRIDE] * 96)
        return self.set_override(
            home_id, device_id, model, slot_values,
            high_marker=high_marker, low_marker=low_marker,
            battery_range_override=battery_range_override, log=log,
        )

    def set_battery_range(
        self,
        home_id: str,
        device_id: str,
        model: str,
        *,
        smart_pct: int,
        emergency_pct: int,
        enable: bool = True,
        slot_values: bytes | None = None,
        log: Callable[..., None] | None = None,
    ) -> bool:
        """Write the AI Battery Range — opcode 0x1AA0 with `enable` byte.

        Mirrors the app's "Save Battery Range" button. Updates only the
        smart/emergency markers and the ``battery_range_override`` flag,
        **without clearing existing manual per-slot overrides** (issue #55):
        the official app coexists a "customized" battery range with manual
        slot plans, so setting the range must not wipe slot overrides and
        editing slots must not wipe the range. ``enable=True`` activates
        "Battery Range = override" — AI must operate inside
        [emergency_pct, smart_pct]. ``enable=False`` reverts to AI-chosen
        range while keeping the manual slot overrides.

        If *slot_values* is provided (96 or 192 bytes), the existing
        ``get_overrides()`` call is skipped entirely — the caller supplies
        pre-fetched slot data (typically from the coordinator cache) so a
        transient E2E read failure cannot accidentally wipe slots.
        """
        if not (0 <= smart_pct <= 100 and 0 <= emergency_pct <= 100):
            raise ValueError("smart_pct and emergency_pct must be 0..100")
        if smart_pct < emergency_pct:
            raise ValueError("smart_pct must be >= emergency_pct")
        if slot_values is not None and len(slot_values) in (96, 192):
            slots = slot_values
        else:
            current = self.get_overrides(home_id, device_id, model, log=log)
            if current and "slots" in current and isinstance(current["slots"], (list, bytes)):
                slots = bytes(current["slots"])
            else:
                slots = bytes([SLOT_NO_OVERRIDE] * 96)
            if len(slots) not in (96, 192):
                slots = bytes([SLOT_NO_OVERRIDE] * 96)
        return self.set_override(
            home_id, device_id, model, slots,
            high_marker=smart_pct, low_marker=emergency_pct,
            battery_range_override=enable, log=log,
        )

    # ── Sell (discharge-to-grid) ──────────────────────────────────────

    def send_sell(
        self,
        home_id: str,
        device_id: str,
        model: str,
        duration_seconds: int,
        *,
        label: str = "Sell",
        log: Callable[..., None] | None = None,
    ) -> bool:
        """Send a sell (discharge-to-grid) command.

        Uses the shared cached E2E credentials so the per-device ``chat_secret``
        is not rotated out from under the active stream session (#47 follow-up).

        Args:
            duration_seconds: How long the sell window lasts.
            label: Verbose log label for the E2E command.
            log: Optional log callback.

        Returns:
            *True* if acknowledged.
        """
        creds = self.get_e2e_credentials(home_id, device_id, model)
        return _e2e.send_sell(creds, duration_seconds, label=label, log=log)

    def cancel_sell(
        self,
        home_id: str,
        device_id: str,
        model: str,
        *,
        label: str = "Cancel sell",
        log: Callable[..., None] | None = None,
    ) -> bool:
        """Cancel an active sell command.

        Uses the shared cached E2E credentials so the per-device ``chat_secret``
        is not rotated out from under the active stream session (#47 follow-up).
        """
        creds = self.get_e2e_credentials(home_id, device_id, model)
        return _e2e.cancel_sell(creds, label=label, log=log)

    # Emergency charge uses the same E2E type 0x01 command as sell.
    # The battery decides whether to charge or discharge based on its
    # current state; the protocol payload is identical.

    def emergency_charge_on(
        self,
        home_id: str,
        device_id: str,
        model: str,
        duration_seconds: int,
        *,
        log: Callable[..., None] | None = None,
    ) -> bool:
        """Enable emergency charge for *duration_seconds*."""
        return self.send_sell(
            home_id, device_id, model, duration_seconds,
            label="Emergency charge", log=log,
        )

    def emergency_charge_window(
        self,
        home_id: str,
        device_id: str,
        model: str,
        start_unix: int,
        end_unix: int,
        *,
        log: Callable[..., None] | None = None,
    ) -> bool:
        """Start emergency charge for a specific time window.

        Uses the shared cached E2E credentials so the per-device ``chat_secret``
        is not rotated out from under the active stream session (#47 follow-up).

        Args:
            start_unix: Window start as a Unix timestamp.
            end_unix:   Window end as a Unix timestamp.
        """
        creds = self.get_e2e_credentials(home_id, device_id, model)
        return _e2e.set_emergency_charge(
            creds, on=True,
            start_unix=start_unix, end_unix=end_unix,
            log=log,
        )

    def emergency_charge_off(
        self,
        home_id: str,
        device_id: str,
        model: str,
        *,
        log: Callable[..., None] | None = None,
    ) -> bool:
        """Disable emergency charge.

        Uses the shared cached E2E credentials and sends the cancel payload
        (9 zero bytes) via ``set_emergency_charge(on=False)``, matching the
        on-path used by :meth:`emergency_charge_window` (#47).
        """
        creds = self.get_e2e_credentials(home_id, device_id, model)
        return _e2e.set_emergency_charge(creds, on=False, log=log)

    # ── Peak shaving ─────────────────────────────────────────────────

    def get_peak_shaving(
        self,
        home_id: str,
        device_id: str,
        model: str,
        *,
        log: Callable[..., None] | None = None,
    ) -> dict:
        """Read peak shaving config and schedule via E2E.

        Returns a dict with ``config`` and ``schedule`` sub-dicts.
        """
        creds = self.e2e_login(home_id, device_id, model)
        return _e2e.read_peak_shaving(creds, log=log)

    def toggle_peak_shaving(
        self,
        home_id: str,
        device_id: str,
        model: str,
        enabled: bool,
        *,
        log: Callable[..., None] | None = None,
    ) -> bool:
        """Toggle peak shaving on or off."""
        creds = self.e2e_login(home_id, device_id, model)
        return _e2e.toggle_peak_shaving(creds, enabled, log=log)

    def set_peak_shaving_points(
        self,
        home_id: str,
        device_id: str,
        model: str,
        peak_reserve_pct: int,
        ups_reserve_pct: int,
        *,
        log: Callable[..., None] | None = None,
    ) -> bool:
        """Set peak shaving reserve percentages."""
        creds = self.e2e_login(home_id, device_id, model)
        return _e2e.set_peak_shaving_points(
            creds, peak_reserve_pct, ups_reserve_pct, log=log,
        )

    def set_peak_shaving_schedule(
        self,
        home_id: str,
        device_id: str,
        model: str,
        schedule_id: int,
        start_seconds: int,
        end_seconds: int,
        repeat_days: int,
        min_peak_power_w: int,
        *,
        all_day: bool = False,
        trailing: bytes = b"",
        log: Callable[..., None] | None = None,
    ) -> bool:
        """Add or modify a peak shaving schedule."""
        creds = self.e2e_login(home_id, device_id, model)
        return _e2e.set_peak_shaving_schedule(
            creds, schedule_id, start_seconds, end_seconds,
            repeat_days, min_peak_power_w,
            all_day=all_day, trailing=trailing, log=log,
        )

    def set_peak_shaving_redundancy(
        self,
        home_id: str,
        device_id: str,
        model: str,
        redundancy: int,
        *,
        log: Callable[..., None] | None = None,
    ) -> bool:
        """Set peak shaving redundancy value."""
        creds = self.e2e_login(home_id, device_id, model)
        return _e2e.set_peak_shaving_redundancy(creds, redundancy, log=log)

    def set_third_party_pv(
        self,
        home_id: str,
        device_id: str,
        model: str,
        enabled: bool,
        *,
        log: Callable[..., None] | None = None,
    ) -> bool:
        """Enable or disable third-party PV input."""
        creds = self.e2e_login(home_id, device_id, model)
        return _e2e.set_thirdparty_pv(creds, enabled, log=log)

    def set_selling_protection(
        self,
        home_id: str,
        device_id: str,
        model: str,
        enabled: bool,
        threshold_w: int = 0,
        *,
        log: Callable[..., None] | None = None,
    ) -> bool:
        """Enable/disable selling protection (grid-export cap, 0x5E)."""
        creds = self.e2e_login(home_id, device_id, model)
        return _e2e.set_selling_protection(creds, enabled, threshold_w, log=log)

    def get_selling_protection(
        self,
        home_id: str,
        device_id: str,
        model: str,
        *,
        log: Callable[..., None] | None = None,
    ) -> dict | None:
        """Read selling-protection state (0x5F)."""
        creds = self.e2e_login(home_id, device_id, model)
        return _e2e.get_selling_protection(creds, log=log)

    def set_virtualpowerplant(
        self,
        home_id: str,
        device_id: str,
        model: str,
        enabled: bool,
        *,
        log: Callable[..., None] | None = None,
    ) -> bool:
        """Set sell-back-to-grid (VPP) state (0x05). Sends user_id for auth."""
        creds = self.e2e_login(home_id, device_id, model)
        user_id = creds.get("user_id", "")
        return _e2e.set_virtualpowerplant(creds, enabled, user_id=user_id, log=log)

    def get_virtualpowerplant(
        self,
        home_id: str,
        device_id: str,
        model: str,
        *,
        log: Callable[..., None] | None = None,
    ) -> dict | None:
        """Read sell-back-to-grid state (0x06)."""
        creds = self.e2e_login(home_id, device_id, model)
        return _e2e.get_virtualpowerplant(creds, log=log)

    # ── Manual selling (0x80 / 0x81) ─────────────────────────────────

    def set_manual_selling(
        self,
        home_id: str,
        device_id: str,
        model: str,
        on: bool,
        target_energy_kwh: int | float = 0,
        *,
        expand: bool = False,
        log: Callable[..., None] | None = None,
    ) -> bool:
        """Start or stop manual grid-export (selling) with a kWh target.

        Args:
            on: ``True`` to start selling, ``False`` to stop.
            target_energy_kwh: Total kWh to sell before stopping (required
                when *on* is ``True``).
            expand: Set the ``isExpandSelling`` flag in the payload.
            log: Optional log callback.

        Returns:
            ``True`` if the device acknowledged the command.
        """
        creds = self.e2e_login(home_id, device_id, model)
        return _e2e.set_manual_selling(
            creds, on, target_energy_kwh, expand=expand, log=log,
        )

    def get_manual_selling(
        self,
        home_id: str,
        device_id: str,
        model: str,
        *,
        log: Callable[..., None] | None = None,
    ) -> dict | None:
        """Read current manual-selling state and energy counters (0x81).

        Returns a dict with ``enabled``, ``first_use``,
        ``target_energy_kwh``, ``sold_so_far_kwh``, and
        ``remaining_kwh``; or *None* if the device did not respond.
        """
        creds = self.e2e_login(home_id, device_id, model)
        return _e2e.get_manual_selling(creds, log=log)

    # ── Scheduled mode (reserve mode) ────────────────────────────────

    def get_schedule_mode(
        self,
        home_id: str,
        device_id: str,
        model: str,
        *,
        log: Callable[..., None] | None = None,
    ) -> dict | None:
        """Read the scheduled mode configuration via E2E (opcode 0x18).

        Returns a dict with ``smart``, ``emergency``, ``weekday_slots``,
        ``weekend_slots``, ``sync``, ``full_charge``, ``enable``; or *None*.
        """
        creds = self.e2e_login(home_id, device_id, model)
        return _e2e.read_schedule_mode(creds, log=log)

    def set_reserve_mode(
        self,
        home_id: str,
        device_id: str,
        model: str,
        reserve_mode: int,
        weekday_slots: list[int] | None = None,
        weekend_slots: list[int] | None = None,
        *,
        smart_pct: int,
        emergency_pct: int,
        sync: bool = False,
        enable: int = 0,
        log: Callable[..., None] | None = None,
    ) -> bool:
        """Set the battery reserve mode via E2E (opcode 0x19).

        Args:
            reserve_mode: 1=priceTracking, 2=scheduled, 3=aiAdapter.
            weekday_slots: 24 wire values for Mon–Fri. An hour carries a target
                percentage, not a flag — see ``e2e.encode_slot``.
            weekend_slots: 24 wire values for Sat–Sun.
            smart_pct: Smart battery % (high marker). Required, with no default:
                opcode 0x19 carries it on every write, so a default would
                overwrite the battery's current range.
            emergency_pct: Emergency battery % (low marker). As *smart_pct*.
        """
        creds = self.e2e_login(home_id, device_id, model)
        return _e2e.set_reserve_mode(
            creds, reserve_mode, weekday_slots, weekend_slots,
            smart_pct=smart_pct, emergency_pct=emergency_pct,
            sync=sync, enable=enable, log=log,
        )

"""Verisure IT API client.

Typed async client for the Verisure Italy GraphQL API. Every response
is parsed into a Pydantic model directly from JSON. If the response
doesn't match: ValidationError. No dicts, no Any, no negotiation.

Takes an aiohttp ClientSession via constructor injection.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import random
import secrets
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import Literal

import jwt
from aiohttp import ClientConnectorError, ClientSession
from pydantic import ValidationError

from .diagnostics import format_failure_report
from .exceptions import (
    APIConnectionError,
    APIResponseError,
    ArmingExceptionError,
    AuthenticationError,
    ImageCaptureError,
    LoginRejectedError,
    OperationFailedError,
    OperationTimeoutError,
    SameStateError,
    SessionExpiredError,
    StateNotObservedError,
    TwoFactorRequiredError,
    VerisureError,
    WAFBlockedError,
)
from .graphql import (
    ARM_PANEL_MUTATION,
    ARM_STATUS_QUERY,
    CHECK_ALARM_QUERY,
    CHECK_ALARM_STATUS_QUERY,
    DEVICE_LIST_QUERY,
    DISARM_PANEL_MUTATION,
    DISARM_STATUS_QUERY,
    GENERAL_STATUS_QUERY,
    GET_EXCEPTIONS_QUERY,
    GET_PHOTO_IMAGES_QUERY,
    GET_THUMBNAIL_QUERY,
    INSTALLATION_LIST_QUERY,
    LOGIN_TOKEN_MUTATION,
    LOGOUT_MUTATION,
    REQUEST_IMAGES_MUTATION,
    REQUEST_IMAGES_STATUS_QUERY,
    SEND_OTP_MUTATION,
    SERVICES_QUERY,
    VALIDATE_DEVICE_MUTATION,
)
from .models import (
    CAMERA_DEVICE_TYPES,
    CAMERA_IMAGE_DEVICE_TYPE,
    CAMERA_IMAGE_MEDIA_TYPE,
    CAMERA_IMAGE_RESOLUTION,
    PROTO_TO_STATE,
    AlarmPartition,
    AlarmState,
    ArmCommand,
    ArmResult,
    CameraDevice,
    DisarmResult,
    GeneralStatus,
    Installation,
    InteriorMode,
    LoginResponse,
    OperationResult,
    OtpPhone,
    PerimeterMode,
    ProtoCode,
    RawDevice,
    Service,
    ServiceRequest,
    Thumbnail,
    ZoneException,
    active_services,
    parse_proto_code,
)
from .resolver import CommandResolver
from .responses import (
    ArmPanelEnvelope,
    ArmStatusEnvelope,
    CheckAlarmEnvelope,
    CheckAlarmStatusEnvelope,
    DeviceListEnvelope,
    DisarmPanelEnvelope,
    DisarmStatusEnvelope,
    ErrorResponse,
    GeneralStatusEnvelope,
    GetExceptionsEnvelope,
    InstallationListEnvelope,
    LoginEnvelope,
    PhotoImagesEnvelope,
    RequestImagesEnvelope,
    RequestImagesStatusEnvelope,
    SendOtpEnvelope,
    ServicesEnvelope,
    ThumbnailEnvelope,
    ValidateDeviceEnvelope,
)

_LOGGER = logging.getLogger(__name__)

API_URL = "https://customers.verisure.it/owa-api/graphql"
API_CALLBY = "OWA_10"
API_COUNTRY = "IT"
API_LANG = "it"

DEVICE_BRAND = "samsung"
DEVICE_NAME = "SM-S901U"
DEVICE_OS_VERSION = "12"
DEVICE_VERSION = "10.102.0"

ALARM_STATUS_SERVICE_ID = "11"
DEFAULT_POLL_DELAY: float = 2.0
DEFAULT_POLL_TIMEOUT: float = 60.0

# Retry schedule for transient upstream failures. Delays apply BEFORE
# each retry attempt — first attempt is always immediate. Base values
# are multiplied by (1 ± _RETRY_JITTER) to avoid thundering-herd when
# multiple clients retry simultaneously.
#
# With (5.0, 10.0) a single coordinator tick may block up to ~15s
# absorbing blips; persistent failures still surface on the third
# attempt. See docs/findings/unavailable-flapping.md.
_RETRY_DELAYS: tuple[float, ...] = (5.0, 10.0)

# Seconds to wait before the next login after 1, 2, 3, ... consecutive
# rejections (403 on mkLoginToken, Issue #13). Without it the
# coordinator re-logged in on every 5s poll — an account-lockout risk.
# One more rejection after the last delay raises LoginRejectedError
# and the client stops logging in for good.
_LOGIN_BACKOFF: tuple[float, ...] = (60.0, 120.0, 300.0, 900.0)
_RETRY_JITTER: float = 0.2

# Max bytes of response text written to the debug log per call. Responses
# carrying JPEG payloads (thumbnails, photos) would otherwise swamp the log.
_DEBUG_RESPONSE_MAX_BYTES = 4096

# Keys scrubbed from GraphQL variables before logging. These are
# credentials, opaque device identifiers or the installation number
# (PII) — never written to logs.
_SENSITIVE_VAR_KEYS: frozenset[str] = frozenset(
    {
        "password",
        "idDevice",
        "idDeviceIndigitall",
        "uuid",
        "numinst",
        "otpHash",
    }
)

# Keys scrubbed, at any depth, from GraphQL response bodies before
# logging: the login JWT and refresh token (xSLoginToken /
# xSValidateDevice), the capabilities JWT (xSSrv), the installation
# number and the xSSrv installation identity — alias (the street
# address), SIM number and instIbs (PII). `alias` also drops zone
# names from arm exceptions; those still surface in the raised error.
_SENSITIVE_RESPONSE_KEYS: frozenset[str] = frozenset(
    {
        "hash",
        "refreshToken",
        "capabilities",
        "numinst",
        "alias",
        "sim",
        "instIbs",
    }
)

# Type aliases
PollFn = Callable[[Installation, str, int], Awaitable[OperationResult]]
GraphQLVars = dict[str, str | int | bool | list[int]]
GraphQLContent = dict[str, str | GraphQLVars]
type JsonValue = str | int | float | bool | list[JsonValue] | dict[str, JsonValue] | None


def _sanitize_vars(variables: GraphQLVars | None) -> dict[str, str | int | bool | list[int]]:
    """Return a copy of GraphQL variables safe to write to debug logs."""
    if variables is None:
        return {}
    return {k: ("<redacted>" if k in _SENSITIVE_VAR_KEYS else v) for k, v in variables.items()}


def _redact_json(value: JsonValue) -> JsonValue:
    """Return a copy of a decoded JSON value with sensitive keys redacted."""
    if isinstance(value, dict):
        return {
            k: ("<redacted>" if k in _SENSITIVE_RESPONSE_KEYS else _redact_json(v))
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [_redact_json(v) for v in value]
    return value


def _sanitize_response(response_text: str) -> str:
    """Return a response body safe to write to debug logs.

    JSON bodies are re-serialized with sensitive keys redacted. A body
    that is not JSON (Incapsula WAF HTML, empty 5xx) carries no GraphQL
    payload and is returned unchanged.
    """
    try:
        decoded: JsonValue = json.loads(response_text)
    except ValueError:
        return response_text
    return json.dumps(_redact_json(decoded), ensure_ascii=False)


def generate_uuid() -> str:
    """Generate a device UUID for the API."""
    from uuid import uuid4

    return str(uuid4()).replace("-", "")[0:16]


def generate_device_id() -> str:
    """Generate a device identifier for the API."""
    return secrets.token_urlsafe(16) + ":APA91b" + secrets.token_urlsafe(130)[0:134]


class VerisureClient:
    """Typed async client for the Verisure Italy GraphQL API.

    All public methods return Pydantic models or raise typed exceptions.
    No dicts leak out. No silent failures.
    """

    def __init__(
        self,
        username: str,
        password: str,
        http_session: ClientSession,
        device_id: str,
        uuid: str,
        id_device_indigitall: str,
        poll_delay: float = DEFAULT_POLL_DELAY,
        poll_timeout: float = DEFAULT_POLL_TIMEOUT,
    ) -> None:
        self._username = username
        self._password = password
        self._http = http_session
        self._device_id = device_id
        self._uuid = uuid
        self._id_device_indigitall = id_device_indigitall
        self._poll_delay = poll_delay
        self._poll_timeout = poll_timeout

        self._auth_token: str | None = None
        self._auth_token_exp: datetime = datetime.min.replace(tzinfo=UTC)
        self._login_timestamp: int = 0
        self._refresh_token: str = ""
        self._otp_challenge: tuple[str, str] | None = None

        self._capabilities: dict[str, str] = {}
        self._capabilities_exp: dict[str, datetime] = {}
        self._services_cache: dict[str, frozenset[ServiceRequest]] = {}
        self._partitions_cache: dict[str, tuple[AlarmPartition, ...]] = {}
        self._last_proto: str = ""
        self._apollo_operation_id: str = secrets.token_hex(64)
        self._auth_lock = asyncio.Lock()
        self._login_rejections: int = 0
        self._login_retry_at: float = 0.0
        self._monotonic: Callable[[], float] = time.monotonic

    def set_poll_params(self, *, timeout: float | None = None, delay: float | None = None) -> None:
        """Update poll parameters at runtime."""
        if timeout is not None:
            self._poll_timeout = timeout
        if delay is not None:
            self._poll_delay = delay

    @property
    def refresh_token(self) -> str:
        """Return the current refresh token, or '' if none."""
        return self._refresh_token

    def set_last_proto(self, proto_code: str) -> None:
        """Set last known proto code from external polling (e.g. coordinator).

        Ensures arm/disarm commands send correct currentStatus from the
        first operation after startup, not an empty string.
        """
        self._update_last_proto(proto_code, source="external")

    def _update_last_proto(self, proto_code: str, *, source: str) -> None:
        """Update _last_proto with a DEBUG log of the transition."""
        if proto_code != self._last_proto:
            _LOGGER.debug(
                "last_proto: %r -> %r (source=%s)",
                self._last_proto,
                proto_code,
                source,
            )
        self._last_proto = proto_code

    def observed_proto(self) -> ProtoCode | None:
        """Return the last proto code observed or commanded, None before the first.

        Raises UnexpectedStateError if the tracked code is not a ProtoCode.
        """
        if not self._last_proto:
            return None
        return parse_proto_code(self._last_proto)

    def _current_alarm_state(self) -> AlarmState:
        """Return the client's tracked current state as an AlarmState.

        Returns the AlarmState derived from _last_proto. Raises
        UnexpectedStateError if _last_proto is a non-empty string but
        not a valid ProtoCode. Raises StateNotObservedError if no proto
        has been observed yet — arm/disarm requires a known current state
        to pick transition commands.
        """
        if not self._last_proto:
            raise StateNotObservedError(
                "Client has no current-state observation yet — fetch xSStatus before arm/disarm."
            )
        return PROTO_TO_STATE[parse_proto_code(self._last_proto)]

    def _log_failure(
        self,
        *,
        operation: Literal["arm", "disarm"],
        installation: Installation,
        command: ArmCommand | None,
        error: VerisureError,
    ) -> None:
        """Emit a structured BEGIN/END-marker failure report at ERROR level.

        Single emit site for arm/disarm failures. The block is PII-safe by
        construction (hashed numinst, no names/addresses/tokens) and can be
        pasted verbatim into a GitHub issue.
        """
        # Empty frozenset / empty tuple are the correct pre-auth fallbacks
        # for reporting — not a silent-degradation bypass; we want the
        # failure dump even if the cache hasn't been populated yet (e.g. an
        # error during the first service fetch itself).
        active = self._services_cache.get(installation.number, frozenset())
        report = format_failure_report(
            operation=operation,
            installation=installation,
            command=command,
            active_services=active,
            current_proto=self._last_proto,
            alarm_partitions=self.cached_partitions(installation),
            error=error,
        )
        _LOGGER.error("%s", report)

    async def _active_services_cached(
        self,
        installation: Installation,
    ) -> frozenset[ServiceRequest]:
        """Return the installation's active services, fetching + caching on miss.

        Returns the frozenset of active ServiceRequest codes. Services
        are static for an installation; cache is populated once per
        session. As a side-effect, `get_services` also populates
        `_partitions_cache[installation.number]`. Tests seed both caches
        directly to skip the xSSrv round-trip before arm/disarm.
        """
        cached = self._services_cache.get(installation.number)
        if cached is not None:
            return cached
        services = await self.get_services(installation)
        active = active_services(services)
        self._services_cache[installation.number] = active
        return active

    def cached_partitions(
        self,
        installation: Installation,
    ) -> tuple[AlarmPartition, ...]:
        """Return the installation's cached alarm partitions.

        Returns `()` if the cache has not been populated yet (fail-secure:
        empty partitions → INTERIOR_ONLY effective family → no PERI commands).
        Populated as a side-effect of `get_services` — called on first
        coordinator refresh and on any arm/disarm via `_active_services_cached`.
        The HA coordinator reads this after `get_services` returns to expose
        `coordinator.alarm_partitions`. Tests seed directly via
        `client._partitions_cache[installation.number] = (...)`.

        Treats `not yet populated` and `provisioned without perimeter
        permission` identically — both produce `()`, both demote to
        INTERIOR_ONLY at the resolver. Callers that need to distinguish
        the two cases must check `installation.number in self._partitions_cache`
        explicitly.
        """
        return self._partitions_cache.get(installation.number, ())

    # -------------------------------------------------------------------
    # HTTP transport — returns raw response text, never dicts
    # -------------------------------------------------------------------

    async def _execute_raw(
        self,
        content: GraphQLContent,
        operation: str,
        installation: Installation | None,
    ) -> str:
        """Send a GraphQL request. Returns raw JSON response text.

        Handles HTTP-level errors only. Does NOT check for GraphQL errors.
        Use _execute for the common path that also checks GraphQL errors.
        """
        headers = self._build_headers(operation, installation)
        if _LOGGER.isEnabledFor(logging.DEBUG):
            variables = content.get("variables")
            safe_vars = (
                _sanitize_vars(variables)  # type: ignore[arg-type]
                if isinstance(variables, dict)
                else {}
            )
            _LOGGER.debug("[%s] request vars=%s", operation, safe_vars)

        try:
            async with self._http.post(API_URL, headers=headers, json=content) as resp:
                http_status = resp.status
                response_text = await resp.text()
        except ClientConnectorError as err:
            raise APIConnectionError(f"Connection error with {API_URL}: {err}") from err

        if _LOGGER.isEnabledFor(logging.DEBUG):
            safe_text = _sanitize_response(response_text)
            snippet = safe_text[:_DEBUG_RESPONSE_MAX_BYTES]
            truncated = " (truncated)" if len(safe_text) > _DEBUG_RESPONSE_MAX_BYTES else ""
            _LOGGER.debug(
                "[%s] http=%d response%s: %s",
                operation,
                http_status,
                truncated,
                snippet,
            )

        if http_status == 403:
            if "_Incapsula_Resource" in response_text:
                raise WAFBlockedError("Blocked by Incapsula WAF — back off and retry")
            raise APIResponseError(
                f"HTTP 403 from Verisure API ({operation})",
                http_status=403,
            )

        if http_status >= 400:
            raise APIResponseError(
                f"HTTP {http_status} from Verisure API ({operation})",
                http_status=http_status,
            )

        return response_text

    async def _execute(
        self,
        content: GraphQLContent,
        operation: str,
        installation: Installation | None,
    ) -> str:
        """Send a GraphQL request with error checking. Returns response text.

        Raises on HTTP errors, GraphQL errors, session expiry, and 2FA.

        Absorbs transient upstream failures by retrying inside a single
        coordinator tick. Retried: network errors (APIConnectionError)
        and APIResponseError when the HTTP status is 5xx or absent
        (GraphQL-layer errors — the Verisure backend periodically
        returns Node.js "undefined" errors under load). Not retried:
        4xx, WAF blocks, session expiry, 2FA, validation errors — each
        has its own recovery path.
        """
        last_exc: APIConnectionError | APIResponseError | None = None
        max_attempts = len(_RETRY_DELAYS) + 1

        for attempt in range(1, max_attempts + 1):
            if attempt > 1:
                assert last_exc is not None
                base = _RETRY_DELAYS[attempt - 2]
                delay = base * (1.0 + (random.random() - 0.5) * 2 * _RETRY_JITTER)
                _LOGGER.warning(
                    "Transient %s on %s, retry %d/%d in %.1fs: %s",
                    type(last_exc).__name__,
                    operation,
                    attempt,
                    max_attempts,
                    delay,
                    last_exc.message,
                )
                await asyncio.sleep(delay)

            try:
                response_text = await self._execute_raw(content, operation, installation)
                try:
                    self._check_graphql_errors(response_text, operation)
                except SessionExpiredError:
                    # Server said the session is dead. Nuke cached tokens so
                    # the next _ensure_auth does a full refresh — otherwise
                    # we trust the local JWT exp claim and keep sending
                    # stale credentials forever (Mode C, 2026-04-20).
                    self._auth_token = None
                    if installation is not None:
                        self._capabilities.pop(installation.number, None)
                        self._capabilities_exp.pop(installation.number, None)
                    raise
                return response_text
            except APIConnectionError as err:
                last_exc = err
            except APIResponseError as err:
                # 4xx (except 5xx) is a client error — not retried.
                if err.http_status is not None and 400 <= err.http_status < 500:
                    raise
                last_exc = err

        assert last_exc is not None
        raise last_exc

    def _check_graphql_errors(
        self, response_text: str, operation: str
    ) -> tuple[str, list[OtpPhone]] | None:
        """Parse error responses and raise specific exceptions.

        Returns (otp_hash, phones) if the response is an OTP challenge.
        Returns None if the response is not an error.
        Raises on all other error types.
        """
        try:
            error_resp = ErrorResponse.model_validate_json(response_text)
        except ValidationError:
            return None  # Not an error response shape

        if not error_resp.errors:
            return None

        first = error_resp.errors[0]

        # Check for session expiry
        if first.data is not None and first.data.status == 403:
            raise SessionExpiredError(f"Session expired during {operation}")

        # Check for 2FA requirement
        if first.data is not None and first.data.need_device_authorization:
            raise TwoFactorRequiredError("2FA authentication required")

        # OTP challenge — return data instead of raising
        if first.data is not None and first.data.auth_otp_hash is not None:
            phones = first.data.auth_phones or []
            return (first.data.auth_otp_hash, phones)

        # Old-style error with reason
        if first.data is not None and first.data.reason is not None:
            raise APIResponseError(
                first.data.reason,
                http_status=None,
            )

        if first.message:
            raise APIResponseError(
                first.message,
                http_status=None,
            )

        # Catch-all: errors list is non-empty but no branch handled it
        raise APIResponseError(
            f"Unknown GraphQL error during {operation}: {first}",
            http_status=None,
        )

    def _build_headers(
        self,
        operation: str,
        installation: Installation | None,
    ) -> dict[str, str]:
        """Build request headers."""
        headers: dict[str, str] = {
            "app": json.dumps({"appVersion": DEVICE_VERSION, "origin": "native"}),
            "User-Agent": (
                "Mozilla/5.0 (Linux; Android 12; SM-S901U)"
                " AppleWebKit/537.36 (KHTML, like Gecko)"
                " Chrome/102.0.5005.124 Mobile Safari/537.36"
            ),
            "X-APOLLO-OPERATION-ID": self._apollo_operation_id,
            "X-APOLLO-OPERATION-NAME": operation,
            "extension": '{"mode":"full"}',
        }

        if installation is not None:
            headers["numinst"] = installation.number
            headers["panel"] = installation.panel
            cap = self._capabilities.get(installation.number, "")
            if cap:
                headers["X-Capabilities"] = cap

        if self._auth_token:
            headers["auth"] = json.dumps(
                {
                    "loginTimestamp": self._login_timestamp,
                    "user": self._username,
                    "id": self._generate_request_id(),
                    "country": API_COUNTRY,
                    "lang": API_LANG,
                    "callby": API_CALLBY,
                    "hash": self._auth_token,
                }
            )

        if operation in ("mkValidateDevice", "RefreshLogin", "mkSendOTP"):
            headers["auth"] = json.dumps(
                {
                    "loginTimestamp": self._login_timestamp,
                    "user": self._username,
                    "id": self._generate_request_id(),
                    "country": API_COUNTRY,
                    "lang": API_LANG,
                    "callby": API_CALLBY,
                    "hash": "",
                    "refreshToken": "",
                }
            )

        if self._otp_challenge is not None:
            headers["security"] = json.dumps(
                {
                    "token": self._otp_challenge[1],
                    "type": "OTP",
                    "otpHash": self._otp_challenge[0],
                }
            )

        return headers

    def _generate_request_id(self) -> str:
        now = datetime.now(tz=UTC)
        return (
            f"OWA_______________{self._username}_______________"
            f"{now.year}{now.month}{now.day}{now.hour}"
            f"{now.minute}{now.microsecond}"
        )

    # -------------------------------------------------------------------
    # Auth token management
    # -------------------------------------------------------------------

    def _decode_jwt_expiry(self, token: str) -> datetime:
        """Decode JWT to extract expiry. Raises AuthenticationError."""
        try:
            decoded: dict[str, str | int | float] = jwt.decode(  # type: ignore[reportUnknownMemberType]
                token,
                options={"verify_signature": False},
                algorithms=["EdDSA", "HS256"],
            )
        except jwt.exceptions.DecodeError as err:
            raise AuthenticationError(f"Failed to decode JWT: {err}") from err

        exp = decoded.get("exp")
        if not isinstance(exp, (int, float)):
            raise AuthenticationError("JWT missing exp claim")
        return datetime.fromtimestamp(exp, tz=UTC)

    async def _ensure_auth(self, installation: Installation) -> None:
        """Ensure both auth and capabilities tokens are valid.

        Uses a lock to prevent concurrent callers from racing on token refresh.
        """
        async with self._auth_lock:
            token_expiring = datetime.now(tz=UTC) + timedelta(minutes=1) > self._auth_token_exp
            if self._auth_token is None or token_expiring:
                await self.login()

            cap_exp = self._capabilities_exp.get(
                installation.number, datetime.min.replace(tzinfo=UTC)
            )
            if datetime.now(tz=UTC) + timedelta(minutes=1) > cap_exp:
                await self.get_services(installation)

    # -------------------------------------------------------------------
    # Authentication
    # -------------------------------------------------------------------

    def _check_login_backoff(self) -> None:
        """Refuse a login, without sending it, while backing off.

        Raises LoginRejectedError once the backoff is exhausted, and
        APIResponseError while a backoff delay is running.
        """
        if self._login_rejections > len(_LOGIN_BACKOFF):
            raise LoginRejectedError(
                f"Verisure rejected {self._login_rejections} logins in a row (403); stopped trying"
            )
        remaining = self._login_retry_at - self._monotonic()
        if remaining > 0:
            raise APIResponseError(
                f"Login backoff after {self._login_rejections} rejected login(s): "
                f"next attempt in {remaining:.0f}s",
                http_status=None,
            )

    async def login(self) -> LoginResponse:
        """Authenticate. Returns LoginResponse or raises.

        Raises AuthenticationError for confirmed credential problems
        (null hash in response, malformed JWT). Raises APIResponseError
        for upstream/transient errors — the coordinator surfaces those
        as UpdateFailed, not ConfigEntryAuthFailed, so a flaky Verisure
        backend does not lock the integration out. Raises
        TwoFactorRequiredError if 2FA is needed.

        See docs/findings/unavailable-flapping.md for why generic
        APIResponseError must NOT be reclassified as AuthenticationError.
        """
        content: GraphQLContent = {
            "operationName": "mkLoginToken",
            "variables": {
                "user": self._username,
                "password": self._password,
                "id": self._generate_request_id(),
                "country": API_COUNTRY,
                "callby": API_CALLBY,
                "lang": API_LANG,
                "idDevice": self._device_id,
                "idDeviceIndigitall": self._id_device_indigitall,
                "deviceType": "",
                "deviceVersion": DEVICE_VERSION,
                "deviceResolution": "",
                "deviceName": DEVICE_NAME,
                "deviceBrand": DEVICE_BRAND,
                "deviceOsVersion": DEVICE_OS_VERSION,
                "uuid": self._uuid,
            },
            "query": LOGIN_TOKEN_MUTATION,
        }

        self._check_login_backoff()
        try:
            response_text = await self._execute(content, "mkLoginToken", None)
        except SessionExpiredError as err:
            # A 403 on login is not an expired session: there is none
            # yet. Raised as-is it escaped the coordinator's re-login
            # handler as an unexpected error (Issue #13). Upstream
            # rejection of unknown cause: back off, and give up once the
            # backoff is exhausted.
            self._login_rejections += 1
            if self._login_rejections > len(_LOGIN_BACKOFF):
                raise LoginRejectedError(
                    f"Verisure rejected {self._login_rejections} logins in a row (403); "
                    "stopped trying"
                ) from err
            delay = _LOGIN_BACKOFF[self._login_rejections - 1]
            self._login_retry_at = self._monotonic() + delay
            _LOGGER.warning(
                "Login rejected by Verisure (403), %d in a row; next attempt in %.0fs",
                self._login_rejections,
                delay,
            )
            raise APIResponseError(
                "Login rejected by Verisure (403)",
                http_status=None,
            ) from err
        self._login_rejections = 0
        self._login_retry_at = 0.0

        envelope = LoginEnvelope.model_validate_json(response_text)
        result = envelope.data.xSLoginToken

        if result.need_device_authorization:
            raise TwoFactorRequiredError("2FA authentication required")

        if result.hash is None:
            raise AuthenticationError("Login returned null auth token")

        self._auth_token = result.hash
        self._login_timestamp = int(datetime.now(tz=UTC).timestamp() * 1000)
        self._auth_token_exp = self._decode_jwt_expiry(self._auth_token)

        if result.refresh_token:
            self._refresh_token = result.refresh_token

        _LOGGER.info("Login successful, token expires %s", self._auth_token_exp)
        return result

    async def validate_device(
        self,
        otp_hash: str | None,
        sms_code: str | None,
    ) -> tuple[str | None, list[OtpPhone]]:
        """Validate device, optionally with OTP code.

        Returns (otp_hash, phones) if OTP challenge is needed.
        Returns (None, []) if validation succeeded.
        """
        content: GraphQLContent = {
            "operationName": "mkValidateDevice",
            "variables": {
                "idDevice": self._device_id,
                "idDeviceIndigitall": self._id_device_indigitall,
                "uuid": self._uuid,
                "deviceName": DEVICE_NAME,
                "deviceBrand": DEVICE_BRAND,
                "deviceOsVersion": DEVICE_OS_VERSION,
                "deviceVersion": DEVICE_VERSION,
            },
            "query": VALIDATE_DEVICE_MUTATION,
        }

        if otp_hash is not None and sms_code is not None:
            self._otp_challenge = (otp_hash, sms_code)

        try:
            response_text = await self._execute_raw(content, "mkValidateDevice", None)
            self._otp_challenge = None
        except APIResponseError as err:
            self._otp_challenge = None
            raise AuthenticationError(f"Device validation failed: {err.message}") from err

        # Check for GraphQL errors — OTP challenges return data instead
        # of raising, so we handle them here in one parse pass.
        try:
            otp = self._check_graphql_errors(response_text, "mkValidateDevice")
        except APIResponseError as err:
            raise AuthenticationError(f"Device validation failed: {err.message}") from err
        if otp is not None:
            return otp

        envelope = ValidateDeviceEnvelope.model_validate_json(response_text)
        result = envelope.data.xSValidateDevice

        # Successful validation may return hash=null (Verisure IT).
        # This means the device is now authorized — caller must login()
        # again to obtain the actual auth token.
        if result.hash is not None:
            self._auth_token = result.hash
            self._auth_token_exp = self._decode_jwt_expiry(self._auth_token)
            if result.refresh_token:
                self._refresh_token = result.refresh_token

        return (None, [])

    async def send_otp(self, phone_id: int, otp_hash: str) -> bool:
        """Request an OTP SMS. Returns True on success."""
        content: GraphQLContent = {
            "operationName": "mkSendOTP",
            "variables": {"recordId": phone_id, "otpHash": otp_hash},
            "query": SEND_OTP_MUTATION,
        }
        response_text = await self._execute(content, "mkSendOTP", None)
        envelope = SendOtpEnvelope.model_validate_json(response_text)
        return envelope.data.xSSendOtp.res == "OK"

    async def logout(self) -> None:
        """Logout and clear auth state."""
        empty_vars: GraphQLVars = {}
        content: GraphQLContent = {
            "operationName": "Logout",
            "variables": empty_vars,
            "query": LOGOUT_MUTATION,
        }
        try:
            await self._execute(content, "Logout", None)
        finally:
            self._auth_token = None
            self._auth_token_exp = datetime.min.replace(tzinfo=UTC)
            self._login_timestamp = 0
            self._refresh_token = ""

    # -------------------------------------------------------------------
    # Installation & Services
    # -------------------------------------------------------------------

    async def list_installations(self) -> list[Installation]:
        """List all installations. Raises on failure."""
        content: GraphQLContent = {
            "operationName": "mkInstallationList",
            "query": INSTALLATION_LIST_QUERY,
        }
        response_text = await self._execute(content, "mkInstallationList", None)
        envelope = InstallationListEnvelope.model_validate_json(response_text)
        return envelope.data.xSInstallations.installations

    async def get_services(self, installation: Installation) -> list[Service]:
        """Get available services and refresh capabilities token."""
        content: GraphQLContent = {
            "operationName": "Srv",
            "variables": {
                "numinst": installation.number,
                "uuid": self._uuid,
            },
            "query": SERVICES_QUERY,
        }
        response_text = await self._execute(content, "Srv", None)
        envelope = ServicesEnvelope.model_validate_json(response_text)
        srv = envelope.data.xSSrv.installation

        # Update capabilities token
        self._capabilities[installation.number] = srv.capabilities
        self._capabilities_exp[installation.number] = self._decode_jwt_expiry(srv.capabilities)

        # Services and partitions might change if the installation is
        # reconfigured; refresh both per-installation caches on every
        # capabilities rotation. Services are popped (re-derived lazily
        # by _active_services_cached when next consulted); partitions
        # are written directly since they're already in their final
        # tuple shape on the parsed envelope.
        #
        # `configRepoUser` is absent on some installs (Issue #7 — observed
        # on SDVFAST). Treat as empty partitions: effective_family() then
        # demotes PERI_CAPABLE to INTERIOR_ONLY, which is the conservative
        # path. INTERIOR_ONLY panels (e.g. SDVFAST) ignore partitions, so
        # the empty tuple is a no-op there.
        self._services_cache.pop(installation.number, None)
        self._partitions_cache[installation.number] = (
            tuple(srv.config_repo_user.alarm_partitions)
            if srv.config_repo_user is not None
            else ()
        )

        return srv.services

    # -------------------------------------------------------------------
    # Alarm Status
    # -------------------------------------------------------------------

    async def check_alarm(self, installation: Installation) -> str:
        """Initiate alarm status check. Returns reference ID for polling.

        WARNING: This pings the physical panel and creates a timeline
        entry in the Verisure app. Use get_general_status() for passive polling.
        """
        await self._ensure_auth(installation)
        content: GraphQLContent = {
            "operationName": "CheckAlarm",
            "variables": {
                "numinst": installation.number,
                "panel": installation.panel,
            },
            "query": CHECK_ALARM_QUERY,
        }
        response_text = await self._execute(content, "CheckAlarm", installation)
        envelope = CheckAlarmEnvelope.model_validate_json(response_text)
        return envelope.data.xSCheckAlarm.reference_id

    async def poll_alarm_status(
        self,
        installation: Installation,
        reference_id: str,
    ) -> OperationResult:
        """Poll alarm status until complete or timeout.

        Returns OperationResult or raises OperationTimeoutError.
        """
        return await self._poll_operation(
            installation,
            reference_id,
            self._check_alarm_status_once,
        )

    async def _check_alarm_status_once(
        self,
        installation: Installation,
        reference_id: str,
        counter: int,
    ) -> OperationResult:
        """Single alarm status poll."""
        content: GraphQLContent = {
            "operationName": "CheckAlarmStatus",
            "variables": {
                "numinst": installation.number,
                "panel": installation.panel,
                "referenceId": reference_id,
                "idService": ALARM_STATUS_SERVICE_ID,
                "counter": counter,
            },
            "query": CHECK_ALARM_STATUS_QUERY,
        }
        response_text = await self._execute(content, "CheckAlarmStatus", installation)
        envelope = CheckAlarmStatusEnvelope.model_validate_json(response_text)
        return envelope.data.xSCheckAlarmStatus

    async def get_general_status(self, installation: Installation) -> GeneralStatus:
        """Get alarm status passively (does NOT ping the panel).

        Uses xSStatus which reads server-side cached state.
        Does NOT create timeline entries in the Verisure app.
        """
        await self._ensure_auth(installation)
        content: GraphQLContent = {
            "operationName": "Status",
            "variables": {"numinst": installation.number},
            "query": GENERAL_STATUS_QUERY,
        }
        response_text = await self._execute(content, "Status", installation)
        envelope = GeneralStatusEnvelope.model_validate_json(response_text)
        return envelope.data.xSStatus

    # -------------------------------------------------------------------
    # Arm / Disarm
    # -------------------------------------------------------------------

    async def arm(
        self,
        installation: Installation,
        target_state: AlarmState,
        force_arming_remote_id: str | None = None,
        suid: str | None = None,
    ) -> ArmResult:
        """Arm the alarm. Polls until complete.

        Returns ArmResult or raises OperationTimeoutError/OperationFailedError.
        Raises ArmingExceptionError if open zones detected (NON_BLOCKING with
        allowForcing). Caller can retry with force_arming_remote_id + suid
        from the exception to override.
        Raises UnsupportedCommandError if the panel's active services do
        not honour the command needed to reach target_state — refused
        locally with zero bytes sent to the panel.

        Every VerisureError raised from this method is first reported via
        `_log_failure`, which emits a single ERROR-level BEGIN/END block
        with the diagnostic context (panel, family, command, services,
        proto, error). Exceptions: SameStateError (benign race — panel
        already in target state) and ValueError (unsupported transition,
        programmer error) pass through without a failure report.
        """
        await self._ensure_auth(installation)

        # `command` is kept alive outside the resolver.resolve() call so
        # that if resolve() itself raises (UnsupportedCommandError,
        # StateNotObservedError), the failure report shows
        # command_selected: N/A rather than referring to a stale value.
        command: ArmCommand | None = None
        try:
            active = await self._active_services_cached(installation)
            resolver = CommandResolver(
                panel=installation.panel,
                active_services=active,
                alarm_partitions=self.cached_partitions(installation),
            )
            current_state = self._current_alarm_state()
            command = resolver.resolve(
                target=target_state,
                current=current_state,
            )

            _LOGGER.debug(
                "arm: target=%s command=%s panel=%s currentStatus=%r "
                "force_arming_remote_id=%r suid=%r",
                target_state,
                command.value,
                installation.panel,
                self._last_proto,
                force_arming_remote_id,
                suid,
            )

            variables: GraphQLVars = {
                "request": command.value,
                "numinst": installation.number,
                "panel": installation.panel,
                "currentStatus": self._last_proto,
            }
            if force_arming_remote_id is not None:
                variables["forceArmingRemoteId"] = force_arming_remote_id
            if suid is not None:
                variables["suid"] = suid

            content: GraphQLContent = {
                "operationName": "xSArmPanel",
                "variables": variables,
                "query": ARM_PANEL_MUTATION,
            }
            response_text = await self._execute(content, "xSArmPanel", installation)
            envelope = ArmPanelEnvelope.model_validate_json(response_text)
            arm_resp = envelope.data.xSArmPanel

            _LOGGER.debug(
                "arm: panel accepted command res=%s msg=%r referenceId=%s",
                arm_resp.res,
                arm_resp.msg,
                arm_resp.reference_id,
            )

            if arm_resp.res != "OK":
                raise OperationFailedError(
                    f"Arm rejected: {arm_resp.msg}",
                    error_code=None,
                    error_type=None,
                    response_msg=arm_resp.msg,
                )

            poll_fn = partial(
                self._check_arm_status_once,
                command=command,
                force_arming_remote_id=force_arming_remote_id,
            )
            result = await self._poll_operation(installation, arm_resp.reference_id, poll_fn)

            # Poll completed successfully — proto fields must be present.
            # If they're None after a non-WAIT, non-ERROR result, the API
            # returned something unexpected and we crash loud.
            if result.protom_response is None or result.protom_response_data is None:
                raise APIResponseError(
                    "Arm completed but response missing proto fields",
                    http_status=None,
                )

            self._update_last_proto(result.protom_response, source="arm")
            return ArmResult(
                res=result.res,
                msg=result.msg,
                status=result.status,
                numinst=result.numinst,
                protomResponse=result.protom_response,
                protomResponseDate=result.protom_response_data,
                requestId="",
                error=None,
            )
        except SameStateError:
            # Benign no-op race: panel already in target state. No
            # failure report — caller will log debug + refresh.
            raise
        except VerisureError as exc:
            # Real failures get the diagnostic report block. ValueError
            # from the resolver (unknown panel, cross-perimeter guard)
            # is a caller misuse bug — surfaces raw, no report.
            self._log_failure(
                operation="arm",
                installation=installation,
                command=command,
                error=exc,
            )
            raise

    async def _check_arm_status_once(
        self,
        installation: Installation,
        reference_id: str,
        counter: int,
        command: ArmCommand,
        force_arming_remote_id: str | None = None,
    ) -> OperationResult:
        """Single arm status poll."""
        variables: GraphQLVars = {
            "request": command.value,
            "numinst": installation.number,
            "panel": installation.panel,
            "referenceId": reference_id,
            "counter": counter,
        }
        if force_arming_remote_id is not None:
            variables["forceArmingRemoteId"] = force_arming_remote_id

        content: GraphQLContent = {
            "operationName": "ArmStatus",
            "variables": variables,
            "query": ARM_STATUS_QUERY,
        }
        response_text = await self._execute(content, "ArmStatus", installation)
        envelope = ArmStatusEnvelope.model_validate_json(response_text)
        arm_result = envelope.data.xSArmStatus

        _LOGGER.debug(
            "arm poll #%d: res=%s status=%r proto=%r",
            counter,
            arm_result.res,
            arm_result.status,
            arm_result.protom_response,
        )

        # Detect force-arm-eligible error BEFORE converting to OperationResult
        if (
            arm_result.res == "ERROR"
            and arm_result.error is not None
            and arm_result.error.type == "NON_BLOCKING"
            and arm_result.error.allow_forcing
            and arm_result.error.reference_id is not None
        ):
            suid = arm_result.error.suid or ""
            exceptions = await self._get_exceptions(
                installation, arm_result.error.reference_id, suid
            )
            raise ArmingExceptionError(arm_result.error.reference_id, suid, exceptions)

        # Surface non-force-arm errors with full diagnostic info
        # (mirrors the disarm path in _check_disarm_status_once)
        if arm_result.res == "ERROR" and arm_result.error is not None:
            raise OperationFailedError(
                f"Arm rejected: {arm_result.msg}",
                error_code=arm_result.error.code,
                error_type=arm_result.error.type,
                response_msg=arm_result.msg,
            )

        # Return as OperationResult for the generic poll machinery
        return OperationResult(
            res=arm_result.res,
            msg=arm_result.msg,
            status=arm_result.status,
            numinst=arm_result.numinst,
            protomResponse=arm_result.protom_response,
            protomResponseDate=arm_result.protom_response_data,
        )

    async def _get_exceptions(
        self,
        installation: Installation,
        reference_id: str,
        suid: str,
    ) -> list[ZoneException]:
        """Fetch arming exception details (open zones).

        Polls xSGetExceptions until OK or timeout. Returns zone list.
        """
        counter = 1
        max_polls = max(10, round(self._poll_timeout / max(1, self._poll_delay)))

        while counter <= max_polls:
            content: GraphQLContent = {
                "operationName": "xSGetExceptions",
                "variables": {
                    "numinst": installation.number,
                    "panel": installation.panel,
                    "referenceId": reference_id,
                    "counter": counter,
                    "suid": suid,
                },
                "query": GET_EXCEPTIONS_QUERY,
            }
            response_text = await self._execute(content, "xSGetExceptions", installation)
            envelope = GetExceptionsEnvelope.model_validate_json(response_text)
            result = envelope.data.xSGetExceptions

            if result.res == "OK":
                return result.exceptions or []

            if result.res != "WAIT":
                _LOGGER.warning(
                    "Unexpected xSGetExceptions result: %s (msg=%s)",
                    result.res,
                    result.msg,
                )
                return []

            await asyncio.sleep(self._poll_delay)
            counter += 1

        _LOGGER.warning(
            "xSGetExceptions timed out after %d polls — zone details unavailable",
            max_polls,
        )
        return []

    async def disarm(self, installation: Installation) -> DisarmResult:
        """Disarm the alarm completely. Polls until complete.

        Returns DisarmResult or raises OperationTimeoutError/OperationFailedError.

        Every VerisureError raised from this method is first reported via
        `_log_failure`, emitting a single ERROR-level BEGIN/END block with
        diagnostic context. Exceptions: SameStateError (benign race —
        panel already disarmed) and ValueError (unsupported transition,
        programmer error) pass through without a failure report.
        """
        await self._ensure_auth(installation)

        command: ArmCommand | None = None
        try:
            active = await self._active_services_cached(installation)
            resolver = CommandResolver(
                panel=installation.panel,
                active_services=active,
                alarm_partitions=self.cached_partitions(installation),
            )
            current_state = self._current_alarm_state()
            target = AlarmState(
                interior=InteriorMode.OFF,
                perimeter=PerimeterMode.OFF,
            )
            # If current == target (already disarmed), resolver raises
            # SameStateError — a benign race. HA's alarm panel catches
            # it at the entity layer, logs debug, refreshes state, and
            # returns without firing a failure notification. Direct API
            # callers may see it surface: the exception message is
            # self-explanatory.
            command = resolver.resolve(target=target, current=current_state)

            _LOGGER.debug(
                "disarm: command=%s panel=%s currentStatus=%r",
                command.value,
                installation.panel,
                self._last_proto,
            )

            content: GraphQLContent = {
                "operationName": "xSDisarmPanel",
                "variables": {
                    "request": command.value,
                    "numinst": installation.number,
                    "panel": installation.panel,
                },
                "query": DISARM_PANEL_MUTATION,
            }
            response_text = await self._execute(content, "xSDisarmPanel", installation)
            envelope = DisarmPanelEnvelope.model_validate_json(response_text)
            disarm_resp = envelope.data.xSDisarmPanel

            _LOGGER.debug(
                "disarm: panel accepted command res=%s msg=%r referenceId=%s",
                disarm_resp.res,
                disarm_resp.msg,
                disarm_resp.reference_id,
            )

            if disarm_resp.res != "OK":
                raise OperationFailedError(
                    f"Disarm rejected: {disarm_resp.msg}",
                    error_code=None,
                    error_type=None,
                    response_msg=disarm_resp.msg,
                )

            poll_fn = partial(
                self._check_disarm_status_once,
                command=command,
            )
            result = await self._poll_operation(installation, disarm_resp.reference_id, poll_fn)

            if result.protom_response is None or result.protom_response_data is None:
                raise APIResponseError(
                    "Disarm completed but response missing proto fields",
                    http_status=None,
                )

            self._update_last_proto(result.protom_response, source="disarm")
            return DisarmResult(
                res=result.res,
                msg=result.msg,
                numinst=result.numinst,
                protomResponse=result.protom_response,
                protomResponseDate=result.protom_response_data,
                requestId="",
                error=None,
            )
        except SameStateError:
            # Benign no-op race: panel already disarmed. No failure report.
            raise
        except VerisureError as exc:
            self._log_failure(
                operation="disarm",
                installation=installation,
                command=command,
                error=exc,
            )
            raise

    async def _check_disarm_status_once(
        self,
        installation: Installation,
        reference_id: str,
        counter: int,
        command: ArmCommand,
    ) -> OperationResult:
        """Single disarm status poll."""
        content: GraphQLContent = {
            "operationName": "DisarmStatus",
            "variables": {
                "request": command.value,
                "numinst": installation.number,
                "panel": installation.panel,
                "referenceId": reference_id,
                "counter": counter,
            },
            "query": DISARM_STATUS_QUERY,
        }
        response_text = await self._execute(content, "DisarmStatus", installation)
        envelope = DisarmStatusEnvelope.model_validate_json(response_text)
        disarm_result = envelope.data.xSDisarmStatus

        _LOGGER.debug(
            "disarm poll #%d: res=%s status=%r proto=%r",
            counter,
            disarm_result.res,
            disarm_result.status,
            disarm_result.protom_response,
        )

        # Surface disarm errors with full diagnostic info
        if disarm_result.res == "ERROR" and disarm_result.error is not None:
            raise OperationFailedError(
                f"Disarm rejected: {disarm_result.msg}",
                error_code=disarm_result.error.code,
                error_type=disarm_result.error.type,
                response_msg=disarm_result.msg,
            )

        return OperationResult(
            res=disarm_result.res,
            msg=disarm_result.msg,
            status=disarm_result.status,
            numinst=disarm_result.numinst,
            protomResponse=disarm_result.protom_response,
            protomResponseDate=disarm_result.protom_response_data,
        )

    # -------------------------------------------------------------------
    # Camera / Images
    # -------------------------------------------------------------------

    async def get_raw_device_list(self, installation: Installation) -> list[RawDevice]:
        """Return the unfiltered device list from xSDeviceList.

        Used by the probe to dump every declared device. For cameras,
        callers should use list_camera_devices which filters and
        validates for camera-specific use.
        """
        await self._ensure_auth(installation)
        content: GraphQLContent = {
            "operationName": "xSDeviceList",
            "variables": {
                "numinst": installation.number,
                "panel": installation.panel,
            },
            "query": DEVICE_LIST_QUERY,
        }
        response_text = await self._execute(content, "xSDeviceList", installation)
        envelope = DeviceListEnvelope.model_validate_json(response_text)
        return envelope.data.xSDeviceList.devices

    async def list_camera_devices(self, installation: Installation) -> list[CameraDevice]:
        """List active camera devices. Filters xSDeviceList for camera types.

        Returns CameraDevice list or raises on API failure.
        """
        raw_devices = await self.get_raw_device_list(installation)

        cameras: list[CameraDevice] = []
        for raw in raw_devices:
            if raw.device_type not in CAMERA_DEVICE_TYPES:
                continue
            # Only explicit False filters. `null` = active per upstream
            # guerrerotook/securitas-direct-new-api.
            if raw.is_active is False:
                continue

            if not raw.code.isdigit():
                _LOGGER.warning(
                    "Camera %s has non-numeric code %r, skipping",
                    raw.name,
                    raw.code,
                )
                continue
            code = int(raw.code)
            zone_id = raw.zone_id or f"{raw.device_type}{code:02d}"

            cameras.append(
                CameraDevice(
                    id=raw.id,
                    code=code,
                    zone_id=zone_id,
                    name=raw.name,
                    device_type=raw.device_type,
                    serial_number=raw.serial_number,
                )
            )

        _LOGGER.info("Found %d camera devices", len(cameras))
        return cameras

    async def request_images(
        self,
        installation: Installation,
        camera: CameraDevice,
    ) -> str:
        """Request the panel to capture a new image. Returns reference ID.

        Raises OperationFailedError if the panel rejects the request.
        """
        await self._ensure_auth(installation)
        device_type_id = CAMERA_IMAGE_DEVICE_TYPE[camera.device_type]
        content: GraphQLContent = {
            "operationName": "RequestImages",
            "variables": {
                "numinst": installation.number,
                "panel": installation.panel,
                "devices": [camera.code],
                "resolution": CAMERA_IMAGE_RESOLUTION,
                "mediaType": CAMERA_IMAGE_MEDIA_TYPE,
                "deviceType": device_type_id,
            },
            "query": REQUEST_IMAGES_MUTATION,
        }
        response_text = await self._execute(content, "RequestImages", installation)
        envelope = RequestImagesEnvelope.model_validate_json(response_text)
        result = envelope.data.xSRequestImages

        if result.res != "OK":
            raise OperationFailedError(
                f"Image request rejected: {result.msg}",
                error_code=None,
                error_type=None,
                response_msg=result.msg,
            )
        return result.reference_id

    async def check_request_images_status(
        self,
        installation: Installation,
        camera: CameraDevice,
        reference_id: str,
        counter: int,
    ) -> bool:
        """Check status of image request. Returns True when complete."""
        content: GraphQLContent = {
            "operationName": "RequestImagesStatus",
            "variables": {
                "numinst": installation.number,
                "panel": installation.panel,
                "devices": [camera.code],
                "referenceId": reference_id,
                "counter": counter,
            },
            "query": REQUEST_IMAGES_STATUS_QUERY,
        }
        response_text = await self._execute(content, "RequestImagesStatus", installation)
        envelope = RequestImagesStatusEnvelope.model_validate_json(response_text)
        result = envelope.data.xSRequestImagesStatus

        if result.res == "ERROR":
            raise OperationFailedError(
                f"Image capture error: {result.msg}",
                error_code=None,
                error_type=None,
                response_msg=result.msg,
            )

        msg = result.msg or ""
        return "processing" not in msg and result.res != "WAIT"

    async def get_thumbnail(
        self,
        installation: Installation,
        camera: CameraDevice,
    ) -> Thumbnail:
        """Fetch the latest thumbnail image for a camera device."""
        await self._ensure_auth(installation)
        content: GraphQLContent = {
            "operationName": "mkGetThumbnail",
            "variables": {
                "numinst": installation.number,
                "panel": installation.panel,
                "device": camera.device_type,
                "zoneId": camera.zone_id,
            },
            "query": GET_THUMBNAIL_QUERY,
        }
        response_text = await self._execute(content, "mkGetThumbnail", installation)
        envelope = ThumbnailEnvelope.model_validate_json(response_text)
        return envelope.data.xSGetThumbnail

    async def get_photo_images(
        self,
        installation: Installation,
        id_signal: str,
        signal_type: str,
    ) -> bytes | None:
        """Fetch full-resolution image. Returns decoded JPEG bytes or None.

        Picks the largest BINARY image from the response and validates
        it starts with JPEG magic bytes (0xFFD8).
        """
        await self._ensure_auth(installation)
        content: GraphQLContent = {
            "operationName": "mkGetPhotoImages",
            "variables": {
                "numinst": installation.number,
                "idSignal": id_signal,
                "signalType": signal_type,
                "panel": installation.panel,
            },
            "query": GET_PHOTO_IMAGES_QUERY,
        }
        response_text = await self._execute(content, "mkGetPhotoImages", installation)
        envelope = PhotoImagesEnvelope.model_validate_json(response_text)
        devices = envelope.data.xSGetPhotoImages.devices
        if not devices:
            return None

        binary_images = [
            img for dev in devices for img in dev.images if img.type == "BINARY" and img.image
        ]
        if not binary_images:
            return None

        best = max(binary_images, key=lambda img: len(img.image))
        decoded = base64.b64decode(best.image)

        # Validate JPEG magic bytes
        if len(decoded) < 2 or decoded[0] != 0xFF or decoded[1] != 0xD8:
            _LOGGER.warning("Full image is not valid JPEG")
            return None

        return decoded

    async def capture_image(
        self,
        installation: Installation,
        camera: CameraDevice,
    ) -> bytes:
        """Request capture, wait for completion, return thumbnail JPEG bytes.

        Full flow: request → poll status → poll thumbnail until updated.
        Returns decoded JPEG bytes.
        Raises ImageCaptureError on timeout or invalid image data.
        Raises OperationFailedError if the panel rejects the capture request.
        """
        # Get baseline thumbnail to detect when new one arrives
        baseline = await self.get_thumbnail(installation, camera)
        baseline_id = baseline.id_signal
        baseline_image = baseline.image

        # Request capture — let OperationFailedError propagate
        reference_id = await self.request_images(installation, camera)

        async def _poll_capture() -> Thumbnail:
            # Wait for capture to complete
            counter = 1
            while True:
                await asyncio.sleep(self._poll_delay)
                done = await self.check_request_images_status(
                    installation, camera, reference_id, counter
                )
                if done:
                    break
                counter += 1

            # Wait for thumbnail to update (CDN propagation)
            while True:
                await asyncio.sleep(max(5, self._poll_delay))
                thumb = await self.get_thumbnail(installation, camera)
                # Detect update: idSignal changed, or for PIR cameras
                # (idSignal=None), image content changed
                if thumb.id_signal != baseline_id:
                    return thumb
                if baseline_id is None and thumb.image != baseline_image:
                    return thumb

        try:
            thumbnail = await asyncio.wait_for(_poll_capture(), timeout=self._poll_timeout)
        except TimeoutError:
            raise ImageCaptureError(
                f"Image capture timed out for {camera.name} after {self._poll_timeout}s"
            ) from None

        if not thumbnail.image:
            raise ImageCaptureError(f"Capture completed but no image data for {camera.name}")

        decoded = base64.b64decode(thumbnail.image)
        if len(decoded) < 2 or decoded[0] != 0xFF or decoded[1] != 0xD8:
            raise ImageCaptureError(f"Captured image is not valid JPEG for {camera.name}")

        return decoded

    # -------------------------------------------------------------------
    # Generic polling — typed, bounded, no Any
    # -------------------------------------------------------------------

    async def _poll_operation(
        self,
        installation: Installation,
        reference_id: str,
        poll_fn: Callable[[Installation, str, int], Awaitable[OperationResult]],
    ) -> OperationResult:
        """Poll until complete or timeout.

        Returns OperationResult or raises OperationTimeoutError.
        """

        async def _do_poll() -> OperationResult:
            counter = 1
            while True:
                await asyncio.sleep(self._poll_delay)
                result = await poll_fn(installation, reference_id, counter)
                if not result.is_pending:
                    if result.res == "ERROR":
                        raise OperationFailedError(
                            f"Panel rejected operation: {result.msg}",
                            error_code=None,
                            error_type=None,
                            response_msg=result.msg,
                        )
                    if result.protom_response is not None:
                        self._update_last_proto(result.protom_response, source="poll")
                    return result
                counter += 1

        try:
            return await asyncio.wait_for(_do_poll(), timeout=self._poll_timeout)
        except TimeoutError:
            raise OperationTimeoutError(
                f"Operation did not complete within {self._poll_timeout}s. "
                f"Fail-secure: assuming previous state is still active."
            ) from None

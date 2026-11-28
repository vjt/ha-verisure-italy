"""Verisure API exceptions.

Every exception type corresponds to a distinct failure mode.
No generic catch-alls. Callers handle specific errors or let them
propagate to generate human-visible notifications.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .models import ArmCommand, ServiceRequest, ZoneException


class VerisureError(Exception):
    """Base exception for all Verisure API errors."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class AuthenticationError(VerisureError):
    """Login failed — bad credentials or account locked."""


class LoginRejectedError(AuthenticationError):
    """Verisure kept rejecting the login; the client stopped trying.

    Raised once the login backoff is exhausted, and on every login
    attempt after that. Terminal for this client instance: only new
    credentials (a new client) try again.
    """


class TwoFactorRequiredError(VerisureError):
    """Device needs 2FA validation before it can be used."""


class SessionExpiredError(VerisureError):
    """JWT token expired — need to re-authenticate."""


class APIResponseError(VerisureError):
    """API returned an error in the GraphQL response.

    Attributes:
        http_status: HTTP status code if available.
    """

    def __init__(
        self,
        message: str,
        http_status: int | None,
    ) -> None:
        super().__init__(message)
        self.http_status = http_status


class WAFBlockedError(VerisureError):
    """Request blocked by Incapsula WAF. Back off and retry later."""


class APIConnectionError(VerisureError):
    """Network-level failure connecting to the Verisure API."""


class UnexpectedStateError(VerisureError):
    """Alarm reported a state that doesn't match our model.

    This is a security-critical error. The integration MUST NOT
    guess or default — it must notify a human.
    """

    def __init__(self, proto_code: str) -> None:
        super().__init__(
            f"Unexpected alarm proto code: {proto_code!r}. Human verification required."
        )
        self.proto_code = proto_code


class SameStateError(VerisureError):
    """Requested transition is a no-op — panel already in the target state.

    Benign race: the entity called arm/disarm with a stale view of the
    panel's current state, but by the time the resolver runs, the client's
    `_last_proto` has caught up and already matches the target. Caller
    should log at debug, refresh the entity state, and return — this is
    NOT a failure and MUST NOT emit a failure notification.
    """


class StateNotObservedError(VerisureError):
    """No xSStatus observation yet — arm/disarm requires a known current state.

    The resolver selects armed→armed transition commands (ARMINTFPART1,
    ARMPARTFINTDAY1, ARMPARTFINTNIGHT1) based on the CURRENT alarm
    state. Until the client has seen at least one xSStatus response,
    we don't know the current state and cannot safely pick a command.

    Usually transient: the HA coordinator polls xSStatus on setup
    before any arm/disarm can be dispatched.
    """


class OperationTimeoutError(VerisureError):
    """Arm/disarm operation did not complete within the timeout.

    Fail-secure: caller must assume the previous state is still
    active and notify a human.
    """


# `msg` of an arm/disarm status poll when the cloud gave up waiting for
# the panel to answer the request (docs/findings/panel-unresponsive.md).
# Also reported for a disarm without permission (docs/findings/verisure-api.md).
NO_RESPONSE_TO_REQUEST_MSG = "alarm-manager.error_no_response_to_request"


class OperationFailedError(VerisureError):
    """Arm/disarm operation was rejected by the panel.

    Attributes:
        error_code: panel error code if available.
        error_type: panel error type if available.
        response_msg: the API response's `msg` field verbatim, None if
            the response carried none.
    """

    def __init__(
        self,
        message: str,
        error_code: str | None,
        error_type: str | None,
        response_msg: str | None,
    ) -> None:
        super().__init__(message)
        self.error_code = error_code
        self.error_type = error_type
        self.response_msg = response_msg

    @property
    def no_response(self) -> bool:
        """True when the cloud reports the panel never answered the request."""
        return self.response_msg == NO_RESPONSE_TO_REQUEST_MSG


class UnsupportedPanelError(VerisureError):
    """Panel type is not in SUPPORTED_PANELS — arm/disarm refused.

    Fail-secure: the integration has no verified command mapping for
    this panel, so it sends nothing. Caller must surface a probe so the
    user can report capabilities and get the panel type supported.
    """

    def __init__(self, panel: str, message: str) -> None:
        super().__init__(message)
        self.panel = panel


class ImageCaptureError(VerisureError):
    """Image capture failed — timeout, invalid data, or no image returned."""


class ArmingExceptionError(VerisureError):
    """Arming blocked by open zones (NON_BLOCKING with allowForcing).

    Carries force-arm context so the caller can retry with
    forceArmingRemoteId to override the exception.
    """

    def __init__(
        self,
        reference_id: str,
        suid: str,
        exceptions: list[ZoneException],
    ) -> None:
        details = ", ".join(e.alias for e in exceptions)
        super().__init__(f"Arming blocked by open zones: {details}")
        self.reference_id = reference_id
        self.suid = suid
        self.exceptions = exceptions


class UnsupportedCommandError(VerisureError):
    """The panel's active services don't support the requested command.

    Raised by CommandResolver before any mutation is sent. The command
    would be rejected by the panel anyway — we surface the refusal
    locally with diagnostic context (which services are missing)
    instead of paying a round-trip + deciphering the API error.
    """

    def __init__(
        self,
        *,
        command: ArmCommand,
        panel: str,
        missing_services: frozenset[ServiceRequest],
        detail: str | None = None,
    ) -> None:
        if not missing_services and detail is None:
            raise ValueError(
                "UnsupportedCommandError requires missing_services or detail; got both empty."
            )
        self.command = command
        self.panel = panel
        self.missing_services = missing_services
        self.detail = detail
        if detail is not None:
            message = f"Panel {panel!r} cannot honour {command.value!r}: {detail}"
        else:
            missing = ", ".join(sorted(s.value for s in missing_services))
            message = (
                f"Panel {panel!r} cannot honour {command.value!r}: "
                f"missing active service(s): {missing}"
            )
        super().__init__(message)

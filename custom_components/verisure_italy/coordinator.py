"""DataUpdateCoordinator for Verisure Italy."""

from __future__ import annotations

import asyncio
import base64
import io
import logging
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from enum import StrEnum
from functools import partial
from typing import TYPE_CHECKING, Protocol, runtime_checkable

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Awaitable, Callable

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util
from pydantic import AwareDatetime, BaseModel, ConfigDict, ValidationError

from verisure_italy import (
    AlarmState,
    ArmResult,
    AuthenticationError,
    CameraDevice,
    DisarmResult,
    GeneralStatus,
    Installation,
    ProtoCode,
    ServiceRequest,
    SessionExpiredError,
    TwoFactorRequiredError,
    VerisureClient,
    WAFBlockedError,
    parse_proto_code,
)
from verisure_italy import (
    active_services as parse_active_services,
)
from verisure_italy.exceptions import (
    APIConnectionError,
    APIResponseError,
    ImageCaptureError,
    OperationFailedError,
    OperationTimeoutError,
    UnexpectedStateError,
)
from verisure_italy.models import (
    PROTO_TO_STATE,
    STATE_TO_PROTO,
    AlarmPartition,
    StatusException,
    ZoneException,
)

from .const import (
    CONF_DEVICE_ID,
    CONF_DISARM_CONFIRM_DELAY,
    CONF_INSTALLATION,
    CONF_POLL_DELAY,
    CONF_POLL_INTERVAL,
    CONF_POLL_TIMEOUT,
    CONF_UUID,
    DEFAULT_DISARM_CONFIRM_DELAY,
    DEFAULT_POLL_DELAY,
    DEFAULT_POLL_INTERVAL,
    DEFAULT_POLL_TIMEOUT,
    DOMAIN,
)

_LOGGER = logging.getLogger(__name__)


def _overlay_text(jpeg_bytes: bytes, camera_name: str, timestamp: datetime) -> bytes:
    """Overlay camera name and timestamp on a JPEG image.

    Draws white text with dark shadow in the bottom-left corner.
    Returns the modified JPEG as bytes.
    """
    from PIL import Image, ImageDraw, ImageFont

    img = Image.open(io.BytesIO(jpeg_bytes))
    draw = ImageDraw.Draw(img)

    # Use default font — no external font files needed
    try:
        font = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 14)
    except OSError:
        font = ImageFont.load_default()

    text = f"{camera_name}  {timestamp.strftime('%Y-%m-%d %H:%M:%S')}"

    # Position: bottom-left with padding
    x = 8
    y = img.height - 24

    # Dark shadow for readability
    draw.text((x + 1, y + 1), text, fill="black", font=font)
    draw.text((x, y), text, fill="white", font=font)

    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=85)
    return buf.getvalue()


class VerisureStatusData(BaseModel):
    """Data returned by the coordinator."""

    model_config = ConfigDict(frozen=True)

    alarm_state: AlarmState
    proto_code: ProtoCode
    timestamp: AwareDatetime  # xSStatus timestampUpdate
    exceptions: list[StatusException]


class PendingDisarm(BaseModel):
    """An externally-sourced "D" reading held back until confirmed.

    xSStatus occasionally reports "D" for a few seconds while the panel
    stays armed (phantom disarm, docs/findings/phantom-disarm.md). A
    single response is indistinguishable from a real disarm; only
    persistence of the same `timestampUpdate` tells them apart.
    """

    model_config = ConfigDict(frozen=True)

    timestamp_update: AwareDatetime
    first_seen: float  # event-loop clock, seconds


class PanelProblemReason(StrEnum):
    """Why the panel is considered unresponsive."""

    # The cloud answered alarm-manager.error_no_response_to_request.
    NO_RESPONSE = "no_response"
    # Our status polling gave up before the operation completed.
    TIMEOUT = "timeout"
    # The operation reported success with a protomResponse other than
    # the target state (docs/findings/panel-unresponsive.md).
    STATE_MISMATCH = "state_mismatch"


class PanelOperation(StrEnum):
    """The command whose outcome raised a panel problem."""

    ARM = "arm"
    DISARM = "disarm"
    FORCE_ARM = "force_arm"


class PanelProblem(BaseModel):
    """Evidence that the panel stopped answering the cloud.

    Taken only from the answers to arm/disarm commands the integration
    sends anyway: no extra API call, and never xSCheckAlarm, which pings
    the panel and writes an entry in the user's Verisure timeline.
    See docs/findings/panel-unresponsive.md.
    """

    model_config = ConfigDict(frozen=True)

    reason: PanelProblemReason
    since: AwareDatetime  # wall clock when the outcome came back
    operation: PanelOperation
    expected: ProtoCode  # proto code of the requested target state
    got: str | None  # protomResponse as sent; None when the panel sent none


class ForceArmContext(BaseModel):
    """Typed context for a pending force-arm operation."""

    model_config = ConfigDict(frozen=True)

    reference_id: str
    suid: str
    mode: str
    target: AlarmState
    exceptions: list[ZoneException]
    created_at: datetime


@runtime_checkable
class ForceArmable(Protocol):
    """Protocol for entities that support force-arm operations."""

    async def async_force_arm(self) -> None: ...
    async def async_force_arm_cancel(self) -> None: ...


@runtime_checkable
class AlarmPanelHandle(ForceArmable, Protocol):
    """Protocol for the alarm entity as seen by the perimeter switch."""

    async def async_perimeter_arm(self) -> None: ...
    async def async_perimeter_disarm(self) -> None: ...


class CameraRefreshable(Protocol):
    """Protocol for camera entities that refresh from coordinator data."""

    def refresh_from_coordinator(self) -> None: ...


class VerisureCoordinator(DataUpdateCoordinator[VerisureStatusData]):
    """Coordinator that polls xSStatus for passive alarm state."""

    config_entry: ConfigEntry

    def __init__(self, hass: HomeAssistant, config_entry: ConfigEntry) -> None:
        opts = config_entry.options
        poll_interval = opts.get(CONF_POLL_INTERVAL, DEFAULT_POLL_INTERVAL)
        poll_timeout = opts.get(CONF_POLL_TIMEOUT, DEFAULT_POLL_TIMEOUT)
        poll_delay = opts.get(CONF_POLL_DELAY, DEFAULT_POLL_DELAY)
        disarm_confirm_delay = opts.get(CONF_DISARM_CONFIRM_DELAY, DEFAULT_DISARM_CONFIRM_DELAY)

        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=timedelta(seconds=poll_interval),
            config_entry=config_entry,
        )

        self.client = VerisureClient(
            username=config_entry.data[CONF_USERNAME],
            password=config_entry.data[CONF_PASSWORD],
            http_session=async_get_clientsession(hass),
            device_id=config_entry.data[CONF_DEVICE_ID],
            uuid=config_entry.data[CONF_UUID],
            id_device_indigitall="",
            poll_timeout=float(poll_timeout),
            poll_delay=float(poll_delay),
        )
        # v2: full Installation persisted by config flow (or synthesized from
        # the three scalars during v1→v2 migration). Metadata fields default
        # to None when absent — matching the soften-on-schema-drift design
        # in Installation. No empty-string placeholders.
        self.installation = Installation.model_validate(config_entry.data[CONF_INSTALLATION])

        # Active services — populated during first refresh from xSSrv.
        # Surfaces sub-capability flags (ARMNIGHT, ARMANNEX, …) consumed
        # by the resolver (`_COMMAND_REQUIRES` in resolver.py). Frozenset
        # starts empty; the first-refresh fetch is mandatory and
        # `UpdateFailed` is raised if it errors — no silent fallback.
        # The perimeter gate itself is NOT driven from here as of v0.9.4
        # (see alarm_partitions below + docs/findings/configrepouser-
        # partitions.md).
        self.active_services: frozenset[ServiceRequest] = frozenset()
        # Alarm partitions — populated alongside active_services on first
        # refresh. The HA entity calls
        # effective_family(panel, alarm_partitions) which gates `*PERI*`
        # commands on partition `02` (PERIMETRAL) `enterStates` being
        # non-empty. A PERI_CAPABLE model whose user lacks perimeter
        # permission gets demoted to INTERIOR_ONLY for arm-target
        # selection — otherwise the resolver would emit *PERI* commands
        # the panel rejects with error_code 101 / error_mpj_exception
        # (Issue #5, laurafabry SDVECU). Tuple starts empty (fail-secure:
        # no partitions → INTERIOR_ONLY).
        self.alarm_partitions: tuple[AlarmPartition, ...] = ()
        self._services_discovered: bool = False

        # Camera state — populated during first refresh
        self.camera_devices: list[CameraDevice] = []
        self._cameras_discovered = False
        self.camera_images: dict[str, bytes] = {}  # zone_id → JPEG bytes
        self.camera_timestamps: dict[str, str] = {}  # zone_id → timestamp
        self.camera_capturing: set[str] = set()  # zone_ids currently capturing
        self._capture_lock = asyncio.Lock()  # one capture at a time

        # Force-arm context — shared between alarm entity and force-arm buttons
        self.force_context: ForceArmContext | None = None

        # Updates-suppressed flag. True while an arm/disarm mutation is in
        # flight. Prevents a background poll from overwriting the ARMING /
        # DISARMING transition state with a stale snapshot of the panel
        # (the panel takes seconds to move, our poll is every 5s). Entered
        # via the `suppress_updates()` context manager — paired with the
        # entity's `_arm_lock` so the whole arm call is race-free end-to-end.
        self._updates_suppressed: bool = False

        # Disarm confirmation. A "D" polled while the client last saw an
        # armed state is held in `_pending_disarm` and published only if
        # a poll at least `disarm_confirm_delay` seconds later returns
        # "D" with the same timestampUpdate. Anything else discards it.
        self.disarm_confirm_delay: float = float(disarm_confirm_delay)
        self._pending_disarm: PendingDisarm | None = None
        self._disarm_recheck_unsub: Callable[[], None] | None = None
        self._clock: Callable[[], float] = hass.loop.time

        # Panel health. Set when an arm/disarm gets no answer from the
        # panel, or the wrong one; cleared by an operation answered with
        # its target state, or by an xSStatus timestampUpdate newer than
        # the problem. Rendered by the "panel unresponsive" binary sensor.
        self.panel_problem: PanelProblem | None = None
        self._utcnow: Callable[[], datetime] = dt_util.utcnow

        # Set by VerisureAlarmPanel.__init__ — used by force-arm buttons and
        # the perimeter switch
        self.alarm_entity: AlarmPanelHandle | None = None

        # Camera entity references — set by camera.async_setup_entry
        self.camera_entities: list[CameraRefreshable] = []

    async def async_shutdown(self) -> None:
        """Clean up entity references. Session managed by HA."""
        self._cancel_disarm_recheck()
        self.camera_entities.clear()
        self.alarm_entity = None
        await super().async_shutdown()

    @asynccontextmanager
    async def suppress_updates(self) -> AsyncGenerator[None]:
        """Suppress background polls while a mutation is in flight.

        Use with `async with` around arm/disarm calls — composable with
        the entity's arm-lock via `async with lock, coord.suppress_updates():`.
        While active, `_async_update_data` returns the cached snapshot
        instead of hitting the client — so a 5s-interval poll can't race
        the panel's multi-second transition and overwrite the ARMING /
        DISARMING placeholder state with stale data.

        Requires `self.data is not None` (first refresh already done).
        `async_config_entry_first_refresh()` runs in `async_setup_entry`
        before any entity exists, so this invariant holds by construction
        — anything else is a programming error.
        """
        # DataUpdateCoordinator types `self.data` as non-None, but in
        # practice it starts as None and only gets populated by the first
        # refresh. The check below is a real runtime invariant — pyright
        # sees HA's (optimistic) annotation and flags it as unnecessary.
        if self.data is None:  # type: ignore[reportUnnecessaryComparison]
            raise RuntimeError(
                "suppress_updates() called before first refresh — "
                "nothing to serve as cached snapshot"
            )
        if self._updates_suppressed:
            raise RuntimeError("suppress_updates() is not re-entrant")
        self._updates_suppressed = True
        try:
            yield
        finally:
            self._updates_suppressed = False

    def notify_camera_entities(self) -> None:
        """Notify camera entities that images have been updated."""
        for entity in self.camera_entities:
            entity.refresh_from_coordinator()

    # --- Arm / Disarm (with session recovery) ---

    async def async_arm(
        self,
        target: AlarmState,
        force_arming_remote_id: str | None = None,
        suid: str | None = None,
    ) -> ArmResult:
        """Arm the alarm with one retry on session expiry.

        Returns the panel's answer. Raises ArmingExceptionError,
        OperationFailedError, OperationTimeoutError, or VerisureError
        through to the caller. The outcome updates `panel_problem`.
        """
        operation = (
            PanelOperation.ARM if force_arming_remote_id is None else PanelOperation.FORCE_ARM
        )
        return await self._run_operation(
            operation,
            STATE_TO_PROTO[target],
            partial(
                self.client.arm,
                self.installation,
                target,
                force_arming_remote_id=force_arming_remote_id,
                suid=suid,
            ),
        )

    async def async_disarm(self) -> DisarmResult:
        """Disarm the alarm with one retry on session expiry.

        Returns the panel's answer. Raises OperationFailedError,
        OperationTimeoutError, or VerisureError through to the caller.
        The outcome updates `panel_problem`.
        """
        return await self._run_operation(
            PanelOperation.DISARM,
            ProtoCode.DISARMED,
            partial(self.client.disarm, self.installation),
        )

    async def _run_operation[R: (ArmResult, DisarmResult)](
        self,
        operation: PanelOperation,
        expected: ProtoCode,
        call: Callable[[], Awaitable[R]],
    ) -> R:
        """Send an arm/disarm, re-logging in once on session expiry.

        Returns the panel's answer or raises what the client raised.
        A timeout or a no-response refusal flags the panel unresponsive;
        an answer other than `expected` flags a state mismatch; the
        expected answer clears any flag. Every other error leaves it as
        it was: a panel that refuses a command is still answering.
        """
        try:
            try:
                result = await call()
            except SessionExpiredError:
                _LOGGER.info("Session expired during %s — re-authenticating", operation)
                await self.client.login()
                result = await call()
        except OperationTimeoutError:
            self._flag_panel_problem(PanelProblemReason.TIMEOUT, operation, expected, None)
            raise
        except OperationFailedError as err:
            if err.no_response:
                self._flag_panel_problem(PanelProblemReason.NO_RESPONSE, operation, expected, None)
            raise

        got = result.protom_response
        if got != expected.value:
            self._flag_panel_problem(PanelProblemReason.STATE_MISMATCH, operation, expected, got)
        elif self._clear_panel_problem(f"{operation} answered {got}"):
            self.async_update_listeners()
        return result

    def _flag_panel_problem(
        self,
        reason: PanelProblemReason,
        operation: PanelOperation,
        expected: ProtoCode,
        got: str | None,
    ) -> None:
        """Record that the panel did not answer `operation` as asked; notify listeners."""
        problem = PanelProblem(
            reason=reason,
            since=self._utcnow(),
            operation=operation,
            expected=expected,
            got=got,
        )
        _LOGGER.warning(
            "Panel unresponsive: %s %s (expected %s, got %s)",
            operation,
            reason,
            expected.value,
            got,
        )
        self.panel_problem = problem
        self.async_update_listeners()

    def _clear_panel_problem(self, why: str) -> bool:
        """Drop the panel problem. Returns whether there was one to drop."""
        problem = self.panel_problem
        if problem is None:
            return False
        _LOGGER.info(
            "Panel answering again (%s): clearing %s since %s",
            why,
            problem.reason,
            problem.since.isoformat(),
        )
        self.panel_problem = None
        return True

    def restore_panel_problem(self, problem: PanelProblem) -> None:
        """Carry a panel problem over a restart unless xSStatus moved on since.

        Called by the binary sensor with its restored state, after the
        first refresh. A problem seen live in this run is newer and wins.
        """
        if self.panel_problem is not None:
            return
        if self.data.timestamp > problem.since:
            _LOGGER.info(
                "Panel problem from before restart (%s since %s) dropped: "
                "xSStatus recorded %s since",
                problem.reason,
                problem.since.isoformat(),
                self.data.timestamp.isoformat(),
            )
            return
        _LOGGER.warning(
            "Panel unresponsive since %s (%s %s, restored)",
            problem.since.isoformat(),
            problem.operation,
            problem.reason,
        )
        self.panel_problem = problem

    async def _async_update_data(self) -> VerisureStatusData:
        """Poll xSStatus for current alarm state."""
        if self._updates_suppressed:
            # Mutation (arm/disarm) in flight — serve cached snapshot.
            # The invariant `self.data is not None` is enforced by
            # suppress_updates() itself.
            assert self.data is not None
            _LOGGER.debug("Poll suppressed — serving cached snapshot")
            return self.data
        try:
            status: GeneralStatus = await self.client.get_general_status(self.installation)
        except SessionExpiredError:
            _LOGGER.debug("Session expired, re-authenticating")
            try:
                await self.client.login()
                status = await self.client.get_general_status(self.installation)
            except (AuthenticationError, TwoFactorRequiredError) as err:
                raise ConfigEntryAuthFailed(f"Re-authentication failed: {err.message}") from err
            except (APIConnectionError, APIResponseError, WAFBlockedError) as err:
                # Transient network error during re-login must NOT bubble out
                # unhandled (DataUpdateCoordinator would log "Unexpected
                # error" and give up). It's also NOT a credential-fault —
                # mapping it to ConfigEntryAuthFailed would trigger HA's
                # re-auth dialog even though the user's creds are fine.
                # Treat as a transient update failure; the coordinator
                # retries on the next poll interval.
                raise UpdateFailed(f"Re-authentication network error: {err.message}") from err
        except (AuthenticationError, TwoFactorRequiredError) as err:
            raise ConfigEntryAuthFailed(err.message) from err
        except (APIConnectionError, APIResponseError, WAFBlockedError) as err:
            raise UpdateFailed(err.message) from err
        except UnexpectedStateError as err:
            _LOGGER.error("Unexpected alarm state: %s", err.proto_code)
            await self.hass.services.async_call(
                "persistent_notification",
                "create",
                {
                    "message": (
                        f"Your alarm reported unknown state code: **{err.proto_code}**. "
                        f"The alarm entity is now unavailable. "
                        f"Verify your alarm status through the Verisure app immediately."
                    ),
                    "title": "Verisure Italy — Unknown Alarm State",
                    "notification_id": f"{DOMAIN}.unknown_state",
                },
            )
            self.hass.bus.async_fire(
                f"{DOMAIN}_unknown_state",
                {
                    "proto_code": err.proto_code,
                    "installation": self.installation.number,
                },
            )
            raise UpdateFailed(err.message) from err
        except ValidationError as err:
            raise UpdateFailed(f"API response format changed: {err}") from err

        # Fetch active services on first successful refresh. Drives
        # effective_family() — must complete before any arm command, so
        # we fetch synchronously here rather than lazily on first arm.
        # If the fetch fails (network, schema drift, …), surface as
        # UpdateFailed: we cannot safely select arm targets without
        # knowing whether perimeter is provisioned.
        if not self._services_discovered:
            try:
                services = await self.client.get_services(self.installation)
            except (APIConnectionError, APIResponseError, WAFBlockedError) as err:
                raise UpdateFailed(f"Active-services fetch failed: {err.message}") from err
            except ValidationError as err:
                raise UpdateFailed(f"xSSrv schema drift: {err}") from err
            self.active_services = parse_active_services(services)
            self.alarm_partitions = self.client.cached_partitions(self.installation)
            self._services_discovered = True
            _LOGGER.info(
                "Active services on %s panel: %s",
                self.installation.panel,
                sorted(s.value for s in self.active_services),
            )

        # Discover camera devices on first successful refresh
        if not self._cameras_discovered:
            self._cameras_discovered = True
            try:
                self.camera_devices = await self.client.list_camera_devices(self.installation)
                _LOGGER.info(
                    "Discovered %d cameras: %s",
                    len(self.camera_devices),
                    ", ".join(c.name for c in self.camera_devices),
                )
            except (APIConnectionError, APIResponseError, WAFBlockedError) as err:
                _LOGGER.warning("Camera discovery failed: %s", err.message)
                self.camera_devices = []
            except ValidationError as err:
                # Upstream camera listing schema drift — log and carry on
                # with no cameras rather than crashing the alarm poll.
                _LOGGER.warning(
                    "Camera discovery returned a payload we can't parse: %s",
                    err,
                )
                self.camera_devices = []

        proto = parse_proto_code(status.status)
        if not self._may_publish(proto, status.timestamp_update):
            # Unconfirmed "D": keep serving the last confirmed snapshot.
            # The client's last proto is left untouched too, so an arm
            # or disarm in the meantime sends the real current state.
            # A held "D" implies a prior armed observation, hence data.
            assert self.data is not None
            return self.data
        alarm_state = PROTO_TO_STATE[proto]

        # A record newer than the problem means the panel reported to the
        # cloud after we saw it silent. Listeners hear it with this data.
        problem = self.panel_problem
        if problem is not None and status.timestamp_update > problem.since:
            self._clear_panel_problem(f"xSStatus recorded {status.timestamp_update.isoformat()}")

        # Keep the client's currentStatus in sync with passive polls,
        # so the first arm/disarm after startup sends the real proto code.
        self.client.set_last_proto(status.status)

        return VerisureStatusData(
            alarm_state=alarm_state,
            proto_code=proto,
            timestamp=status.timestamp_update,
            exceptions=status.exceptions or [],
        )

    def _may_publish(self, proto: ProtoCode, timestamp_update: datetime) -> bool:
        """Decide whether a polled proto code may be published now.

        Returns False while an externally-sourced "D" awaits
        confirmation. A "D" needs none when the client already tracks
        "D" (our own disarm command, or already disarmed) or has no
        observation yet (first refresh).
        """
        pending = self._pending_disarm
        if proto != ProtoCode.DISARMED:
            if pending is not None:
                _LOGGER.warning(
                    "Unconfirmed disarm discarded: panel reports %s "
                    "(timestampUpdate=%s) %.1fs after D (timestampUpdate=%s)",
                    proto.value,
                    timestamp_update,
                    self._clock() - pending.first_seen,
                    pending.timestamp_update,
                )
                self._clear_pending_disarm()
            return True

        prior = self.client.observed_proto()
        if prior is None or prior == ProtoCode.DISARMED:
            self._clear_pending_disarm()
            return True

        now = self._clock()
        if pending is None or pending.timestamp_update != timestamp_update:
            _LOGGER.info(
                "Unconfirmed disarm: D (timestampUpdate=%s) while last state %s "
                "— holding, recheck in %.0fs",
                timestamp_update,
                prior.value,
                self.disarm_confirm_delay,
            )
            self._pending_disarm = PendingDisarm(timestamp_update=timestamp_update, first_seen=now)
            self._schedule_disarm_recheck()
            return False

        elapsed = now - pending.first_seen
        if elapsed < self.disarm_confirm_delay:
            return False

        _LOGGER.info(
            "Disarm confirmed: D with same timestampUpdate=%s after %.1fs",
            timestamp_update,
            elapsed,
        )
        self._clear_pending_disarm()
        return True

    def _schedule_disarm_recheck(self) -> None:
        """Poll again once the confirmation delay has elapsed."""
        self._cancel_disarm_recheck()

        @callback
        def _on_recheck(_now: datetime) -> None:
            self._disarm_recheck_unsub = None
            self.hass.async_create_task(self.async_refresh(), "verisure_italy_disarm_recheck")

        self._disarm_recheck_unsub = async_call_later(
            self.hass, self.disarm_confirm_delay, _on_recheck
        )

    def _cancel_disarm_recheck(self) -> None:
        if self._disarm_recheck_unsub is not None:
            self._disarm_recheck_unsub()
            self._disarm_recheck_unsub = None

    def _clear_pending_disarm(self) -> None:
        self._pending_disarm = None
        self._cancel_disarm_recheck()

    async def async_capture_all_cameras(self) -> None:
        """Capture all cameras concurrently, staggered 0.5s apart.

        Uses a lock so only one capture round runs at a time.
        Cameras launch 0.5s apart to be polite to the API, but all
        run concurrently. Individual failures retry with backoff.
        """
        if not self.camera_devices:
            return

        if self._capture_lock.locked():
            _LOGGER.debug("Capture round already in progress, skipping")
            return

        async with self._capture_lock:
            _LOGGER.info(
                "Starting capture for %d cameras (2s stagger)",
                len(self.camera_devices),
            )

            async def _launch(camera: CameraDevice, delay: float) -> bool:
                if delay > 0:
                    await asyncio.sleep(delay)
                return await self.capture_single_camera(camera)

            results = await asyncio.gather(
                *(_launch(camera, i * 2.0) for i, camera in enumerate(self.camera_devices)),
                return_exceptions=True,
            )

            ok = 0
            for r in results:
                if r is True:
                    ok += 1
                elif isinstance(r, BaseException):
                    _LOGGER.error("Unexpected capture error: %s", r)
            fail = len(results) - ok
            _LOGGER.info("Capture round complete: %d ok, %d failed", ok, fail)

    async def async_refresh_all_thumbnails(self) -> None:
        """Passively refresh thumbnails from Verisure CDN. No panel ping.

        This is the camera equivalent of xSStatus — reads server-side cached
        images without creating timeline entries or app notifications.
        """
        if not self.camera_devices:
            return

        if self._capture_lock.locked():
            _LOGGER.debug("Active capture in progress, skipping thumbnail refresh")
            return

        async with self._capture_lock:
            for camera in self.camera_devices:
                await self._fetch_thumbnail(camera)

    async def capture_single_camera(self, camera: CameraDevice, _retries_left: int = 2) -> bool:
        """Capture a single camera image. Returns True on success.

        Uses capture_image for the thumbnail, then tries get_photo_images
        for a full-resolution version. Stores whichever is best.
        Retries with exponential backoff on failure.
        """
        self.camera_capturing.add(camera.zone_id)
        try:
            image_bytes = await self.client.capture_image(self.installation, camera)
        except (
            APIConnectionError,
            APIResponseError,
            WAFBlockedError,
            SessionExpiredError,
            OperationFailedError,
            OperationTimeoutError,
            ImageCaptureError,
        ) as err:
            self.camera_capturing.discard(camera.zone_id)
            if _retries_left > 0:
                backoff = 3 * (3 - _retries_left)  # 3s, 6s
                _LOGGER.info(
                    "Capture failed for %s: %s — retrying in %ds (%d left)",
                    camera.name,
                    err.message,
                    backoff,
                    _retries_left,
                )
                await asyncio.sleep(backoff)
                return await self.capture_single_camera(camera, _retries_left=_retries_left - 1)
            _LOGGER.warning(
                "Capture failed for %s: %s (no more retries)",
                camera.name,
                err.message,
            )
            return False

        try:
            now = datetime.now()  # local time — displayed on camera overlay
            self.camera_timestamps[camera.zone_id] = now.isoformat()
            self.camera_images[camera.zone_id] = await self.hass.async_add_executor_job(
                _overlay_text, image_bytes, camera.name, now
            )
            _LOGGER.info("Captured %s: %d bytes", camera.name, len(image_bytes))

            # Try to upgrade to full-resolution image (some panels have higher-res)
            await self._try_full_image(camera, now)
            return True
        finally:
            self.camera_capturing.discard(camera.zone_id)

    async def _try_full_image(self, camera: CameraDevice, timestamp: datetime) -> None:
        """Try to fetch full-res image using the latest thumbnail's id_signal."""
        try:
            thumbnail = await self.client.get_thumbnail(self.installation, camera)
        except (
            APIConnectionError,
            APIResponseError,
            WAFBlockedError,
            SessionExpiredError,
        ) as err:
            _LOGGER.debug("Thumbnail fetch failed for %s: %s", camera.name, err.message)
            return

        if not thumbnail.id_signal or not thumbnail.signal_type:
            return

        try:
            full_image = await self.client.get_photo_images(
                self.installation, thumbnail.id_signal, thumbnail.signal_type
            )
        except (
            APIConnectionError,
            APIResponseError,
            WAFBlockedError,
            SessionExpiredError,
        ) as err:
            _LOGGER.debug("Full image fetch failed for %s: %s", camera.name, err.message)
            return

        if full_image is not None and len(full_image) > len(
            self.camera_images.get(camera.zone_id, b"")
        ):
            self.camera_images[camera.zone_id] = await self.hass.async_add_executor_job(
                _overlay_text, full_image, camera.name, timestamp
            )
            _LOGGER.info(
                "Upgraded %s to full image: %d bytes",
                camera.name,
                len(full_image),
            )

    async def _fetch_thumbnail(self, camera: CameraDevice) -> None:
        """Fetch the latest cached thumbnail for a camera."""
        try:
            thumbnail = await self.client.get_thumbnail(self.installation, camera)
        except (
            APIConnectionError,
            APIResponseError,
            WAFBlockedError,
            SessionExpiredError,
        ) as err:
            _LOGGER.warning(
                "Thumbnail fetch failed for %s: %s",
                camera.name,
                err.message,
            )
            return

        if not thumbnail.image:
            return

        decoded = base64.b64decode(thumbnail.image)
        if len(decoded) < 2 or decoded[0] != 0xFF or decoded[1] != 0xD8:
            _LOGGER.warning("Thumbnail for %s is not valid JPEG", camera.name)
            return

        # Parse timestamp from API or use now
        if thumbnail.timestamp:
            try:
                ts = datetime.fromisoformat(thumbnail.timestamp)
            except ValueError:
                # Upstream API change or corrupt payload: overlay a clock
                # reading we CAN vouch for and surface the mismatch so
                # we notice it in logs instead of silently drifting.
                _LOGGER.warning(
                    "Thumbnail timestamp %r from %s is not ISO-8601; "
                    "overlaying local time instead",
                    thumbnail.timestamp,
                    camera.name,
                )
                ts = datetime.now()  # local time for overlay
            self.camera_timestamps[camera.zone_id] = thumbnail.timestamp
        else:
            ts = datetime.now()  # local time for overlay
            self.camera_timestamps[camera.zone_id] = ts.isoformat()

        self.camera_images[camera.zone_id] = await self.hass.async_add_executor_job(
            _overlay_text, decoded, camera.name, ts
        )
        _LOGGER.info("Loaded cached thumbnail for %s: %d bytes", camera.name, len(decoded))

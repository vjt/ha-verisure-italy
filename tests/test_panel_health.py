"""Panel unresponsive detection (docs/findings/panel-unresponsive.md).

The coordinator learns that the panel stopped answering only from the
answers to arm/disarm commands it already sends, and forgets it when an
operation is answered with its target state or xSStatus records
something newer. Mocks at the HTTP boundary: real client, real parsing,
real coordinator logic.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock

import jwt as pyjwt
import pytest
from aiohttp import ClientSession
from aioresponses import aioresponses

from custom_components.verisure_italy.coordinator import (
    PanelOperation,
    PanelProblem,
    PanelProblemReason,
    VerisureCoordinator,
    VerisureStatusData,
)
from verisure_italy.client import API_URL, VerisureClient
from verisure_italy.exceptions import (
    NO_RESPONSE_TO_REQUEST_MSG,
    OperationFailedError,
    OperationTimeoutError,
)
from verisure_italy.models import (
    PROTO_TO_STATE,
    STATE_TO_PROTO,
    AlarmPartition,
    AlarmState,
    Installation,
    InteriorMode,
    PerimeterMode,
    ProtoCode,
    ServiceRequest,
)

INSTALLATION = Installation(number="1234567", alias="Home", panel="SDVECU", type="home")

ARMED_AWAY = AlarmState(interior=InteriorMode.TOTAL, perimeter=PerimeterMode.ON)

# Shape of the incident in docs/findings/panel-unresponsive.md, on a
# synthetic clock: the operation came back one second after the record
# xSStatus then kept serving for hours.
DETECTED_AT = datetime(2026, 1, 1, 12, 0, 1, tzinfo=UTC)
STALE_RECORD_MS = "1767268800000"  # 12:00:00Z, one second before detection
SAME_INSTANT_MS = "1767268801000"  # 12:00:01Z, the detection instant itself
NEWER_RECORD_MS = "1767276000000"  # 14:00:00Z, the panel talked to the cloud again


def _jwt() -> str:
    exp = (datetime.now(tz=UTC) + timedelta(hours=1)).timestamp()
    return pyjwt.encode(
        {"exp": exp}, "test-secret-key-that-is-long-enough-for-hs256", algorithm="HS256"
    )


def _ms(value: str) -> datetime:
    return datetime.fromtimestamp(int(value) / 1000, tz=UTC)


@pytest.fixture
def mock_api():
    with aioresponses() as m:
        yield m


@pytest.fixture
async def client():
    """A logged-in client with the SDVECU services and perimeter partition cached."""
    async with ClientSession() as session:
        c = VerisureClient(
            username="test@test.it",
            password="password123",
            http_session=session,
            device_id="test-device-id",
            uuid="test-uuid-1234",
            id_device_indigitall="",
            poll_delay=0.0,
            poll_timeout=2.0,
        )
        c._auth_token = _jwt()
        c._auth_token_exp = datetime.now(tz=UTC) + timedelta(hours=1)
        c._login_timestamp = int(datetime.now().timestamp() * 1000)
        c._capabilities[INSTALLATION.number] = _jwt()
        c._capabilities_exp[INSTALLATION.number] = datetime.now(tz=UTC) + timedelta(hours=1)
        c._services_cache[INSTALLATION.number] = frozenset(
            {ServiceRequest.ARM, ServiceRequest.DARM, ServiceRequest.ARMNIGHT, ServiceRequest.EST}
        )
        c._partitions_cache[INSTALLATION.number] = (
            AlarmPartition(id="01", enterStates=("D",), leaveStates=("A",)),
            AlarmPartition(id="02", enterStates=("B", "A"), leaveStates=("D",)),
        )
        yield c


def _coordinator(
    client: VerisureClient, proto: ProtoCode, timestamp_ms: str
) -> VerisureCoordinator:
    """Coordinator whose last published xSStatus was `proto` at `timestamp_ms`."""
    coord = VerisureCoordinator.__new__(VerisureCoordinator)
    coord.client = client
    coord.installation = INSTALLATION
    coord.data = VerisureStatusData(
        alarm_state=PROTO_TO_STATE[proto],
        proto_code=proto,
        timestamp=_ms(timestamp_ms),
        exceptions=[],
    )
    coord.panel_problem = None
    coord._utcnow = lambda: DETECTED_AT
    coord.async_update_listeners = MagicMock()
    coord._updates_suppressed = False
    coord._pending_disarm = None
    coord._disarm_recheck_unsub = None
    coord._services_discovered = True
    coord._cameras_discovered = True
    coord.hass = MagicMock()
    coord._clock = lambda: 1000.0
    coord.disarm_confirm_delay = 5.0
    client.set_last_proto(proto.value)
    return coord


def _problem(reason: PanelProblemReason) -> PanelProblem:
    return PanelProblem(
        reason=reason,
        since=DETECTED_AT,
        operation=PanelOperation.DISARM,
        expected=ProtoCode.DISARMED,
        got=None,
    )


# --- Verisure responses, shapes as captured on SDVECU ---------------------


def _panel_accepted(operation: str) -> str:
    return json.dumps(
        {
            "data": {
                operation: {
                    "res": "OK",
                    "msg": "alarm-manager.processed.request",
                    "referenceId": "ref-redacted",
                }
            }
        }
    )


def _status_poll(
    operation: str,
    *,
    res: str,
    msg: str | None,
    proto: str | None,
    proto_date: str | None,
    error: dict[str, str] | None,
) -> str:
    return json.dumps(
        {
            "data": {
                operation: {
                    "res": res,
                    "msg": msg,
                    "numinst": None,
                    "protomResponse": proto,
                    "protomResponseDate": proto_date,
                    "requestId": "",
                    "error": error,
                }
            }
        }
    )


def _waiting(operation: str) -> str:
    return _status_poll(operation, res="WAIT", msg=None, proto=None, proto_date=None, error=None)


def _answered(operation: str, proto: ProtoCode) -> str:
    return _status_poll(
        operation,
        res="OK",
        msg="alarm-manager.processed.request",
        proto=proto.value,
        proto_date="2026-01-01T12:00:00Z",
        error=None,
    )


def _general_status(proto: ProtoCode, timestamp_ms: str) -> str:
    return json.dumps(
        {
            "data": {
                "xSStatus": {
                    "status": proto.value,
                    "timestampUpdate": timestamp_ms,
                    "exceptions": None,
                }
            }
        }
    )


# --- Operations ------------------------------------------------------------


class TestOperationOutcomes:
    async def test_no_response_disarm_flags_panel(self, mock_api, client):
        """20:32 sequence: DARM1 accepted, WAIT x3, then no response from the panel."""
        coord = _coordinator(client, ProtoCode.TOTAL, STALE_RECORD_MS)
        mock_api.post(API_URL, body=_panel_accepted("xSDisarmPanel"))
        for _ in range(3):
            mock_api.post(API_URL, body=_waiting("xSDisarmStatus"))
        mock_api.post(
            API_URL,
            body=_status_poll(
                "xSDisarmStatus",
                res="ERROR",
                msg=NO_RESPONSE_TO_REQUEST_MSG,
                proto=None,
                proto_date="2026-01-01T12:00:01Z",
                error=None,
            ),
        )

        with pytest.raises(OperationFailedError):
            await coord.async_disarm()

        assert coord.panel_problem == PanelProblem(
            reason=PanelProblemReason.NO_RESPONSE,
            since=DETECTED_AT,
            operation=PanelOperation.DISARM,
            expected=ProtoCode.DISARMED,
            got=None,
        )
        coord.async_update_listeners.assert_called()

    async def test_timeout_flags_panel(self, mock_api, client):
        coord = _coordinator(client, ProtoCode.DISARMED, STALE_RECORD_MS)
        client.set_poll_params(timeout=0.05, delay=0.0)
        mock_api.post(API_URL, body=_panel_accepted("xSArmPanel"))
        mock_api.post(API_URL, body=_waiting("xSArmStatus"), repeat=True)

        with pytest.raises(OperationTimeoutError):
            await coord.async_arm(ARMED_AWAY)

        assert coord.panel_problem is not None
        assert coord.panel_problem.reason == PanelProblemReason.TIMEOUT
        assert coord.panel_problem.operation == PanelOperation.ARM
        assert coord.panel_problem.expected == STATE_TO_PROTO[ARMED_AWAY]
        assert coord.panel_problem.got is None

    async def test_force_arm_outcome_is_labelled_force_arm(self, mock_api, client):
        coord = _coordinator(client, ProtoCode.DISARMED, STALE_RECORD_MS)
        client.set_poll_params(timeout=0.05, delay=0.0)
        mock_api.post(API_URL, body=_panel_accepted("xSArmPanel"))
        mock_api.post(API_URL, body=_waiting("xSArmStatus"), repeat=True)

        with pytest.raises(OperationTimeoutError):
            await coord.async_arm(
                ARMED_AWAY, force_arming_remote_id="ref-redacted", suid="suid-redacted"
            )

        assert coord.panel_problem is not None
        assert coord.panel_problem.operation == PanelOperation.FORCE_ARM

    async def test_success_with_another_state_flags_mismatch(self, mock_api, client):
        """First disarm of the incident: success reported, the cloud then held T."""
        coord = _coordinator(client, ProtoCode.TOTAL_PERIMETER, STALE_RECORD_MS)
        mock_api.post(API_URL, body=_panel_accepted("xSDisarmPanel"))
        mock_api.post(API_URL, body=_answered("xSDisarmStatus", ProtoCode.TOTAL))

        result = await coord.async_disarm()

        assert result.protom_response == ProtoCode.TOTAL.value
        assert coord.panel_problem == PanelProblem(
            reason=PanelProblemReason.STATE_MISMATCH,
            since=DETECTED_AT,
            operation=PanelOperation.DISARM,
            expected=ProtoCode.DISARMED,
            got=ProtoCode.TOTAL.value,
        )

    async def test_answered_operation_clears_problem(self, mock_api, client):
        coord = _coordinator(client, ProtoCode.TOTAL, STALE_RECORD_MS)
        coord.panel_problem = _problem(PanelProblemReason.NO_RESPONSE)
        mock_api.post(API_URL, body=_panel_accepted("xSDisarmPanel"))
        mock_api.post(API_URL, body=_answered("xSDisarmStatus", ProtoCode.DISARMED))

        await coord.async_disarm()

        assert coord.panel_problem is None
        coord.async_update_listeners.assert_called()

    async def test_answered_operation_without_problem_stays_clear(self, mock_api, client):
        coord = _coordinator(client, ProtoCode.DISARMED, STALE_RECORD_MS)
        mock_api.post(API_URL, body=_panel_accepted("xSArmPanel"))
        mock_api.post(API_URL, body=_answered("xSArmStatus", STATE_TO_PROTO[ARMED_AWAY]))

        await coord.async_arm(ARMED_AWAY)

        assert coord.panel_problem is None

    async def test_other_refusal_leaves_problem_untouched(self, mock_api, client):
        """A refusal the panel did answer is not evidence it went silent."""
        coord = _coordinator(client, ProtoCode.DISARMED, STALE_RECORD_MS)
        earlier = _problem(PanelProblemReason.TIMEOUT)
        coord.panel_problem = earlier
        mock_api.post(API_URL, body=_panel_accepted("xSArmPanel"))
        mock_api.post(
            API_URL,
            body=_status_poll(
                "xSArmStatus",
                res="ERROR",
                msg="alarm-manager.error_mpj_exception",
                proto=None,
                proto_date=None,
                error={"code": "101", "type": "BLOCKING"},
            ),
        )

        with pytest.raises(OperationFailedError):
            await coord.async_arm(ARMED_AWAY)

        assert coord.panel_problem is earlier

    async def test_other_refusal_does_not_flag(self, mock_api, client):
        coord = _coordinator(client, ProtoCode.DISARMED, STALE_RECORD_MS)
        mock_api.post(API_URL, body=_panel_accepted("xSArmPanel"))
        mock_api.post(
            API_URL,
            body=_status_poll(
                "xSArmStatus",
                res="ERROR",
                msg="alarm-manager.error_mpj_exception",
                proto=None,
                proto_date=None,
                error={"code": "101", "type": "BLOCKING"},
            ),
        )

        with pytest.raises(OperationFailedError):
            await coord.async_arm(ARMED_AWAY)

        assert coord.panel_problem is None


# --- xSStatus polls --------------------------------------------------------


class TestStatusRecordClears:
    async def test_record_older_than_problem_keeps_it(self, mock_api, client):
        """The cloud kept serving the record from before detection."""
        coord = _coordinator(client, ProtoCode.TOTAL, STALE_RECORD_MS)
        problem = _problem(PanelProblemReason.STATE_MISMATCH)
        coord.panel_problem = problem
        mock_api.post(API_URL, body=_general_status(ProtoCode.TOTAL, STALE_RECORD_MS))

        await coord._async_update_data()

        assert coord.panel_problem is problem

    async def test_record_at_detection_instant_keeps_it(self, mock_api, client):
        coord = _coordinator(client, ProtoCode.TOTAL, STALE_RECORD_MS)
        problem = _problem(PanelProblemReason.STATE_MISMATCH)
        coord.panel_problem = problem
        mock_api.post(API_URL, body=_general_status(ProtoCode.TOTAL, SAME_INSTANT_MS))

        await coord._async_update_data()

        assert coord.panel_problem is problem

    async def test_newer_record_clears_it(self, mock_api, client):
        coord = _coordinator(client, ProtoCode.TOTAL, STALE_RECORD_MS)
        coord.panel_problem = _problem(PanelProblemReason.NO_RESPONSE)
        mock_api.post(API_URL, body=_general_status(ProtoCode.DISARMED, NEWER_RECORD_MS))
        client.set_last_proto(ProtoCode.DISARMED.value)  # skip the phantom-disarm hold

        data = await coord._async_update_data()

        assert coord.panel_problem is None
        assert data.timestamp == _ms(NEWER_RECORD_MS)


# --- Restart ---------------------------------------------------------------


class TestRestore:
    async def test_restored_problem_kept_while_status_is_older(self, client):
        coord = _coordinator(client, ProtoCode.TOTAL, STALE_RECORD_MS)
        problem = _problem(PanelProblemReason.STATE_MISMATCH)

        coord.restore_panel_problem(problem)

        assert coord.panel_problem == problem

    async def test_restored_problem_dropped_when_status_moved_on(self, client):
        coord = _coordinator(client, ProtoCode.DISARMED, NEWER_RECORD_MS)

        coord.restore_panel_problem(_problem(PanelProblemReason.NO_RESPONSE))

        assert coord.panel_problem is None

    async def test_live_problem_wins_over_restored_one(self, client):
        coord = _coordinator(client, ProtoCode.TOTAL, STALE_RECORD_MS)
        live = _problem(PanelProblemReason.TIMEOUT)
        coord.panel_problem = live

        coord.restore_panel_problem(_problem(PanelProblemReason.NO_RESPONSE))

        assert coord.panel_problem is live

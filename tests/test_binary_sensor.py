"""Panel unresponsive binary sensor: rendering, translations, restart survival."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

from homeassistant.components.binary_sensor import BinarySensorDeviceClass
from homeassistant.helpers.restore_state import RestoredExtraData

from custom_components.verisure_italy.binary_sensor import VerisurePanelUnresponsiveSensor
from custom_components.verisure_italy.const import DOMAIN
from custom_components.verisure_italy.coordinator import (
    PanelOperation,
    PanelProblem,
    PanelProblemReason,
    VerisureCoordinator,
    VerisureStatusData,
)
from verisure_italy.models import PROTO_TO_STATE, Installation, ProtoCode

INTEGRATION_DIR = Path("custom_components/verisure_italy")

DETECTED_AT = datetime(2026, 1, 1, 12, 0, 1, tzinfo=UTC)
STALE_RECORD = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)
NEWER_RECORD = datetime(2026, 1, 1, 14, 0, 0, tzinfo=UTC)

PROBLEM = PanelProblem(
    reason=PanelProblemReason.STATE_MISMATCH,
    since=DETECTED_AT,
    operation=PanelOperation.DISARM,
    expected=ProtoCode.DISARMED,
    got=ProtoCode.TOTAL.value,
)


def _coordinator(record: datetime) -> VerisureCoordinator:
    """Coordinator after its first refresh, last xSStatus recorded at `record`."""
    coord = VerisureCoordinator.__new__(VerisureCoordinator)
    coord.installation = Installation(number="1234567", alias="Home", panel="SDVECU", type="home")
    coord.data = VerisureStatusData(
        alarm_state=PROTO_TO_STATE[ProtoCode.TOTAL],
        proto_code=ProtoCode.TOTAL,
        timestamp=record,
        exceptions=[],
    )
    coord.panel_problem = None
    coord.async_add_listener = MagicMock(return_value=MagicMock())
    return coord


def _sensor(coord: VerisureCoordinator) -> VerisurePanelUnresponsiveSensor:
    sensor = VerisurePanelUnresponsiveSensor(coord)
    sensor.async_write_ha_state = MagicMock()
    return sensor


class TestRendering:
    def test_off_without_problem(self):
        sensor = _sensor(_coordinator(STALE_RECORD))

        assert sensor.is_on is False
        assert sensor.extra_state_attributes == {}

    def test_on_with_problem_and_its_attributes(self):
        coord = _coordinator(STALE_RECORD)
        sensor = _sensor(coord)

        coord.panel_problem = PROBLEM
        sensor._handle_coordinator_update()

        assert sensor.is_on is True
        assert sensor.extra_state_attributes == {
            "reason": PROBLEM.reason.value,
            "since": PROBLEM.since.isoformat(),
            "operation": PROBLEM.operation.value,
            "expected": PROBLEM.expected.value,
            "got": PROBLEM.got,
        }
        sensor.async_write_ha_state.assert_called()

    def test_off_again_when_cleared(self):
        coord = _coordinator(STALE_RECORD)
        coord.panel_problem = PROBLEM
        sensor = _sensor(coord)

        coord.panel_problem = None
        sensor._handle_coordinator_update()

        assert sensor.is_on is False
        assert sensor.extra_state_attributes == {}

    def test_problem_device_class_and_stable_unique_id(self):
        coord = _coordinator(STALE_RECORD)
        sensor = _sensor(coord)

        assert sensor.device_class == BinarySensorDeviceClass.PROBLEM
        assert sensor.unique_id == f"{DOMAIN}_{coord.installation.number}_panel_unresponsive"


class TestTranslations:
    def _entry(self) -> dict[str, dict[str, dict[str, str]]]:
        strings = json.loads((INTEGRATION_DIR / "strings.json").read_text())
        sensor = _sensor(_coordinator(STALE_RECORD))
        return strings["entity"]["binary_sensor"][sensor.translation_key]

    def test_name_translated(self):
        assert self._entry()["name"]

    def test_every_reason_translated(self):
        states = self._entry()["state_attributes"]["reason"]["state"]
        assert set(states) == {r.value for r in PanelProblemReason}

    def test_every_operation_translated(self):
        states = self._entry()["state_attributes"]["operation"]["state"]
        assert set(states) == {o.value for o in PanelOperation}


class TestRestart:
    async def _restart(
        self, before: VerisurePanelUnresponsiveSensor, record: datetime
    ) -> tuple[VerisureCoordinator, VerisurePanelUnresponsiveSensor]:
        """Persist `before` the way RestoreEntity does, add a fresh sensor."""
        stored = json.loads(json.dumps(before.extra_restore_state_data.as_dict()))
        coord = _coordinator(record)
        after = _sensor(coord)
        after.async_get_last_extra_data = AsyncMock(return_value=RestoredExtraData(stored))
        await after.async_added_to_hass()
        return coord, after

    async def test_problem_survives_restart(self):
        coord = _coordinator(STALE_RECORD)
        coord.panel_problem = PROBLEM
        before = _sensor(coord)

        coord_after, after = await self._restart(before, STALE_RECORD)

        assert coord_after.panel_problem == PROBLEM
        assert after.is_on is True

    async def test_problem_dropped_when_status_moved_on_during_restart(self):
        coord = _coordinator(STALE_RECORD)
        coord.panel_problem = PROBLEM
        before = _sensor(coord)

        coord_after, after = await self._restart(before, NEWER_RECORD)

        assert coord_after.panel_problem is None
        assert after.is_on is False

    async def test_no_problem_survives_as_no_problem(self):
        before = _sensor(_coordinator(STALE_RECORD))

        coord_after, after = await self._restart(before, STALE_RECORD)

        assert coord_after.panel_problem is None
        assert after.is_on is False

    async def test_first_start_without_stored_state(self):
        coord = _coordinator(STALE_RECORD)
        sensor = _sensor(coord)
        sensor.async_get_last_extra_data = AsyncMock(return_value=None)

        await sensor.async_added_to_hass()

        assert coord.panel_problem is None
        assert sensor.is_on is False

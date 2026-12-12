"""Perimeter switch: availability gate, state rendering, delegation."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.exceptions import HomeAssistantError

from custom_components.verisure_italy.switch import VerisurePerimeterSwitch, async_setup_entry
from verisure_italy.models import PROTO_TO_STATE, AlarmPartition, Installation, ProtoCode

_FULL = AlarmPartition.model_validate({"id": "02", "enterStates": ("01",), "leaveStates": ("01",)})
_EMPTY = AlarmPartition.model_validate({"id": "02", "enterStates": (), "leaveStates": ()})


def _coordinator(proto: ProtoCode, panel: str, partitions: tuple[AlarmPartition, ...]):
    coord = MagicMock()
    coord.installation = Installation(number="1234567", alias="Home", panel=panel, type="home")
    coord.alarm_partitions = partitions
    coord.data.alarm_state = PROTO_TO_STATE[proto]
    return coord


async def _setup(coord) -> list:
    added: list = []
    entry = MagicMock()
    entry.runtime_data = coord
    await async_setup_entry(MagicMock(), entry, lambda ents: added.extend(ents))
    return added


class TestAvailabilityGate:
    async def test_created_with_perimeter_permission(self):
        added = await _setup(_coordinator(ProtoCode.DISARMED, "SDVECU", (_FULL,)))
        assert len(added) == 1

    async def test_not_created_without_partition_permission(self):
        assert await _setup(_coordinator(ProtoCode.DISARMED, "SDVECU", (_EMPTY,))) == []

    async def test_not_created_on_interior_only_model(self):
        assert await _setup(_coordinator(ProtoCode.DISARMED, "SDVFAST", ())) == []


class TestState:
    @pytest.mark.parametrize(
        ("proto", "expected"),
        [
            (ProtoCode.DISARMED, False),
            (ProtoCode.PERIMETER_ONLY, True),
            (ProtoCode.PARTIAL, False),
            (ProtoCode.PARTIAL_PERIMETER, True),
            (ProtoCode.TOTAL, False),
            (ProtoCode.TOTAL_PERIMETER, True),
        ],
    )
    def test_is_on_follows_perimeter_axis(self, proto, expected):
        switch = VerisurePerimeterSwitch(_coordinator(proto, "SDVECU", (_FULL,)))
        assert switch.is_on is expected


class TestDelegation:
    async def test_turn_on_and_off_call_alarm_entity(self):
        coord = _coordinator(ProtoCode.DISARMED, "SDVECU", (_FULL,))
        coord.alarm_entity.async_perimeter_arm = AsyncMock()
        coord.alarm_entity.async_perimeter_disarm = AsyncMock()
        switch = VerisurePerimeterSwitch(coord)

        await switch.async_turn_on()
        await switch.async_turn_off()

        coord.alarm_entity.async_perimeter_arm.assert_awaited_once()
        coord.alarm_entity.async_perimeter_disarm.assert_awaited_once()

    async def test_no_alarm_entity_raises(self):
        coord = _coordinator(ProtoCode.DISARMED, "SDVECU", (_FULL,))
        coord.alarm_entity = None
        with pytest.raises(HomeAssistantError):
            await VerisurePerimeterSwitch(coord).async_turn_on()

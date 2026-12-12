"""Perimeter switch for Verisure Italy.

Mirrors the "Perimeter Alarm" section of the Verisure app, independent of
the interior alarm panel. Only created on installs whose user may arm the
perimeter (effective family PERI_CAPABLE). Every operation is delegated to
the alarm entity so the arm lock, audit trail and error handling are one
code path.
"""

from __future__ import annotations

import logging
from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from verisure_italy.models import PanelFamily, PerimeterMode, effective_family

from . import VerisureConfigEntry
from .const import DOMAIN
from .coordinator import AlarmPanelHandle, VerisureCoordinator

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: VerisureConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the perimeter switch when this account may control the perimeter."""
    coordinator = config_entry.runtime_data
    family = effective_family(coordinator.installation.panel, coordinator.alarm_partitions)
    if family != PanelFamily.PERI_CAPABLE:
        _LOGGER.debug("No perimeter switch: effective family is %s", family)
        return
    async_add_entities([VerisurePerimeterSwitch(coordinator)])


class VerisurePerimeterSwitch(  # type: ignore[reportIncompatibleVariableOverride]
    CoordinatorEntity[VerisureCoordinator], SwitchEntity
):
    """On = perimeter armed (proto E, B or A)."""

    _attr_has_entity_name = True
    _attr_icon = "mdi:shield-home-outline"
    _attr_name = "Perimeter"

    def __init__(self, coordinator: VerisureCoordinator) -> None:
        super().__init__(coordinator)
        inst = coordinator.installation
        self._attr_unique_id = f"{DOMAIN}_{inst.number}_perimeter"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, inst.number)})

    @property
    def is_on(self) -> bool:  # type: ignore[override]
        return self.coordinator.data.alarm_state.perimeter == PerimeterMode.ON

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._alarm().async_perimeter_arm()

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._alarm().async_perimeter_disarm()

    def _alarm(self) -> AlarmPanelHandle:
        alarm = self.coordinator.alarm_entity
        if alarm is None:
            raise HomeAssistantError("Perimeter switch used but alarm entity not registered")
        return alarm

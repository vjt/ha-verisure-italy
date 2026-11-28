"""Binary sensor for Verisure Italy — panel unresponsive."""

from __future__ import annotations

from typing import Any

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import ExtraStoredData, RestoreEntity
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from pydantic import BaseModel, ConfigDict

from . import VerisureConfigEntry
from .const import DOMAIN
from .coordinator import PanelProblem, VerisureCoordinator


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: VerisureConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the panel unresponsive sensor from a config entry."""
    async_add_entities([VerisurePanelUnresponsiveSensor(config_entry.runtime_data)])


class StoredPanelProblem(BaseModel):
    """What the sensor keeps across a Home Assistant restart."""

    model_config = ConfigDict(frozen=True)

    problem: PanelProblem | None


class PanelProblemExtraData(ExtraStoredData):
    """RestoreEntity carrier for a StoredPanelProblem."""

    def __init__(self, stored: StoredPanelProblem) -> None:
        self.stored = stored

    def as_dict(self) -> dict[str, Any]:
        """JSON-serialisable form, parsed back by StoredPanelProblem."""
        return self.stored.model_dump(mode="json")


# Same CoordinatorEntity / platform-entity _attr_* variance clash as the
# other platforms: C3 linearization resolves it at runtime, pyright strict
# cannot see it.
class VerisurePanelUnresponsiveSensor(  # type: ignore[reportIncompatibleVariableOverride]
    CoordinatorEntity[VerisureCoordinator], BinarySensorEntity, RestoreEntity
):
    """On while the panel is not answering the cloud.

    Renders `VerisureCoordinator.panel_problem`, which only the answers to
    our own arm/disarm commands and the xSStatus polls feed. Survives a
    restart unless xSStatus has recorded something newer meanwhile.
    """

    _attr_has_entity_name = True
    _attr_translation_key = "panel_unresponsive"
    _attr_device_class = BinarySensorDeviceClass.PROBLEM

    def __init__(self, coordinator: VerisureCoordinator) -> None:
        super().__init__(coordinator)
        inst = coordinator.installation
        self._attr_unique_id = f"{DOMAIN}_{inst.number}_panel_unresponsive"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, inst.number)})
        self._update_from_coordinator()

    async def async_added_to_hass(self) -> None:
        """Hand the problem stored before the restart to the coordinator."""
        await super().async_added_to_hass()
        extra = await self.async_get_last_extra_data()
        if extra is not None:
            stored = StoredPanelProblem.model_validate(extra.as_dict())
            if stored.problem is not None:
                self.coordinator.restore_panel_problem(stored.problem)
        self._update_from_coordinator()

    @property
    def extra_restore_state_data(self) -> PanelProblemExtraData:
        """The current problem, for RestoreEntity to persist."""
        return PanelProblemExtraData(StoredPanelProblem(problem=self.coordinator.panel_problem))

    @callback
    def _handle_coordinator_update(self) -> None:
        self._update_from_coordinator()
        super()._handle_coordinator_update()

    def _update_from_coordinator(self) -> None:
        problem = self.coordinator.panel_problem
        self._attr_is_on = problem is not None
        if problem is None:
            self._attr_extra_state_attributes = {}
            return
        self._attr_extra_state_attributes = {
            "reason": problem.reason.value,
            "since": problem.since.isoformat(),
            "operation": problem.operation.value,
            "expected": problem.expected.value,
            "got": problem.got,
        }

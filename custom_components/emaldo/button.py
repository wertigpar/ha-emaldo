"""Button entities for Emaldo."""

from __future__ import annotations

from typing import Any

from homeassistant.components.button import ButtonEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .schedule_coordinator import EmaldoScheduleCoordinator
from .services import SERVICE_EXPORT_CLOUD_IDENTITY


def _uid_base(coordinator: Any) -> str:
    """Return stable UID base (legacy for primary, device-scoped for fan-out)."""
    if getattr(coordinator, "_legacy_uid_mode", False):
        return coordinator.home_id
    return coordinator.device_id or coordinator.home_id


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Emaldo button entities from a config entry."""
    data = hass.data[DOMAIN][entry.entry_id]
    async_add_entities(
        EmaldoExportCloudIdentityButton(item["schedule"])
        for item in data.get("devices") or [data]
    )


class EmaldoExportCloudIdentityButton(
    CoordinatorEntity[EmaldoScheduleCoordinator], ButtonEntity
):
    """Save the battery's cloud-issued identity to a private file.

    The identity can only be obtained while Emaldo's cloud exists; the file is
    what a local takeover needs if the cloud goes away.
    """

    _attr_has_entity_name = True
    _attr_translation_key = "export_cloud_identity"
    _attr_icon = "mdi:shield-key"
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator: EmaldoScheduleCoordinator) -> None:
        """Initialise the button."""
        super().__init__(coordinator)
        self._attr_unique_id = f"{_uid_base(coordinator)}_export_cloud_identity"

    @property
    def device_info(self) -> DeviceInfo:
        """Return device info."""
        c = self.coordinator
        return DeviceInfo(
            identifiers={(DOMAIN, c.device_id or c.home_id)},
            name=c.device_name or "Emaldo Battery",
            manufacturer="Emaldo",
            model=c.device_model,
        )

    async def async_press(self) -> None:
        """Run the export for this battery."""
        data = {"device_id": self.coordinator.device_id} if self.coordinator.device_id else {}
        await self.hass.services.async_call(
            DOMAIN, SERVICE_EXPORT_CLOUD_IDENTITY, data, blocking=True
        )

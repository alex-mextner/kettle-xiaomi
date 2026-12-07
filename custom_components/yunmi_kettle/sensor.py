"""Sensors: current water temperature and status."""
from __future__ import annotations

from datetime import datetime

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity, SensorStateClass
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory, UnitOfTemperature
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN, STATUS_NAMES
from .entity import YunmiKettleEntity


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, add: AddEntitiesCallback) -> None:
    coordinator = hass.data[DOMAIN][entry.entry_id]
    add([
        KettleTemp(coordinator), KettleStatus(coordinator), KettleKeepwarmTarget(coordinator),
        KettleRaw(coordinator, "err_state", "mdi:alert-circle-outline"),
        KettleRaw(coordinator, "keepwarm_mode", "mdi:thermometer-lines"),
        KettleRaw(coordinator, "keepwarm_remaining", "mdi:timer-outline"),
        KettleLastRead(coordinator),
    ])


class KettleTemp(YunmiKettleEntity, SensorEntity):
    _attr_translation_key = "current_temp"
    _attr_device_class = SensorDeviceClass.TEMPERATURE
    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, coordinator) -> None:
        super().__init__(coordinator, "current_temp")

    @property
    def native_value(self) -> int | None:
        return (self.coordinator.data or {}).get("current_temp")


class KettleStatus(YunmiKettleEntity, SensorEntity):
    _attr_translation_key = "status"
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = list(STATUS_NAMES.values())

    def __init__(self, coordinator) -> None:
        super().__init__(coordinator, "status")

    @property
    def native_value(self) -> str | None:
        return STATUS_NAMES.get((self.coordinator.data or {}).get("status"))


class KettleKeepwarmTarget(YunmiKettleEntity, SensorEntity):
    """The temperature the kettle will keep warm at = the active profile's preset.
    Read-only; edit it via the per-profile temperature numbers + the profile select."""

    _attr_translation_key = "keepwarm_target"
    _attr_device_class = SensorDeviceClass.TEMPERATURE
    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
    _attr_icon = "mdi:target"

    def __init__(self, coordinator) -> None:
        super().__init__(coordinator, "keepwarm_target")

    @property
    def native_value(self) -> int | None:
        return (self.coordinator.data or {}).get("profile_temp")


class KettleRaw(YunmiKettleEntity, SensorEntity):
    """Raw device value (diagnostic): err-state bitmask, keep-warm mode, keep-warm time."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator, key: str, icon: str) -> None:
        super().__init__(coordinator, key)
        self._key = key
        self._attr_translation_key = key
        self._attr_icon = icon

    @property
    def native_value(self) -> int | None:
        return (self.coordinator.data or {}).get(self._key)


class KettleLastRead(YunmiKettleEntity, SensorEntity):
    """When the kettle last answered with a real temperature reading (not a carried-over value)."""

    _attr_translation_key = "last_read"
    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator) -> None:
        super().__init__(coordinator, "last_read")

    @property
    def available(self) -> bool:
        # Stays available through outages: the point is to show how old the last real reading is.
        return True

    @property
    def native_value(self) -> datetime | None:
        return (self.coordinator.data or {}).get("fresh_at")

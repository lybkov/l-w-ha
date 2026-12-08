from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from homeassistant.components.sensor import (
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import LuxWaterCoordinator


@dataclass(frozen=True, kw_only=True)
class LuxWaterSensorDescription(SensorEntityDescription):
    value_key: str


SENSORS: tuple[LuxWaterSensorDescription, ...] = (
    LuxWaterSensorDescription(
        key="status",
        translation_key="status",
        icon="mdi:state-machine",
        value_key="status",
    ),
    LuxWaterSensorDescription(
        key="last_order",
        translation_key="last_order",
        icon="mdi:receipt-text",
        value_key="last_order_id",
    ),
    LuxWaterSensorDescription(
        key="last_order_date",
        translation_key="last_order_date",
        icon="mdi:clock-outline",
        value_key="last_order_date",
    ),
    LuxWaterSensorDescription(
        key="delivery_date",
        translation_key="delivery_date",
        icon="mdi:calendar-today",
        value_key="delivery_date",
    ),
    LuxWaterSensorDescription(
        key="order_price",
        translation_key="order_price",
        icon="mdi:currency-rub",
        native_unit_of_measurement="₽",
        value_key="order_price",
    ),
    LuxWaterSensorDescription(
        key="notification_status",
        translation_key="notification_status",
        icon="mdi:bell-check",
        value_key="notification_status",
    ),
    LuxWaterSensorDescription(
        key="notification_queue",
        translation_key="notification_queue",
        icon="mdi:tray-full",
        state_class=SensorStateClass.MEASUREMENT,
        value_key="notification_queue",
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator: LuxWaterCoordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_entities(
        LuxWaterSensor(coordinator, entry, desc) for desc in SENSORS
    )


class LuxWaterSensor(CoordinatorEntity[LuxWaterCoordinator], SensorEntity):
    entity_description: LuxWaterSensorDescription
    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: LuxWaterCoordinator,
        entry: ConfigEntry,
        description: LuxWaterSensorDescription,
    ) -> None:
        super().__init__(coordinator)
        self.entity_description = description
        self._attr_unique_id = f"{entry.entry_id}_{description.key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name="Lux Water",
            manufacturer="Люкс Вода",
        )

    @property
    def native_value(self) -> Any:
        if not self.coordinator.data:
            return None
        return self.coordinator.data.get(self.entity_description.value_key)

from __future__ import annotations

from homeassistant.components import persistent_notification
from homeassistant.components.button import ButtonEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .coordinator import LuxWaterCoordinator


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator: LuxWaterCoordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_entities([
        LuxWaterOrderButton(coordinator, entry),
        LuxWaterTestNotificationButton(coordinator, entry),
    ])


class LuxWaterBaseButton(ButtonEntity):
    _attr_has_entity_name = True

    def __init__(self, coordinator: LuxWaterCoordinator, entry: ConfigEntry) -> None:
        self.coordinator = coordinator
        self._entry = entry
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name="Lux Water",
            manufacturer="Люкс Вода",
        )


class LuxWaterOrderButton(LuxWaterBaseButton):
    _attr_translation_key = "order"
    _attr_icon = "mdi:water"

    def __init__(self, coordinator: LuxWaterCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{entry.entry_id}_order"

    async def async_press(self) -> None:
        await self.coordinator.async_place_order()


class LuxWaterTestNotificationButton(LuxWaterBaseButton):
    _attr_translation_key = "test_notification"
    _attr_icon = "mdi:bell-ring"

    def __init__(self, coordinator: LuxWaterCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{entry.entry_id}_test_notification"

    async def async_press(self) -> None:
        ok, detail = await self.coordinator.notifier.async_send_test()
        title = "Lux Water: Тест уведомления My"
        message = (
            "Тестовое уведомление поставлено в очередь отправки My."
            if ok
            else f"Ошибка отправки тестового уведомления: {detail}"
        )
        try:
            persistent_notification.async_create(
                self.hass,
                message,
                title=title,
                notification_id=f"{DOMAIN}_{self._entry.entry_id}_test_notification",
            )
        except Exception:
            pass

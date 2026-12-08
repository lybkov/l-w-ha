from __future__ import annotations

import asyncio
from types import MappingProxyType
from typing import Any

import httpx
import pytest
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import entity_registry as er

from custom_components.lux_water.const import (
    CONF_ADDRESS_ID,
    CONF_ADDRESS_NAME,
    CONF_COMMENT,
    CONF_CONFIRMATION_DEVICE,
    CONF_LOGIN,
    CONF_MY_ENABLED,
    CONF_MY_EVENTS,
    CONF_MY_TOKEN,
    CONF_MY_URL,
    CONF_PASSWORD,
    CONF_REQUIRE_CONFIRMATION,
    CONFIRMATION_TIMEOUT_SECONDS,
    DEFAULT_MY_EVENTS,
    DEFAULT_REQUIRE_CONFIRMATION,
    DOMAIN,
    EVENT_ORDER_SUCCESS,
    STATUS_AWAITING_CONFIRMATION,
    STATUS_READY,
    STATUS_UNCERTAIN,
)
from custom_components.lux_water.coordinator import (
    ACTION_CANCEL_PREFIX,
    ACTION_CONFIRM_PREFIX,
    LuxWaterCoordinator,
)
from tests.conftest import LuxWaterMockServer, make_matching_order


def _patch_lux_api(monkeypatch: pytest.MonkeyPatch, mock: LuxWaterMockServer) -> None:
    from custom_components.lux_water import api as api_mod

    orig_init = api_mod.LuxWaterApi.__init__

    def patched_init(self: api_mod.LuxWaterApi) -> None:
        orig_init(self)
        self._client = httpx.AsyncClient(
            verify=True,
            timeout=30.0,
            follow_redirects=False,
            transport=httpx.MockTransport(mock.handler),
            event_hooks={"request": [self._guard_request]},
        )

    monkeypatch.setattr(api_mod.LuxWaterApi, "__init__", patched_init)


def _register_notify_recorder(hass: HomeAssistant, service_name: str = "mobile_app_iphone") -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []

    async def _handler(call: ServiceCall) -> None:
        calls.append({"service": service_name, "data": dict(call.data)})

    hass.services.async_register("notify", service_name, _handler)
    return calls


def _make_entry(
    entry_id: str = "conf-1",
    require_confirmation: bool | None = None,
    my_enabled: bool = False,
    confirmation_device: str | None = "mobile_app_iphone",
) -> ConfigEntry:
    options: dict[str, Any] = {}
    if require_confirmation is not None:
        options[CONF_REQUIRE_CONFIRMATION] = require_confirmation
    if require_confirmation and confirmation_device:
        options[CONF_CONFIRMATION_DEVICE] = confirmation_device
    return ConfigEntry(
        version=2,
        minor_version=1,
        domain=DOMAIN,
        title="Lux Water",
        data={
            CONF_LOGIN: "user@example.com",
            CONF_PASSWORD: "secret",
            CONF_ADDRESS_ID: "101",
            CONF_ADDRESS_NAME: "г. Екатеринбург, ул. Ленина, д. 1",
            CONF_COMMENT: "Позвоните перед доставкой",
            CONF_MY_ENABLED: my_enabled,
            CONF_MY_URL: "https://my.example.com/notify",
            CONF_MY_TOKEN: "tok",
            CONF_MY_EVENTS: list(DEFAULT_MY_EVENTS),
        },
        source="user",
        options=options,
        unique_id="user@example.com",
        entry_id=entry_id,
        discovery_keys=MappingProxyType({}),
        subentries_data=None,
    )


@pytest.mark.asyncio
async def test_default_confirmation_off_and_options_flow_persistence(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert DEFAULT_REQUIRE_CONFIRMATION is False
    assert CONFIRMATION_TIMEOUT_SECONDS == 300

    mock = LuxWaterMockServer()
    _patch_lux_api(monkeypatch, mock)
    _register_notify_recorder(hass)

    entry = _make_entry(entry_id="opt-conf-1")
    await hass.config_entries.async_add(entry)
    assert entry.state == ConfigEntryState.LOADED

    opt_res = await hass.config_entries.options.async_init(entry.entry_id)
    assert opt_res["type"] == FlowResultType.FORM
    schema_keys = {str(k) for k in opt_res["data_schema"].schema}
    assert CONF_REQUIRE_CONFIRMATION in schema_keys
    assert CONF_CONFIRMATION_DEVICE not in schema_keys

    opt_res = await hass.config_entries.options.async_configure(
        opt_res["flow_id"],
        {
            CONF_LOGIN: "user@example.com",
            CONF_PASSWORD: "secret",
            CONF_ADDRESS_ID: "101",
            CONF_COMMENT: "Позвоните перед доставкой",
            CONF_REQUIRE_CONFIRMATION: True,
            CONF_MY_ENABLED: False,
            CONF_MY_URL: "https://my.example.com/notify",
            CONF_MY_TOKEN: "",
            CONF_MY_EVENTS: list(DEFAULT_MY_EVENTS),
        },
    )
    assert opt_res["type"] == FlowResultType.FORM
    assert opt_res["step_id"] == "confirmation_device"

    opt_res = await hass.config_entries.options.async_configure(
        opt_res["flow_id"],
        {CONF_CONFIRMATION_DEVICE: "mobile_app_iphone"},
    )
    assert opt_res["type"] == FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()

    assert entry.options[CONF_REQUIRE_CONFIRMATION] is True
    assert entry.options[CONF_CONFIRMATION_DEVICE] == "mobile_app_iphone"
    coord = hass.data[DOMAIN][entry.entry_id]
    assert coord._cfg()[CONF_REQUIRE_CONFIRMATION] is True
    assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.asyncio
async def test_order_without_confirmation_no_iphone_prompt_and_siri_button(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    mock = LuxWaterMockServer()
    mock.orders = []
    mock.on_submit = lambda m: m.orders.append(make_matching_order("9001"))
    _patch_lux_api(monkeypatch, mock)
    notify_calls = _register_notify_recorder(hass)

    entry = _make_entry(entry_id="no-conf-1", require_confirmation=False, my_enabled=True)
    await hass.config_entries.async_add(entry)
    coord = hass.data[DOMAIN][entry.entry_id]

    my_events: list[dict[str, Any]] = []
    coord.notifier._client = httpx.AsyncClient(
        verify=True,
        timeout=15.0,
        follow_redirects=False,
        transport=httpx.MockTransport(
            lambda req: (
                my_events.append(json_loads(req)) or httpx.Response(200, json={"ok": True})
            )
        ),
    )

    reg = er.async_get(hass)
    order_btn = next(
        e for e in er.async_entries_for_config_entry(reg, entry.entry_id)
        if e.unique_id == f"{entry.entry_id}_order"
    )
    await hass.services.async_call("button", "press", {"entity_id": order_btn.entity_id}, blocking=True)
    for _ in range(20):
        if any(e.get("id") == "lux-water-order-9001-success" for e in my_events):
            break
        await asyncio.sleep(0.02)

    assert notify_calls == []
    assert coord.data["status"] == STATUS_READY
    assert coord.data["last_order_id"] == "9001"
    assert mock.post_make_count == 1
    assert any(e.get("id") == "lux-water-order-9001-success" for e in my_events)
    assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.asyncio
async def test_confirmation_flow_confirm_duplicate_and_wrong_id(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    mock = LuxWaterMockServer()
    mock.orders = []
    mock.on_submit = lambda m: m.orders.append(make_matching_order("9002"))
    _patch_lux_api(monkeypatch, mock)
    notify_calls = _register_notify_recorder(hass)

    entry = _make_entry(entry_id="conf-flow-1", require_confirmation=True)
    await hass.config_entries.async_add(entry)
    coord: LuxWaterCoordinator = hass.data[DOMAIN][entry.entry_id]

    await coord.async_place_order()
    assert coord.data["status"] == STATUS_AWAITING_CONFIRMATION
    assert mock.calls == []
    assert len(notify_calls) == 1

    payload = notify_calls[0]["data"]
    assert payload["title"] == "Люкс Вода — подтвердите заказ"
    assert "2 бутылки воды (19 л)" in payload["message"]
    actions = payload["data"]["actions"]
    confirm_action = actions[0]["action"]
    assert confirm_action.startswith(ACTION_CONFIRM_PREFIX)
    op_id = confirm_action[len(ACTION_CONFIRM_PREFIX):]

    # Repeated button press while confirmation is active must not send a second notification
    await coord.async_place_order()
    assert len(notify_calls) == 1
    assert mock.calls == []

    # Wrong operation_id must be ignored
    assert await coord.async_confirm_order("wrong-op-id") is False
    assert mock.post_make_count == 0

    # Valid mobile_app_notification_action triggers order placement
    hass.bus.async_fire("mobile_app_notification_action", {"action": confirm_action})
    await hass.async_block_till_done()

    assert coord.data["status"] == STATUS_READY
    assert coord.data["last_order_id"] == "9002"
    assert mock.post_make_count == 1

    # Repeated confirmation for already-used operation_id must be ignored
    assert await coord.async_confirm_order(op_id) is False
    assert mock.post_make_count == 1
    assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.asyncio
async def test_confirmation_cancel_does_not_touch_cart_or_create_order(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    mock = LuxWaterMockServer()
    _patch_lux_api(monkeypatch, mock)
    notify_calls = _register_notify_recorder(hass)

    entry = _make_entry(entry_id="conf-cancel-1", require_confirmation=True)
    await hass.config_entries.async_add(entry)
    coord: LuxWaterCoordinator = hass.data[DOMAIN][entry.entry_id]

    await coord.async_place_order()
    assert coord.data["status"] == STATUS_AWAITING_CONFIRMATION
    cancel_action = notify_calls[0]["data"]["data"]["actions"][1]["action"]
    assert cancel_action.startswith(ACTION_CANCEL_PREFIX)

    hass.bus.async_fire("mobile_app_notification_action", {"action": cancel_action})
    await hass.async_block_till_done()

    assert coord.data["status"] == STATUS_READY
    assert coord.data["pending_confirmation"] is None
    assert mock.calls == []
    assert mock.post_make_count == 0
    assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.asyncio
async def test_confirmation_timeout_cancels_and_ignores_expired_confirm(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    mock = LuxWaterMockServer()
    _patch_lux_api(monkeypatch, mock)
    notify_calls = _register_notify_recorder(hass)

    entry = _make_entry(entry_id="conf-to-1", require_confirmation=True)
    await hass.config_entries.async_add(entry)
    coord: LuxWaterCoordinator = hass.data[DOMAIN][entry.entry_id]
    coord._confirmation_timeout = 0.05

    await coord.async_place_order()
    assert coord.data["status"] == STATUS_AWAITING_CONFIRMATION
    confirm_action = notify_calls[0]["data"]["data"]["actions"][0]["action"]
    op_id = confirm_action[len(ACTION_CONFIRM_PREFIX):]

    await asyncio.sleep(0.12)
    await hass.async_block_till_done()

    assert coord.data["status"] == STATUS_READY
    assert coord.data["pending_confirmation"] is None
    assert await coord.async_confirm_order(op_id) is False
    assert mock.post_make_count == 0
    assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.asyncio
async def test_restart_cancels_unconfirmed_request_without_uncertain(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    mock = LuxWaterMockServer()
    _patch_lux_api(monkeypatch, mock)
    notify_calls = _register_notify_recorder(hass)

    entry = _make_entry(entry_id="conf-restart-1", require_confirmation=True)
    await hass.config_entries.async_add(entry)
    coord1: LuxWaterCoordinator = hass.data[DOMAIN][entry.entry_id]

    await coord1.async_place_order()
    assert coord1.data["status"] == STATUS_AWAITING_CONFIRMATION
    op_id = coord1.data["pending_confirmation"]["operation_id"]

    # Simulate HA restart: unload and reload entry
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.config_entries.async_setup(entry.entry_id)
    coord2: LuxWaterCoordinator = hass.data[DOMAIN][entry.entry_id]

    assert coord2.data["status"] == STATUS_READY
    assert coord2.data["status"] != STATUS_UNCERTAIN
    assert coord2.data["pending_confirmation"] is None
    assert await coord2.async_confirm_order(op_id) is False
    assert mock.post_make_count == 0
    assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.asyncio
async def test_uncertain_blocks_even_when_confirmation_enabled(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    mock = LuxWaterMockServer()
    _patch_lux_api(monkeypatch, mock)
    notify_calls = _register_notify_recorder(hass)

    entry = _make_entry(entry_id="conf-unc-1", require_confirmation=True)
    await hass.config_entries.async_add(entry)
    coord: LuxWaterCoordinator = hass.data[DOMAIN][entry.entry_id]
    coord._state["status"] = STATUS_UNCERTAIN
    coord._state["pending_operation"] = {"product_id": 77684, "quantity": 2}
    await coord._safe_save_state()

    await coord.async_place_order()
    assert notify_calls == []
    assert coord.data["status"] == STATUS_UNCERTAIN
    assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.asyncio
async def test_parallel_confirmation_and_live_options_toggle_without_restart(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    mock = LuxWaterMockServer()
    mock.orders = []
    mock.on_submit = lambda m: m.orders.append(make_matching_order("9003"))
    _patch_lux_api(monkeypatch, mock)
    notify_calls = _register_notify_recorder(hass)

    entry = _make_entry(entry_id="conf-live-1", require_confirmation=True)
    await hass.config_entries.async_add(entry)
    coord: LuxWaterCoordinator = hass.data[DOMAIN][entry.entry_id]

    await asyncio.gather(coord.async_place_order(), coord.async_place_order())
    assert len(notify_calls) == 1
    assert coord.data["status"] == STATUS_AWAITING_CONFIRMATION

    opt_res = await hass.config_entries.options.async_init(entry.entry_id)
    opt_res = await hass.config_entries.options.async_configure(
        opt_res["flow_id"],
        {
            CONF_LOGIN: "user@example.com",
            CONF_PASSWORD: "secret",
            CONF_ADDRESS_ID: "101",
            CONF_COMMENT: "Позвоните перед доставкой",
            CONF_REQUIRE_CONFIRMATION: False,
            CONF_MY_ENABLED: False,
            CONF_MY_URL: "https://my.example.com/notify",
            CONF_MY_TOKEN: "",
            CONF_MY_EVENTS: list(DEFAULT_MY_EVENTS),
        },
    )
    assert opt_res["type"] == FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()

    coord_reloaded: LuxWaterCoordinator = hass.data[DOMAIN][entry.entry_id]
    assert coord_reloaded.data["status"] == STATUS_READY
    await coord_reloaded.async_place_order()
    assert len(notify_calls) == 1
    assert coord_reloaded.data["last_order_id"] == "9003"
    assert mock.post_make_count == 1
    assert await hass.config_entries.async_unload(entry.entry_id)


def json_loads(req: httpx.Request) -> dict[str, Any]:
    import json
    return json.loads(req.content.decode("utf-8"))

from __future__ import annotations

import asyncio
from types import MappingProxyType
from typing import Any

import httpx
import pytest
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.core import Context, HomeAssistant, ServiceCall
from homeassistant.data_entry_flow import FlowResultType

from custom_components.lux_water.const import (
    CONF_ADDRESS_ID,
    CONF_ADDRESS_NAME,
    CONF_COMMENT,
    CONF_CONFIRMATION_DEVICE,
    CONF_FORCE_RESOLVE_UNCERTAIN,
    CONF_LOGIN,
    CONF_MY_ENABLED,
    CONF_MY_EVENTS,
    CONF_MY_TOKEN,
    CONF_MY_URL,
    CONF_PASSWORD,
    CONF_REQUIRE_CONFIRMATION,
    CONF_RESOLVE_UNCERTAIN,
    DEFAULT_MY_EVENTS,
    DOMAIN,
    STATUS_AWAITING_CONFIRMATION,
    STATUS_ERROR,
    STATUS_READY,
    STATUS_UNCERTAIN,
)
from custom_components.lux_water.coordinator import (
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


def _make_entry(
    entry_id: str = "m31-1",
    require_confirmation: bool = False,
    confirmation_device: str = "",
) -> ConfigEntry:
    options: dict[str, Any] = {}
    if require_confirmation:
        options[CONF_REQUIRE_CONFIRMATION] = True
    if confirmation_device:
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
            CONF_MY_ENABLED: False,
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
async def test_f016_delayed_order_server_rejection_and_gui_manual_confirm(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    mock = LuxWaterMockServer()
    _patch_lux_api(monkeypatch, mock)
    entry = _make_entry("f016-1")
    await hass.config_entries.async_add(entry)
    coord: LuxWaterCoordinator = hass.data[DOMAIN][entry.entry_id]

    await coord.async_place_order()
    assert coord.data["status"] == STATUS_UNCERTAIN

    # Delayed order appears in history -> resolves without force_manual
    mock.orders.append(make_matching_order("99100"))
    await coord.async_resolve_uncertain(force_manual=False)
    assert coord.data["status"] == STATUS_READY
    assert coord.data["last_order_id"] == "99100"
    assert mock.post_make_count == 1

    # Server explicit rejection (HTTP 200 without redirect) -> does not lock in uncertain
    mock.orders = []
    mock.submit_response = {"success": False}
    await coord.async_place_order()
    assert coord.data["status"] == STATUS_ERROR
    assert coord.data["pending_operation"] is None

    # Uncertain with empty history -> GUI manual unlock requires explicit confirmation step
    mock.submit_response = {"redirect": "/personal/order/?ORDER_ID=99101"}
    await coord.async_place_order()
    assert coord.data["status"] == STATUS_UNCERTAIN
    post_count_before = mock.post_make_count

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
            CONF_RESOLVE_UNCERTAIN: True,
        },
    )
    assert opt_res["type"] == FlowResultType.FORM
    assert opt_res["step_id"] == "resolve_uncertain_confirm"

    opt_res = await hass.config_entries.options.async_configure(
        opt_res["flow_id"],
        {CONF_FORCE_RESOLVE_UNCERTAIN: False},
    )
    assert opt_res["type"] == FlowResultType.FORM
    assert opt_res["errors"]["base"] == "manual_confirm_required"

    opt_res = await hass.config_entries.options.async_configure(
        opt_res["flow_id"],
        {CONF_FORCE_RESOLVE_UNCERTAIN: True},
    )
    assert opt_res["type"] == FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()

    coord2: LuxWaterCoordinator = hass.data[DOMAIN][entry.entry_id]
    assert coord2.data["status"] == STATUS_READY
    assert mock.post_make_count == post_count_before
    assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.asyncio
async def test_f017_f018_strict_and_unambiguous_matching(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    mock = LuxWaterMockServer()
    _patch_lux_api(monkeypatch, mock)
    entry = _make_entry("f017-1")
    await hass.config_entries.async_add(entry)
    coord: LuxWaterCoordinator = hass.data[DOMAIN][entry.entry_id]

    await coord.async_place_order()
    assert coord.data["status"] == STATUS_UNCERTAIN
    pending = coord.data["pending_operation"]

    base = make_matching_order("99200")
    for field_mutator in (
        lambda o: o.update({"addressDelivery": ""}),
        lambda o: (o.pop("total", None), o.get("data", {}).pop("totalSum", None), o.pop("sum", None), o["items"][0].pop("sum", None)),
        lambda o: (o.pop("timestamp", None), o.get("data", {}).pop("userDateTime", None)),
        lambda o: o["items"][0].update({"quantity": 1}),
        lambda o: o["items"].append({"productId": 99999, "quantity": 1, "sum": 100}),
        lambda o: o.update({"paySystemName": "Наличные курьеру"}),
    ):
        cand = make_matching_order("99201")
        field_mutator(cand)
        assert coord._order_matches_pending(cand, pending) is False

    # Normalized address + Decimal match succeeds
    norm_cand = make_matching_order("99202")
    norm_cand["addressDelivery"] = "Екатеринбург, Ленина 1"
    norm_cand["total"] = "848.00"
    assert coord._order_matches_pending(norm_cand, pending) is True

    # Multiple matching orders without unique candidate -> ambiguous -> None
    m1 = make_matching_order("99203")
    m2 = make_matching_order("99204")
    assert coord._match_order([m1, m2], pending, candidate_order_id=None) is None
    assert coord._match_order([m1], pending, candidate_order_id=None) is m1

    # Detail enrichment when history item lacks addressDelivery
    incomplete = make_matching_order("99205")
    incomplete["addressDelivery"] = ""
    orig_get_detail = coord.api.get_order_detail

    async def fake_detail(oid: str) -> dict[str, Any] | None:
        if oid == "99205":
            return {"addressDelivery": "г. Екатеринбург, ул. Ленина, д. 1"}
        return await orig_get_detail(oid)

    monkeypatch.setattr(coord.api, "get_order_detail", fake_detail)
    enriched = await coord._enrich_candidate_orders([incomplete], pending)
    assert coord._order_matches_pending(enriched[0], pending) is True

    assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.asyncio
async def test_f019_unload_failure_and_reload_lifecycle(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    mock = LuxWaterMockServer()
    _patch_lux_api(monkeypatch, mock)
    entry = _make_entry("f019-1")
    await hass.config_entries.async_add(entry)
    coord: LuxWaterCoordinator = hass.data[DOMAIN][entry.entry_id]

    orig_unload_platforms = hass.config_entries.async_unload_platforms

    async def fail_unload_platforms(ce: ConfigEntry, platforms: Any) -> bool:
        return False

    monkeypatch.setattr(hass.config_entries, "async_unload_platforms", fail_unload_platforms)
    assert await hass.config_entries.async_unload(entry.entry_id) is False
    assert entry.entry_id in hass.data[DOMAIN]
    assert coord._shutting_down is False
    assert coord.api._client.is_closed is False

    monkeypatch.setattr(hass.config_entries, "async_unload_platforms", orig_unload_platforms)

    entry2 = _make_entry("f019-2")
    await hass.config_entries.async_add(entry2)
    coord2: LuxWaterCoordinator = hass.data[DOMAIN][entry2.entry_id]
    assert await hass.config_entries.async_reload(entry2.entry_id) is True
    coord_new: LuxWaterCoordinator = hass.data[DOMAIN][entry2.entry_id]
    assert coord_new is not coord2
    assert coord2._shutting_down is True
    assert coord2.api._client.is_closed is True
    assert await hass.config_entries.async_unload(entry2.entry_id) is True


@pytest.mark.asyncio
async def test_f020_device_selection_isolation_and_sender_check(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    mock = LuxWaterMockServer()
    mock.orders = []
    mock.on_submit = lambda m: m.orders.append(make_matching_order("99300"))
    _patch_lux_api(monkeypatch, mock)

    entry_no_dev = _make_entry("f020-nodev")
    await hass.config_entries.async_add(entry_no_dev)

    # Cannot enable confirmation when no mobile devices exist
    opt_res = await hass.config_entries.options.async_init(entry_no_dev.entry_id)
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
    assert opt_res["errors"]["base"] == "no_mobile_devices"
    assert await hass.config_entries.async_unload(entry_no_dev.entry_id)

    # Register two mobile devices via mobile_app ConfigEntries + notify services
    sent_to: list[tuple[str, dict[str, Any]]] = []

    async def _rec_andrey(call: ServiceCall) -> None:
        sent_to.append(("mobile_app_iphone_andrey", dict(call.data)))

    async def _rec_other(call: ServiceCall) -> None:
        sent_to.append(("mobile_app_ipad_other", dict(call.data)))

    hass.services.async_register("notify", "mobile_app_iphone_andrey", _rec_andrey)
    hass.services.async_register("notify", "mobile_app_ipad_other", _rec_other)

    ma1 = ConfigEntry(
        version=1,
        minor_version=1,
        domain="mobile_app",
        title="iPhone Andrey",
        data={"device_name": "iPhone Andrey", "user_id": "user-andrey", "device_id": "dev-andrey"},
        source="user",
        options={},
        unique_id="ma-1",
        entry_id="ma-1",
        discovery_keys=MappingProxyType({}),
        subentries_data=None,
    )
    ma2 = ConfigEntry(
        version=1,
        minor_version=1,
        domain="mobile_app",
        title="iPad Other",
        data={"device_name": "iPad Other", "user_id": "user-other", "device_id": "dev-other"},
        source="user",
        options={},
        unique_id="ma-2",
        entry_id="ma-2",
        discovery_keys=MappingProxyType({}),
        subentries_data=None,
    )
    orig_async_entries = hass.config_entries.async_entries

    def fake_async_entries(domain: str | None = None) -> list[ConfigEntry]:
        if domain == "mobile_app":
            return [ma1, ma2]
        return orig_async_entries(domain)

    monkeypatch.setattr(hass.config_entries, "async_entries", fake_async_entries)

    entry = _make_entry(
        "f020-dev",
        require_confirmation=True,
        confirmation_device="mobile_app_iphone_andrey",
    )
    await hass.config_entries.async_add(entry)
    coord: LuxWaterCoordinator = hass.data[DOMAIN][entry.entry_id]

    await coord.async_place_order()
    assert coord.data["status"] == STATUS_AWAITING_CONFIRMATION
    assert len(sent_to) == 1
    assert sent_to[0][0] == "mobile_app_iphone_andrey"
    confirm_action = sent_to[0][1]["data"]["actions"][0]["action"]
    assert confirm_action.startswith(ACTION_CONFIRM_PREFIX)

    # Response from another user/device must be rejected
    hass.bus.async_fire(
        "mobile_app_notification_action",
        {"action": confirm_action, "sourceDeviceID": "dev-other"},
        context=Context(user_id="user-other"),
    )
    await hass.async_block_till_done()
    assert coord.data["status"] == STATUS_AWAITING_CONFIRMATION
    assert mock.post_make_count == 0

    # Response from the selected user/device succeeds
    hass.bus.async_fire(
        "mobile_app_notification_action",
        {"action": confirm_action, "sourceDeviceID": "dev-andrey"},
        context=Context(user_id="user-andrey"),
    )
    await hass.async_block_till_done()
    assert coord.data["status"] == STATUS_READY
    assert coord.data["last_order_id"] == "99300"
    assert mock.post_make_count == 1

    # Unavailable selected device blocks order creation
    hass.services.async_remove("notify", "mobile_app_iphone_andrey")
    await coord.async_place_order()
    assert coord.data["status"] == STATUS_ERROR
    assert mock.post_make_count == 1
    assert await hass.config_entries.async_unload(entry.entry_id)

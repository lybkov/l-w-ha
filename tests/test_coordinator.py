from __future__ import annotations

import asyncio
from types import MappingProxyType
from typing import Any

import httpx
import pytest
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from custom_components.lux_water.api import LuxWaterError
from custom_components.lux_water.const import (
    CONF_ADDRESS_ID,
    CONF_ADDRESS_NAME,
    CONF_COMMENT,
    CONF_LOGIN,
    CONF_MY_ENABLED,
    CONF_MY_EVENTS,
    CONF_MY_TOKEN,
    CONF_MY_URL,
    CONF_PASSWORD,
    DEFAULT_MY_EVENTS,
    DOMAIN,
    STATUS_ERROR,
    STATUS_READY,
    STATUS_UNCERTAIN,
)
from custom_components.lux_water.coordinator import LuxWaterCoordinator
from tests.conftest import LuxWaterMockServer, make_matching_order


def _make_entry(
    entry_id: str = "entry-1",
    login: str = "user@example.com",
    my_enabled: bool = False,
) -> ConfigEntry:
    return ConfigEntry(
        version=2,
        minor_version=1,
        domain=DOMAIN,
        title="Lux Water",
        data={
            CONF_LOGIN: login,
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
        options={},
        unique_id=login,
        entry_id=entry_id,
        discovery_keys=MappingProxyType({}),
        subentries_data=None,
    )


def _wire_mock(coord: LuxWaterCoordinator, mock: LuxWaterMockServer, my_handler=None) -> None:
    coord.api._client = httpx.AsyncClient(
        verify=True,
        timeout=30.0,
        follow_redirects=False,
        transport=httpx.MockTransport(mock.handler),
        event_hooks={"request": [coord.api._guard_request]},
    )
    if my_handler is not None:
        coord.notifier._client = httpx.AsyncClient(
            verify=True,
            timeout=15.0,
            follow_redirects=False,
            transport=httpx.MockTransport(my_handler),
        )


@pytest.mark.asyncio
async def test_successful_order_and_ha_notification(hass: HomeAssistant) -> None:
    mock = LuxWaterMockServer()
    mock.on_submit = lambda m: m.orders.append(make_matching_order("99001", total=848))

    entry = _make_entry("c1")
    coord = LuxWaterCoordinator(hass, entry)
    _wire_mock(coord, mock)
    await coord.async_initialize()

    await coord.async_place_order()
    assert mock.post_make_count == 1
    assert coord.data["status"] == STATUS_READY
    assert coord.data["last_order_id"] == "99001"
    assert coord.data["order_price"] == 848.0
    pn_data = hass.data.get("persistent_notification")
    assert pn_data is not None
    await coord.async_shutdown()


@pytest.mark.asyncio
async def test_redirect_without_history_confirmation_goes_uncertain_f003(hass: HomeAssistant) -> None:
    mock = LuxWaterMockServer()
    mock.submit_response = {"redirect": "/personal/order/make/?ORDER_ID=99002"}

    entry = _make_entry("c2")
    coord = LuxWaterCoordinator(hass, entry)
    _wire_mock(coord, mock)
    await coord.async_initialize()

    await coord.async_place_order()
    assert mock.post_make_count == 1
    assert coord.data["status"] == STATUS_UNCERTAIN
    assert coord.data["last_order_id"] is None
    await coord.async_shutdown()


@pytest.mark.asyncio
async def test_http_500_and_timeout_reconcile_without_retry(hass: HomeAssistant) -> None:
    mock = LuxWaterMockServer()
    mock.submit_status = 500
    mock.on_submit = lambda m: m.orders.append(make_matching_order("99003", total=848))

    entry = _make_entry("c3")
    coord = LuxWaterCoordinator(hass, entry)
    _wire_mock(coord, mock)
    await coord.async_initialize()

    await coord.async_place_order()
    assert mock.post_make_count == 1
    assert coord.data["status"] == STATUS_READY
    assert coord.data["last_order_id"] == "99003"
    await coord.async_shutdown()

    mock2 = LuxWaterMockServer()
    mock2.submit_timeout = True
    entry2 = _make_entry("c3b")
    coord2 = LuxWaterCoordinator(hass, entry2)
    _wire_mock(coord2, mock2)
    await coord2.async_initialize()

    await coord2.async_place_order()
    assert mock2.post_make_count == 1
    assert coord2.data["status"] == STATUS_UNCERTAIN
    await coord2.async_shutdown()


@pytest.mark.asyncio
async def test_strict_order_matching_and_existing_ids_excluded_f002_f012(hass: HomeAssistant) -> None:
    mock = LuxWaterMockServer()
    existing = make_matching_order("88001", total=848)
    existing["status"] = "Доставлен"
    mock.orders = [existing]

    def add_mismatched(m: LuxWaterMockServer) -> None:
        m.orders.append(make_matching_order("99010", total=999))
        m.orders.append(make_matching_order("99011", address="Другой адрес", total=848))
        m.orders.append(make_matching_order("99012", quantity=1, total=848))
        m.orders.append(make_matching_order("99013", pay_system="Наличные курьеру", total=848))

    mock.on_submit = add_mismatched
    entry = _make_entry("c4")
    coord = LuxWaterCoordinator(hass, entry)
    _wire_mock(coord, mock)
    await coord.async_initialize()

    await coord.async_place_order()
    assert coord.data["status"] == STATUS_UNCERTAIN
    assert coord.data["last_order_id"] is None
    await coord.async_shutdown()


@pytest.mark.asyncio
async def test_manual_resolve_blocked_when_api_unavailable_f001(hass: HomeAssistant) -> None:
    mock = LuxWaterMockServer()
    entry = _make_entry("c5")
    coord = LuxWaterCoordinator(hass, entry)
    _wire_mock(coord, mock)
    await coord.async_initialize()

    await coord.async_place_order()
    assert coord.data["status"] == STATUS_UNCERTAIN

    mock.orders_status = 500
    with pytest.raises(LuxWaterError):
        await coord.async_resolve_uncertain()
    assert coord.data["status"] == STATUS_UNCERTAIN

    mock.orders_status = 200
    with pytest.raises(LuxWaterError):
        await coord.async_resolve_uncertain()
    assert coord.data["status"] == STATUS_UNCERTAIN
    assert coord.data["pending_operation"] is not None

    await coord.async_resolve_uncertain(force_manual=True)
    assert coord.data["status"] == STATUS_READY
    assert coord.data["pending_operation"] is None
    await coord.async_shutdown()


@pytest.mark.asyncio
async def test_restart_recovery_updates_entities_and_notifies_f004(hass: HomeAssistant) -> None:
    mock = LuxWaterMockServer()
    entry = _make_entry("c6", my_enabled=True)
    coord = LuxWaterCoordinator(hass, entry)
    _wire_mock(coord, mock, lambda req: httpx.Response(500))
    await coord.async_initialize()

    await coord.async_place_order()
    assert coord.data["status"] == STATUS_UNCERTAIN
    await coord.async_shutdown()

    mock.orders.append(make_matching_order("99020", total=848))
    sent_my: list[str] = []
    coord2 = LuxWaterCoordinator(hass, entry)
    _wire_mock(coord2, mock, lambda req: (sent_my.append(req.content.decode()), httpx.Response(201))[1])
    await coord2.async_initialize()

    assert coord2.data["status"] == STATUS_READY
    assert coord2.data["last_order_id"] == "99020"
    for _ in range(20):
        if any("lux-water-order-99020-success" in s for s in sent_my):
            break
        await asyncio.sleep(0.05)
    assert any("lux-water-order-99020-success" in s for s in sent_my)
    await coord2.async_shutdown()


@pytest.mark.asyncio
async def test_payment_unavailable_and_history_parse_error_f011(hass: HomeAssistant) -> None:
    mock = LuxWaterMockServer()
    mock.pay_systems = [{"id": "1", "name": "Наличные курьеру"}]
    entry = _make_entry("c7")
    coord = LuxWaterCoordinator(hass, entry)
    _wire_mock(coord, mock)
    await coord.async_initialize()

    await coord.async_place_order()
    assert mock.post_make_count == 0
    assert coord.data["status"] == STATUS_READY

    mock.orders_html_override = "<html>broken</html>"
    await coord.async_place_order()
    assert mock.post_make_count == 0
    assert coord.data["status"] == STATUS_ERROR
    await coord.async_shutdown()


@pytest.mark.asyncio
async def test_pre_post_save_failure_aborts_order_and_notification_isolation_f006_f013(
    hass: HomeAssistant,
) -> None:
    mock = LuxWaterMockServer()
    entry = _make_entry("c8")
    coord = LuxWaterCoordinator(hass, entry)
    _wire_mock(coord, mock)
    await coord.async_initialize()

    orig_save = coord._store.async_save
    calls = 0

    async def fail_second_save(data: Any) -> None:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError("Disk write error")
        await orig_save(data)

    coord._store.async_save = fail_second_save  # type: ignore[method-assign]
    await coord.async_place_order()
    assert mock.post_make_count == 0
    assert coord.data["status"] == STATUS_ERROR

    coord._store.async_save = orig_save  # type: ignore[method-assign]

    async def broken_notify(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("My broken")

    coord.notifier.async_enqueue = broken_notify  # type: ignore[method-assign]
    mock.on_submit = lambda m: m.orders.append(make_matching_order("99030", total=848))
    await coord.async_place_order()
    assert coord.data["status"] == STATUS_READY
    assert coord.data["last_order_id"] == "99030"
    await coord.async_shutdown()


@pytest.mark.asyncio
async def test_parallel_lock_and_shutdown_during_request_f007(hass: HomeAssistant) -> None:
    mock = LuxWaterMockServer()
    started = asyncio.Event()
    proceed = asyncio.Event()

    async def slow_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/personal/order/make/" and req.method == "POST":
            started.set()
            await proceed.wait()
        return mock.handler(req)

    entry = _make_entry("c9")
    coord = LuxWaterCoordinator(hass, entry)
    coord.api._client = httpx.AsyncClient(
        verify=True,
        timeout=30.0,
        follow_redirects=False,
        transport=httpx.MockTransport(slow_handler),
    )
    await coord.async_initialize()

    task1 = asyncio.create_task(coord.async_place_order())
    await started.wait()

    await coord.async_place_order()
    assert mock.post_make_count == 0

    await coord.async_shutdown()
    with pytest.raises(asyncio.CancelledError):
        await task1
    assert coord._state["status"] == STATUS_UNCERTAIN
    assert coord._state["pending_operation"] is not None

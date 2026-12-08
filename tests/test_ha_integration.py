from __future__ import annotations

import json
from pathlib import Path
from types import MappingProxyType
from typing import Any

import httpx
import pytest
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import entity_registry as er

from custom_components.lux_water.const import (
    CONF_ADDRESS_ID,
    CONF_ADDRESS_NAME,
    CONF_COMMENT,
    CONF_LOGIN,
    CONF_MY_ENABLED,
    CONF_MY_EVENTS,
    CONF_MY_QUEUE_ACTION,
    CONF_MY_TOKEN,
    CONF_MY_URL,
    CONF_PASSWORD,
    DEFAULT_MY_EVENTS,
    DOMAIN,
    QUEUE_ACTION_KEEP,
)
from tests.conftest import LuxWaterMockServer, ROOT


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


@pytest.mark.asyncio
async def test_config_flow_email_validation_and_creation(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    mock = LuxWaterMockServer()
    _patch_lux_api(monkeypatch, mock)

    res = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    assert res["type"] == FlowResultType.FORM

    res = await hass.config_entries.flow.async_configure(
        res["flow_id"],
        {CONF_LOGIN: "+79001234567", CONF_PASSWORD: "secret"},
    )
    assert res["type"] == FlowResultType.FORM
    assert res["errors"]["base"] == "invalid_email"

    mock.auth_ok = False
    res = await hass.config_entries.flow.async_configure(
        res["flow_id"],
        {CONF_LOGIN: "user@example.com", CONF_PASSWORD: "wrong"},
    )
    assert res["type"] == FlowResultType.FORM
    assert res["errors"]["base"] == "invalid_auth"

    mock.auth_ok = True
    res = await hass.config_entries.flow.async_configure(
        res["flow_id"],
        {CONF_LOGIN: "user@example.com", CONF_PASSWORD: "secret"},
    )
    assert res["type"] == FlowResultType.FORM
    assert res["step_id"] == "settings"

    res = await hass.config_entries.flow.async_configure(
        res["flow_id"],
        {CONF_COMMENT: "Домофон 12", CONF_MY_ENABLED: False},
    )
    assert res["type"] == FlowResultType.CREATE_ENTRY
    assert res["data"][CONF_LOGIN] == "user@example.com"
    assert res["data"][CONF_ADDRESS_ID] == "101"


@pytest.mark.asyncio
async def test_migration_phone_to_reauth_preserves_settings(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    mock = LuxWaterMockServer()
    _patch_lux_api(monkeypatch, mock)

    entry = ConfigEntry(
        version=1,
        minor_version=1,
        domain=DOMAIN,
        title="Lux Water",
        data={
            CONF_LOGIN: "+79001234567",
            CONF_PASSWORD: "old",
            CONF_ADDRESS_ID: "101",
            CONF_ADDRESS_NAME: "г. Екатеринбург, ул. Ленина, д. 1",
            CONF_COMMENT: "Мой комментарий",
            CONF_MY_ENABLED: True,
            CONF_MY_URL: "https://my.example.com/n",
            CONF_MY_TOKEN: "my-tok",
            CONF_MY_EVENTS: list(DEFAULT_MY_EVENTS),
        },
        source="user",
        options={},
        unique_id="+79001234567",
        entry_id="mig-1",
        discovery_keys=MappingProxyType({}),
        subentries_data=None,
    )
    await hass.config_entries.async_add(entry)
    assert entry.version == 2
    assert entry.state == ConfigEntryState.SETUP_ERROR
    assert entry.data[CONF_COMMENT] == "Мой комментарий"
    assert entry.data[CONF_MY_TOKEN] == "my-tok"

    flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert any(f["context"].get("source") == "reauth" for f in flows)
    reauth_flow = next(f for f in flows if f["context"].get("source") == "reauth")

    res = await hass.config_entries.flow.async_configure(
        reauth_flow["flow_id"],
        {CONF_LOGIN: "user@example.com", CONF_PASSWORD: "new-secret"},
    )
    assert res["type"] == FlowResultType.ABORT
    assert entry.data[CONF_LOGIN] == "user@example.com"
    assert entry.data[CONF_COMMENT] == "Мой комментарий"
    assert entry.data[CONF_ADDRESS_ID] == "101"
    assert entry.data[CONF_MY_TOKEN] == "my-tok"


@pytest.mark.asyncio
async def test_setup_entities_button_press_and_options_queue_choice(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    mock = LuxWaterMockServer()
    _patch_lux_api(monkeypatch, mock)

    entry = ConfigEntry(
        version=2,
        minor_version=1,
        domain=DOMAIN,
        title="Lux Water",
        data={
            CONF_LOGIN: "user@example.com",
            CONF_PASSWORD: "secret",
            CONF_ADDRESS_ID: "101",
            CONF_ADDRESS_NAME: "г. Екатеринбург, ул. Ленина, д. 1",
            CONF_COMMENT: "Коммент",
            CONF_MY_ENABLED: True,
            CONF_MY_URL: "https://my.example.com/n1",
            CONF_MY_TOKEN: "tok1",
            CONF_MY_EVENTS: list(DEFAULT_MY_EVENTS),
        },
        source="user",
        options={},
        unique_id="user@example.com",
        entry_id="ent-1",
        discovery_keys=MappingProxyType({}),
        subentries_data=None,
    )
    await hass.config_entries.async_add(entry)
    assert entry.state == ConfigEntryState.LOADED

    reg = er.async_get(hass)
    entities = er.async_entries_for_config_entry(reg, entry.entry_id)
    assert len(entities) == 9
    buttons = [e for e in entities if e.domain == "button"]
    sensors = [e for e in entities if e.domain == "sensor"]
    assert len(buttons) == 2
    assert len(sensors) == 7
    assert {e.unique_id for e in buttons} == {f"{entry.entry_id}_order", f"{entry.entry_id}_test_notification"}

    coord = hass.data[DOMAIN][entry.entry_id]
    await coord.notifier._stop_worker()
    coord.notifier._client = httpx.AsyncClient(
        verify=True,
        timeout=15.0,
        follow_redirects=False,
        transport=httpx.MockTransport(lambda req: httpx.Response(500)),
    )

    test_btn = next(e for e in buttons if e.unique_id.endswith("_test_notification"))
    await hass.services.async_call("button", "press", {"entity_id": test_btn.entity_id}, blocking=True)
    assert coord.notifier.queue_size == 1
    assert mock.calls == []

    opt_res = await hass.config_entries.options.async_init(entry.entry_id)
    assert opt_res["type"] == FlowResultType.FORM
    opt_res = await hass.config_entries.options.async_configure(
        opt_res["flow_id"],
        {
            CONF_LOGIN: "user@example.com",
            CONF_PASSWORD: "secret",
            CONF_ADDRESS_ID: "101",
            CONF_COMMENT: "Коммент",
            CONF_MY_ENABLED: True,
            CONF_MY_URL: "https://my.example.com/n2",
            CONF_MY_TOKEN: "tok2",
            CONF_MY_EVENTS: list(DEFAULT_MY_EVENTS),
        },
    )
    assert opt_res["type"] == FlowResultType.FORM
    assert opt_res["step_id"] == "my_queue"

    opt_res = await hass.config_entries.options.async_configure(
        opt_res["flow_id"],
        {CONF_MY_QUEUE_ACTION: QUEUE_ACTION_KEEP},
    )
    assert opt_res["type"] == FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()

    coord_reloaded = hass.data[DOMAIN][entry.entry_id]
    assert coord_reloaded.notifier.queue_size == 0
    assert coord_reloaded.notifier.queue_size_for("https://my.example.com/n1", "tok1") == 1

    assert await hass.config_entries.async_unload(entry.entry_id)


def test_hacs_and_localizations_valid() -> None:
    hacs = json.loads((ROOT / "hacs.json").read_text(encoding="utf-8"))
    manifest = json.loads((ROOT / "custom_components" / "lux_water" / "manifest.json").read_text(encoding="utf-8"))
    strings = json.loads((ROOT / "custom_components" / "lux_water" / "strings.json").read_text(encoding="utf-8"))
    en = json.loads((ROOT / "custom_components" / "lux_water" / "translations" / "en.json").read_text(encoding="utf-8"))
    ru = json.loads((ROOT / "custom_components" / "lux_water" / "translations" / "ru.json").read_text(encoding="utf-8"))

    assert hacs["name"] == "Lux Water"
    assert manifest["domain"] == DOMAIN
    assert manifest["config_flow"] is True
    assert strings == en
    assert set(ru["config"]["error"].keys()) == set(en["config"]["error"].keys())
    assert set(ru["options"]["error"].keys()) == set(en["options"]["error"].keys())
    assert set(ru["selector"]["my_queue_action"]["options"].keys()) == {"keep", "delete"}

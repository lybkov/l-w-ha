from __future__ import annotations

from typing import Any

import httpx
import voluptuous as vol
from homeassistant import config_entries
from homeassistant.core import callback
from homeassistant.data_entry_flow import FlowResult
from homeassistant.helpers import selector

from .api import LuxWaterApi, LuxWaterAuthError, LuxWaterCaptchaError, LuxWaterError
from .const import (
    CONF_ADDRESS_ID,
    CONF_ADDRESS_NAME,
    CONF_COMMENT,
    CONF_CONFIRMATION_DEVICE,
    CONF_FORCE_RESOLVE_UNCERTAIN,
    CONF_LOGIN,
    CONF_MY_ENABLED,
    CONF_MY_EVENTS,
    CONF_MY_QUEUE_ACTION,
    CONF_MY_TOKEN,
    CONF_MY_URL,
    CONF_PASSWORD,
    CONF_REQUIRE_CONFIRMATION,
    CONF_RESOLVE_UNCERTAIN,
    DEFAULT_COMMENT,
    DEFAULT_MY_EVENTS,
    DEFAULT_MY_URL,
    DEFAULT_REQUIRE_CONFIRMATION,
    DOMAIN,
    EVENT_LEVELS,
    QUEUE_ACTION_DELETE,
    QUEUE_ACTION_KEEP,
    STATUS_UNCERTAIN,
    is_valid_email,
)
from .coordinator import (
    LuxWaterUncertainNeedsManualConfirmError,
    get_mobile_app_devices,
)


def _events_selector() -> selector.SelectSelector:
    options = [
        selector.SelectOptionDict(value=key, label=key)
        for key in EVENT_LEVELS
    ]
    return selector.SelectSelector(
        selector.SelectSelectorConfig(
            options=options,
            multiple=True,
            mode=selector.SelectSelectorMode.LIST,
            translation_key="my_events",
        )
    )


def _queue_action_selector() -> selector.SelectSelector:
    options = [
        selector.SelectOptionDict(value=QUEUE_ACTION_KEEP, label=QUEUE_ACTION_KEEP),
        selector.SelectOptionDict(value=QUEUE_ACTION_DELETE, label=QUEUE_ACTION_DELETE),
    ]
    return selector.SelectSelector(
        selector.SelectSelectorConfig(
            options=options,
            mode=selector.SelectSelectorMode.LIST,
            translation_key="my_queue_action",
        )
    )


async def _validate_credentials(
    login: str,
    password: str,
) -> tuple[list[dict[str, Any]], str | None]:
    if not is_valid_email(login):
        return [], "invalid_email"
    api = LuxWaterApi()
    try:
        await api.login(login, password)
        init_data = await api.get_init_data()
        addresses = (init_data.get("userData") or {}).get("addresses") or []
        if not addresses:
            return [], "no_addresses"
        return addresses, None
    except LuxWaterCaptchaError:
        return [], "captcha_required"
    except LuxWaterAuthError:
        return [], "invalid_auth"
    except (httpx.HTTPError, LuxWaterError):
        return [], "cannot_connect"
    finally:
        await api.close()


class LuxWaterConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    VERSION = 2

    def __init__(self) -> None:
        self._login = ""
        self._password = ""
        self._addresses: list[dict[str, Any]] = []

    @staticmethod
    @callback
    def async_get_options_flow(
        config_entry: config_entries.ConfigEntry,
    ) -> LuxWaterOptionsFlow:
        return LuxWaterOptionsFlow(config_entry)

    async def async_step_user(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> FlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            login = user_input[CONF_LOGIN].strip()
            password = user_input[CONF_PASSWORD]
            addresses, err = await _validate_credentials(login, password)
            if err:
                errors["base"] = err
            else:
                await self.async_set_unique_id(login.lower())
                self._abort_if_unique_id_configured()
                self._login = login
                self._password = password
                self._addresses = addresses
                return await self.async_step_settings()

        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema({
                vol.Required(CONF_LOGIN): str,
                vol.Required(CONF_PASSWORD): str,
            }),
            errors=errors,
        )

    async def async_step_settings(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> FlowResult:
        if user_input is not None:
            addr_id = str(
                user_input.get(CONF_ADDRESS_ID)
                or self._addresses[0]["ID"]
            )
            addr = next(
                (a for a in self._addresses if str(a["ID"]) == addr_id),
                self._addresses[0],
            )
            data = {
                CONF_LOGIN: self._login,
                CONF_PASSWORD: self._password,
                CONF_ADDRESS_ID: str(addr["ID"]),
                CONF_ADDRESS_NAME: str(addr.get("UF_NAME") or ""),
                CONF_COMMENT: user_input.get(CONF_COMMENT, DEFAULT_COMMENT),
                CONF_REQUIRE_CONFIRMATION: bool(
                    user_input.get(CONF_REQUIRE_CONFIRMATION, DEFAULT_REQUIRE_CONFIRMATION)
                ),
                CONF_MY_ENABLED: bool(user_input.get(CONF_MY_ENABLED, False)),
                CONF_MY_URL: user_input.get(CONF_MY_URL, DEFAULT_MY_URL),
                CONF_MY_TOKEN: user_input.get(CONF_MY_TOKEN, ""),
                CONF_MY_EVENTS: list(user_input.get(CONF_MY_EVENTS, DEFAULT_MY_EVENTS)),
            }
            return self.async_create_entry(
                title=f"Lux Water ({self._login})",
                data=data,
            )

        schema_dict: dict[Any, Any] = {}
        if len(self._addresses) > 1:
            addr_options = [
                selector.SelectOptionDict(
                    value=str(a["ID"]),
                    label=str(a.get("UF_NAME") or a["ID"]),
                )
                for a in self._addresses
            ]
            schema_dict[vol.Required(CONF_ADDRESS_ID, default=str(self._addresses[0]["ID"]))] = (
                selector.SelectSelector(
                    selector.SelectSelectorConfig(options=addr_options)
                )
            )
        schema_dict.update({
            vol.Optional(CONF_COMMENT, default=DEFAULT_COMMENT): str,
            vol.Optional(CONF_REQUIRE_CONFIRMATION, default=DEFAULT_REQUIRE_CONFIRMATION): bool,
            vol.Optional(CONF_MY_ENABLED, default=False): bool,
            vol.Optional(CONF_MY_URL, default=DEFAULT_MY_URL): str,
            vol.Optional(CONF_MY_TOKEN, default=""): str,
            vol.Optional(CONF_MY_EVENTS, default=DEFAULT_MY_EVENTS): _events_selector(),
        })
        return self.async_show_form(
            step_id="settings",
            data_schema=vol.Schema(schema_dict),
        )

    async def async_step_reauth(
        self,
        entry_data: dict[str, Any],
    ) -> FlowResult:
        self._login = str(entry_data.get(CONF_LOGIN) or "")
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> FlowResult:
        errors: dict[str, str] = {}
        entry = self._get_reauth_entry()
        if user_input is not None:
            login = user_input[CONF_LOGIN].strip()
            password = user_input[CONF_PASSWORD]
            _, err = await _validate_credentials(login, password)
            if err:
                errors["base"] = err
            else:
                if entry.options and (CONF_LOGIN in entry.options or CONF_PASSWORD in entry.options):
                    new_options = dict(entry.options)
                    new_options[CONF_LOGIN] = login
                    new_options[CONF_PASSWORD] = password
                    self.hass.config_entries.async_update_entry(entry, options=new_options)
                return self.async_update_reload_and_abort(
                    entry,
                    data_updates={CONF_LOGIN: login, CONF_PASSWORD: password},
                )

        current_login = str(entry.options.get(CONF_LOGIN) or entry.data.get(CONF_LOGIN) or "")
        default_login = current_login if is_valid_email(current_login) else ""
        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema({
                vol.Required(CONF_LOGIN, default=default_login): str,
                vol.Required(CONF_PASSWORD): str,
            }),
            errors=errors,
        )

    async def async_step_reconfigure(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> FlowResult:
        errors: dict[str, str] = {}
        entry = self._get_reconfigure_entry()
        if user_input is not None:
            login = user_input[CONF_LOGIN].strip()
            password = user_input[CONF_PASSWORD]
            addresses, err = await _validate_credentials(login, password)
            if err:
                errors["base"] = err
            else:
                addr = addresses[0]
                updates = {
                    CONF_LOGIN: login,
                    CONF_PASSWORD: password,
                    CONF_ADDRESS_ID: str(addr["ID"]),
                    CONF_ADDRESS_NAME: str(addr.get("UF_NAME") or ""),
                }
                if entry.options:
                    new_options = {**entry.options}
                    for k, v in updates.items():
                        if k in new_options:
                            new_options[k] = v
                    self.hass.config_entries.async_update_entry(entry, options=new_options)
                return self.async_update_reload_and_abort(
                    entry,
                    data_updates=updates,
                )

        current_login = str(entry.options.get(CONF_LOGIN) or entry.data.get(CONF_LOGIN) or "")
        default_login = current_login if is_valid_email(current_login) else ""
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=vol.Schema({
                vol.Required(CONF_LOGIN, default=default_login): str,
                vol.Required(CONF_PASSWORD): str,
            }),
            errors=errors,
        )


class LuxWaterOptionsFlow(config_entries.OptionsFlow):
    def __init__(self, config_entry: config_entries.ConfigEntry) -> None:
        self._entry = config_entry
        self._pending_options: dict[str, Any] | None = None
        self._pending_my_queue = False

    def _device_selector(self, devices: list[dict[str, str]]) -> selector.SelectSelector:
        options = [
            selector.SelectOptionDict(value=d["id"], label=d["name"])
            for d in devices
        ]
        return selector.SelectSelector(
            selector.SelectSelectorConfig(options=options)
        )

    async def _finish_options(self) -> FlowResult:
        if self._pending_my_queue:
            self._pending_my_queue = False
            return await self.async_step_my_queue()
        assert self._pending_options is not None
        return self.async_create_entry(title="", data=self._pending_options)

    async def async_step_init(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> FlowResult:
        errors: dict[str, str] = {}
        current = {**self._entry.data, **self._entry.options}
        coordinator = self.hass.data.get(DOMAIN, {}).get(self._entry.entry_id)
        is_uncertain = (
            coordinator is not None
            and (coordinator.data or {}).get("status") == STATUS_UNCERTAIN
        )
        devices = get_mobile_app_devices(self.hass)
        device_ids = {d["id"] for d in devices}

        addresses: list[dict[str, Any]] = []
        if current.get(CONF_ADDRESS_ID):
            addresses.append({
                "ID": current[CONF_ADDRESS_ID],
                "UF_NAME": current.get(CONF_ADDRESS_NAME) or current[CONF_ADDRESS_ID],
            })

        need_manual_uncertain = False
        if user_input is not None:
            login = user_input[CONF_LOGIN].strip()
            password = user_input[CONF_PASSWORD]
            if not is_valid_email(login):
                errors["base"] = "invalid_email"
            elif login != current.get(CONF_LOGIN) or password != current.get(CONF_PASSWORD):
                fetched_addrs, err = await _validate_credentials(login, password)
                if err:
                    errors["base"] = err
                else:
                    addresses = fetched_addrs

            req_conf = bool(
                user_input.get(CONF_REQUIRE_CONFIRMATION, DEFAULT_REQUIRE_CONFIRMATION)
            )
            selected_device = str(
                user_input.get(CONF_CONFIRMATION_DEVICE)
                or current.get(CONF_CONFIRMATION_DEVICE)
                or ""
            ).strip()
            if not errors and req_conf:
                if not devices:
                    errors["base"] = "no_mobile_devices"
                elif bool(current.get(CONF_REQUIRE_CONFIRMATION, DEFAULT_REQUIRE_CONFIRMATION)) and (
                    not selected_device or selected_device not in device_ids
                ):
                    errors["base"] = "confirmation_device_required"

            if not errors and is_uncertain and user_input.get(CONF_RESOLVE_UNCERTAIN) and coordinator:
                try:
                    await coordinator.async_resolve_uncertain(force_manual=False)
                except LuxWaterUncertainNeedsManualConfirmError:
                    need_manual_uncertain = True
                except LuxWaterError:
                    errors["base"] = "cannot_resolve_uncertain"

            if not errors:
                addr_id = str(user_input.get(CONF_ADDRESS_ID) or current.get(CONF_ADDRESS_ID) or "")
                addr = next((a for a in addresses if str(a["ID"]) == addr_id), None)
                new_url = str(user_input.get(CONF_MY_URL, DEFAULT_MY_URL)).strip()
                new_token = str(user_input.get(CONF_MY_TOKEN, "")).strip()
                options = {
                    CONF_LOGIN: login,
                    CONF_PASSWORD: password,
                    CONF_ADDRESS_ID: addr_id,
                    CONF_ADDRESS_NAME: str(addr.get("UF_NAME")) if addr else current.get(CONF_ADDRESS_NAME, ""),
                    CONF_COMMENT: user_input.get(CONF_COMMENT, DEFAULT_COMMENT),
                    CONF_REQUIRE_CONFIRMATION: req_conf,
                    CONF_CONFIRMATION_DEVICE: selected_device if req_conf else str(current.get(CONF_CONFIRMATION_DEVICE) or ""),
                    CONF_MY_ENABLED: bool(user_input.get(CONF_MY_ENABLED, False)),
                    CONF_MY_URL: new_url,
                    CONF_MY_TOKEN: new_token,
                    CONF_MY_EVENTS: list(user_input.get(CONF_MY_EVENTS, DEFAULT_MY_EVENTS)),
                }

                old_url = str(current.get(CONF_MY_URL, DEFAULT_MY_URL)).strip()
                old_token = str(current.get(CONF_MY_TOKEN, "")).strip()
                source_changed = (new_url != old_url) or (new_token != old_token)
                self._pending_options = options
                self._pending_my_queue = bool(
                    source_changed
                    and coordinator is not None
                    and coordinator.notifier.queue_size > 0
                )

                if need_manual_uncertain:
                    return await self.async_step_resolve_uncertain_confirm()
                if req_conf and (not selected_device or selected_device not in device_ids):
                    return await self.async_step_confirmation_device()
                return await self._finish_options()

        addr_options = [
            selector.SelectOptionDict(
                value=str(a["ID"]),
                label=str(a.get("UF_NAME") or a["ID"]),
            )
            for a in addresses
        ]
        schema_dict: dict[Any, Any] = {
            vol.Required(CONF_LOGIN, default=current.get(CONF_LOGIN, "")): str,
            vol.Required(CONF_PASSWORD, default=current.get(CONF_PASSWORD, "")): str,
        }
        if addr_options:
            schema_dict[vol.Required(CONF_ADDRESS_ID, default=str(current.get(CONF_ADDRESS_ID, addr_options[0]["value"])))] = (
                selector.SelectSelector(selector.SelectSelectorConfig(options=addr_options))
            )
        req_conf_default = bool(current.get(CONF_REQUIRE_CONFIRMATION, DEFAULT_REQUIRE_CONFIRMATION))
        schema_dict.update({
            vol.Optional(CONF_COMMENT, default=current.get(CONF_COMMENT, DEFAULT_COMMENT)): str,
            vol.Optional(CONF_REQUIRE_CONFIRMATION, default=req_conf_default): bool,
        })
        if req_conf_default and devices:
            dev_default = str(current.get(CONF_CONFIRMATION_DEVICE) or "")
            dev_key = (
                vol.Required(CONF_CONFIRMATION_DEVICE, default=dev_default)
                if dev_default in device_ids
                else vol.Required(CONF_CONFIRMATION_DEVICE)
            )
            schema_dict[dev_key] = self._device_selector(devices)
        schema_dict.update({
            vol.Optional(CONF_MY_ENABLED, default=bool(current.get(CONF_MY_ENABLED, False))): bool,
            vol.Optional(CONF_MY_URL, default=current.get(CONF_MY_URL, DEFAULT_MY_URL)): str,
            vol.Optional(CONF_MY_TOKEN, default=current.get(CONF_MY_TOKEN, "")): str,
            vol.Optional(CONF_MY_EVENTS, default=list(current.get(CONF_MY_EVENTS, DEFAULT_MY_EVENTS))): _events_selector(),
        })
        if is_uncertain:
            schema_dict[vol.Optional(CONF_RESOLVE_UNCERTAIN, default=False)] = bool

        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(schema_dict),
            errors=errors,
        )

    async def async_step_confirmation_device(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> FlowResult:
        errors: dict[str, str] = {}
        devices = get_mobile_app_devices(self.hass)
        device_ids = {d["id"] for d in devices}
        if user_input is not None and self._pending_options is not None:
            selected = str(user_input.get(CONF_CONFIRMATION_DEVICE) or "").strip()
            if not selected or selected not in device_ids:
                errors["base"] = "confirmation_device_required"
            else:
                self._pending_options[CONF_CONFIRMATION_DEVICE] = selected
                return await self._finish_options()

        return self.async_show_form(
            step_id="confirmation_device",
            data_schema=vol.Schema({
                vol.Required(CONF_CONFIRMATION_DEVICE): self._device_selector(devices),
            }),
            errors=errors,
        )

    async def async_step_resolve_uncertain_confirm(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> FlowResult:
        errors: dict[str, str] = {}
        coordinator = self.hass.data.get(DOMAIN, {}).get(self._entry.entry_id)
        if user_input is not None and self._pending_options is not None:
            if user_input.get(CONF_FORCE_RESOLVE_UNCERTAIN) and coordinator is not None:
                try:
                    await coordinator.async_resolve_uncertain(force_manual=True)
                except LuxWaterError:
                    errors["base"] = "cannot_resolve_uncertain"
                else:
                    if (
                        self._pending_options.get(CONF_REQUIRE_CONFIRMATION)
                        and not self._pending_options.get(CONF_CONFIRMATION_DEVICE)
                    ):
                        return await self.async_step_confirmation_device()
                    return await self._finish_options()
            else:
                errors["base"] = "manual_confirm_required"

        return self.async_show_form(
            step_id="resolve_uncertain_confirm",
            data_schema=vol.Schema({
                vol.Required(CONF_FORCE_RESOLVE_UNCERTAIN, default=False): bool,
            }),
            errors=errors,
        )

    async def async_step_my_queue(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> FlowResult:
        if user_input is not None and self._pending_options is not None:
            action = user_input.get(CONF_MY_QUEUE_ACTION, QUEUE_ACTION_KEEP)
            coordinator = self.hass.data.get(DOMAIN, {}).get(self._entry.entry_id)
            if coordinator is not None:
                await coordinator.notifier.async_configure(
                    enabled=bool(self._pending_options.get(CONF_MY_ENABLED, False)),
                    url=str(self._pending_options.get(CONF_MY_URL, DEFAULT_MY_URL)),
                    token=str(self._pending_options.get(CONF_MY_TOKEN, "")),
                    enabled_events=list(self._pending_options.get(CONF_MY_EVENTS, DEFAULT_MY_EVENTS)),
                    clear_previous_queue=(action == QUEUE_ACTION_DELETE),
                )
            return self.async_create_entry(title="", data=self._pending_options)

        return self.async_show_form(
            step_id="my_queue",
            data_schema=vol.Schema({
                vol.Required(CONF_MY_QUEUE_ACTION, default=QUEUE_ACTION_KEEP): _queue_action_selector(),
            }),
        )

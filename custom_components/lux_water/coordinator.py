from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import logging
import re
import time
from typing import Any
from uuid import uuid4
from zoneinfo import ZoneInfo

import httpx
from homeassistant.components import persistent_notification
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.core import CALLBACK_TYPE, Event, HomeAssistant, callback
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import slugify

from .api import LuxWaterApi, LuxWaterAuthError, LuxWaterCaptchaError, LuxWaterError
from .const import (
    CONF_ADDRESS_ID,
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
    COURIER_CARD_NAME,
    DEFAULT_COMMENT,
    DEFAULT_MY_EVENTS,
    DEFAULT_MY_URL,
    DEFAULT_REQUIRE_CONFIRMATION,
    DOMAIN,
    EVENT_AUTH_ERROR,
    EVENT_DELIVERY_UNAVAILABLE,
    EVENT_DUPLICATE_BLOCKED,
    EVENT_LEVELS,
    EVENT_ORDER_ERROR,
    EVENT_ORDER_STARTED,
    EVENT_ORDER_SUCCESS,
    EVENT_ORDER_UNCERTAIN,
    EVENT_PAYMENT_UNAVAILABLE,
    EVENT_PRODUCT_UNAVAILABLE,
    PRODUCT_ID,
    PRODUCT_NAME,
    PRODUCT_QUANTITY,
    STATUS_AWAITING_CONFIRMATION,
    STATUS_ERROR,
    STATUS_ORDERING,
    STATUS_READY,
    STATUS_UNCERTAIN,
    TZ_YEKATERINBURG,
)
from .notifications import MyNotifier

_LOGGER = logging.getLogger(__name__)
ACTION_CONFIRM_PREFIX = "LUX_WATER_CONFIRM_"
ACTION_CANCEL_PREFIX = "LUX_WATER_CANCEL_"
_ADDR_PREFIX_RE = re.compile(r"\b(?:г|город|ул|улица|пр|пр-т|проспект|д|дом|кв|квартира|к|корп|корпус|стр|строение)\b\.?")


class LuxWaterUncertainNeedsManualConfirmError(LuxWaterError):
    pass


def get_mobile_app_devices(hass: HomeAssistant) -> list[dict[str, str]]:
    notify_services = hass.services.async_services().get("notify", {})
    devices: list[dict[str, str]] = []
    seen_ids: set[str] = set()
    for entry in hass.config_entries.async_entries("mobile_app"):
        name = str(entry.data.get("device_name") or entry.title or entry.entry_id)
        service_id = f"mobile_app_{slugify(name)}"
        if notify_services and service_id not in notify_services and entry.state != ConfigEntryState.LOADED:
            continue
        if service_id in seen_ids:
            continue
        seen_ids.add(service_id)
        devices.append({
            "id": service_id,
            "name": name,
            "entry_id": entry.entry_id,
            "user_id": str(entry.data.get("user_id") or ""),
            "device_id": str(entry.data.get("device_id") or ""),
        })
    for svc_name in sorted(notify_services):
        if svc_name.startswith("mobile_app_") and svc_name not in seen_ids:
            seen_ids.add(svc_name)
            friendly = svc_name[len("mobile_app_"):].replace("_", " ").strip().title() or svc_name
            devices.append({
                "id": svc_name,
                "name": friendly,
                "entry_id": "",
                "user_id": "",
                "device_id": "",
            })
    return devices


def _norm_text(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "").strip().lower())


def _norm_address(value: Any) -> str:
    text = str(value or "").strip().lower().replace("ё", "е")
    text = re.sub(r"[.,;:/\\\-]+", " ", text)
    text = _ADDR_PREFIX_RE.sub(" ", text)
    return re.sub(r"\s+", " ", text).strip()


def _to_decimal(value: Any) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return Decimal(str(value).strip().replace(",", ".")).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )
    except (InvalidOperation, ValueError):
        return None


def _safe_error_text(exc: Exception) -> str:
    if isinstance(exc, LuxWaterCaptchaError):
        return "Требуется CAPTCHA или SMS-подтверждение"
    if isinstance(exc, LuxWaterAuthError):
        return "Ошибка авторизации Lux Water"
    if isinstance(exc, httpx.TimeoutException):
        return "Превышено время ожидания ответа сервера"
    if isinstance(exc, httpx.HTTPStatusError):
        return f"Ошибка сервера HTTP {exc.response.status_code}"
    if isinstance(exc, httpx.HTTPError):
        return "Сетевая ошибка при обращении к серверу"
    if isinstance(exc, LuxWaterError):
        return str(exc)
    return f"Ошибка выполнения ({type(exc).__name__})"


def _extract_checkout_total(
    order_init: dict[str, Any],
    cart: dict[str, Any],
    delivery: dict[str, Any],
) -> Decimal:
    for key in ("total", "totalPrice", "orderTotalSum", "price"):
        val = order_init.get(key)
        if isinstance(val, dict):
            val = val.get("ORDER_TOTAL_PRICE") or val.get("total")
        num = _to_decimal(val)
        if num is not None and num > Decimal("0"):
            return num
    cart_sum = _to_decimal(cart.get("sum")) or Decimal("0.00")
    delivery_sum = _to_decimal(delivery.get("price")) or Decimal("0.00")
    tare_sum = _to_decimal(order_init.get("taraTotalPrice")) or Decimal("0.00")
    bonuses = _to_decimal(order_init.get("bonusesUsed")) or Decimal("0.00")
    return (cart_sum + delivery_sum + tare_sum - bonuses).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP
    )


def _extract_order_total(order: dict[str, Any]) -> Decimal | None:
    data = order.get("data") or {}
    for val in (order.get("total"), data.get("totalSum")):
        num = _to_decimal(val)
        if num is not None:
            return num
    base = _to_decimal(order.get("sum"))
    if base is None:
        items = order.get("items") or []
        if not items:
            return None
        base = Decimal("0.00")
        for it in items:
            it_sum = _to_decimal(it.get("sum"))
            if it_sum is None:
                return None
            base += it_sum
    tare = _to_decimal(data.get("taraTotalPrice")) or Decimal("0.00")
    delivery_sum = _to_decimal(data.get("orderDeliverySum")) or Decimal("0.00")
    bonuses = _to_decimal(data.get("bonusesUsed")) or Decimal("0.00")
    return (base + tare + delivery_sum - bonuses).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP
    )


def _order_has_all_mandatory_fields(order: dict[str, Any]) -> bool:
    if not _norm_address(order.get("addressDelivery")):
        return False
    if not str(order.get("deliveryDate") or "").strip():
        return False
    if not (order.get("items") or []):
        return False
    if _extract_order_total(order) is None:
        return False
    if _extract_order_timestamp(order) is None:
        return False
    return True


def _extract_order_timestamp(order: dict[str, Any]) -> float | None:
    ts = order.get("timestamp")
    if ts is not None:
        try:
            return float(ts)
        except (TypeError, ValueError):
            pass
    dt_str = (order.get("data") or {}).get("userDateTime")
    if dt_str:
        try:
            dt = datetime.strptime(str(dt_str).strip(), "%d.%m.%Y %H:%M")
            return dt.replace(tzinfo=ZoneInfo(TZ_YEKATERINBURG)).timestamp()
        except ValueError:
            pass
    return None


class LuxWaterCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=DOMAIN,
        )
        self.entry = entry
        self.api = LuxWaterApi()
        self.notifier = MyNotifier(hass, entry.entry_id, on_update=self._on_notifier_update)
        self._store: Store[dict[str, Any]] = Store(
            hass,
            1,
            f"{DOMAIN}_{entry.entry_id}_state",
        )
        self._order_lock = asyncio.Lock()
        self._active_order_task: asyncio.Task[Any] | None = None
        self._bg_tasks: set[asyncio.Task[Any]] = set()
        self._shutting_down = False
        self._confirmation_timeout: float = CONFIRMATION_TIMEOUT_SECONDS
        self._confirmation_timer_unsub: CALLBACK_TYPE | None = None
        self._unsub_action_listener: CALLBACK_TYPE | None = None
        self._state: dict[str, Any] = {
            "status": STATUS_READY,
            "pending_confirmation": None,
            "pending_operation": None,
            "last_order": None,
            "last_error": None,
        }

    def _on_notifier_update(self) -> None:
        self.async_set_updated_data(self._build_data())

    def _build_data(self) -> dict[str, Any]:
        last_order = self._state.get("last_order") or {}
        return {
            "status": self._state.get("status", STATUS_READY),
            "pending_confirmation": self._state.get("pending_confirmation"),
            "pending_operation": self._state.get("pending_operation"),
            "last_order_id": last_order.get("id"),
            "last_order_date": last_order.get("created_at"),
            "delivery_date": last_order.get("delivery_date"),
            "delivery_interval": last_order.get("delivery_interval"),
            "order_price": last_order.get("price"),
            "payment_name": last_order.get("payment_name"),
            "last_error": self._state.get("last_error"),
            "notification_status": self.notifier.status,
            "notification_queue": self.notifier.queue_size,
        }

    def _cfg(self) -> dict[str, Any]:
        return {**self.entry.data, **self.entry.options}

    async def async_initialize(self) -> None:
        try:
            stored = await self._store.async_load()
        except Exception as exc:
            _LOGGER.warning("Failed to load coordinator state: %s", type(exc).__name__)
            stored = None
        if stored:
            self._state.update(stored)
        cfg = self._cfg()
        await self.notifier.async_initialize(
            enabled=bool(cfg.get(CONF_MY_ENABLED, False)),
            url=str(cfg.get(CONF_MY_URL, DEFAULT_MY_URL)),
            token=str(cfg.get(CONF_MY_TOKEN, "")),
            enabled_events=list(cfg.get(CONF_MY_EVENTS, DEFAULT_MY_EVENTS)),
        )
        if (
            self._state.get("pending_confirmation")
            or self._state.get("status") == STATUS_AWAITING_CONFIRMATION
        ):
            self._state["pending_confirmation"] = None
            if self._state.get("status") == STATUS_AWAITING_CONFIRMATION:
                self._state["status"] = STATUS_READY
            await self._safe_save_state()
        if self._state.get("pending_operation") or self._state.get("status") == STATUS_ORDERING:
            await self._reconcile_pending()
        if self._unsub_action_listener is not None:
            self._unsub_action_listener()
            self._unsub_action_listener = None
        self._unsub_action_listener = self.hass.bus.async_listen(
            "mobile_app_notification_action",
            self._handle_notification_action,
        )
        self.async_set_updated_data(self._build_data())

    def _spawn_task(self, coro: Any) -> asyncio.Task[Any]:
        task = self.hass.async_create_task(coro)
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)
        return task

    async def async_shutdown(self) -> None:
        self._shutting_down = True
        self._cancel_confirmation_timer()
        if self._unsub_action_listener is not None:
            self._unsub_action_listener()
            self._unsub_action_listener = None
        if self._active_order_task and not self._active_order_task.done():
            self._active_order_task.cancel()
            try:
                await self._active_order_task
            except asyncio.CancelledError:
                pass
        for task in list(self._bg_tasks):
            if not task.done():
                task.cancel()
        if self._bg_tasks:
            await asyncio.gather(*self._bg_tasks, return_exceptions=True)
        await self.notifier.async_close()
        await self.api.close()

    async def _save_state(self) -> None:
        await self._store.async_save(self._state)
        self.async_set_updated_data(self._build_data())

    async def _safe_save_state(self) -> bool:
        try:
            await self._save_state()
            return True
        except Exception as exc:
            _LOGGER.warning("Failed to save state: %s", type(exc).__name__)
            self.async_set_updated_data(self._build_data())
            return False

    def _ha_notify(self, suffix: str, title: str, message: str) -> None:
        try:
            persistent_notification.async_create(
                self.hass,
                message,
                title=title,
                notification_id=f"{DOMAIN}_{self.entry.entry_id}_{suffix}",
            )
        except Exception as exc:
            _LOGGER.warning("HA persistent notification failed: %s", type(exc).__name__)

    async def _notify(self, event_type: str, event_id: str, title: str, message: str) -> None:
        try:
            await self.notifier.async_enqueue(
                event_type=event_type,
                event_id=event_id,
                title=title,
                message=message,
                level=EVENT_LEVELS[event_type],
            )
        except Exception as exc:
            _LOGGER.warning("My notification dispatch failed: %s", type(exc).__name__)

    def _order_matches_pending(self, order: dict[str, Any], pending: dict[str, Any]) -> bool:
        existing_ids = {str(x) for x in (pending.get("existing_order_ids") or [])}
        prev_id = pending.get("prev_order_id")
        if prev_id:
            existing_ids.add(str(prev_id))

        oid = str(order.get("id") or "")
        if not oid or oid in existing_ids or order.get("canceled"):
            return False

        order_date = str(order.get("deliveryDate") or "").strip()
        pending_date = str(pending.get("delivery_date") or "").strip()
        if not order_date or not pending_date or order_date != pending_date:
            return False

        items = order.get("items") or []
        if len(items) != 1:
            return False
        item = items[0]
        try:
            if (
                int(item.get("productId", 0)) != int(pending["product_id"])
                or int(item.get("quantity", 0)) != int(pending["quantity"])
            ):
                return False
        except (TypeError, ValueError):
            return False

        order_addr = _norm_address(order.get("addressDelivery"))
        pending_addr = _norm_address(pending.get("address_name"))
        if not order_addr or not pending_addr or order_addr != pending_addr:
            return False

        pay_name = _norm_text(
            order.get("paySystemName") or (order.get("data") or {}).get("paySystemName")
        )
        if pay_name and COURIER_CARD_NAME not in pay_name:
            return False

        expected_total = _to_decimal(pending.get("expected_total", pending.get("expected_sum")))
        order_total = _extract_order_total(order)
        if expected_total is None or order_total is None:
            return False
        if abs(order_total - expected_total) > Decimal("0.01"):
            return False

        created_ts = pending.get("created_ts")
        order_ts = _extract_order_timestamp(order)
        if created_ts is None or order_ts is None:
            return False
        if order_ts < float(created_ts) - 120.0 or order_ts > float(created_ts) + 3600.0:
            return False

        return True

    async def _enrich_candidate_orders(
        self,
        orders: list[dict[str, Any]],
        pending: dict[str, Any],
    ) -> list[dict[str, Any]]:
        existing_ids = {str(x) for x in (pending.get("existing_order_ids") or [])}
        prev_id = pending.get("prev_order_id")
        if prev_id:
            existing_ids.add(str(prev_id))
        enriched: list[dict[str, Any]] = []
        for order in orders:
            oid = str(order.get("id") or "")
            if (
                oid
                and oid not in existing_ids
                and not order.get("canceled")
                and not _order_has_all_mandatory_fields(order)
            ):
                detail = await self.api.get_order_detail(oid)
                if detail:
                    merged = {**order}
                    for k, v in detail.items():
                        if merged.get(k) in (None, "", []):
                            merged[k] = v
                    if isinstance(detail.get("data"), dict):
                        merged["data"] = {**detail["data"], **(order.get("data") or {})}
                    enriched.append(merged)
                    continue
            enriched.append(order)
        return enriched

    def _match_order(
        self,
        orders: list[dict[str, Any]],
        pending: dict[str, Any],
        candidate_order_id: str | None = None,
    ) -> dict[str, Any] | None:
        matches = [o for o in orders if self._order_matches_pending(o, pending)]
        if candidate_order_id:
            cand_matches = [o for o in matches if str(o.get("id")) == str(candidate_order_id)]
            if len(cand_matches) == 1:
                return cand_matches[0]
            if len(cand_matches) > 1:
                return None
        if len(matches) == 1:
            return matches[0]
        return None

    def _apply_confirmed_order(
        self,
        order: dict[str, Any],
        pending: dict[str, Any],
    ) -> None:
        price_dec = _extract_order_total(order)
        price: float | None = (
            float(price_dec)
            if price_dec is not None
            else pending.get("expected_total", pending.get("expected_sum"))
        )
        created_at = (order.get("data") or {}).get("userDateTime") or pending.get("created_at")
        self._state["last_order"] = {
            "id": str(order.get("id")),
            "created_at": created_at,
            "delivery_date": order.get("deliveryDate") or pending.get("delivery_date"),
            "delivery_interval": (order.get("deliveryTime") or pending.get("delivery_interval") or "").replace("\xa0", " "),
            "price": price,
            "payment_name": order.get("paySystemName") or pending.get("payment_name"),
            "status": order.get("status"),
        }
        self._state["pending_operation"] = None
        self._state["status"] = STATUS_READY
        self._state["last_error"] = None

    async def _notify_order_confirmed(self) -> None:
        lo = self._state["last_order"]
        msg = (
            f"Заказ №{lo['id']}. Вода 19 л × {PRODUCT_QUANTITY}. "
            f"Доставка: {lo['delivery_date']} ({lo['delivery_interval']}). "
            f"Стоимость: {lo['price']} ₽. Оплата: картой курьеру."
        )
        await self._notify(
            EVENT_ORDER_SUCCESS,
            f"lux-water-order-{lo['id']}-success",
            "Вода успешно заказана",
            msg,
        )
        self._ha_notify("order_result", "Lux Water: Вода успешно заказана", msg)

    async def _reconcile_pending(self) -> None:
        pending = self._state.get("pending_operation")
        if not pending:
            if self._state.get("status") == STATUS_ORDERING:
                self._state["status"] = STATUS_UNCERTAIN
                await self._safe_save_state()
            return
        cfg = self._cfg()
        try:
            await self.api.login(cfg[CONF_LOGIN], cfg[CONF_PASSWORD])
            orders = await self._enrich_candidate_orders(await self.api.get_orders(), pending)
            matched = self._match_order(
                orders,
                pending,
                candidate_order_id=pending.get("candidate_order_id"),
            )
            if matched:
                self._apply_confirmed_order(matched, pending)
                await self._safe_save_state()
                await self._notify_order_confirmed()
                return
        except Exception as exc:
            _LOGGER.warning("Pending order reconciliation failed: %s", type(exc).__name__)
        self._state["status"] = STATUS_UNCERTAIN
        await self._safe_save_state()

    async def async_resolve_uncertain(self, force_manual: bool = False) -> None:
        if self._state.get("status") != STATUS_UNCERTAIN:
            return
        cfg = self._cfg()
        try:
            await self.api.login(cfg[CONF_LOGIN], cfg[CONF_PASSWORD])
            orders = await self.api.get_orders()
        except Exception as exc:
            raise LuxWaterError(_safe_error_text(exc)) from exc

        pending = self._state.get("pending_operation")
        if pending:
            orders = await self._enrich_candidate_orders(orders, pending)
            matched = self._match_order(
                orders,
                pending,
                candidate_order_id=pending.get("candidate_order_id"),
            )
            if matched:
                self._apply_confirmed_order(matched, pending)
                await self._save_state()
                await self._notify_order_confirmed()
                return

            if not pending.get("server_rejected") and not force_manual:
                raise LuxWaterUncertainNeedsManualConfirmError(
                    "Заказ не найден в истории; подтверждения отказа сервера нет"
                )
        elif not force_manual:
            raise LuxWaterUncertainNeedsManualConfirmError(
                "Данные незавершённой операции отсутствуют; требуется явное подтверждение"
            )

        self._state["pending_operation"] = None
        self._state["status"] = STATUS_READY
        self._state["last_error"] = None
        await self._save_state()

    def _cancel_confirmation_timer(self) -> None:
        if self._confirmation_timer_unsub is not None:
            self._confirmation_timer_unsub()
            self._confirmation_timer_unsub = None

    @callback
    def _handle_notification_action(self, event: Event) -> None:
        if self._shutting_down:
            return
        action = str((event.data or {}).get("action") or "")
        event_user_id = event.context.user_id if event.context else None
        event_data = event.data or {}
        event_device_id = event_data.get("sourceDeviceID") or event_data.get("device_id")
        if action.startswith(ACTION_CONFIRM_PREFIX):
            op_id = action[len(ACTION_CONFIRM_PREFIX):]
            self._spawn_task(
                self.async_confirm_order(
                    op_id,
                    event_user_id=event_user_id,
                    event_device_id=str(event_device_id) if event_device_id else None,
                )
            )
        elif action.startswith(ACTION_CANCEL_PREFIX):
            op_id = action[len(ACTION_CANCEL_PREFIX):]
            self._spawn_task(
                self.async_cancel_confirmation(
                    op_id,
                    event_user_id=event_user_id,
                    event_device_id=str(event_device_id) if event_device_id else None,
                )
            )

    def _confirmation_sender_allowed(
        self,
        pending_conf: dict[str, Any],
        event_user_id: str | None,
        event_device_id: str | None,
    ) -> bool:
        expected_user_id = str(pending_conf.get("expected_user_id") or "")
        if expected_user_id and event_user_id and str(event_user_id) != expected_user_id:
            return False
        expected_device_id = str(pending_conf.get("expected_device_id") or "")
        if expected_device_id and event_device_id and str(event_device_id) != expected_device_id:
            return False
        return True

    async def _send_confirmation_notification(
        self,
        operation_id: str,
    ) -> tuple[bool, dict[str, str]]:
        target = str(self._cfg().get(CONF_CONFIRMATION_DEVICE) or "").strip()
        if not target:
            return False, {}
        services = self.hass.services.async_services().get("notify", {})
        if target not in services:
            return False, {}
        device_info = next(
            (d for d in get_mobile_app_devices(self.hass) if d["id"] == target),
            {},
        )
        payload = {
            "title": "Люкс Вода — подтвердите заказ",
            "message": "Заказать 2 бутылки воды (19 л) на завтра, оплата картой курьеру?",
            "data": {
                "tag": f"lux_water_confirm_{self.entry.entry_id}",
                "actions": [
                    {
                        "action": f"{ACTION_CONFIRM_PREFIX}{operation_id}",
                        "title": "Подтвердить заказ",
                    },
                    {
                        "action": f"{ACTION_CANCEL_PREFIX}{operation_id}",
                        "title": "Отменить",
                        "destructive": True,
                    },
                ],
            },
        }
        try:
            await self.hass.services.async_call("notify", target, payload, blocking=True)
            return True, device_info
        except Exception as exc:
            _LOGGER.warning("Confirmation notify.%s failed: %s", target, type(exc).__name__)
            return False, {}

    async def _request_confirmation(self) -> None:
        if self._shutting_down:
            return
        existing = self._state.get("pending_confirmation")
        if existing and time.time() < float(existing.get("expires_ts") or 0):
            return

        target = str(self._cfg().get(CONF_CONFIRMATION_DEVICE) or "").strip()
        services = self.hass.services.async_services().get("notify", {})
        if not target or target not in services:
            self._state["status"] = STATUS_ERROR
            self._state["last_error"] = "Выбранное устройство подтверждения недоступно"
            await self._safe_save_state()
            self._ha_notify("order_result", "Lux Water: Ошибка подтверждения", self._state["last_error"])
            return

        self._cancel_confirmation_timer()
        op_id = uuid4().hex[:16]
        now_ts = time.time()
        device_info = next(
            (d for d in get_mobile_app_devices(self.hass) if d["id"] == target),
            {},
        )
        self._state["pending_confirmation"] = {
            "operation_id": op_id,
            "created_ts": now_ts,
            "expires_ts": now_ts + self._confirmation_timeout,
            "target_device": target,
            "expected_user_id": device_info.get("user_id") or "",
            "expected_device_id": device_info.get("device_id") or "",
        }
        self._state["status"] = STATUS_AWAITING_CONFIRMATION
        self._state["last_error"] = None
        if not await self._safe_save_state():
            self._state["pending_confirmation"] = None
            self._state["status"] = STATUS_ERROR
            self._state["last_error"] = "Ошибка сохранения состояния подтверждения"
            self.async_set_updated_data(self._build_data())
            self._ha_notify("order_result", "Lux Water: Ошибка оформления", self._state["last_error"])
            return

        sent, _ = await self._send_confirmation_notification(op_id)
        if not sent:
            self._state["pending_confirmation"] = None
            self._state["status"] = STATUS_ERROR
            self._state["last_error"] = "Выбранное устройство подтверждения недоступно"
            await self._safe_save_state()
            self._ha_notify("order_result", "Lux Water: Ошибка подтверждения", self._state["last_error"])
            return

        @callback
        def _on_timeout(_now: Any) -> None:
            if not self._shutting_down:
                self._spawn_task(self.async_expire_confirmation(op_id))

        self._confirmation_timer_unsub = async_call_later(
            self.hass,
            self._confirmation_timeout,
            _on_timeout,
        )

    async def async_expire_confirmation(self, operation_id: str) -> None:
        pending_conf = self._state.get("pending_confirmation")
        if not pending_conf or str(pending_conf.get("operation_id")) != str(operation_id):
            return
        self._cancel_confirmation_timer()
        self._state["pending_confirmation"] = None
        if self._state.get("status") == STATUS_AWAITING_CONFIRMATION:
            self._state["status"] = STATUS_READY
        await self._safe_save_state()

    async def async_cancel_confirmation(
        self,
        operation_id: str,
        event_user_id: str | None = None,
        event_device_id: str | None = None,
    ) -> bool:
        if self._shutting_down:
            return False
        pending_conf = self._state.get("pending_confirmation")
        if not pending_conf or str(pending_conf.get("operation_id")) != str(operation_id):
            return False
        if not self._confirmation_sender_allowed(pending_conf, event_user_id, event_device_id):
            return False
        self._cancel_confirmation_timer()
        self._state["pending_confirmation"] = None
        if self._state.get("status") == STATUS_AWAITING_CONFIRMATION:
            self._state["status"] = STATUS_READY
        await self._safe_save_state()
        return True

    async def async_confirm_order(
        self,
        operation_id: str,
        event_user_id: str | None = None,
        event_device_id: str | None = None,
    ) -> bool:
        if self._shutting_down:
            return False
        pending_conf = self._state.get("pending_confirmation")
        if not pending_conf or str(pending_conf.get("operation_id")) != str(operation_id):
            return False
        if not self._confirmation_sender_allowed(pending_conf, event_user_id, event_device_id):
            return False
        if time.time() > float(pending_conf.get("expires_ts") or 0):
            await self.async_expire_confirmation(operation_id)
            return False
        self._cancel_confirmation_timer()
        self._state["pending_confirmation"] = None
        self._state["status"] = STATUS_READY
        await self._safe_save_state()
        await self._execute_order()
        return True

    async def async_place_order(self) -> None:
        if self._shutting_down:
            return
        if self._order_lock.locked():
            await self._notify(
                EVENT_DUPLICATE_BLOCKED,
                f"lux-water-dup-{uuid4()}",
                "Повторный заказ заблокирован",
                "Операция оформления уже выполняется.",
            )
            return

        if self._state.get("status") == STATUS_UNCERTAIN or self._state.get("pending_operation"):
            msg = "Результат предыдущего оформления не подтверждён. Повторный заказ заблокирован."
            await self._notify(
                EVENT_ORDER_UNCERTAIN,
                f"lux-water-uncertain-{uuid4()}",
                "Требуется проверка заказа",
                msg,
            )
            self._ha_notify("order_result", "Lux Water: Требуется проверка заказа", msg)
            return

        if bool(self._cfg().get(CONF_REQUIRE_CONFIRMATION, DEFAULT_REQUIRE_CONFIRMATION)):
            await self._request_confirmation()
            return

        await self._execute_order()

    async def _execute_order(self) -> None:
        if self._shutting_down:
            return
        if self._order_lock.locked():
            await self._notify(
                EVENT_DUPLICATE_BLOCKED,
                f"lux-water-dup-{uuid4()}",
                "Повторный заказ заблокирован",
                "Операция оформления уже выполняется.",
            )
            return

        if self._state.get("status") == STATUS_UNCERTAIN or self._state.get("pending_operation"):
            msg = "Результат предыдущего оформления не подтверждён. Повторный заказ заблокирован."
            await self._notify(
                EVENT_ORDER_UNCERTAIN,
                f"lux-water-uncertain-{uuid4()}",
                "Требуется проверка заказа",
                msg,
            )
            self._ha_notify("order_result", "Lux Water: Требуется проверка заказа", msg)
            return

        async with self._order_lock:
            self._active_order_task = asyncio.current_task()
            cfg = self._cfg()
            run_id = uuid4().hex[:12]
            self._state["status"] = STATUS_ORDERING
            self._state["last_error"] = None
            if not await self._safe_save_state():
                self._state["status"] = STATUS_ERROR
                self._state["last_error"] = "Ошибка сохранения состояния заказа"
                self.async_set_updated_data(self._build_data())
                self._ha_notify("order_result", "Lux Water: Ошибка оформления", self._state["last_error"])
                self._active_order_task = None
                return

            await self._notify(
                EVENT_ORDER_STARTED,
                f"lux-water-start-{run_id}",
                "Начато оформление заказа",
                "Запущена проверка и подготовка заказа воды.",
            )

            try:
                try:
                    await self.api.login(cfg[CONF_LOGIN], cfg[CONF_PASSWORD])
                    init_data = await self.api.get_init_data()
                except LuxWaterCaptchaError as exc:
                    err_text = _safe_error_text(exc)
                    self._state["status"] = STATUS_ERROR
                    self._state["last_error"] = err_text
                    await self._safe_save_state()
                    await self._notify(
                        EVENT_ORDER_ERROR,
                        f"lux-water-captcha-{run_id}",
                        "Требуется подтверждение",
                        err_text,
                    )
                    self._ha_notify("order_result", "Lux Water: Требуется подтверждение", err_text)
                    return
                except Exception as exc:
                    err_text = _safe_error_text(exc)
                    self._state["status"] = STATUS_ERROR
                    self._state["last_error"] = err_text
                    await self._safe_save_state()
                    await self._notify(
                        EVENT_AUTH_ERROR,
                        f"lux-water-auth-{run_id}",
                        "Ошибка авторизации",
                        err_text,
                    )
                    self._ha_notify("order_result", "Lux Water: Ошибка авторизации", err_text)
                    return

                try:
                    tomorrow = (
                        datetime.now(ZoneInfo(TZ_YEKATERINBURG)) + timedelta(days=1)
                    ).strftime("%d.%m.%Y")
                    existing_orders = await self.api.get_orders()
                    existing_order_ids = [
                        str(o["id"]) for o in existing_orders if o.get("id") is not None
                    ]

                    for order in existing_orders:
                        if order.get("canceled"):
                            continue
                        status_str = str(order.get("status") or "").lower()
                        if any(k in status_str for k in ("доставлен", "отменен", "отменён", "выполнен")):
                            continue
                        if str(order.get("deliveryDate") or "") == tomorrow:
                            has_same = any(
                                int(it.get("productId", 0)) == PRODUCT_ID
                                for it in (order.get("items") or [])
                            )
                            if has_same:
                                msg = f"Обнаружен активный заказ №{order.get('id')} на {tomorrow}."
                                self._state["status"] = STATUS_READY
                                await self._safe_save_state()
                                await self._notify(
                                    EVENT_DUPLICATE_BLOCKED,
                                    f"lux-water-active-{order.get('id')}",
                                    "Повторный заказ заблокирован",
                                    msg,
                                )
                                self._ha_notify("order_result", "Lux Water: Повторный заказ заблокирован", msg)
                                return

                    user = init_data.get("userData") or {}
                    addresses = user.get("addresses") or []
                    target_addr_id = str(cfg.get(CONF_ADDRESS_ID) or "")
                    addr = next((a for a in addresses if str(a.get("ID")) == target_addr_id), None)
                    if not addr and len(addresses) == 1 and not target_addr_id:
                        addr = addresses[0]
                    if not addr:
                        raise LuxWaterError("Выбранный адрес доставки недоступен")

                    city_id = str(addr.get("UF_GORODID") or init_data.get("selectedCityId") or "")
                    if not city_id:
                        raise LuxWaterError("Не удалось определить город доставки")
                    await self.api.set_city(city_id)

                    cart = await self.api.get_cart()
                    if cart.get("items") or cart.get("itemsDelay"):
                        await self.api.clear_cart()

                    catalog = await self.api.get_water_catalog()
                    product = next((p for p in catalog if p["id"] == PRODUCT_ID), None)
                    if not product:
                        msg = f"Товар «{PRODUCT_NAME}» (ID {PRODUCT_ID}) отсутствует в каталоге."
                        self._state["status"] = STATUS_READY
                        await self._safe_save_state()
                        await self._notify(
                            EVENT_PRODUCT_UNAVAILABLE,
                            f"lux-water-prod-{run_id}",
                            "Товар недоступен",
                            msg,
                        )
                        self._ha_notify("order_result", "Lux Water: Товар недоступен", msg)
                        return

                    await self.api.add_to_cart(PRODUCT_ID, PRODUCT_QUANTITY)
                    cart = await self.api.get_cart()
                    cart_items = cart.get("items") or []
                    if (
                        len(cart_items) != 1
                        or int(cart_items[0].get("productId", 0)) != PRODUCT_ID
                        or int(cart_items[0].get("quantity", 0)) != PRODUCT_QUANTITY
                    ):
                        raise LuxWaterError("Содержимое корзины не соответствует ожидаемому")

                    self.api.set_return_tare_cookie(cart_items, init_data.get("tareItems") or [])
                    checkout = await self.api.get_checkout_data()
                    order_init = checkout["initial_data"]

                    pay_systems = order_init.get("paySystems") or []
                    card_pay = next(
                        (p for p in pay_systems if COURIER_CARD_NAME in str(p.get("name") or "").lower()),
                        None,
                    )
                    if not card_pay:
                        msg = "Оплата картой курьеру недоступна. Заказ не создан."
                        self._state["status"] = STATUS_READY
                        await self._safe_save_state()
                        await self._notify(
                            EVENT_PAYMENT_UNAVAILABLE,
                            f"lux-water-pay-{run_id}",
                            "Способ оплаты недоступен",
                            msg,
                        )
                        self._ha_notify("order_result", "Lux Water: Способ оплаты недоступен", msg)
                        return

                    intervals = await self.api.get_delivery_intervals(
                        tomorrow,
                        addr["UF_XML_ID"],
                        city_id,
                    )
                    free_interval = next((it for it in intervals if not it.get("pay")), None)
                    if not free_interval:
                        msg = "На завтра отсутствуют доступные интервалы бесплатной доставки."
                        self._state["status"] = STATUS_READY
                        await self._safe_save_state()
                        await self._notify(
                            EVENT_DELIVERY_UNAVAILABLE,
                            f"lux-water-delivery-{run_id}",
                            "Не удалось заказать воду",
                            msg,
                        )
                        self._ha_notify("order_result", "Lux Water: Доставка недоступна", msg)
                        return

                    delivery = next(
                        (d for d in order_init.get("delivery") or [] if d.get("checked")),
                        (order_init.get("delivery") or [{}])[0],
                    )
                    expected_total = _extract_checkout_total(order_init, cart, delivery)
                    if expected_total <= 0:
                        raise LuxWaterError("Не удалось определить итоговую стоимость заказа")

                    props = {p["fieldName"]: p.get("value") or "" for p in order_init.get("props") or []}
                    comment = str(cfg.get(CONF_COMMENT) or DEFAULT_COMMENT).strip()

                    payload = {
                        "confirmorder": "Y",
                        "profile_change": "N",
                        "is_ajax_post": "Y",
                        "json": "Y",
                        "sessid": checkout["sessid"],
                        "DELIVERY_ID": str(delivery.get("id", "2")),
                        "PAY_SYSTEM_ID": str(card_pay["id"]),
                        "ORDER_DESCRIPTION": comment,
                        "ORDER_PROP_1": props.get("ORDER_PROP_1") or user.get("name", ""),
                        "ORDER_PROP_2": props.get("ORDER_PROP_2") or user.get("email", ""),
                        "ORDER_PROP_3": props.get("ORDER_PROP_3") or user.get("phone", ""),
                        "ORDER_PROP_4": props.get("ORDER_PROP_4") or "",
                        "ORDER_PROP_7": addr["UF_NAME"],
                        "ORDER_PROP_38": addr["UF_XML_ID"],
                        "ORDER_PROP_21": tomorrow,
                        "ORDER_PROP_22": free_interval["value"],
                        "ORDER_PROP_35": "day",
                    }

                    for req_key in (
                        "ORDER_PROP_1",
                        "ORDER_PROP_3",
                        "ORDER_PROP_4",
                        "ORDER_PROP_7",
                        "ORDER_PROP_38",
                        "ORDER_PROP_21",
                        "ORDER_PROP_22",
                        "PAY_SYSTEM_ID",
                    ):
                        if not payload.get(req_key):
                            raise LuxWaterError(f"Отсутствует обязательное поле оформления: {req_key}")

                    now_ts = time.time()
                    pending = {
                        "product_id": PRODUCT_ID,
                        "product_name": cart_items[0].get("name") or PRODUCT_NAME,
                        "quantity": PRODUCT_QUANTITY,
                        "address_name": addr["UF_NAME"],
                        "delivery_date": tomorrow,
                        "delivery_interval": free_interval["value"],
                        "payment_id": str(card_pay["id"]),
                        "payment_name": card_pay["name"],
                        "expected_sum": cart.get("sum"),
                        "expected_total": str(expected_total),
                        "existing_order_ids": existing_order_ids,
                        "server_rejected": False,
                        "created_ts": now_ts,
                        "created_at": datetime.now(ZoneInfo(TZ_YEKATERINBURG)).strftime("%d.%m.%Y %H:%M"),
                    }
                    self._state["pending_operation"] = pending
                    try:
                        await self._save_state()
                    except Exception:
                        self._state["pending_operation"] = None
                        self._state["status"] = STATUS_ERROR
                        self._state["last_error"] = "Ошибка сохранения состояния перед отправкой заказа"
                        self.async_set_updated_data(self._build_data())
                        await self._notify(
                            EVENT_ORDER_ERROR,
                            f"lux-water-save-{run_id}",
                            "Ошибка оформления",
                            self._state["last_error"],
                        )
                        self._ha_notify("order_result", "Lux Water: Ошибка оформления", self._state["last_error"])
                        return

                except Exception as exc:
                    err_text = _safe_error_text(exc)
                    self._state["status"] = STATUS_ERROR
                    self._state["last_error"] = err_text
                    await self._safe_save_state()
                    await self._notify(
                        EVENT_ORDER_ERROR,
                        f"lux-water-prep-{run_id}",
                        "Ошибка оформления",
                        err_text,
                    )
                    self._ha_notify("order_result", "Lux Water: Ошибка оформления", err_text)
                    return

                candidate_order_id: str | None = None
                try:
                    res = await self.api.submit_order(payload)
                    redirect = res.get("redirect")
                    if not redirect:
                        pending["server_rejected"] = True
                        await self._safe_save_state()
                        raise LuxWaterError("Сервер отклонил оформление заказа")
                    m_order = re.search(r"ORDER_ID=(\d+)", str(redirect))
                    candidate_order_id = m_order.group(1) if m_order else None
                    if candidate_order_id:
                        pending["candidate_order_id"] = candidate_order_id
                        await self._safe_save_state()
                except Exception as exc:
                    self._state["last_error"] = _safe_error_text(exc)

                orders: list[dict[str, Any]] = []
                history_ok = False
                try:
                    orders = await self._enrich_candidate_orders(await self.api.get_orders(), pending)
                    history_ok = True
                except Exception as exc:
                    _LOGGER.warning("Order history check failed after submit: %s", type(exc).__name__)

                matched = self._match_order(orders, pending, candidate_order_id=candidate_order_id)
                if matched:
                    self._apply_confirmed_order(matched, pending)
                    await self._safe_save_state()
                    await self._notify_order_confirmed()
                    return

                if history_ok and pending.get("server_rejected"):
                    self._state["pending_operation"] = None
                    self._state["status"] = STATUS_ERROR
                    self._state["last_error"] = "Сервер отклонил оформление заказа"
                    await self._safe_save_state()
                    await self._notify(
                        EVENT_ORDER_ERROR,
                        f"lux-water-reject-{run_id}",
                        "Ошибка оформления",
                        self._state["last_error"],
                    )
                    self._ha_notify("order_result", "Lux Water: Ошибка оформления", self._state["last_error"])
                    return

                self._state["status"] = STATUS_UNCERTAIN
                await self._safe_save_state()
                msg = "Результат оформления не подтверждён. Повторный заказ заблокирован."
                await self._notify(
                    EVENT_ORDER_UNCERTAIN,
                    f"lux-water-uncertain-{run_id}",
                    "Требуется проверка заказа",
                    msg,
                )
                self._ha_notify("order_result", "Lux Water: Требуется проверка заказа", msg)

            except asyncio.CancelledError:
                if self._state.get("pending_operation"):
                    self._state["status"] = STATUS_UNCERTAIN
                else:
                    self._state["status"] = STATUS_ERROR
                self._state["last_error"] = "Операция оформления прервана"
                try:
                    await asyncio.shield(self._store.async_save(self._state))
                except Exception:
                    pass
                self.async_set_updated_data(self._build_data())
                raise
            finally:
                self._active_order_task = None
                if self._state.get("status") == STATUS_ORDERING:
                    self._state["status"] = (
                        STATUS_UNCERTAIN if self._state.get("pending_operation") else STATUS_ERROR
                    )
                    self.async_set_updated_data(self._build_data())

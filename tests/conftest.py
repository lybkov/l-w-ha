from __future__ import annotations

from datetime import datetime, timedelta
import html
import json
from pathlib import Path
import sys
import time
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pytest
import pytest_asyncio

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from homeassistant import config_entries, loader
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.setup import async_setup_component


def tomorrow_str() -> str:
    return (datetime.now(ZoneInfo("Asia/Yekaterinburg")) + timedelta(days=1)).strftime("%d.%m.%Y")


def make_orders_html(orders: list[dict[str, Any]]) -> str:
    encoded = html.escape(json.dumps(orders, ensure_ascii=False), quote=True)
    return f'<html><body><orders-history :orders-data="{encoded}"></orders-history></body></html>'


def make_checkout_html(
    sessid: str = "0123456789abcdef0123456789abcdef",
    pay_systems: list[dict[str, Any]] | None = None,
    total: float | None = 848,
) -> str:
    if pay_systems is None:
        pay_systems = [
            {"id": "1", "name": "Наличные курьеру"},
            {"id": "12", "name": "Картой курьеру"},
            {"id": "16", "name": "Онлайн-оплата на сайте"},
        ]
    init_data: dict[str, Any] = {
        "paySystems": pay_systems,
        "delivery": [{"id": "2", "name": "Доставка", "checked": True, "price": 0}],
        "props": [
            {"fieldName": "ORDER_PROP_1", "value": "Иван Иванов"},
            {"fieldName": "ORDER_PROP_2", "value": "user@example.com"},
            {"fieldName": "ORDER_PROP_3", "value": "+79000000000"},
            {"fieldName": "ORDER_PROP_4", "value": "620000"},
        ],
    }
    if total is not None:
        init_data["total"] = total
    encoded = html.escape(json.dumps(init_data, ensure_ascii=False), quote=True)
    return (
        f'<html><script>"bitrix_sessid":"{sessid}"</script>'
        f'<order-form :initial-data="{encoded}" :addresses="[]"></order-form></html>'
    )


def make_catalog_html() -> str:
    return (
        '<product v-if="true" :initial="{ id: 77684, countInPackage: \'1\' }">'
        '<a href="/catalog/voda/19l-dp/">Вода 19л дп</a>'
        "</product>"
    )


def make_matching_order(
    order_id: str = "99001",
    delivery_date: str | None = None,
    address: str = "г. Екатеринбург, ул. Ленина, д. 1",
    total: float = 848,
    product_id: str = "77684",
    quantity: int = 2,
    pay_system: str = "Картой курьеру",
    timestamp: float | None = None,
    canceled: bool = False,
) -> dict[str, Any]:
    return {
        "id": int(order_id) if order_id.isdigit() else order_id,
        "timestamp": timestamp if timestamp is not None else time.time(),
        "deliveryDate": delivery_date or tomorrow_str(),
        "deliveryTime": "09:00 - 18:00",
        "status": "Создан",
        "canceled": canceled,
        "paySystemName": pay_system,
        "addressDelivery": address,
        "items": [{"productId": product_id, "quantity": quantity, "sum": total}],
        "sum": total,
        "total": total,
        "data": {
            "taraTotalPrice": 0,
            "orderDeliverySum": 0,
            "bonusesUsed": 0,
        },
    }


class LuxWaterMockServer:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []
        self.post_make_count = 0
        self.auth_payloads: list[dict[str, Any]] = []
        self.auth_ok = True
        self.auth_captcha = False
        self.orders: list[dict[str, Any]] = []
        self.orders_status = 200
        self.orders_html_override: str | None = None
        self.submit_status = 200
        self.submit_response: dict[str, Any] = {"redirect": "/personal/order/make/?ORDER_ID=99001"}
        self.submit_timeout = False
        self.on_submit: Any = None
        self.pay_systems: list[dict[str, Any]] | None = None
        self.intervals: list[dict[str, Any]] = [
            {"value": "09:00 - 14:00", "pay": True},
            {"value": "09:00 - 18:00", "pay": False},
        ]
        self.checkout_total: float | None = 848
        self.addresses: list[dict[str, Any]] = [
            {
                "ID": "101",
                "UF_NAME": "г. Екатеринбург, ул. Ленина, д. 1",
                "UF_XML_ID": "addr-xml-101",
                "UF_GORODID": "81",
            }
        ]
        self.cart_items: list[dict[str, Any]] = []
        self.catalog_present = True

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.calls.append((request.method, path))

        if path == "/api/v1/auth/":
            body = json.loads(request.content.decode("utf-8"))
            self.auth_payloads.append(body)
            if self.auth_captcha:
                return httpx.Response(200, json={"success": False, "message": "Введите капчу"})
            if not self.auth_ok:
                return httpx.Response(200, json={"success": False, "message": "Неверный логин или пароль"})
            return httpx.Response(200, json={"success": True})

        if path == "/api/v1/init-data/":
            return httpx.Response(
                200,
                json={
                    "data": {
                        "selectedCityId": 81,
                        "tareItems": [{"volume": "19000", "price": 400}],
                        "userData": {
                            "id": "1",
                            "isAuthorized": True,
                            "name": "Иван Иванов",
                            "email": "user@example.com",
                            "phone": "+79000000000",
                            "addresses": self.addresses,
                        },
                    }
                },
            )

        if path == "/api/v1/setCity/":
            return httpx.Response(200, json={"success": True})

        if path == "/api/v1/cart/":
            total_sum = sum(it.get("sum", 0) for it in self.cart_items)
            return httpx.Response(200, json={"items": self.cart_items, "itemsDelay": [], "sum": total_sum})

        if path == "/api/v1/cart/clear/":
            self.cart_items = []
            return httpx.Response(200, json={"success": True})

        if path == "/catalog/voda/":
            html_body = make_catalog_html() if self.catalog_present else "<html></html>"
            return httpx.Response(200, text=html_body)

        if path == "/api/v1/products/get-balance/":
            return httpx.Response(200, json={"items": [{"productId": "77684", "price": 424}]})

        if path == "/api/v1/products/add-to-cart/":
            self.cart_items = [
                {
                    "cartId": 555,
                    "productId": "77684",
                    "quantity": 2,
                    "price": 424,
                    "sum": 848,
                    "name": "Вода 19л дп",
                    "volume": 19000,
                }
            ]
            return httpx.Response(200, json={"success": True})

        if path == "/personal/order/make/" and request.method == "GET":
            return httpx.Response(
                200,
                text=make_checkout_html(pay_systems=self.pay_systems, total=self.checkout_total),
            )

        if path == "/api/v1/user/delivery-time/":
            return httpx.Response(200, json={"items": self.intervals})

        if path == "/personal/order/make/" and request.method == "POST":
            self.post_make_count += 1
            if self.on_submit:
                self.on_submit(self)
            if self.submit_timeout:
                raise httpx.ReadTimeout("Timed out")
            return httpx.Response(self.submit_status, json=self.submit_response)

        if path == "/personal/order/":
            if self.orders_status in (301, 302, 303, 307, 308):
                return httpx.Response(self.orders_status, headers={"Location": "https://l-w.ru/"})
            if self.orders_status != 200:
                return httpx.Response(self.orders_status, text="Error")
            body = (
                self.orders_html_override
                if self.orders_html_override is not None
                else make_orders_html(self.orders)
            )
            return httpx.Response(200, text=body)

        return httpx.Response(404)


@pytest_asyncio.fixture
async def hass(tmp_path: Path) -> HomeAssistant:
    (tmp_path / "custom_components").symlink_to(ROOT / "custom_components")
    ha = HomeAssistant(str(tmp_path))
    loader.async_setup(ha)
    await dr.async_load(ha)
    await er.async_load(ha)
    ha.config_entries = config_entries.ConfigEntries(ha, {})
    await ha.config_entries.async_initialize()
    await ha.async_start()
    await async_setup_component(ha, "persistent_notification", {})
    try:
        yield ha
    finally:
        await ha.async_stop()

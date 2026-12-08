from __future__ import annotations

import html
import json
import re
import urllib.parse
from typing import Any

import httpx

from .const import ALLOWED_HOST, BASE_URL


class LuxWaterError(Exception):
    pass


class LuxWaterAuthError(LuxWaterError):
    pass


class LuxWaterCaptchaError(LuxWaterError):
    pass


class LuxWaterApi:
    def __init__(self) -> None:
        self._client = httpx.AsyncClient(
            verify=True,
            timeout=30.0,
            follow_redirects=False,
            event_hooks={"request": [self._guard_request]},
        )

    async def _guard_request(self, request: httpx.Request) -> None:
        if request.url.host != ALLOWED_HOST:
            request.headers.pop("cookie", None)
            request.headers.pop("authorization", None)
            raise LuxWaterError(f"Blocked cross-domain request to {request.url.host}")

    async def close(self) -> None:
        await self._client.aclose()

    async def login(self, login: str, password: str) -> None:
        resp = await self._client.post(
            f"{BASE_URL}/api/v1/auth/",
            json={"login": login, "password": password, "remember": "N"},
        )
        resp.raise_for_status()
        try:
            data = resp.json()
        except ValueError as exc:
            raise LuxWaterError("Invalid authentication response") from exc
        if not isinstance(data, dict) or not data.get("success"):
            msg = str(data.get("message") or "") if isinstance(data, dict) else ""
            lowered = msg.lower()
            if any(k in lowered for k in ("captcha", "капч", "sms", "смс", "код")):
                raise LuxWaterCaptchaError("CAPTCHA or SMS verification required")
            raise LuxWaterAuthError("Authentication failed")

    async def get_init_data(self) -> dict[str, Any]:
        resp = await self._client.get(f"{BASE_URL}/api/v1/init-data/")
        resp.raise_for_status()
        data = resp.json().get("data") or {}
        if not (data.get("userData") or {}).get("isAuthorized"):
            raise LuxWaterAuthError("Session is not authorized")
        return data

    async def set_city(self, city_id: str) -> None:
        self._client.cookies.set("selectedCityId", str(city_id), domain=ALLOWED_HOST)
        resp = await self._client.post(
            f"{BASE_URL}/api/v1/setCity/",
            data={"cityId": str(city_id)},
        )
        resp.raise_for_status()

    async def get_cart(self) -> dict[str, Any]:
        resp = await self._client.get(f"{BASE_URL}/api/v1/cart/")
        resp.raise_for_status()
        return resp.json()

    async def clear_cart(self) -> None:
        resp = await self._client.post(f"{BASE_URL}/api/v1/cart/clear/")
        resp.raise_for_status()
        cart = await self.get_cart()
        if cart.get("items") or cart.get("itemsDelay"):
            raise LuxWaterError("Cart is not empty after clear")

    async def get_water_catalog(self) -> list[dict[str, Any]]:
        resp = await self._client.get(f"{BASE_URL}/catalog/voda/")
        resp.raise_for_status()
        items: list[dict[str, Any]] = []
        for block in resp.text.split("<product v-if=")[1:]:
            m_id = re.search(r"id\s*:\s*(\d+)", block)
            m_title = re.search(
                r'href="(/catalog/voda/[^"]+)"[^>]*>\s*([^<\n]+?)\s*</a>',
                block,
            )
            m_cnt = re.search(r"countInPackage\s*:\s*'(\d+)'", block)
            if m_id and m_title:
                items.append({
                    "id": int(m_id.group(1)),
                    "name": html.unescape(m_title.group(2).strip()),
                    "url": m_title.group(1),
                    "multiplicity": int(m_cnt.group(1)) if m_cnt else 1,
                })
        if not items:
            return []
        payload = {f"productId[{i}]": item["id"] for i, item in enumerate(items)}
        bal_resp = await self._client.post(
            f"{BASE_URL}/api/v1/products/get-balance/",
            data=payload,
        )
        bal_resp.raise_for_status()
        raw_items = bal_resp.json().get("items", [])
        bal_map = (
            {int(x["productId"]): x for x in raw_items}
            if isinstance(raw_items, list)
            else {int(k): v for k, v in raw_items.items()}
        )
        for item in items:
            info = bal_map.get(item["id"], {})
            item["price"] = info.get("price")
        return items

    async def add_to_cart(self, product_id: int, quantity: int) -> None:
        resp = await self._client.post(
            f"{BASE_URL}/api/v1/products/add-to-cart/",
            data={
                "products[0][id]": str(product_id),
                "products[0][quantity]": str(quantity),
            },
        )
        resp.raise_for_status()
        try:
            data = resp.json()
        except ValueError as exc:
            raise LuxWaterError("Invalid add-to-cart response") from exc
        if not isinstance(data, dict) or not data.get("success"):
            raise LuxWaterError("Add to cart failed")

    def set_return_tare_cookie(
        self,
        cart_items: list[dict[str, Any]],
        tare_items: list[dict[str, Any]],
    ) -> None:
        tare_cookie = []
        for item in cart_items:
            tare = next(
                (t for t in tare_items if str(t.get("volume")) == str(item.get("volume"))),
                None,
            )
            if tare:
                tare_cookie.append({
                    "cartItemId": item["cartId"],
                    "productId": item["productId"],
                    "volume": item["volume"],
                    "quantity": item["quantity"],
                    "price": tare["price"],
                })
        self._client.cookies.set(
            "returnTareData",
            urllib.parse.quote(json.dumps(tare_cookie)),
            domain=ALLOWED_HOST,
        )

    async def get_checkout_data(self) -> dict[str, Any]:
        resp = await self._client.get(f"{BASE_URL}/personal/order/make/")
        if resp.status_code != 200:
            raise LuxWaterError(f"Checkout page returned HTTP {resp.status_code}")
        m_sess = re.search(r'"bitrix_sessid":"([a-f0-9]+)"', resp.text) or re.search(
            r"sessid['\":=\s]+([a-f0-9]{20,})",
            resp.text,
        )
        m_init = re.search(r':initial-data="([^"]+)"', resp.text)
        m_addr = re.search(r':addresses="([^"]+)"', resp.text)
        if not m_sess or not m_init:
            raise LuxWaterError("Failed to parse checkout form data")
        return {
            "sessid": m_sess.group(1),
            "initial_data": json.loads(html.unescape(m_init.group(1))),
            "addresses": json.loads(html.unescape(m_addr.group(1))) if m_addr else [],
        }

    async def get_delivery_intervals(
        self,
        delivery_date: str,
        address_xml_id: str,
        city_id: str,
    ) -> list[dict[str, Any]]:
        resp = await self._client.get(
            f"{BASE_URL}/api/v1/user/delivery-time/",
            params={
                "deliveryDate": delivery_date,
                "addressId": address_xml_id,
                "selectedCityId": city_id,
            },
        )
        resp.raise_for_status()
        return resp.json().get("items") or []

    async def submit_order(self, payload: dict[str, str]) -> dict[str, Any]:
        resp = await self._client.post(f"{BASE_URL}/personal/order/make/", data=payload)
        resp.raise_for_status()
        try:
            data = resp.json()
        except ValueError as exc:
            raise LuxWaterError("Invalid order submission response") from exc
        if not isinstance(data, dict):
            raise LuxWaterError("Unexpected order submission response")
        return data

    async def get_orders(self) -> list[dict[str, Any]]:
        resp = await self._client.get(f"{BASE_URL}/personal/order/")
        if resp.status_code in (301, 302, 303, 307, 308):
            raise LuxWaterAuthError("Session expired while fetching order history")
        resp.raise_for_status()
        if "<orders-history" not in resp.text:
            raise LuxWaterError("Failed to parse order history page")
        m = re.search(r':orders-data="([^"]*)"', resp.text)
        if not m:
            raise LuxWaterError("Missing orders-data attribute in order history")
        try:
            parsed = json.loads(html.unescape(m.group(1)))
        except ValueError as exc:
            raise LuxWaterError("Invalid order history JSON") from exc
        if not isinstance(parsed, list):
            raise LuxWaterError("Invalid order history format")
        return parsed

    async def get_order_detail(self, order_id: str) -> dict[str, Any] | None:
        try:
            resp = await self._client.get(f"{BASE_URL}/personal/order/{order_id}/")
            if resp.status_code != 200:
                return None
            if resp.headers.get("content-type", "").startswith("application/json"):
                data = resp.json()
                return data if isinstance(data, dict) else None
            m = re.search(r':order-data="([^"]*)"', resp.text)
            if m:
                parsed = json.loads(html.unescape(m.group(1)))
                return parsed if isinstance(parsed, dict) else None
        except Exception:
            return None
        return None

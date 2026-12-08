from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
import json
from typing import Any

import httpx
import pytest
from homeassistant.core import HomeAssistant

from custom_components.lux_water.const import (
    EVENT_ORDER_STARTED,
    EVENT_ORDER_SUCCESS,
    MY_MAX_PAYLOAD_BYTES,
    MY_STATUS_CONNECTED,
    MY_STATUS_DISABLED,
    MY_STATUS_ERROR,
    MY_STATUS_NOT_CONFIGURED,
    MY_STATUS_NOT_VERIFIED,
    MY_STATUS_RETRYING,
)
from custom_components.lux_water.notifications import MyNotifier, parse_retry_after


def _make_notifier(
    hass: HomeAssistant,
    entry_id: str,
    handler,
) -> MyNotifier:
    n = MyNotifier(hass, entry_id)
    n._client = httpx.AsyncClient(
        verify=True,
        timeout=15.0,
        follow_redirects=False,
        transport=httpx.MockTransport(handler),
    )
    return n


def test_parse_retry_after_seconds_and_http_date() -> None:
    assert parse_retry_after("12") == 12.0
    assert parse_retry_after("2.5") == 2.5
    future = datetime.now(timezone.utc) + timedelta(seconds=30)
    parsed = parse_retry_after(format_datetime(future, usegmt=True))
    assert 20.0 <= parsed <= 35.0
    assert parse_retry_after("invalid", default=45.0) == 45.0


@pytest.mark.asyncio
async def test_status_lifecycle_and_not_connected_before_success(hass: HomeAssistant) -> None:
    n = _make_notifier(hass, "e1", lambda req: httpx.Response(201, json={"ok": True}))
    await n.async_initialize(False, "", "", [EVENT_ORDER_SUCCESS])
    assert n.status == MY_STATUS_DISABLED

    await n.async_configure(True, "", "", [EVENT_ORDER_SUCCESS])
    assert n.status == MY_STATUS_NOT_CONFIGURED

    await n.async_configure(True, "https://my.example.com/notify", "tok-1", [EVENT_ORDER_SUCCESS])
    assert n.status == MY_STATUS_NOT_VERIFIED

    await n.async_enqueue(EVENT_ORDER_SUCCESS, "evt-1", "Title", "Body", "success")
    for _ in range(20):
        if n.queue_size == 0 and n.status == MY_STATUS_CONNECTED:
            break
        await asyncio.sleep(0.05)
    assert n.status == MY_STATUS_CONNECTED
    assert n.queue_size == 0
    await n.async_close()


@pytest.mark.asyncio
async def test_event_filtering_and_deduplication_across_restart(hass: HomeAssistant) -> None:
    sent: list[dict[str, Any]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        sent.append(json.loads(req.content.decode("utf-8")))
        return httpx.Response(200, json={"ok": True})

    n = _make_notifier(hass, "e2", handler)
    await n.async_initialize(True, "https://my.example.com/notify", "tok-2", [EVENT_ORDER_SUCCESS])

    await n.async_enqueue(EVENT_ORDER_STARTED, "evt-start", "Started", "Msg", "info")
    assert n.queue_size == 0

    await n.async_enqueue(EVENT_ORDER_SUCCESS, "order-100", "Success", "Msg", "success")
    await n.async_enqueue(EVENT_ORDER_SUCCESS, "order-100", "Success", "Msg", "success")
    for _ in range(20):
        if len(sent) == 1 and n.queue_size == 0:
            break
        await asyncio.sleep(0.05)
    assert len(sent) == 1
    await n.async_close()

    n2 = _make_notifier(hass, "e2", handler)
    await n2.async_initialize(True, "https://my.example.com/notify", "tok-2", [EVENT_ORDER_SUCCESS])
    await n2.async_enqueue(EVENT_ORDER_SUCCESS, "order-100", "Success", "Msg", "success")
    await asyncio.sleep(0.1)
    assert len(sent) == 1
    await n2.async_close()


@pytest.mark.asyncio
async def test_http_codes_retry_after_and_test_notification_queue(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    responses: list[httpx.Response] = [
        httpx.Response(429, headers={"Retry-After": "1"}),
        httpx.Response(503, headers={"Retry-After": "1"}),
        httpx.Response(201, json={"ok": True}),
        httpx.Response(401),
        httpx.Response(422),
    ]
    seen_ids: list[str] = []
    sleeps: list[float] = []

    orig_sleep = asyncio.sleep

    async def fast_sleep(sec: float) -> None:
        if sec >= 0.5:
            sleeps.append(sec)
        await orig_sleep(0)

    monkeypatch.setattr("custom_components.lux_water.notifications.asyncio.sleep", fast_sleep)

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        seen_ids.append(body["id"])
        return responses.pop(0)

    n = _make_notifier(hass, "e3", handler)
    await n.async_initialize(True, "https://my.example.com/notify", "tok-3", [EVENT_ORDER_SUCCESS])

    ok, _ = await n.async_send_test()
    assert ok is True
    for _ in range(30):
        if n.status == MY_STATUS_CONNECTED and n.queue_size == 0:
            break
        await asyncio.sleep(0.02)
    assert n.status == MY_STATUS_CONNECTED
    assert len(set(seen_ids)) == 1
    assert len(seen_ids) == 3
    assert sleeps[:2] == [1.0, 1.0]

    await n.async_enqueue(EVENT_ORDER_SUCCESS, "evt-401", "T", "M", "success")
    for _ in range(20):
        if n.status == MY_STATUS_ERROR and n.queue_size == 0:
            break
        await asyncio.sleep(0.02)
    assert n.status == MY_STATUS_ERROR

    await n.async_enqueue(EVENT_ORDER_SUCCESS, "evt-422", "T", "M", "success")
    for _ in range(20):
        if not responses and n.queue_size == 0:
            break
        await asyncio.sleep(0.02)
    assert n.status == MY_STATUS_ERROR
    await n.async_close()


@pytest.mark.asyncio
async def test_queue_isolation_and_preserve_on_disable_and_source_change(hass: HomeAssistant) -> None:
    sent_urls: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        sent_urls.append(str(req.url))
        return httpx.Response(500)

    n = _make_notifier(hass, "e4", handler)
    await n.async_initialize(True, "https://old.example.com/n", "tok-old", [EVENT_ORDER_SUCCESS])
    await n._stop_worker()
    await n.async_enqueue(EVENT_ORDER_SUCCESS, "evt-old", "Old", "Msg", "success")
    await asyncio.sleep(0.02)
    assert n.queue_size == 1

    await n.async_configure(False, "https://old.example.com/n", "tok-old", [EVENT_ORDER_SUCCESS])
    assert n.status == MY_STATUS_DISABLED
    assert n.queue_size == 1

    sent_urls.clear()
    await n.async_configure(
        True,
        "https://new.example.com/n",
        "tok-new",
        [EVENT_ORDER_SUCCESS],
        clear_previous_queue=False,
    )
    assert n.queue_size == 0
    assert n.queue_size_for("https://old.example.com/n", "tok-old") == 1
    await asyncio.sleep(0.05)
    assert sent_urls == []

    await n.async_configure(True, "https://old.example.com/n", "tok-old", [EVENT_ORDER_SUCCESS])
    assert n.queue_size == 1

    await n.async_configure(
        True,
        "https://new.example.com/n",
        "tok-new",
        [EVENT_ORDER_SUCCESS],
        clear_previous_queue=True,
    )
    assert n.queue_size_for("https://old.example.com/n", "tok-old") == 0
    await n.async_close()


@pytest.mark.asyncio
async def test_payload_size_limit_and_save_error_isolation(hass: HomeAssistant) -> None:
    n = _make_notifier(hass, "e5", lambda req: httpx.Response(200))
    fitted = n._fit_payload({
        "id": "x" * 200,
        "title": "t" * 500,
        "message": "m" * 100000,
        "level": "info",
    })
    assert len(json.dumps(fitted, ensure_ascii=False).encode("utf-8")) <= MY_MAX_PAYLOAD_BYTES

    async def broken_save(_data: Any) -> None:
        raise OSError("Disk full")

    n._store.async_save = broken_save  # type: ignore[method-assign]
    await n.async_initialize(True, "https://my.example.com/n", "tok", [EVENT_ORDER_SUCCESS])
    await n.async_enqueue(EVENT_ORDER_SUCCESS, "evt-disk", "T", "M", "success")
    assert n.queue_size == 1
    await n.async_close()

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Callable
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from hashlib import sha256
import json
import logging
import time
from typing import Any
from uuid import uuid4

import httpx
from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store

from .const import (
    DOMAIN,
    MY_MAX_PAYLOAD_BYTES,
    MY_RATE_LIMIT_PER_MIN,
    MY_STATUS_CONNECTED,
    MY_STATUS_DISABLED,
    MY_STATUS_ERROR,
    MY_STATUS_NOT_CONFIGURED,
    MY_STATUS_NOT_VERIFIED,
    MY_STATUS_RETRYING,
)

_LOGGER = logging.getLogger(__name__)
_MAX_SENT_IDS = 200


def parse_retry_after(header_value: str | None, default: float = 60.0) -> float:
    if not header_value:
        return default
    raw = header_value.strip()
    try:
        return max(0.0, float(raw))
    except ValueError:
        pass
    try:
        dt = parsedate_to_datetime(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        delta = (dt - datetime.now(timezone.utc)).total_seconds()
        return max(0.0, delta)
    except (TypeError, ValueError):
        return default


class MyNotifier:
    def __init__(
        self,
        hass: HomeAssistant,
        entry_id: str,
        on_update: Callable[[], None] | None = None,
    ) -> None:
        self._hass = hass
        self._store: Store[dict[str, Any]] = Store(
            hass,
            1,
            f"{DOMAIN}_{entry_id}_notifications",
        )
        self._on_update = on_update
        self._client = httpx.AsyncClient(
            verify=True,
            timeout=15.0,
            follow_redirects=False,
        )
        self._enabled = False
        self._url = ""
        self._token = ""
        self._enabled_events: set[str] = set()
        self._queues: dict[str, list[dict[str, Any]]] = {}
        self._sent_ids: list[str] = []
        self._timestamps: deque[float] = deque()
        self._worker_task: asyncio.Task[None] | None = None
        self._wakeup = asyncio.Event()
        self._status = MY_STATUS_DISABLED
        self._last_error: str | None = None
        self._config_hash = ""
        self._verified = False

    @property
    def _queue(self) -> list[dict[str, Any]]:
        if not self._config_hash:
            return []
        return self._queues.setdefault(self._config_hash, [])

    @property
    def status(self) -> str:
        return self._status

    @property
    def queue_size(self) -> int:
        return len(self._queue)

    @property
    def last_error(self) -> str | None:
        return self._last_error

    @property
    def config_hash(self) -> str:
        return self._config_hash

    def queue_size_for(self, url: str, token: str) -> int:
        h = self._compute_hash(url.strip(), token.strip())
        return len(self._queues.get(h, []))

    def _notify_update(self) -> None:
        if self._on_update:
            self._on_update()

    def _compute_hash(self, url: str, token: str) -> str:
        return sha256(f"{url}|{token}".encode("utf-8")).hexdigest()

    async def async_initialize(
        self,
        enabled: bool,
        url: str,
        token: str,
        enabled_events: list[str],
    ) -> None:
        try:
            stored = await self._store.async_load() or {}
        except Exception as exc:
            _LOGGER.warning("Failed to load notification store: %s", type(exc).__name__)
            stored = {}
        self._config_hash = str(stored.get("config_hash") or "")
        raw_queues = stored.get("queues")
        if isinstance(raw_queues, dict):
            self._queues = {
                str(k): list(v) for k, v in raw_queues.items() if isinstance(v, list)
            }
        elif stored.get("queue") and self._config_hash:
            self._queues = {self._config_hash: list(stored["queue"])}
        self._sent_ids = list(stored.get("sent_ids") or [])[-_MAX_SENT_IDS:]
        await self.async_configure(enabled, url, token, enabled_events)

    async def async_configure(
        self,
        enabled: bool,
        url: str,
        token: str,
        enabled_events: list[str],
        clear_previous_queue: bool = False,
    ) -> None:
        clean_url = url.strip()
        clean_token = token.strip()
        new_hash = self._compute_hash(clean_url, clean_token) if (clean_url and clean_token) else ""

        if self._config_hash and new_hash != self._config_hash:
            if clear_previous_queue:
                self._queues.pop(self._config_hash, None)
            self._verified = False

        if new_hash:
            self._config_hash = new_hash
            self._queues.setdefault(new_hash, [])
        elif clear_previous_queue and self._config_hash:
            self._queues.pop(self._config_hash, None)
            self._config_hash = ""

        self._url = clean_url
        self._token = clean_token
        self._enabled_events = set(enabled_events)
        self._last_error = None

        if not enabled:
            self._enabled = False
            self._status = MY_STATUS_DISABLED
            await self._stop_worker()
            await self._safe_save()
            self._notify_update()
            return

        if not clean_url or not clean_token:
            self._enabled = False
            self._status = MY_STATUS_NOT_CONFIGURED
            await self._stop_worker()
            await self._safe_save()
            self._notify_update()
            return

        self._enabled = True
        self._status = MY_STATUS_CONNECTED if self._verified else MY_STATUS_NOT_VERIFIED
        await self._safe_save()
        self._ensure_worker()
        if self._queue:
            self._wakeup.set()
        self._notify_update()

    async def async_close(self) -> None:
        await self._stop_worker()
        await self._client.aclose()

    async def _save(self) -> None:
        await self._store.async_save({
            "queues": {k: v for k, v in self._queues.items() if v},
            "config_hash": self._config_hash,
            "sent_ids": self._sent_ids[-_MAX_SENT_IDS:],
        })

    async def _safe_save(self) -> bool:
        try:
            await self._save()
            return True
        except Exception as exc:
            self._last_error = f"Save error: {type(exc).__name__}"
            _LOGGER.warning("Failed to save notification queue: %s", type(exc).__name__)
            return False

    def _ensure_worker(self) -> None:
        if self._worker_task is None or self._worker_task.done():
            if hasattr(self._hass, "async_create_background_task"):
                self._worker_task = self._hass.async_create_background_task(
                    self._worker_loop(),
                    "lux_water_my_notifier",
                )
            else:
                self._worker_task = self._hass.async_create_task(self._worker_loop())

    async def _stop_worker(self) -> None:
        if self._worker_task and not self._worker_task.done():
            self._worker_task.cancel()
            try:
                await self._worker_task
            except asyncio.CancelledError:
                pass
        self._worker_task = None

    def _fit_payload(self, payload: dict[str, Any]) -> dict[str, Any]:
        title = str(payload.get("title") or "")[:200]
        message = str(payload.get("message") or "")[:4000]
        fitted = {
            "id": str(payload["id"])[:128],
            "title": title,
            "message": message,
            "level": str(payload.get("level") or "info"),
            "url": payload.get("url"),
        }
        while len(json.dumps(fitted, ensure_ascii=False).encode("utf-8")) > MY_MAX_PAYLOAD_BYTES:
            if len(fitted["message"]) > 100:
                fitted["message"] = fitted["message"][:-100] + "..."
            else:
                fitted["title"] = fitted["title"][:50]
                break
        return fitted

    def _is_duplicate(self, event_id: str) -> bool:
        return event_id in self._sent_ids or any(
            item.get("id") == event_id for item in self._queue
        )

    async def async_enqueue(
        self,
        event_type: str,
        event_id: str,
        title: str,
        message: str,
        level: str,
    ) -> None:
        if not self._enabled or event_type not in self._enabled_events:
            return
        if self._is_duplicate(event_id):
            return
        payload = self._fit_payload({
            "id": event_id,
            "title": title,
            "message": message,
            "level": level,
            "url": None,
        })
        self._queue.append(payload)
        await self._safe_save()
        self._ensure_worker()
        self._wakeup.set()
        self._notify_update()

    async def async_send_test(self) -> tuple[bool, str]:
        if not self._enabled:
            return False, "My notifications are disabled or not configured"
        payload = self._fit_payload({
            "id": f"lux-water-test-{uuid4()}",
            "title": "Тест уведомления Lux Water",
            "message": "Интеграция Home Assistant успешно подключена к My.",
            "level": "success",
            "url": None,
        })
        self._queue.append(payload)
        saved = await self._safe_save()
        if not saved:
            self._status = MY_STATUS_ERROR
        self._ensure_worker()
        self._wakeup.set()
        self._notify_update()
        return True, "Queued"

    async def _respect_rate_limit(self) -> None:
        now = time.monotonic()
        while self._timestamps and now - self._timestamps[0] >= 60.0:
            self._timestamps.popleft()
        if len(self._timestamps) >= MY_RATE_LIMIT_PER_MIN:
            wait_for = 60.0 - (now - self._timestamps[0]) + 0.1
            if wait_for > 0:
                await asyncio.sleep(wait_for)
        self._timestamps.append(time.monotonic())

    async def _send_once(
        self, payload: dict[str, Any]
    ) -> tuple[bool, int | None, str, float | None]:
        await self._respect_rate_limit()
        try:
            resp = await self._client.post(
                self._url,
                headers={
                    "Authorization": f"Bearer {self._token}",
                    "Content-Type": "application/json",
                },
                json=payload,
            )
        except httpx.TimeoutException:
            return False, None, "Timeout", None
        except httpx.HTTPError as exc:
            return False, None, f"Network error: {type(exc).__name__}", None

        if resp.status_code in (200, 201):
            return True, resp.status_code, "OK", None
        retry_after = (
            parse_retry_after(resp.headers.get("Retry-After"))
            if resp.status_code in (429, 503)
            else None
        )
        return False, resp.status_code, f"HTTP {resp.status_code}", retry_after

    def _record_sent(self, event_id: str) -> None:
        if event_id not in self._sent_ids:
            self._sent_ids.append(event_id)
            if len(self._sent_ids) > _MAX_SENT_IDS:
                self._sent_ids = self._sent_ids[-_MAX_SENT_IDS:]

    async def _worker_loop(self) -> None:
        backoff = 5.0
        while self._enabled:
            if not self._queue:
                self._wakeup.clear()
                await self._wakeup.wait()
                continue
            item = self._queue[0]
            ok, code, detail, retry_after = await self._send_once(item)
            if ok:
                popped = self._queue.pop(0)
                self._record_sent(str(popped.get("id") or ""))
                await self._safe_save()
                self._verified = True
                self._status = MY_STATUS_CONNECTED
                self._last_error = None
                backoff = 5.0
                self._notify_update()
                continue

            if code in (401, 403, 413, 422):
                self._queue.pop(0)
                await self._safe_save()
                self._status = MY_STATUS_ERROR
                self._last_error = detail
                _LOGGER.error("My notification rejected (%s)", detail)
                self._notify_update()
                continue

            self._status = MY_STATUS_RETRYING
            self._last_error = detail
            self._notify_update()
            if code == 429 and retry_after is not None:
                await asyncio.sleep(retry_after)
            else:
                delay = retry_after if retry_after is not None else backoff
                await asyncio.sleep(delay)
                backoff = min(backoff * 2.0, 300.0)

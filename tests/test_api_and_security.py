from __future__ import annotations

import httpx
import pytest

from custom_components.lux_water.api import (
    LuxWaterApi,
    LuxWaterAuthError,
    LuxWaterCaptchaError,
    LuxWaterError,
)
from custom_components.lux_water.const import is_valid_email
from tests.conftest import LuxWaterMockServer, make_orders_html


def _attach_mock(api: LuxWaterApi, handler) -> None:
    api._client = httpx.AsyncClient(
        verify=True,
        timeout=30.0,
        follow_redirects=False,
        transport=httpx.MockTransport(handler),
        event_hooks={"request": [api._guard_request]},
    )


def test_email_validation() -> None:
    assert is_valid_email("user@example.com")
    assert is_valid_email("user.name+tag@sub.domain.ru")
    assert not is_valid_email("")
    assert not is_valid_email("+79001234567")
    assert not is_valid_email("89001234567")
    assert not is_valid_email("invalid-email")
    assert not is_valid_email("user@localhost")


def test_tls_and_redirect_policy() -> None:
    api = LuxWaterApi()
    assert api._client.follow_redirects is False


@pytest.mark.asyncio
async def test_cross_domain_guard_blocks_secrets() -> None:
    api = LuxWaterApi()
    _attach_mock(api, lambda req: httpx.Response(200))
    with pytest.raises(LuxWaterError, match="Blocked cross-domain"):
        await api._client.get(
            "https://evil.example.com/steal",
            headers={"cookie": "PHPSESSID=secret", "authorization": "Bearer secret"},
        )
    await api.close()


@pytest.mark.asyncio
async def test_email_auth_sends_login_field_and_sanitizes_errors() -> None:
    mock = LuxWaterMockServer()
    api = LuxWaterApi()
    _attach_mock(api, mock.handler)

    await api.login("user@example.com", "secret-pass")
    assert mock.auth_payloads == [{"login": "user@example.com", "password": "secret-pass", "remember": "N"}]

    mock.auth_ok = False
    with pytest.raises(LuxWaterAuthError) as exc_info:
        await api.login("user@example.com", "wrong-pass")
    assert "secret" not in str(exc_info.value)
    assert "wrong-pass" not in str(exc_info.value)

    mock.auth_captcha = True
    with pytest.raises(LuxWaterCaptchaError):
        await api.login("user@example.com", "secret-pass")
    await api.close()


@pytest.mark.asyncio
async def test_get_orders_distinguishes_empty_from_errors() -> None:
    mock = LuxWaterMockServer()
    api = LuxWaterApi()
    _attach_mock(api, mock.handler)

    mock.orders = []
    assert await api.get_orders() == []

    mock.orders_status = 302
    with pytest.raises(LuxWaterAuthError):
        await api.get_orders()

    mock.orders_status = 200
    mock.orders_html_override = "<html><body>Broken page</body></html>"
    with pytest.raises(LuxWaterError):
        await api.get_orders()

    mock.orders_html_override = '<orders-history :orders-data="not-json"></orders-history>'
    with pytest.raises(LuxWaterError):
        await api.get_orders()

    mock.orders_html_override = make_orders_html([{"id": 1}])
    assert await api.get_orders() == [{"id": 1}]
    await api.close()


@pytest.mark.asyncio
async def test_add_to_cart_error_does_not_leak_raw_api_response() -> None:
    api = LuxWaterApi()
    _attach_mock(
        api,
        lambda req: httpx.Response(200, json={"success": False, "secret_debug": "internal-token-xyz"}),
    )
    with pytest.raises(LuxWaterError) as exc_info:
        await api.add_to_cart(77684, 2)
    assert "internal-token-xyz" not in str(exc_info.value)
    await api.close()

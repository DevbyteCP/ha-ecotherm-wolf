# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 DevbyteCP
"""ISM7 reboot watchdog.

When the auto-reconnect can't re-establish the link after a configured number
of consecutive attempts, the coordinator power-cycles the gateway once over
its HTTP firmware endpoint, then keeps reconnecting. A cooldown prevents a
reboot loop while the gateway boots; the feature stays inert until a reboot
password is configured.
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

pytest.importorskip("homeassistant")
pytest.importorskip("pytest_homeassistant_custom_component")

import aiohttp  # noqa: E402
from homeassistant.core import HomeAssistant  # noqa: E402

from custom_components.ecotherm_wolf.const import (  # noqa: E402
    REBOOT_PATH,
)
from custom_components.ecotherm_wolf.coordinator import (  # noqa: E402
    EcothermWolfCoordinator,
)
from custom_components.ecotherm_wolf.definitions.catalog import (  # noqa: E402
    Catalog,
    DeviceDefinition,
)


def _coord(
    hass: HomeAssistant, *, failures: int = 0, **kwargs,
) -> EcothermWolfCoordinator:
    catalog = Catalog(devices={"CHA-10": DeviceDefinition("CHA-10", "CHA")})
    client = MagicMock()
    client.connected = False
    client.consecutive_connect_failures = failures
    client.send = AsyncMock()
    client.force_disconnect = AsyncMock()
    client.on_update = MagicMock()
    client.on_reconnect = MagicMock()
    opts = {
        "reboot_after_failures": 5,
        "reboot_host": "192.0.2.10",
        "reboot_username": "admin",
        "reboot_password": "secret",
        "reboot_notify_service": "",
    }
    opts.update(kwargs)
    return EcothermWolfCoordinator(
        hass=hass, client=client, catalog=catalog,
        device_map={1: "CHA-10"}, selected=[], **opts,
    )


# -- enable / threshold gating --------------------------------------------- #
@pytest.mark.asyncio
async def test_no_reboot_when_password_missing(hass: HomeAssistant) -> None:
    """Inert without credentials -- nothing to call on the protected endpoint."""
    coord = _coord(hass, failures=10, reboot_password="")
    coord._reboot_gateway_http = AsyncMock(return_value=True)
    await coord._maybe_reboot_gateway()
    coord._reboot_gateway_http.assert_not_called()


@pytest.mark.asyncio
async def test_no_reboot_when_threshold_zero(hass: HomeAssistant) -> None:
    coord = _coord(hass, failures=10, reboot_after_failures=0)
    coord._reboot_gateway_http = AsyncMock(return_value=True)
    await coord._maybe_reboot_gateway()
    coord._reboot_gateway_http.assert_not_called()


@pytest.mark.asyncio
async def test_no_reboot_below_threshold(hass: HomeAssistant) -> None:
    coord = _coord(hass, failures=4, reboot_after_failures=5)
    coord._reboot_gateway_http = AsyncMock(return_value=True)
    await coord._maybe_reboot_gateway()
    coord._reboot_gateway_http.assert_not_called()


# -- firing + cooldown ------------------------------------------------------ #
@pytest.mark.asyncio
async def test_reboot_fires_at_threshold(hass: HomeAssistant) -> None:
    coord = _coord(hass, failures=5, reboot_after_failures=5)
    coord._reboot_gateway_http = AsyncMock(return_value=True)
    coord._notify_reboot = AsyncMock()
    await coord._maybe_reboot_gateway()
    coord._reboot_gateway_http.assert_awaited_once()
    coord._notify_reboot.assert_awaited_once_with(5)
    assert coord._last_reboot_at is not None


@pytest.mark.asyncio
async def test_cooldown_blocks_second_reboot(hass: HomeAssistant) -> None:
    coord = _coord(hass, failures=9, reboot_cooldown_seconds=600)
    coord._reboot_gateway_http = AsyncMock(return_value=True)
    coord._notify_reboot = AsyncMock()
    await coord._maybe_reboot_gateway()  # fires
    await coord._maybe_reboot_gateway()  # within cooldown -> blocked
    coord._reboot_gateway_http.assert_awaited_once()


@pytest.mark.asyncio
async def test_reboot_again_after_cooldown(hass: HomeAssistant) -> None:
    coord = _coord(hass, failures=9, reboot_cooldown_seconds=600)
    coord._reboot_gateway_http = AsyncMock(return_value=True)
    coord._notify_reboot = AsyncMock()
    await coord._maybe_reboot_gateway()  # fires
    coord._last_reboot_at = datetime.now(UTC) - timedelta(seconds=601)
    await coord._maybe_reboot_gateway()  # cooldown elapsed -> fires again
    assert coord._reboot_gateway_http.await_count == 2


@pytest.mark.asyncio
async def test_no_notify_when_http_failed(hass: HomeAssistant) -> None:
    """A dead web endpoint -> no success notify, but cooldown still armed."""
    coord = _coord(hass, failures=5)
    coord._reboot_gateway_http = AsyncMock(return_value=False)
    coord._notify_reboot = AsyncMock()
    await coord._maybe_reboot_gateway()
    coord._reboot_gateway_http.assert_awaited_once()
    coord._notify_reboot.assert_not_called()
    assert coord._last_reboot_at is not None  # won't hammer every tick


# -- the actual HTTP POST --------------------------------------------------- #
@pytest.mark.asyncio
async def test_reboot_http_returns_false_on_client_error(
    hass: HomeAssistant,
) -> None:
    coord = _coord(hass)
    session = MagicMock()
    session.post = MagicMock(side_effect=aiohttp.ClientError("boom"))
    with patch(
        "custom_components.ecotherm_wolf.coordinator.async_get_clientsession",
        return_value=session,
    ):
        ok = await coord._reboot_gateway_http()
    assert ok is False


# The gateway restarts right after taking the request and never answers it
# (seen live on firmware 5.20). These tests use a real local TCP server.
@asynccontextmanager
async def _gateway(
    *, hang_up: bool = True, status: str | None = None,
) -> AsyncIterator[tuple[str, list[bytes]]]:
    """Gateway stand-in: answers with ``status``, hangs up or stays silent."""
    received: list[bytes] = []
    release = asyncio.Event()

    async def _handle(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter,
    ) -> None:
        received.append(await reader.readuntil(b"rebo=init"))
        if status is not None:
            writer.write(f"HTTP/1.1 {status}\r\nContent-Length: 0\r\n\r\n".encode())
            await writer.drain()
        elif not hang_up:
            await release.wait()
        writer.close()

    server = await asyncio.start_server(_handle, "127.0.0.1", 0)
    try:
        port = server.sockets[0].getsockname()[1]
        yield f"127.0.0.1:{port}", received
    finally:
        release.set()
        server.close()


@pytest.mark.asyncio
async def test_reboot_http_posts_form_with_basic_auth(
    hass: HomeAssistant, socket_enabled: None,
    recwarn: pytest.WarningsRecorder,
) -> None:
    async with _gateway(status="200 OK") as (host, received):
        coord = _coord(
            hass, reboot_host=host,
            reboot_username="admin", reboot_password="secret",
        )
        ok = await coord._reboot_gateway_http()

    assert ok is True
    head, _, body = received[0].decode().partition("\r\n\r\n")
    assert head.startswith(f"POST {REBOOT_PATH} HTTP/1.1\r\n")
    # base64 of "admin:secret"
    assert "Authorization: Basic YWRtaW46c2VjcmV0" in head
    assert "application/x-www-form-urlencoded" in head
    assert body == "name=reboKickoff&rebo=init"
    # aiohttp 4 drops BasicAuth / auth= -- don't depend on them.
    assert not [w for w in recwarn if "auth" in str(w.message).lower()]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status", ["401 Unauthorized", "404 Not Found", "500 Internal Server Error"],
)
async def test_reboot_http_error_status_is_a_failure(
    hass: HomeAssistant, socket_enabled: None,
    caplog: pytest.LogCaptureFixture, status: str,
) -> None:
    """E.g. a wrong reboot password: the gateway refuses, nothing restarts."""
    async with _gateway(status=status) as (host, received):
        coord = _coord(hass, reboot_host=host)
        ok = await coord._reboot_gateway_http()

    assert len(received) == 1
    assert ok is False
    assert f"HTTP {status[:3]}" in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("hang_up", [True, False], ids=["hangs_up", "silent"])
async def test_reboot_http_no_answer_after_request_counts_as_sent(
    hass: HomeAssistant, socket_enabled: None,
    caplog: pytest.LogCaptureFixture, hang_up: bool,
) -> None:
    async with _gateway(hang_up=hang_up) as (host, received):
        coord = _coord(hass, reboot_host=host)
        with patch(
            "custom_components.ecotherm_wolf.coordinator."
            "REBOOT_HTTP_TIMEOUT_SECONDS", 0.5,
        ), caplog.at_level(logging.INFO):
            ok = await coord._reboot_gateway_http()

    assert len(received) == 1
    assert ok is True
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


@pytest.mark.asyncio
async def test_reboot_http_connection_refused_is_a_failure(
    hass: HomeAssistant, socket_enabled: None,
    caplog: pytest.LogCaptureFixture,
) -> None:
    async with _gateway(hang_up=True) as (host, _):
        pass  # server is gone again, the port refuses connections
    coord = _coord(hass, reboot_host=host)
    ok = await coord._reboot_gateway_http()
    assert ok is False
    assert "failed" in caplog.text


@pytest.mark.asyncio
async def test_reboot_http_connect_timeout_is_a_failure(
    hass: HomeAssistant,
) -> None:
    """The request never left -- unlike a timeout while awaiting the answer."""
    coord = _coord(hass)
    session = MagicMock()
    session.post = MagicMock(side_effect=aiohttp.ConnectionTimeoutError("connect"))
    with patch(
        "custom_components.ecotherm_wolf.coordinator.async_get_clientsession",
        return_value=session,
    ):
        ok = await coord._reboot_gateway_http()
    assert ok is False


# -- notify ----------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_notify_reboot_calls_service(hass: HomeAssistant) -> None:
    coord = _coord(hass, reboot_notify_service="notify.mobile_app_x")
    with patch(
        "homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock,
    ) as call:
        await coord._notify_reboot(7)
    call.assert_awaited_once()
    args = call.call_args.args
    assert args[0] == "notify"
    assert args[1] == "mobile_app_x"
    assert "7" in args[2]["message"]


@pytest.mark.asyncio
async def test_notify_reboot_noop_without_service(hass: HomeAssistant) -> None:
    coord = _coord(hass, reboot_notify_service="")
    with patch(
        "homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock,
    ) as call:
        await coord._notify_reboot(3)
    call.assert_not_called()


# -- runtime 'ISM7 Auto-Reboot' switch -------------------------------------- #
@pytest.mark.asyncio
async def test_switch_off_suppresses_reboot(hass: HomeAssistant) -> None:
    """Even fully configured + over threshold, the switch off blocks the reboot."""
    coord = _coord(hass, failures=10)
    coord._reboot_gateway_http = AsyncMock(return_value=True)
    coord.set_reboot_watchdog_enabled(False)
    assert coord.reboot_watchdog_enabled is False
    await coord._maybe_reboot_gateway()
    coord._reboot_gateway_http.assert_not_called()


@pytest.mark.asyncio
async def test_switch_on_allows_reboot(hass: HomeAssistant) -> None:
    coord = _coord(hass, failures=10)
    coord._reboot_gateway_http = AsyncMock(return_value=True)
    coord._notify_reboot = AsyncMock()
    coord.set_reboot_watchdog_enabled(False)
    coord.set_reboot_watchdog_enabled(True)  # back on (default is on)
    assert coord.reboot_watchdog_enabled is True
    await coord._maybe_reboot_gateway()
    coord._reboot_gateway_http.assert_awaited_once()

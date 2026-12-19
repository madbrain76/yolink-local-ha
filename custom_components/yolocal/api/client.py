"""HTTP client for YoLink Local Hub API."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

import aiohttp

from ..const import API_ENDPOINT
from .auth import TokenManager
from .device import Device

READ_REQUEST_RETRY_ATTEMPTS = 3
TRANSPORT_RETRY_DELAY = 1.0


class ApiError(Exception):
    """Raised when an API call fails."""

    def __init__(self, code: str, desc: str, method: str | None = None) -> None:
        """Initialize the API error."""
        self.code = code
        self.desc = desc
        self.method = method
        prefix = f"{method} failed" if method else "API error"
        super().__init__(f"{prefix}: {code} {desc}".strip())


class YoLinkClient:
    """HTTP client for YoLink Local Hub."""

    def __init__(
        self,
        host: str,
        token_manager: TokenManager,
        session: aiohttp.ClientSession,
        port: int = 1080,
        hosts: Sequence[str] | None = None,
    ) -> None:
        """Initialize the client."""
        self._hosts = tuple(dict.fromkeys(hosts or [host]))
        self._host_index = 0
        self._port = port
        self._token_manager = token_manager
        self._session = session
        # Hub clock minus local clock, from the ``time`` field of the latest
        # reply. None until the hub has answered once.
        self.hub_clock_offset: timedelta | None = None

    @property
    def host(self) -> str:
        """Return the hub host."""
        if hasattr(self._token_manager, "host"):
            return self._token_manager.host
        return self._hosts[self._host_index]

    @property
    def hosts(self) -> tuple[str, ...]:
        """Return all configured hub hosts."""
        return self._hosts

    @property
    def base_url(self) -> str:
        """Return the base URL for the hub."""
        return f"http://{self.host}:{self._port}"

    def switch_host(self) -> bool:
        """Switch to the next configured host."""
        switched_token_host = False
        if hasattr(self._token_manager, "switch_host"):
            switched_token_host = self._token_manager.switch_host()
        if len(self._hosts) <= 1:
            return switched_token_host
        self._host_index = (self._host_index + 1) % len(self._hosts)
        return True

    async def get_devices(self) -> list[Device]:
        """Fetch the list of devices from the hub."""
        result = await self._request(
            {"method": "Home.getDeviceList"},
            retry_transport=True,
        )
        return [Device.from_api(d) for d in result.get("devices", [])]

    async def get_state(self, device: Device) -> dict[str, Any]:
        """Get the current state of a device."""
        return await self._request({
            "method": f"{device.device_type}.getState",
            "targetDevice": device.device_id,
            "token": device.token,
        }, retry_transport=True)

    async def set_state(
        self, device: Device, params: dict[str, Any]
    ) -> dict[str, Any]:
        """Set the state of a device."""
        return await self._request({
            "method": f"{device.device_type}.setState",
            "targetDevice": device.device_id,
            "token": device.token,
            "params": params,
        })

    async def call_method(
        self,
        device: Device,
        method: str,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Invoke an arbitrary device method (e.g. GarageDoor.toggle).

        Never retried at the transport level: methods like ``toggle`` are not
        idempotent, so replaying one could reverse the action.
        """
        payload: dict[str, Any] = {
            "method": f"{device.device_type}.{method}",
            "targetDevice": device.device_id,
            "token": device.token,
        }
        if params is not None:
            payload["params"] = params
        return await self._request(payload)

    async def _request(
        self,
        payload: dict[str, Any],
        retry_transport: bool = False,
    ) -> dict[str, Any]:
        """Make an authenticated API request."""
        attempts = READ_REQUEST_RETRY_ATTEMPTS if retry_transport else 1

        for attempt in range(1, attempts + 1):
            token = await self._token_manager.get_token()
            url = f"{self.base_url}{API_ENDPOINT}"
            headers = {
                "Content-Type": "application/json",
                "Authorization": f"Bearer {token}",
            }

            # Redirects can replay a non-idempotent device command.
            sent = time.time()
            try:
                async with self._session.post(
                    url,
                    json=payload,
                    headers=headers,
                    allow_redirects=False,
                ) as resp:
                    if 300 <= resp.status < 400:
                        raise ApiError(
                            code=str(resp.status),
                            desc="Unexpected HTTP redirect from YoLink hub",
                            method=str(payload.get("method") or ""),
                        )
                    resp.raise_for_status()
                    result = await resp.json()
                    self._record_hub_clock(result, sent, time.time())
            except (TimeoutError, aiohttp.ClientConnectionError):
                if attempt >= attempts:
                    raise
                self.switch_host()
                await asyncio.sleep(TRANSPORT_RETRY_DELAY)
                continue

            if result.get("code") != "000000":
                raise ApiError(
                    code=str(result.get("code", "")),
                    desc=str(result.get("desc", "")),
                    method=str(result.get("method") or payload.get("method") or ""),
                )

            return result.get("data", {})

        raise RuntimeError("unreachable request retry state")

    def _record_hub_clock(self, result: Any, sent: float, received: float) -> None:
        """Measure the hub clock against ours from a reply's ``time`` (ms).

        The hub stamps its reply between ``sent`` and ``received``, so taking
        the midpoint is accurate to half the round trip.
        """
        hub_ms = result.get("time") if isinstance(result, dict) else None
        if not isinstance(hub_ms, (int, float)) or isinstance(hub_ms, bool):
            return
        # An unusable timestamp is ignored: it must never fail the request.
        try:
            hub_time = datetime.fromtimestamp(hub_ms / 1000, UTC)
            local_time = datetime.fromtimestamp((sent + received) / 2, UTC)
        except (OverflowError, OSError, ValueError):
            return
        self.hub_clock_offset = hub_time - local_time


async def create_client(
    host: str,
    client_id: str,
    client_secret: str,
    port: int = 1080,
    hosts: Sequence[str] | None = None,
) -> tuple[YoLinkClient, TokenManager, aiohttp.ClientSession]:
    """Create an authenticated client.

    Returns the client, token manager, and session. Caller is responsible
    for closing the session when done.

    Raises:
        AuthenticationError: If credentials are invalid.
    """
    session = aiohttp.ClientSession()
    try:
        token_manager = TokenManager(
            host,
            client_id,
            client_secret,
            session,
            port,
            hosts=hosts,
        )
        await token_manager.get_token()  # Validates credentials
        client = YoLinkClient(host, token_manager, session, port, hosts=hosts)
        return client, token_manager, session
    except Exception:
        await session.close()
        raise

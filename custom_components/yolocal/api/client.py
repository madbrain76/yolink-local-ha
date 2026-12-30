"""HTTP client for YoLink Local Hub API."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from time import monotonic
from typing import Any

import aiohttp

from ..const import API_ENDPOINT
from .auth import AuthenticationError, TokenManager
from .device import Device

READ_REQUEST_RETRY_ATTEMPTS = 3
TRANSPORT_RETRY_DELAY = 1.0
HUB_PROBE_TIMEOUT = 5.0


@dataclass(slots=True)
class HubHttpStatus:
    """Observed health of one configured HTTP endpoint."""

    reachable: bool | None = None
    last_response: datetime | None = None
    list_latency_ms: float | None = None
    last_observation: float = 0.0

    def observe(self, reachable: bool, started: float) -> None:
        """Keep a newer request's health result over a late older one."""
        if started >= self.last_observation:
            self.reachable = reachable
            self.last_observation = started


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
        self._http_status = {name: HubHttpStatus() for name in self._hosts}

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

    def http_status(self, host: str) -> HubHttpStatus:
        """Return the latest authenticated API observation for an endpoint."""
        return self._http_status[host]

    async def probe_host(self, host: str) -> None:
        """Check one endpoint without changing the active host or polling devices."""
        started = monotonic()
        try:
            async with asyncio.timeout(HUB_PROBE_TIMEOUT):
                await self._request({"method": "Home.getDeviceList"}, host=host)
        except TimeoutError:
            self._http_status[host].observe(False, started)
        except (ApiError, AuthenticationError, aiohttp.ClientError, OSError, ValueError):
            # The request records reachability independently of the API result.
            pass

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
        *,
        host: str | None = None,
    ) -> dict[str, Any]:
        """Make an authenticated API request."""
        attempts = READ_REQUEST_RETRY_ATTEMPTS if retry_transport else 1

        for attempt in range(1, attempts + 1):
            token_started = monotonic()
            try:
                token = (
                    await self._token_manager.get_token_for_host(host)
                    if host is not None
                    else await self._token_manager.get_token()
                )
            except (AuthenticationError, aiohttp.ClientError, OSError, TimeoutError):
                self._http_status[host or self.host].observe(False, token_started)
                raise
            request_host = host or self.host
            status = self._http_status[request_host]
            url = f"http://{request_host}:{self._port}{API_ENDPOINT}"
            headers = {
                "Content-Type": "application/json",
                "Authorization": f"Bearer {token}",
            }

            # Redirects can replay a non-idempotent device command.
            started = monotonic()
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
            except (TimeoutError, aiohttp.ClientConnectionError):
                status.observe(False, started)
                if attempt >= attempts:
                    raise
                self.switch_host()
                await asyncio.sleep(TRANSPORT_RETRY_DELAY)
                continue
            except (ApiError, aiohttp.ClientError, OSError, ValueError):
                status.observe(False, started)
                raise

            status.observe(True, started)
            status.last_response = datetime.now(UTC)
            if payload["method"] == "Home.getDeviceList" and result.get("code") == "000000":
                status.list_latency_ms = round((monotonic() - started) * 1000, 1)
            if result.get("code") != "000000":
                raise ApiError(
                    code=str(result.get("code", "")),
                    desc=str(result.get("desc", "")),
                    method=str(result.get("method") or payload.get("method") or ""),
                )

            return result.get("data", {})

        raise RuntimeError("unreachable request retry state")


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

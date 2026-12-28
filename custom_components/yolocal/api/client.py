"""HTTP client for YoLink Local Hub API."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime, timedelta
from typing import Any

import aiohttp

from ..const import API_ENDPOINT, mqtt_packet_time
from .auth import TokenManager
from .device import Device

READ_REQUEST_RETRY_ATTEMPTS = 3
TRANSPORT_RETRY_DELAY = 1.0

_request_listener: ContextVar[Callable[[], None] | None] = ContextVar(
    "yolocal_request_listener", default=None
)


@contextmanager
def notify_requests(listener: Callable[[], None]) -> Iterator[None]:
    """Call ``listener`` right before each HTTP request sent in this context.

    One client call can send several requests, because reads are retried after
    transport errors. The caller learns when the one that was answered went out,
    and can stop a request by raising from ``listener``.
    """
    token = _request_listener.set(listener)
    try:
        yield
    finally:
        _request_listener.reset(token)


class ApiError(Exception):
    """Raised when an API call fails."""

    def __init__(self, code: str, desc: str, method: str | None = None) -> None:
        """Initialize the API error."""
        self.code = code
        self.desc = desc
        self.method = method
        prefix = f"{method} failed" if method else "API error"
        super().__init__(f"{prefix}: {code} {desc}".strip())


class HubClock:
    """The hub's clock, as its API replies show it.

    Device reports carry the hub's time, which can be ahead of or behind Home
    Assistant's. The hub stamps every reply, errors included, as it answers, so
    each one shows the difference to within the time the request took. A change
    of either clock shows in the next reply.
    """

    def __init__(self) -> None:
        """Start without knowing the hub's time."""
        self._ahead: timedelta | None = None

    def note_reply(
        self, hub_time: datetime | None, sent_at: datetime, received_at: datetime
    ) -> None:
        """Learn from a reply; keep what is known if the reply agrees with it."""
        if hub_time is None:
            return
        least, most = hub_time - received_at, hub_time - sent_at
        if self._ahead is None or not least <= self._ahead <= most:
            self._ahead = least

    def time_at(self, local_time: datetime) -> datetime | None:
        """Return the hub's time at a Home Assistant time, or None if unknown.

        In whole milliseconds, like the times the hub gives.
        """
        if self._ahead is None:
            return None
        hub_time = local_time + self._ahead
        return hub_time.replace(microsecond=hub_time.microsecond // 1000 * 1000)


class YoLinkClient:
    """HTTP client for YoLink Local Hub."""

    def __init__(
        self,
        host: str,
        token_manager: TokenManager,
        session: aiohttp.ClientSession,
        port: int = 1080,
        hosts: Sequence[str] | None = None,
        clock: HubClock | None = None,
    ) -> None:
        """Initialize the client; ``clock`` learns the hub's time from its replies."""
        self._hosts = tuple(dict.fromkeys(hosts or [host]))
        self._host_index = 0
        self._port = port
        self._token_manager = token_manager
        self._session = session
        self._clock = clock or HubClock()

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

            if (listener := _request_listener.get()) is not None:
                listener()
            sent_at = datetime.now(UTC)
            # Redirects can replay a non-idempotent device command.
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
                if attempt >= attempts:
                    raise
                self.switch_host()
                await asyncio.sleep(TRANSPORT_RETRY_DELAY)
                continue

            self._clock.note_reply(mqtt_packet_time(result), sent_at, datetime.now(UTC))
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

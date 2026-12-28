"""HTTP requests, host failover, and token handling."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import aiohttp
import pytest
from yolink_test_helpers import make_app_eui, make_device, make_device_id

import custom_components.yolocal.api.client as client_module
from custom_components.yolocal.api.auth import TokenManager
from custom_components.yolocal.api.client import ApiError, HubClock, YoLinkClient


class FakeApiResponse:
    """Minimal async response object for YoLinkClient tests."""

    def __init__(self, payload: dict[str, object], status: int = 200) -> None:
        """Initialize the fake response."""
        self._payload = payload
        self.status = status

    def raise_for_status(self) -> None:
        """No-op status validation."""
        return

    async def json(self) -> dict[str, object]:
        """Return the configured JSON payload."""
        return self._payload


class FakePostContext:
    """Minimal aiohttp request context manager."""

    def __init__(self, result: object) -> None:
        """Initialize the fake context."""
        self._result = result

    async def __aenter__(self) -> FakeApiResponse:
        """Enter the fake request context."""
        if isinstance(self._result, Exception):
            raise self._result
        return self._result

    async def __aexit__(self, *_args: object) -> None:
        """Exit the fake request context."""
        return


class FakeSession:
    """Fake aiohttp session with queued POST results."""

    def __init__(self, results: list[object]) -> None:
        """Initialize the session."""
        self.results = results
        self.posts: list[dict[str, object]] = []

    def post(self, url: str, **kwargs: object) -> FakePostContext:
        """Return the next queued POST context."""
        self.posts.append({"url": url, **kwargs})
        return FakePostContext(self.results.pop(0))


class FakeTokenManager:
    """Fake token manager for YoLinkClient tests."""

    client_id = "client"

    async def get_token(self) -> str:
        """Return a fake access token."""
        return "token"


def test_get_devices_retries_transient_server_disconnect() -> None:
    """Read-only device list calls should retry transient hub disconnects."""
    old_delay = client_module.TRANSPORT_RETRY_DELAY
    client_module.TRANSPORT_RETRY_DELAY = 0
    try:
        session = FakeSession(
            [
                aiohttp.ClientConnectionError(),
                FakeApiResponse(
                    {
                        "code": "000000",
                        "data": {
                            "devices": [
                                {
                                    "deviceId": make_device_id("door-api"),
                                    "name": "Door",
                                    "token": "device-token",
                                    "type": "DoorSensor",
                                    "appEui": make_app_eui("7704"),
                                }
                            ]
                        },
                    }
                ),
            ]
        )
        client = YoLinkClient("hub.local", FakeTokenManager(), session)

        devices = asyncio.run(client.get_devices())
    finally:
        client_module.TRANSPORT_RETRY_DELAY = old_delay

    assert len(session.posts) == 2
    assert len(devices) == 1
    assert devices[0].device_id == make_device_id("door-api")


def test_set_state_does_not_retry_transport_disconnect() -> None:
    """State-changing commands should not be duplicated after transport errors."""
    session = FakeSession([aiohttp.ClientConnectionError()])
    client = YoLinkClient("hub.local", FakeTokenManager(), session)
    device = make_device(device_id=make_device_id("outlet"), device_type="Outlet")

    try:
        asyncio.run(client.set_state(device, {"state": "closed"}))
    except aiohttp.ClientConnectionError:
        pass
    else:
        raise AssertionError("expected ServerDisconnectedError")

    assert len(session.posts) == 1


@pytest.mark.parametrize("code", ["000000", "000201"])
def test_every_hub_reply_shows_the_hub_time(code: str) -> None:
    """The client learns the hub's clock from replies, error replies included."""
    now = datetime.now(UTC)
    clock = HubClock()
    reply = {"code": code, "data": {}, "time": int(now.timestamp() * 1000) + 90_000}
    client = YoLinkClient(
        "hub.local", FakeTokenManager(), FakeSession([FakeApiResponse(reply)]), clock=clock
    )
    device = make_device(device_id=make_device_id("outlet"), device_type="Outlet")

    assert clock.time_at(now) is None
    try:
        asyncio.run(client.set_state(device, {"state": "closed"}))
    except ApiError:
        assert code == "000201"

    ahead = clock.time_at(now) - now
    assert timedelta(seconds=85) < ahead <= timedelta(seconds=90)


def test_hub_clock_keeps_the_closest_reading_until_a_reply_contradicts_it() -> None:
    """A slow reply agrees with what a quick one showed; a changed clock doesn't."""
    start = datetime(2026, 12, 27, 12, 0, tzinfo=UTC)

    def at(seconds: float) -> datetime:
        return start + timedelta(seconds=seconds)

    clock = HubClock()
    clock.note_reply(None, at(0), at(0))  # A reply without a time shows nothing.
    assert clock.time_at(start) is None
    clock.note_reply(at(60.01), at(0), at(0.02))  # The hub is 60 s ahead.
    assert clock.time_at(start) == at(59.99)
    clock.note_reply(at(64), at(1), at(6))  # Handled 2 s late by Home Assistant.
    assert clock.time_at(start) == at(59.99)
    clock.note_reply(at(10), at(10), at(10))  # The hub's clock was corrected.
    assert clock.time_at(start) == start


def test_read_request_fails_over_to_secondary_host() -> None:
    """Read-only API retries should switch from primary to secondary host."""
    old_delay = client_module.TRANSPORT_RETRY_DELAY
    client_module.TRANSPORT_RETRY_DELAY = 0
    try:
        session = FakeSession(
            [
                FakeApiResponse({"access_token": "primary-token", "expires_in": 7200}),
                aiohttp.ClientConnectionError(),
                FakeApiResponse({"access_token": "secondary-token", "expires_in": 7200}),
                FakeApiResponse({"code": "000000", "data": {"devices": []}}),
            ]
        )
        token_manager = TokenManager(
            "primary.local",
            "client",
            "secret",
            session,
            hosts=["primary.local", "secondary.local"],
        )
        client = YoLinkClient(
            "primary.local",
            token_manager,
            session,
            hosts=["primary.local", "secondary.local"],
        )

        devices = asyncio.run(client.get_devices())
    finally:
        client_module.TRANSPORT_RETRY_DELAY = old_delay

    assert devices == []
    assert session.posts[0]["url"] == "http://primary.local:1080/open/yolink/token"
    assert session.posts[1]["url"] == "http://primary.local:1080/open/yolink/v2/api"
    assert session.posts[2]["url"] == "http://secondary.local:1080/open/yolink/token"
    assert session.posts[3]["url"] == "http://secondary.local:1080/open/yolink/v2/api"
    assert client.host == "secondary.local"


@pytest.mark.parametrize("status", [302, 307, 308])
@pytest.mark.parametrize("method", ["Home.getDeviceList", "GarageDoor.toggle"])
def test_device_api_rejects_http_redirects(status: int, method: str) -> None:
    """Reads and commands reject redirects without replay or host failover."""
    session = FakeSession([FakeApiResponse({"code": "000000"}, status=status)])
    client = YoLinkClient(
        "primary.local",
        FakeTokenManager(),
        session,
        hosts=["primary.local", "secondary.local"],
    )
    if method == "Home.getDeviceList":
        request = client.get_devices()
    else:
        device = make_device(device_id=make_device_id("garage"), device_type="GarageDoor")
        request = client.call_method(device, "toggle")

    with pytest.raises(ApiError, match="Unexpected HTTP redirect") as exc:
        asyncio.run(request)

    assert exc.value.code == str(status)
    assert exc.value.method == method
    assert len(session.posts) == 1
    assert session.posts[0]["allow_redirects"] is False
    assert client.host == "primary.local"


def test_token_manager_fetches_host_specific_tokens() -> None:
    """MQTT tokens should be cached by the host that issued them."""
    session = FakeSession(
        [
            FakeApiResponse({"access_token": "primary-token", "expires_in": 7200}),
            FakeApiResponse({"access_token": "secondary-token", "expires_in": 7200}),
        ]
    )
    token_manager = TokenManager(
        "primary.local",
        "client",
        "secret",
        session,
        hosts=["primary.local", "secondary.local"],
    )

    primary_token = asyncio.run(token_manager.get_token_for_host("primary.local"))
    secondary_token = asyncio.run(token_manager.get_token_for_host("secondary.local"))
    secondary_token_cached = asyncio.run(
        token_manager.get_token_for_host("secondary.local")
    )

    assert primary_token == "primary-token"
    assert secondary_token == "secondary-token"
    assert secondary_token_cached == "secondary-token"
    assert [post["url"] for post in session.posts] == [
        "http://primary.local:1080/open/yolink/token",
        "http://secondary.local:1080/open/yolink/token",
    ]


def test_token_manager_invalidate_token_drops_cached_token() -> None:
    """invalidate_token should force the next request to fetch a new token."""
    manager = TokenManager.__new__(TokenManager)
    manager._host_tokens = {"hub.local": ("old", 1e12)}
    manager._hosts = ("hub.local",)
    manager._host_index = 0
    manager._token = "old"
    manager._expires_at = 1e12

    manager.invalidate_token("hub.local")

    assert manager._cached_token("hub.local") is None
    assert manager._token is None

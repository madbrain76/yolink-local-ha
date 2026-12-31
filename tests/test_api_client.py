"""HTTP requests, host failover, and token handling."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from time import monotonic
from types import SimpleNamespace

import aiohttp
import pytest
from yolink_test_helpers import make_app_eui, make_device, make_device_id

import custom_components.yolocal.api.client as client_module
from custom_components.yolocal.api.auth import TokenManager
from custom_components.yolocal.api.client import (
    ApiError,
    HubClock,
    MqttConnection,
    YoLinkClient,
    create_session,
    notify_requests,
)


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

    def post(
        self, url: str, trace_request_ctx: Callable[[], None] | None = None, **kwargs: object
    ) -> FakePostContext:
        """Send a request like a session of ``create_session``, with the next result."""
        if trace_request_ctx is not None:
            trace_request_ctx()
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
    now, started = datetime.now(UTC), monotonic()
    clock = HubClock()
    reply = {"code": code, "data": {}, "time": int(now.timestamp() * 1000) + 90_000}
    client = YoLinkClient(
        "hub.local", FakeTokenManager(), FakeSession([FakeApiResponse(reply)]), clock=clock
    )
    device = make_device(device_id=make_device_id("outlet"), device_type="Outlet")

    assert clock.latest_time_at(started) is None
    try:
        asyncio.run(client.set_state(device, {"state": "closed"}))
    except ApiError:
        assert code == "000201"

    ahead = clock.latest_time_at(started) - now
    assert timedelta(seconds=89.9) < ahead < timedelta(seconds=95)


def test_hub_clock_gives_the_latest_time_the_replies_allow() -> None:
    """The hub stamps a reply anywhere between its request and its arrival.

    Only what it stamped after the latest time it can have shown is sure to be
    from after a moment. Quick replies narrow that down, a slow one doesn't
    widen it, time does, and a changed clock starts over.
    """
    noon = datetime(2026, 12, 28, 12, 0, tzinfo=UTC)

    def seconds_past_noon(local_time: float) -> float:
        return (clock.latest_time_at(local_time) - noon).total_seconds()

    clock = HubClock()
    clock.note_reply(None, 0, 0)  # A reply without a time shows nothing.
    assert clock.latest_time_at(0) is None

    # Stamped 60 s past noon at any point of the 200 ms the request took.
    clock.note_reply(noon + timedelta(seconds=60), 0, 0.2)
    assert seconds_past_noon(0) == pytest.approx(60, abs=0.002)
    # A quicker one narrows it: the first was stamped 0.13 s or more into it.
    clock.note_reply(noon + timedelta(seconds=60.87), 1, 1.02)
    assert seconds_past_noon(1) == pytest.approx(60.87, abs=0.003)
    # One that took 5 s agrees with that and adds nothing.
    clock.note_reply(noon + timedelta(seconds=66.8), 2, 7)
    assert seconds_past_noon(7) == pytest.approx(66.87, abs=0.01)
    # The clocks may have drifted by a millisecond for every second since.
    assert seconds_past_noon(307) == pytest.approx(366.87 + 0.3, abs=0.01)
    assert clock.changes == 0
    # The hub's clock was set back: only the new reply says anything.
    clock.note_reply(noon + timedelta(seconds=10), 310, 310.01)
    assert seconds_past_noon(310) == pytest.approx(10, abs=0.002)
    assert clock.changes == 1


def test_hub_clock_gives_the_earliest_time_the_replies_allow() -> None:
    """Whatever the hub stamped before that is from before a moment.

    The hub cuts its times to whole milliseconds, so what it stamps at that very
    moment can look up to a millisecond older.
    """
    noon = datetime(2026, 12, 28, 12, 0, tzinfo=UTC)
    clock = HubClock()
    assert clock.earliest_time_at(0) is None
    # Stamped 60 s past noon at any point of the 200 ms the request took: at the
    # earliest reading of its clock, only as the reply came in.
    clock.note_reply(noon + timedelta(seconds=60), 0, 0.2)
    earliest = (clock.earliest_time_at(0.2) - noon).total_seconds()
    assert earliest == pytest.approx(60 - 0.001, abs=0.0001)
    # The clocks may have drifted by a millisecond for every second since.
    earliest = (clock.earliest_time_at(100.2) - noon).total_seconds()
    assert earliest == pytest.approx(160 - 0.001 - 0.1, abs=0.0001)


@pytest.mark.parametrize("shown_by", ["reply", "message"])
def test_hub_clock_tells_what_was_stamped_after_a_moment(monkeypatch, shown_by: str) -> None:
    """A stamp counts if the hub's clock can only have shown it since then.

    The clock is known to within 0.1 s, and set back by a minute later on. What
    the hub stamped before that has a time it has yet to reach, or one from
    before the moment, or came in too soon after the change to tell.
    """
    noon = datetime(2026, 12, 28, 12, 0, tzinfo=UTC)
    clock = HubClock()

    def since(moment: float, stamped: float, *, now: float) -> bool:
        monkeypatch.setattr(client_module, "monotonic", lambda: now)
        return clock.shows_since(noon + timedelta(seconds=stamped), moment)

    assert not since(0, 1, now=2)  # The hub's time is not known yet.
    clock.note_reply(noon + timedelta(seconds=0.1), 0, 0.1)
    assert not since(1, 1.05, now=2)
    assert since(1, 1.2, now=2)
    assert not since(1, 2.2, now=2)

    if shown_by == "message":
        for stamped in (2, -58):
            clock.note_message("device", noon + timedelta(seconds=stamped))
        assert not since(1, 1.2, now=2)  # By how much is not known yet.
    clock.note_reply(noon + timedelta(seconds=-57), 3, 3)
    assert clock.changes == 1
    assert not since(1, 1.2, now=4)
    assert not since(5, -54.5, now=6)
    assert since(14, -45.5, now=15)
    assert not since(14, 2.5, now=15)


def _hub_clock_at(monkeypatch, noon: datetime) -> tuple[HubClock, Callable[[float], None]]:
    """Return a hub clock that showed ``noon`` at 1000 s, and what moves the time on."""
    clock = HubClock()

    def at(local_time: float) -> None:
        monkeypatch.setattr(client_module, "monotonic", lambda: local_time)

    at(1000)
    clock.note_reply(noon, 1000, 1000)
    return clock, at


def test_hub_clock_was_set_back_if_a_message_is_older_than_the_one_it_follows(
    monkeypatch,
) -> None:
    """MQTT keeps a device's messages in order on a connection, but not between two.

    Whatever shows a change first, a message or a reply, it counts once. How far
    the clock is off is then not known until the next reply.
    """
    noon = datetime(2026, 12, 28, 12, 0, tzinfo=UTC)
    clock, at = _hub_clock_at(monkeypatch, noon)
    first, second = clock.new_connection(), clock.new_connection()

    def arrives(
        device: str, seconds: float | None, connection: MqttConnection, *, copy: bool = False
    ) -> int:
        hub_time = None if seconds is None else noon + timedelta(seconds=seconds)
        clock.note_message(device, hub_time, connection, copy=copy)
        return clock.changes

    at(1011)
    assert arrives("meter", 5, first) == 0
    assert arrives("meter", 10, first) == 0
    assert arrives("meter", 9, second) == 0  # Overtaken by the one before it.
    assert arrives("lock", 5, first) == 0  # Another device, on another topic.
    assert arrives("meter", None, first) == 0
    assert arrives("meter", 5, first) == 0  # The hub sent it again.
    assert arrives("meter", 5, clock.new_connection()) == 0
    assert arrives("meter", 4, first, copy=True) == 0  # From before a restart.
    assert clock.latest_time_at(1011) is not None

    at(1012)
    assert arrives("meter", 8, first) == 1  # The clock was set back.
    assert clock.latest_time_at(1012) is None
    assert not clock.shows_since(noon + timedelta(seconds=8), 1000)
    # The other connection brings the same two messages, then the next one.
    assert arrives("meter", 10, second) == 1
    assert arrives("meter", 8, second) == 1
    assert arrives("meter", 8.5, second) == 1
    assert arrives("lock", 4, first) == 1
    clock.note_reply(noon + timedelta(seconds=9), 1013, 1013)
    assert clock.changes == 1

    clock.note_reply(noon + timedelta(seconds=-60), 1200, 1200)
    assert clock.changes == 2
    at(1201)
    assert arrives("meter", -59, first) == 2
    # A copy of what the hub sent before that doesn't make the next one look older.
    assert arrives("meter", 10, first) == 2
    assert arrives("meter", -58, first) == 2
    # Nor does it hide that the clock is set back again.
    assert arrives("meter", 10, first) == 2
    assert arrives("meter", -59.5, first) == 3
    # A new connection brings nothing that was sent before what has arrived already,
    # the last of which can have been late.
    assert arrives("meter", -55, first) == 3
    assert arrives("meter", -57, second) == 3
    assert arrives("meter", -56, clock.new_connection()) == 4


@pytest.mark.parametrize("noticed_by", ["reply", "message"])
def test_a_delayed_message_does_not_count_a_change_of_the_hub_clock_again(
    monkeypatch, noticed_by: str
) -> None:
    """The first message of a device to arrive can be from before that change.

    So the next one, with an earlier time, shows nothing new. That it can is no
    longer so if it would have come in too late, or was sent on a connection that
    was opened since.
    """
    noon = datetime(2026, 12, 28, 12, 0, tzinfo=UTC)

    def changes(first: float, second: float, *, arrive_at: float, opened_at: float) -> int:
        clock, at = _hub_clock_at(monkeypatch, noon)
        at(1009)
        clock.note_message("lock", noon + timedelta(seconds=9))
        at(1010)  # The clock was set back by 5 seconds.
        if noticed_by == "reply":
            clock.note_reply(noon + timedelta(seconds=5), 1010, 1010)
        else:
            clock.note_message("lock", noon + timedelta(seconds=5))
            clock.note_reply(noon + timedelta(seconds=6), 1011, 1011)
        assert clock.changes == 1
        at(opened_at)
        connection = clock.new_connection()
        at(arrive_at)
        for seconds in (first, second):
            clock.note_message("meter", noon + timedelta(seconds=seconds), connection)
        return clock.changes

    assert changes(9.5, 7, arrive_at=1014, opened_at=1000) == 1
    assert changes(8, 7, arrive_at=1014, opened_at=1000) == 1
    assert changes(11, 10.5, arrive_at=1017, opened_at=1000) == 2  # Later than 1010.
    assert changes(9.5, 9, arrive_at=1200, opened_at=1000) == 2
    assert changes(9.5, 9, arrive_at=1016, opened_at=1012) == 2


@pytest.mark.parametrize("set_by", [-3600, 60])
def test_a_message_is_placed_before_or_after_a_change_of_the_hub_clock(
    monkeypatch, set_by: int
) -> None:
    """Its time tells, as far as the clock can't have shown it on both sides."""
    noon = datetime(2026, 12, 28, 12, 0, tzinfo=UTC)
    clock, at = _hub_clock_at(monkeypatch, noon)
    at(1005)
    connection = clock.new_connection()
    clock.note_reply(noon + timedelta(seconds=10 + set_by), 1010, 1010)

    def sent_on(device: str, seconds: float) -> int:
        sent = clock.note_message(device, noon + timedelta(seconds=seconds), connection)
        return sent.sent_on

    at(1012)
    assert sent_on("late", 6) == 0
    assert sent_on("late", 7) == 0
    assert sent_on("meter", 11 + set_by) == 1
    assert sent_on("late", 12 + set_by) == 1
    assert clock.changes == 1
    # The meter's message was sent after the change, so this is another one.
    assert sent_on("meter", 10 + set_by) == 2


def test_messages_alone_show_when_the_hub_clock_was_set_back(monkeypatch) -> None:
    """Without a reply, what arrives soon after that can be from before it."""
    noon = datetime(2026, 12, 28, 12, 0, tzinfo=UTC)
    clock = HubClock()

    def arrive(at: float, device: str, *seconds: float) -> int:
        monkeypatch.setattr(client_module, "monotonic", lambda: at)
        for second in seconds:
            clock.note_message(device, noon + timedelta(seconds=second))
        return clock.changes

    assert arrive(1000, "lock", 5, 0) == 1
    assert arrive(1100, "meter", 5, 4) == 1
    assert arrive(1200, "plug", 200, 199) == 2


def test_a_message_from_before_its_connection_shows_that_the_hub_clock_was_set_back(
    monkeypatch,
) -> None:
    """A connection brings only what the hub sends after it was opened."""
    noon = datetime(2026, 12, 28, 12, 0, tzinfo=UTC)
    clock, at = _hub_clock_at(monkeypatch, noon)
    at(1020)
    connection = clock.new_connection()
    at(1022)
    clock.note_message("meter", noon + timedelta(seconds=19), copy=True, connection=connection)
    assert clock.new_connection().latest == {}
    clock.note_message("meter", noon + timedelta(seconds=20.5), connection)
    assert clock.changes == 0
    sent = clock.note_message("lock", noon + timedelta(seconds=19), connection)
    assert clock.changes == sent.sent_on == 1


def test_a_message_can_be_of_any_age_if_its_connection_is_not_known(monkeypatch) -> None:
    """Also soon after the machine started, when ``monotonic()`` is still low."""
    noon = datetime(2026, 12, 28, 12, 0, tzinfo=UTC)
    monkeypatch.setattr(client_module, "monotonic", lambda: 30)
    clock = HubClock()
    clock.note_reply(noon, 30, 30)
    for connection in (None, MqttConnection()):
        sent = clock.note_message("meter", noon - timedelta(minutes=2), connection)
        assert clock.changes == sent.sent_on == 0


def test_a_reply_under_way_while_the_hub_clock_was_set_shows_nothing(monkeypatch) -> None:
    """It can be stamped before or after that, so the next one doesn't count again."""
    noon = datetime(2026, 12, 28, 12, 0, tzinfo=UTC)
    clock, at = _hub_clock_at(monkeypatch, noon)
    at(1010)
    for seconds in (10, 5):  # The clock was set back by 5 seconds.
        clock.note_message("meter", noon + timedelta(seconds=seconds))
    clock.note_reply(noon + timedelta(seconds=9.9), 1009.9, 1010.1)
    assert clock.latest_time_at(1010) is None
    clock.note_reply(noon + timedelta(seconds=6), 1011, 1011)
    clock.note_reply(noon + timedelta(seconds=9.8), 1009.8, 1011.1)
    clock.note_reply(noon + timedelta(seconds=7), 1012, 1012)
    assert clock.changes == 1


def test_hub_clock_remembers_only_so_many_messages(monkeypatch) -> None:
    """To recognise copies, but a hub can run for months."""
    monkeypatch.setattr(client_module, "MESSAGES_KEPT", 3)
    noon = datetime(2026, 12, 28, 12, 0, tzinfo=UTC)
    clock = HubClock()
    for seconds in range(5):
        clock.note_message("meter", noon + timedelta(seconds=seconds))
    assert [*clock._arrived["meter"]] == [noon + timedelta(seconds=n) for n in (2, 3, 4)]
    clock.note_message("meter", noon + timedelta(seconds=2))
    assert clock.changes == 0


def test_session_tells_when_a_request_goes_out() -> None:
    """aiohttp announces the headers with what the request passed along.

    That stops a request whose listener raises. The token request, which can
    come first, passes nothing and is not announced.
    """
    (trace,) = create_session().trace_configs
    (announce,) = trace.on_request_headers_sent
    session = FakeSession([FakeApiResponse({"code": "000000", "data": {}})])
    passed: list[Callable[[], None]] = []
    sent: list[str] = []

    def post(url: str, *, trace_request_ctx: Callable[[], None], **kwargs: object) -> object:
        passed.append(trace_request_ctx)
        return FakeSession.post(session, url, **kwargs)

    session.post = post
    client = YoLinkClient("127.0.0.1", FakeTokenManager(), session)

    async def scenario() -> None:
        with notify_requests(lambda: sent.append("request")):
            await client.call_method(make_device(device_type="GarageDoor"), "toggle")
            assert sent == []
            await announce(session, SimpleNamespace(trace_request_ctx=None), None)
            assert sent == []
            await announce(session, SimpleNamespace(trace_request_ctx=passed[0]), None)

    asyncio.run(scenario())
    assert sent == ["request"]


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

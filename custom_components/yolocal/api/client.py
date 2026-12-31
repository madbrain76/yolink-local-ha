"""HTTP client for YoLink Local Hub API."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from time import monotonic
from types import SimpleNamespace
from typing import Any, NamedTuple

import aiohttp

from ..const import API_ENDPOINT, mqtt_packet_time
from .auth import AuthenticationError, TokenManager
from .device import Device

READ_REQUEST_RETRY_ATTEMPTS = 3
TRANSPORT_RETRY_DELAY = 1.0
HUB_PROBE_TIMEOUT = 5.0
# The hub cuts its times to whole milliseconds.
HUB_TIME_RESOLUTION = 0.001
# How much the hub's clock and Home Assistant's can drift apart, in seconds per
# second: time synchronization adjusts a running clock by at most 500 ppm, and
# there are two of them.
CLOCK_DRIFT = 0.001
# How long after the hub's clock was set, in seconds, no report confirms a command,
# because MQTT can still deliver what the hub stamped before that.
CLOCK_SETTLING = 10.0
# The latest an MQTT connection that stalled can bring a message, in seconds. If
# nothing comes in for that long, not even the answer to a ping, the client closes
# it (its keepalive is 60 seconds).
MQTT_DELAY = 120.0
# How many messages of a device are remembered, to recognise what is sent again.
MESSAGES_KEPT = 100

_request_listener: ContextVar[Callable[[], None] | None] = ContextVar(
    "yolocal_request_listener", default=None
)
_reply_listener: ContextVar[Callable[[datetime | None], None] | None] = ContextVar(
    "yolocal_reply_listener", default=None
)


@contextmanager
def notify_requests(
    listener: Callable[[], None],
    replied: Callable[[datetime | None], None] | None = None,
) -> Iterator[None]:
    """Call ``listener`` as each HTTP request of this context goes out.

    That is once the client has a token and a connection, right before it writes
    the request (see ``create_session``). A request that gets no connection
    never calls it. One client call can send several requests, because reads are
    retried after transport errors. The caller learns when the one that was
    answered went out, and can stop a request by raising from ``listener``.
    ``replied`` is called with the hub's time of each reply, errors included, or
    None if it isn't known or can be from before the hub's clock was set.
    """
    token, reply_token = _request_listener.set(listener), _reply_listener.set(replied)
    try:
        yield
    finally:
        _request_listener.reset(token)
        _reply_listener.reset(reply_token)


async def _announce_request(
    _session: aiohttp.ClientSession, context: SimpleNamespace, _params: object
) -> None:
    """Call what the request passed as ``trace_request_ctx``, if anything."""
    if context.trace_request_ctx is not None:
        context.trace_request_ctx()


def create_session() -> aiohttp.ClientSession:
    """Create the session for YoLinkClient, which needs to know when requests go out.

    aiohttp can wait for a connection after ``post`` is called. It announces the
    headers once it has one, right before it writes them. An error raised then
    ends the request with nothing sent.
    """
    trace = aiohttp.TraceConfig()
    trace.on_request_headers_sent.append(_announce_request)
    return aiohttp.ClientSession(trace_configs=[trace])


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


class MessageTime(NamedTuple):
    """When the hub sent an MQTT message, by its own clock.

    A message that arrives soon after that clock was set can be from before that.
    ``sent_on`` is the first clock (``HubClock.changes``) the time ``at`` can be from,
    and ``clock`` the last. Of two messages, the later one compares as greater.
    """

    sent_on: int
    at: datetime
    clock: int


@dataclass(slots=True)
class MqttConnection:
    """The last message of each device that an MQTT connection has brought.

    It brings what the hub sends after ``opened_at`` (``monotonic()`` seconds). None
    if that isn't known: then a message on it can be of any age.
    """

    opened_at: float | None = None
    latest: dict[str, MessageTime] = field(default_factory=dict)


class HubClock:
    """The hub's clock, as its API replies and MQTT messages show it.

    Device reports carry the hub's time, which can be ahead of or behind Home
    Assistant's. The hub stamps every reply, errors included, somewhere between
    the request going out and the reply coming in, so each one shows the
    difference to within the time the request took. Replies that agree narrow
    that range, and it widens again with the time since the last one, as clocks
    drift. Local times are ``monotonic()`` seconds, so a correction of Home
    Assistant's own clock changes nothing.

    ``changes`` counts how often the hub's clock was set. A reply shows that if no
    drift explains its time, and an MQTT message if it was sent before the one it
    follows (``note_message``). Hub times from before and after such a change
    can't be compared.
    """

    def __init__(self) -> None:
        """Start without knowing the hub's time."""
        self.changes = 0
        self._changed_at: float | None = None
        # The least and the most the hub's clock can be ahead of monotonic(), in
        # seconds, and the monotonic() time that was known at.
        self._known: tuple[float, float, float] | None = None
        # The same for the hub's clock as it was before it was last set.
        self._known_before: tuple[float, float, float] | None = None
        # Per device, its latest MQTT messages, in the order they first arrived.
        self._arrived: dict[str, dict[datetime, MessageTime]] = {}
        # What arrived without saying on which connection.
        self._connection = MqttConnection()

    def _ahead_at(
        self, local_time: float, *, before: bool = False
    ) -> tuple[float, float] | None:
        """Return the least and the most the hub's clock was ahead at a local time.

        Or, with ``before``, that clock as it was before it was last set.
        """
        if (known := self._known_before if before else self._known) is None:
            return None
        least, most, known_at = known
        drift = abs(local_time - known_at) * CLOCK_DRIFT
        return least - drift, most + drift

    def note_reply(
        self, hub_time: datetime | None, sent_at: float, received_at: float
    ) -> bool:
        """Learn from a reply to a request sent and answered at these local times.

        If the hub's clock turned out to be set while a request was under way, its
        reply can be from before or after that, so it shows nothing. Return whether
        the reply's time is sure to be from the hub's clock as it is now.
        """
        if hub_time is None or (self._changed_at is not None and sent_at < self._changed_at):
            return False
        stamp = hub_time.timestamp()
        least, most = stamp - received_at, stamp + HUB_TIME_RESOLUTION - sent_at
        if (known := self._ahead_at(received_at)) is not None:
            if least <= known[1] and known[0] <= most:
                least, most = max(least, known[0]), min(most, known[1])
            else:
                self._note_change(received_at)
        self._known = (least, most, received_at)
        return True

    def _note_change(self, noticed_at: float) -> None:
        """Note that the hub's clock was set, some time before a local time."""
        self.changes += 1
        self._changed_at = noticed_at
        self._known, self._known_before = None, self._known

    def new_connection(self) -> MqttConnection:
        """Return what ``note_message`` needs to follow a new MQTT connection.

        It brings what the hub sends from now on, so its messages follow the ones
        that have arrived already, on whichever connection.
        """
        latest = {device_id: max(sent.values()) for device_id, sent in self._arrived.items()}
        return MqttConnection(monotonic(), latest)

    def note_message(
        self,
        device_id: str,
        hub_time: datetime | None,
        connection: MqttConnection | None = None,
        *,
        copy: bool = False,
    ) -> MessageTime | None:
        """Learn from an MQTT message of a device, as it arrives on a connection.

        MQTT delivers what is published on one topic in that order, and each device
        has its own topic. A message with an earlier time than the one it follows
        on its connection was therefore sent later, after the hub's clock was set
        back. So was one with an earlier time than the clock can have shown when the
        connection was opened. That is a change not seen yet, unless what came
        before it can be from before the last one (``_place``). How far the clock was
        set back is only known from the next reply.

        That says nothing about messages on two connections, one for each address of
        the hub, where one can overtake another. Nor about a copy of a message that
        arrived before, on the other connection or because the hub sent it again: it
        has the same time, from the clock the hub had then. ``copy`` says so of one
        from before Home Assistant was restarted.

        Return when the hub sent the message.
        """
        if hub_time is None:
            return None
        connection = connection or self._connection
        arrived = self._arrived.get(device_id, {})
        latest = connection.latest.get(device_id)
        copy = copy or hub_time in arrived
        message = arrived.get(hub_time) or self._place(hub_time, connection, latest)
        opened_at = connection.opened_at
        opened = None if opened_at is None else self.earliest_time_at(opened_at)
        if (latest is not None and message < latest) or (
            message.sent_on == self.changes and opened is not None and hub_time < opened
        ):
            if copy:
                return message
            self._note_change(monotonic())
            message = MessageTime(self.changes, hub_time, self.changes)
        connection.latest[device_id] = arrived[hub_time] = message
        self._arrived[device_id] = arrived
        if len(arrived) > MESSAGES_KEPT:
            del arrived[next(iter(arrived))]
        return message

    def clock_of(self, device_id: str, reported_at: datetime, within: timedelta) -> int | None:
        """Return the first clock a report can be from, by the MQTT message it came in.

        The hub sent that ``within`` so long of when it says the device reported.
        None if no such message has arrived.
        """
        arrived = self._arrived.get(device_id, {}).values()
        near = (sent.sent_on for sent in arrived if abs(sent.at - reported_at) <= within)
        return next(near, None)

    def _place(
        self, hub_time: datetime, connection: MqttConnection, latest: MessageTime | None
    ) -> MessageTime:
        """Return which clocks a new message can be from that follows ``latest``.

        That includes the one from before the clock was last set, if the message can be
        that old (``_can_be_from_before``) and its time isn't earlier than what it
        follows. If the clock has yet to reach that time, it is the only one.
        """
        message = MessageTime(self.changes, hub_time, self.changes)
        if not self._can_be_from_before(hub_time, connection.opened_at):
            return message
        before = message._replace(sent_on=self.changes - 1)
        if latest is not None and before < latest:
            return message
        now = self.latest_time_at(monotonic())
        if now is not None and hub_time > now:
            before = before._replace(clock=before.sent_on)
        return before

    def _can_be_from_before(self, hub_time: datetime, opened_at: float | None) -> bool:
        """Return whether a message can be from before the hub's clock was last set.

        If so, it was sent after its connection was opened, at most ``MQTT_DELAY`` ago,
        and has a time that the clock can have shown in between. That is only checked
        if a reply had shown the hub's time.
        """
        since = monotonic() - MQTT_DELAY
        if opened_at is not None:
            since = max(since, opened_at)
        if self._changed_at is None or self._changed_at < since:
            return False
        first = self.earliest_time_at(since, before=True)
        last = self.latest_time_at(self._changed_at, before=True)
        return first is None or last is None or first <= hub_time <= last

    def earliest_time_at(
        self, local_time: float, *, before: bool = False
    ) -> datetime | None:
        """Return the earliest time the hub can have stamped at a local time.

        Anything it stamped with an earlier one is sure to be from before that
        local time. None while no reply has shown the hub's time. ``before`` is as
        in ``_ahead_at``.
        """
        if (ahead := self._ahead_at(local_time, before=before)) is None:
            return None
        return datetime.fromtimestamp(local_time + ahead[0] - HUB_TIME_RESOLUTION, UTC)

    def latest_time_at(
        self, local_time: float, *, before: bool = False
    ) -> datetime | None:
        """Return the latest the hub's clock can have shown at a local time."""
        if (ahead := self._ahead_at(local_time, before=before)) is None:
            return None
        return datetime.fromtimestamp(local_time + ahead[1], UTC)

    def shows_since(self, hub_time: datetime, local_time: float) -> bool:
        """Return whether the hub must have stamped something after a local time.

        The stamp must not be before the latest its clock can have shown then,
        nor after the latest it can show now: that one is from before the clock
        was set back. Soon after the clock was set, any stamp can be from before
        that, so none counts. Nor does any while no reply has shown the hub's time.
        """
        since, now = self.latest_time_at(local_time), self.latest_time_at(monotonic())
        if since is None or now is None:
            return False
        settled = self._changed_at is None or self._changed_at + CLOCK_SETTLING <= local_time
        return settled and since <= hub_time <= now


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

            started = sent_at = monotonic()

            def about_to_send() -> None:
                nonlocal sent_at
                if (listener := _request_listener.get()) is not None:
                    listener()
                sent_at = monotonic()

            # Redirects can replay a non-idempotent device command.
            try:
                async with self._session.post(
                    url,
                    json=payload,
                    headers=headers,
                    allow_redirects=False,
                    trace_request_ctx=about_to_send,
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

            hub_time = mqtt_packet_time(result)
            known = self._clock.note_reply(hub_time, sent_at, monotonic())
            if (replied := _reply_listener.get()) is not None:
                replied(hub_time if known else None)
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
    session = create_session()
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

"""Late results: what was sent, or reported, first never undoes what came after it.

Requests, their replies and MQTT updates can overtake each other. These tests
cover what may confirm a command, which result decides whether a device is
online, settings writes that overlap other changes, and MQTT updates that
arrive out of order. The command tests run the real HTTP client against a
simulated hub, because getting a token and connecting take time too. Timing is
simulated throughout; captured payloads are named where they are used.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from time import monotonic
from types import SimpleNamespace

import aiohttp
import pytest
from homeassistant.exceptions import HomeAssistantError
from lock_v2_helpers import LOCK_V2_GET_STATE, lock_v2_capture
from yolink_test_helpers import (
    make_coordinator,
    make_device,
    make_device_id,
    make_hub_clock,
    moments_later,
    refresh_states,
)

from custom_components.yolocal.api.client import (
    ApiError,
    HubClock,
    MqttConnection,
    YoLinkClient,
    _reply_listener,
)
from custom_components.yolocal.api.device import Device
from custom_components.yolocal.api.mqtt import DeviceEvent
from custom_components.yolocal.entity import YoLocalEntity

# The retry delays are patched out; the simulated hub takes real time.
_wait = asyncio.sleep
CAPTURES = Path(__file__).parents[1] / "captures/devices"
LOCK = {"state": {"lock": "locked"}}


@pytest.fixture(autouse=True)
def _no_retry_delay(monkeypatch) -> None:
    async def no_sleep(_delay: float) -> None:
        return None

    monkeypatch.setattr("custom_components.yolocal.coordinator.asyncio.sleep", no_sleep)


def _capture(path: str) -> dict:
    return json.loads((CAPTURES / path).read_text())


def _ms(when: datetime) -> int:
    return int(when.timestamp() * 1000)


def _deliver(
    coordinator,
    payload: dict,
    when: datetime | None = None,
    connection: MqttConnection | None = None,
) -> None:
    """Deliver an MQTT payload, stamped by the hub at ``when`` if given.

    One connection delivers a device's messages in the order they were sent. Only
    on the ``connection`` to the hub's other address can a message come in after
    one that was sent later. ``MqttConnection()`` has brought nothing yet.
    """
    if when is not None:
        payload = {**payload, "time": _ms(when), "msgid": str(_ms(when))}
    coordinator._on_device_event(DeviceEvent.from_payload(payload), connection)


# --- Commands, sent by the real client to a simulated hub --------------------


class _Hub:
    """The hub's HTTP side: ``answer`` handles each request by its method.

    It returns the reply's data, or raises: an ApiError becomes an error reply,
    anything else a transport error. Every reply carries the hub's time, which
    is ``ahead``, from when it was made, and arrives ``reply_delay`` seconds later.
    """

    def __init__(self) -> None:
        self.answer: Callable[[str, dict], Awaitable[dict]] | None = None
        self.reply_delay = 0.0
        self.ahead = 0.0
        self.writes: list[dict] = []
        self.refresh: Callable[[], Awaitable[None]] | None = None
        self.connect: Callable[[], Awaitable[None]] | None = None

    async def get_token(self) -> str:
        """Run ``refresh`` once, as a token request that takes a while."""
        refresh, self.refresh = self.refresh, None
        if refresh is not None:
            await refresh()
        return "token"

    def post(
        self, _url: str, *, json: dict, trace_request_ctx: Callable[[], None], **_kwargs: object
    ) -> _HubReply:
        return _HubReply(self, json, trace_request_ctx)


class _HubReply:
    def __init__(self, hub: _Hub, request: dict, about_to_send: Callable[[], None]) -> None:
        self._hub, self._request, self._about_to_send = hub, request, about_to_send
        self.status = 200

    async def __aenter__(self) -> _HubReply:
        """Send the request, once ``connect`` has run (also once) and has not failed."""
        connect, self._hub.connect = self._hub.connect, None
        if connect is not None:
            await connect()
        self._about_to_send()
        method, params = self._request["method"], self._request.get("params")
        self._body = {"code": "000000", "method": method}
        if method.endswith(".setState"):
            self._hub.writes.append(params)
        try:
            self._body["data"] = await self._hub.answer(method, params)
        except ApiError as err:
            self._body.update(code=err.code, desc=err.desc)
        self._body["time"] = _ms(datetime.now(UTC) + timedelta(seconds=self._hub.ahead))
        await _wait(self._hub.reply_delay)
        return self

    async def __aexit__(self, *_args: object) -> None:
        return None

    def raise_for_status(self) -> None:
        return None

    async def json(self) -> dict:
        return self._body


def _with_hub(device: Device, state: dict) -> tuple:
    """A coordinator with one device, talking to a simulated hub."""
    hub = _Hub()
    coordinator = make_coordinator()
    coordinator._hub_clock = HubClock()
    coordinator._client = YoLinkClient("127.0.0.1", hub, hub, clock=coordinator._hub_clock)
    coordinator._devices[device.device_id] = device
    coordinator._states[device.device_id] = {"online": True, "state": state}
    return coordinator, hub


def _lock() -> Device:
    return make_device(device_id="LockV2-1", device_type="LockV2", model="YS7616-UC")


def _outlet() -> Device:
    return make_device(
        device_id=make_device_id("outlet"), device_type="Outlet", model="YS6614-UC"
    )


def _switched(outlet: Device, state: str) -> dict:
    return {
        "deviceId": outlet.device_id,
        "event": "Outlet.StatusChange",
        "data": {"state": state},
    }


def _unreachable(method: str) -> ApiError:
    return ApiError("000201", "Cannot connect to the device", method)


@pytest.mark.parametrize("reached_the_lock", [False, True])
def test_a_report_confirms_a_command_only_if_it_must_have_been_made_after_it(
    reached_the_lock: bool,
) -> None:
    """How far the hub's clock is off is only known to within a reply's delay.

    Replays LockV2-1/mqtt_0038.json (locked) during a lock command that times
    out, after a reply that took 200 ms. Stamped 100 ms before the command, it
    is an old report that can look like a new one: the lock is still unlocked,
    so the command is sent again. Made 300 ms after it, it confirms it, even
    though the check read finds the lock busy.
    """
    report = lock_v2_capture("LockV2-1", "mqtt_0038.json")
    coordinator, hub = _with_hub(_lock(), {"lock": "unlocked", "door": "closed"})
    position = "unlocked"

    async def answer(method: str, params: dict) -> dict:
        nonlocal position
        if method == "Home.getDeviceList":
            return {"devices": []}
        if method == "LockV2.getState":
            if reached_the_lock:
                raise ApiError("020104", "Device is busy, try again later.", method)
            return {"online": True, "state": {"lock": position, "door": "closed"}}
        if reached_the_lock or len(hub.writes) > 1:
            position = "locked"
        if len(hub.writes) == 1:
            made_at = datetime.now(UTC) - timedelta(milliseconds=100)
            if reached_the_lock:
                await _wait(0.3)
                made_at = datetime.now(UTC)
            _deliver(coordinator, report, made_at)
            raise TimeoutError
        return {}

    async def scenario() -> None:
        hub.reply_delay = 0.2
        await coordinator._client.get_devices()
        hub.reply_delay = 0
        await coordinator.async_send_command("LockV2-1", LOCK)

    hub.answer = answer
    asyncio.run(scenario())

    assert position == "locked"
    assert hub.writes == [LOCK] * (1 if reached_the_lock else 2)


@pytest.mark.parametrize("fails", ["the write", "what it waits for"])
@pytest.mark.parametrize("waits_for", ["a token", "a connection"])
def test_a_report_from_before_the_command_goes_out_does_not_confirm_it(
    waits_for: str, fails: str
) -> None:
    """A command counts as sent when its request goes out, not when it is given.

    The lock reports "locked" while the client is still getting a token or a
    connection for the command. It is unlocked again by the time the command,
    or what comes before it, times out, so the command must be sent again.
    """
    report = lock_v2_capture("LockV2-1", "mqtt_0038.json")
    coordinator, hub = _with_hub(_lock(), {"lock": "unlocked", "door": "closed"})
    position = "unlocked"

    async def lock_reports() -> None:
        await _wait(0.03)
        _deliver(coordinator, report, datetime.now(UTC))
        await _wait(0.03)
        if fails == "what it waits for":
            raise TimeoutError if waits_for == "a token" else aiohttp.ClientConnectorError

    async def answer(method: str, params: dict) -> dict:
        nonlocal position
        if method == "Home.getDeviceList":
            return {"devices": []}
        if method == "LockV2.getState":
            return {"online": True, "state": {"lock": position, "door": "closed"}}
        if fails == "the write" and len(hub.writes) == 1:
            raise TimeoutError
        position = "locked"
        return {}

    async def scenario() -> None:
        await coordinator._client.get_devices()
        if waits_for == "a token":
            hub.refresh = lock_reports
        else:
            hub.connect = lock_reports
        await coordinator.async_send_command("LockV2-1", LOCK)

    hub.answer = answer
    asyncio.run(scenario())

    assert position == "locked"


@pytest.mark.parametrize("set_back", ["before the command", "after the report"])
def test_a_report_from_before_the_hub_clock_was_set_does_not_confirm_a_command(
    set_back: str,
) -> None:
    """Such a report can carry a later time than the command it came before.

    The lock reports "locked" (LockV2-1/mqtt_0038.json), and is unlocked by the
    time a lock command goes out, which times out. The hub's clock was a minute
    ahead when it stamped the report, and was set back before the command. Or it
    had just been set ahead by 50 ms, and the check read is what shows that.
    """
    report = lock_v2_capture("LockV2-1", "mqtt_0038.json")
    coordinator, hub = _with_hub(_lock(), {"lock": "unlocked", "door": "closed"})
    if set_back == "before the command":
        coordinator._hub_clock = coordinator._client._clock = make_hub_clock(ahead=60)

    async def answer(method: str, params: dict) -> dict:
        if method == "Home.getDeviceList":
            return {"devices": []}
        if method == "LockV2.getState":
            hub.ahead = 0.05 if set_back == "after the report" else 0
            position = "locked" if len(hub.writes) > 1 else "unlocked"
            return {"online": True, "state": {"lock": position, "door": "closed"}}
        if len(hub.writes) == 1:
            made_before = datetime.now(UTC) - timedelta(milliseconds=20)
            if set_back == "after the report":
                await _wait(0.1)
            ahead = 59 if set_back == "before the command" else 0.05
            _deliver(coordinator, report, made_before + timedelta(seconds=ahead))
            raise TimeoutError
        return {}

    async def scenario() -> None:
        await coordinator._client.get_devices()
        await coordinator.async_send_command("LockV2-1", LOCK)

    hub.answer = answer
    asyncio.run(scenario())

    assert coordinator._hub_clock.changes == 1
    assert hub.writes == [LOCK] * 2


@pytest.mark.parametrize("brought_by", ["MQTT", "a reply"])
def test_a_report_kept_since_the_hub_clock_was_set_does_not_confirm_a_command(
    brought_by: str,
) -> None:
    """Its time can look like it is from after the command, long after that change.

    The lock reported "locked" (LockV2-1/mqtt_0038.json) 20 s ago, just before the
    hub's clock was set back by as much. That only arrives during a lock command
    that times out. Or it arrived at once, and is what the hub still answers the
    check read with. The lock has been unlocked since, so the command is sent again.
    """
    report = lock_v2_capture("LockV2-1", "mqtt_0038.json")
    coordinator, hub = _with_hub(_lock(), {"lock": "unlocked", "door": "closed"})
    clock = coordinator._hub_clock

    def reply_arrived(seconds_ago: float, ahead: float) -> None:
        stamped = datetime.now(UTC) + timedelta(seconds=ahead - seconds_ago)
        clock.note_reply(stamped, monotonic() - seconds_ago, monotonic() - seconds_ago)

    async def answer(method: str, params: dict) -> dict:
        if method == "LockV2.getState" and brought_by == "a reply":
            return {**LOCK_V2_GET_STATE, "reportAt": reported_at.isoformat()}
        if method == "LockV2.getState":
            position = "locked" if len(hub.writes) > 1 else "unlocked"
            return {"online": True, "state": {"lock": position, "door": "closed"}}
        if len(hub.writes) == 1:
            await _wait(0.1)
            if brought_by == "MQTT":
                _deliver(coordinator, report, reported_at)
            raise TimeoutError
        return {}

    hub.answer = answer
    reported_at = datetime.now(UTC) + timedelta(milliseconds=50)
    reply_arrived(25, ahead=20)
    if brought_by == "a reply":
        _deliver(coordinator, report, reported_at)
    reply_arrived(18, ahead=0)
    asyncio.run(coordinator.async_send_command("LockV2-1", LOCK))

    assert clock.changes == 1
    assert hub.writes == [LOCK] * 2


def test_a_read_confirms_a_command_whatever_the_hub_clock_does() -> None:
    """The lock's report and a poll both show it locked after the command went out.

    The hub's clock is set after that. The report could then be from before the
    command, but the poll was sent after it.
    """
    report = lock_v2_capture("LockV2-1", "mqtt_0038.json")
    coordinator, hub = _with_hub(_lock(), {"lock": "unlocked", "door": "closed"})

    async def answer(method: str, params: dict) -> dict:
        if method == "Home.getDeviceList":
            return {"devices": []}
        if method == "LockV2.setState":
            _deliver(coordinator, report, moments_later())
            await coordinator._async_update_data()
            hub.ahead = 60
            raise TimeoutError
        if hub.ahead:
            raise ApiError("020104", "Device is busy, try again later.", method)
        return LOCK_V2_GET_STATE

    async def scenario() -> None:
        await coordinator._client.get_devices()
        await coordinator.async_send_command("LockV2-1", LOCK)

    hub.answer = answer
    asyncio.run(scenario())

    assert coordinator._hub_clock.changes == 1
    assert hub.writes == [LOCK]


@pytest.mark.parametrize("attempt", ["retry after 000201", "resend after a timeout"])
def test_a_command_is_not_sent_again_to_a_device_removed_while_getting_a_token(
    attempt: str,
) -> None:
    """The device is checked when the request goes out, not only before the token."""
    outlet = _outlet()
    coordinator, hub = _with_hub(outlet, {"state": "open"})

    async def remove_outlet() -> None:
        await coordinator._async_refresh_devices()

    async def answer(method: str, params: dict) -> dict:
        if method == "Home.getDeviceList":
            return {"devices": []}
        if attempt == "retry after 000201":
            hub.refresh = remove_outlet
            raise _unreachable(method)
        if method == "Outlet.getState":
            hub.refresh = remove_outlet
            return {"state": "open"}
        raise TimeoutError

    hub.answer = answer
    with pytest.raises((ApiError, TimeoutError)):
        asyncio.run(coordinator.async_send_command(outlet.device_id, {"state": "close"}))

    assert outlet.device_id not in coordinator.devices
    assert hub.writes == [{"state": "close"}]


@pytest.mark.parametrize("waits_for", ["a token", "a connection"])
def test_a_command_overtaken_before_it_goes_out_is_not_sent(waits_for: str) -> None:
    """Sent after the newer command, the older one would undo it."""
    outlet = _outlet()
    coordinator, hub = _with_hub(outlet, {"state": "open"})

    async def newer_command() -> None:
        await coordinator.async_send_command(outlet.device_id, {"state": "open"})

    async def answer(method: str, params: dict) -> dict:
        return {"state": "open"} if method == "Outlet.getState" else {}

    hub.answer = answer
    if waits_for == "a token":
        hub.refresh = newer_command
    else:
        hub.connect = newer_command
    with pytest.raises(HomeAssistantError, match="a newer one replaced it"):
        asyncio.run(coordinator.async_send_command(outlet.device_id, {"state": "close"}))

    assert hub.writes == [{"state": "open"}]


def test_a_resend_that_cannot_connect_keeps_what_confirmed_the_command() -> None:
    """The outlet reports the change while the resend is still connecting.

    That can't be the resend's doing, but the first request may have reached it.
    """
    outlet = _outlet()
    coordinator, hub = _with_hub(outlet, {"state": "open"})

    async def outlet_reports() -> None:
        await _wait(0.03)
        _deliver(coordinator, _switched(outlet, "closed"), datetime.now(UTC))
        raise aiohttp.ClientConnectorError

    async def answer(method: str, params: dict) -> dict:
        if method == "Home.getDeviceList":
            return {"devices": []}
        if method == "Outlet.getState":
            hub.connect = outlet_reports
            raise ApiError("020104", "Device is busy, try again later.", method)
        raise TimeoutError

    async def scenario() -> None:
        await coordinator._client.get_devices()
        await coordinator.async_send_command(outlet.device_id, {"state": "close"})

    hub.answer = answer
    asyncio.run(scenario())

    assert hub.writes == [{"state": "close"}]


def test_waiting_for_a_connection_does_not_blur_the_hub_time() -> None:
    """How long a request took counts from when it went out."""
    coordinator, hub = _with_hub(_lock(), {})
    hub.connect = partial(_wait, 0.3)

    async def answer(method: str, params: dict) -> dict:
        return {"devices": []}

    hub.answer = answer
    asyncio.run(coordinator._client.get_devices())

    now = monotonic()
    clock = coordinator._hub_clock
    known_to = clock.latest_time_at(now) - clock.earliest_time_at(now)
    assert known_to < timedelta(seconds=0.2)


@pytest.mark.parametrize("ending", ["removed", "stopping"])
@pytest.mark.parametrize("command", ["toggle", "setState"])
def test_a_first_attempt_is_not_sent_once_the_device_is_gone(command: str, ending: str) -> None:
    """Removed, or YoLink stops, while the client is getting a token for it."""
    door = make_device(
        device_id=make_device_id("garage"), device_type="GarageDoor", model="YS4906-UC"
    )
    coordinator, hub = _with_hub(door, {})
    sent: list[str] = []

    async def end() -> None:
        if ending == "stopping":
            coordinator._shutdown = True
        else:
            await coordinator._async_refresh_devices()

    async def answer(method: str, params: dict) -> dict:
        if method != "Home.getDeviceList":
            sent.append(method)
        return {"devices": []}

    async def scenario() -> None:
        if command == "toggle":
            await coordinator.async_toggle(door.device_id)
        else:
            await coordinator.async_send_command(door.device_id, {"state": "open"})

    hub.answer, hub.refresh = answer, end
    message = "was removed before" if ending == "removed" else "YoLink was stopped before"
    with pytest.raises(HomeAssistantError, match=message):
        asyncio.run(scenario())

    assert sent == []


def test_a_command_confirmed_while_getting_a_token_is_not_sent_again() -> None:
    """The outlet's own report arrives while the resend waits for a token."""
    outlet = _outlet()
    coordinator, hub = _with_hub(outlet, {"state": "open"})

    async def outlet_reports() -> None:
        _deliver(coordinator, _switched(outlet, "closed"), datetime.now(UTC))

    async def answer(method: str, params: dict) -> dict:
        if method == "Home.getDeviceList":
            return {"devices": []}
        if method == "Outlet.getState":
            await _wait(0.03)
            hub.refresh = outlet_reports
            raise ApiError("020104", "Device is busy, try again later.", method)
        raise TimeoutError

    async def scenario() -> None:
        await coordinator._client.get_devices()
        await coordinator.async_send_command(outlet.device_id, {"state": "close"})

    hub.answer = answer
    asyncio.run(scenario())

    assert hub.writes == [{"state": "close"}]


# --- Availability: the newest result decides ---------------------------------


def _siren() -> Device:
    return make_device(device_id=make_device_id("siren"), device_type="Siren", model="YS7103-UC")


SIREN_ON = {
    "online": True,
    "reportAt": datetime.now(UTC).isoformat(),
    "state": {"state": "alert"},
}


@pytest.mark.parametrize(
    ("device", "command", "readback", "late"),
    [
        (_siren(), {"state": {"alarm": True}}, SIREN_ON, "failure"),
        (_siren(), {"state": {"alarm": True}}, SIREN_ON, "failure of its last attempt"),
        (_siren(), {"state": {"alarm": True}}, None, "failure"),
        (_siren(), {"state": {"alarm": True}}, SIREN_ON, {**SIREN_ON, "online": False}),
        (_lock(), LOCK, LOCK_V2_GET_STATE, {**LOCK_V2_GET_STATE, "online": False}),
    ],
    ids=[
        "siren poll fails",
        "siren poll fails last",
        "siren poll fails, no readback",
        "siren reply offline",
        "lock reply offline",
    ],
)
def test_an_older_poll_does_not_take_a_device_offline_after_a_command(
    device: Device, command: dict, readback: dict | None, late: str | dict
) -> None:
    """A poll sent before a command says less than the command and its readback.

    A failed poll takes three requests. Those sent after the readback failed
    too, but not three in a row, so the next poll decides.
    """
    coordinator = make_coordinator()
    coordinator._devices[device.device_id] = device
    coordinator._states[device.device_id] = {"online": True, "state": {}}

    async def scenario() -> None:
        poll_waits, release = asyncio.Event(), asyncio.Event()
        early_failures = 2 if late == "failure of its last attempt" else 0
        commanded = False

        async def set_state(_device: Device, _params: dict) -> dict:
            nonlocal commanded
            commanded = True
            return {}

        async def get_state(_device: Device) -> dict:
            nonlocal early_failures
            if commanded and not release.is_set():
                if readback is None:
                    raise ApiError("020104", "Device is busy, try again later.", "getState")
                return readback
            if early_failures:
                early_failures -= 1
                raise _unreachable("getState")
            poll_waits.set()
            await release.wait()
            if isinstance(late, dict):
                return late
            raise _unreachable("getState")

        coordinator._client = SimpleNamespace(
            get_state=get_state, set_state=set_state, host="127.0.0.1"
        )
        poll = asyncio.create_task(coordinator._async_update_data())
        await poll_waits.wait()
        await coordinator.async_send_command(device.device_id, command)
        assert YoLocalEntity(coordinator, device).available
        release.set()
        await poll

    asyncio.run(scenario())

    assert YoLocalEntity(coordinator, device).available


@pytest.mark.parametrize(
    ("device", "command", "reply"),
    [(_siren(), {"state": {"alarm": True}}, SIREN_ON), (_lock(), LOCK, LOCK_V2_GET_STATE)],
    ids=["siren", "lock"],
)
def test_an_older_reply_does_not_bring_a_device_back_after_a_failed_command(
    device: Device, command: dict, reply: dict
) -> None:
    """The same order the other way round; the reply's values still apply."""
    coordinator = make_coordinator()
    coordinator._devices[device.device_id] = device
    coordinator._states[device.device_id] = {"online": True, "state": {}}

    async def scenario() -> None:
        poll_waits, release = asyncio.Event(), asyncio.Event()

        async def set_state(_device: Device, _params: dict) -> dict:
            raise _unreachable("setState")

        async def get_state(_device: Device) -> dict:
            poll_waits.set()
            await release.wait()
            return reply

        coordinator._client = SimpleNamespace(
            get_state=get_state, set_state=set_state, host="127.0.0.1"
        )
        poll = asyncio.create_task(coordinator._async_update_data())
        await poll_waits.wait()
        with pytest.raises(ApiError):
            await coordinator.async_send_command(device.device_id, command)
        release.set()
        await poll

    asyncio.run(scenario())

    assert not YoLocalEntity(coordinator, device).available
    assert reply["state"].items() <= coordinator.get_state(device.device_id)["state"].items()


def test_a_successful_command_brings_a_device_back_that_an_older_poll_took_offline() -> None:
    """The poll fails while the command is under way, and the readback fails too."""
    coordinator = make_coordinator()
    siren = _siren()
    coordinator._devices[siren.device_id] = siren
    coordinator._states[siren.device_id] = {"online": True, "state": {}}

    async def scenario() -> None:
        poll_waits, release = asyncio.Event(), asyncio.Event()

        async def set_state(_device: Device, _params: dict) -> dict:
            release.set()
            await poll
            assert not YoLocalEntity(coordinator, siren).available
            return {}

        async def get_state(_device: Device) -> dict:
            if release.is_set() and poll.done():
                raise ApiError("020104", "Device is busy, try again later.", "getState")
            poll_waits.set()
            await release.wait()
            raise _unreachable("getState")

        coordinator._client = SimpleNamespace(
            get_state=get_state, set_state=set_state, host="127.0.0.1"
        )
        poll = asyncio.create_task(coordinator._async_update_data())
        await poll_waits.wait()
        await coordinator.async_send_command(siren.device_id, {"state": {"alarm": True}})

    asyncio.run(scenario())

    assert YoLocalEntity(coordinator, siren).available


@pytest.mark.parametrize("poll_fails", ["before the command", "after the command"])
def test_an_outlet_that_obeyed_a_command_does_not_go_offline_for_its_silence(
    poll_fails: str,
) -> None:
    """Its last report is too old, and a poll sent before the command fails.

    The report of the change is lost and the readback fails, so the command's
    success is the only news. The next refresh must not go by the old silence.
    """
    coordinator = make_coordinator()
    outlet = _outlet()
    coordinator._devices[outlet.device_id] = outlet
    long_ago = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
    coordinator._contacts[outlet.device_id] = {"at": long_ago, "source": "mqtt_event"}
    coordinator._states[outlet.device_id] = {"online": True, "state": {"state": "open"}}

    async def scenario() -> None:
        poll_waits, release = asyncio.Event(), asyncio.Event()

        async def set_state(_device: Device, _params: dict) -> dict:
            release.set()
            return {}

        async def get_state(_device: Device) -> dict:
            poll_waits.set()
            await release.wait()
            raise _unreachable("getState")

        coordinator._client = SimpleNamespace(
            get_state=get_state, set_state=set_state, host="127.0.0.1"
        )
        poll = asyncio.create_task(refresh_states(coordinator))
        await poll_waits.wait()
        if poll_fails == "before the command":
            release.set()
            await poll
            assert not YoLocalEntity(coordinator, outlet).available
        await coordinator.async_send_command(outlet.device_id, {"state": "close"})
        await poll
        coordinator._enforce_live_read_deadlines()

    asyncio.run(scenario())

    assert YoLocalEntity(coordinator, outlet).available


def test_an_older_reply_does_not_bring_a_device_back_after_a_failed_poll() -> None:
    """A command's readback waits while a poll sent after it fails."""
    coordinator = make_coordinator()
    siren = _siren()
    coordinator._devices[siren.device_id] = siren
    coordinator._states[siren.device_id] = {"online": True, "state": {}}

    async def scenario() -> None:
        readback_waits, release = asyncio.Event(), asyncio.Event()

        async def set_state(_device: Device, _params: dict) -> dict:
            return {}

        async def get_state(_device: Device) -> dict:
            if readback_waits.is_set():
                raise _unreachable("getState")
            readback_waits.set()
            await release.wait()
            return SIREN_ON

        coordinator._client = SimpleNamespace(
            get_state=get_state, set_state=set_state, host="127.0.0.1"
        )
        command = asyncio.create_task(
            coordinator.async_send_command(siren.device_id, {"state": {"alarm": True}})
        )
        await readback_waits.wait()
        await coordinator._async_update_data()
        assert not YoLocalEntity(coordinator, siren).available
        release.set()
        await command

    asyncio.run(scenario())

    assert not YoLocalEntity(coordinator, siren).available
    assert coordinator.get_state(siren.device_id)["state"] == SIREN_ON["state"]


@pytest.mark.parametrize("write", ["toggle", "setAttributes", "userManagement"])
def test_a_failed_poll_does_not_undo_that_a_device_answered_another_write(write: str) -> None:
    """Every write that a device answers shows it online, as a command does.

    The lock was last heard from too long ago to excuse the failed poll.
    """
    coordinator = make_coordinator()
    device = _lock()
    if write == "toggle":
        device = make_device(device_type="GarageDoor", model="YS4906-UC")
    coordinator._devices[device.device_id] = device
    coordinator._states[device.device_id] = {"online": True, "state": {}}

    async def scenario() -> None:
        poll_waits, release = asyncio.Event(), asyncio.Event()
        written = False

        async def call_method(_device: Device, _method: str, _params: object = None) -> dict:
            nonlocal written
            written = True
            return {}

        async def get_state(_device: Device) -> dict:
            if written and not release.is_set():
                return {**LOCK_V2_GET_STATE, "attributes": {"autoLock": 30}}
            poll_waits.set()
            await release.wait()
            raise _unreachable("getState")

        coordinator._client = SimpleNamespace(
            get_state=get_state, call_method=call_method, host="127.0.0.1"
        )
        poll = asyncio.create_task(coordinator._async_update_data())
        await poll_waits.wait()
        if write == "toggle":
            await coordinator.async_toggle(device.device_id)
        elif write == "setAttributes":
            await coordinator.async_set_attributes(device.device_id, {"autoLock": 30})
        else:
            await coordinator.async_user_management(device.device_id, {"command": "getUsers"})
        release.set()
        await poll

    asyncio.run(scenario())

    assert YoLocalEntity(coordinator, device).available


@pytest.mark.parametrize("reports", ["before the first request", "after the first request"])
def test_a_failed_poll_counts_from_when_its_first_request_goes_out(reports: str) -> None:
    """A siren reports while the poll waits for a connection, or after it got one.

    All three requests of the poll then fail. Only a report from after the first
    one says that the siren can be reached all the same.
    """
    siren = _siren()
    coordinator, hub = _with_hub(siren, {"state": "normal"})
    requests = 0

    def report() -> None:
        payload = {"deviceId": siren.device_id, "event": "Siren.Report"}
        _deliver(coordinator, {**payload, "data": {"state": "normal"}}, datetime.now(UTC))

    async def connect() -> None:
        if reports == "before the first request":
            report()

    async def answer(method: str, _params: dict) -> dict:
        nonlocal requests
        requests += 1
        if requests == 1 and reports == "after the first request":
            report()
        raise _unreachable(method)

    hub.connect, hub.answer = connect, answer
    asyncio.run(refresh_states(coordinator))

    assert requests == 3
    available = YoLocalEntity(coordinator, siren).available
    assert available is (reports == "after the first request")


def test_a_failed_read_is_not_repeated_for_a_device_that_left() -> None:
    """It doesn't even wait for a connection, which would hold up other reads."""
    siren = _siren()
    coordinator, hub = _with_hub(siren, {"state": "normal"})
    connects = 0

    async def connect() -> None:
        nonlocal connects
        connects += 1

    async def answer(method: str, _params: dict) -> dict:
        coordinator._devices.clear()
        hub.connect = connect
        raise _unreachable(method)

    hub.answer = answer
    asyncio.run(refresh_states(coordinator))

    assert connects == 0


def _siren_echo(data: dict) -> dict:
    return {"deviceId": _siren().device_id, "event": "Siren.getState", "data": data}


@pytest.mark.parametrize("succeeds", [True, False], ids=["success", "failure"])
def test_the_mqtt_copy_of_an_older_reply_does_not_undo_a_command(succeeds: bool) -> None:
    """The hub publishes its replies to getState too, and that copy can't be ordered.

    A poll goes out, then a command succeeds or fails. The copy of the poll's
    reply says the opposite, and so does the reply itself, right after it.
    """
    coordinator = make_coordinator()
    siren = _siren()
    coordinator._devices[siren.device_id] = siren
    coordinator._states[siren.device_id] = {"online": True, "state": {}}
    reply = {"state": {"state": "normal"}, **({"online": False} if succeeds else {})}

    async def scenario() -> None:
        poll_waits, release = asyncio.Event(), asyncio.Event()

        async def set_state(_device: Device, _params: dict) -> dict:
            if succeeds:
                return {}
            raise _unreachable("setState")

        async def get_state(_device: Device) -> dict:
            if poll_waits.is_set() and not release.is_set():
                return {"online": True, "state": {"state": "alert"}}
            poll_waits.set()
            await release.wait()
            _deliver(coordinator, _siren_echo(reply), datetime.now(UTC))
            assert YoLocalEntity(coordinator, siren).available is succeeds
            return reply

        coordinator._client = SimpleNamespace(
            get_state=get_state, set_state=set_state, host="127.0.0.1"
        )
        poll = asyncio.create_task(coordinator._async_update_data())
        await poll_waits.wait()
        try:
            await coordinator.async_send_command(siren.device_id, {"state": {"alarm": True}})
        except ApiError:
            assert not succeeds
        release.set()
        await poll

    asyncio.run(scenario())

    assert YoLocalEntity(coordinator, siren).available is succeeds


def test_a_late_copy_of_a_reply_does_not_bring_a_device_back() -> None:
    """It can come in after the read it copies, and after the next one failed.

    A poll reads GarageDoor-1 (controller_get_state.json) and the next one fails.
    Only then does MQTT deliver the first reply's copy.
    """
    reply = _capture("GarageDoor-1/controller_get_state.json")["response"]["data"]
    coordinator = make_coordinator()
    door = make_device(device_id="GarageDoor-1", device_type="GarageDoor", model="YS4906-UC")
    coordinator._devices[door.device_id] = door
    answers = True

    async def get_state(_device: Device) -> dict:
        if answers:
            return reply
        raise _unreachable("GarageDoor.getState")

    coordinator._client = SimpleNamespace(get_state=get_state, host="127.0.0.1")
    asyncio.run(refresh_states(coordinator))
    answered_at = datetime.now(UTC)
    assert YoLocalEntity(coordinator, door).available
    answers = False
    asyncio.run(refresh_states(coordinator))
    assert not YoLocalEntity(coordinator, door).available

    copy = {"deviceId": door.device_id, "event": "GarageDoor.getState", "data": reply}
    _deliver(coordinator, copy, answered_at)
    assert not YoLocalEntity(coordinator, door).available
    asyncio.run(refresh_states(coordinator))
    assert not YoLocalEntity(coordinator, door).available
    answers = True
    asyncio.run(refresh_states(coordinator))
    assert YoLocalEntity(coordinator, door).available


def test_only_the_reply_itself_shows_when_a_battery_sensor_reported() -> None:
    """Its MQTT copy often comes just before it, and must not get in its way.

    LeakSensor-1 has been silent for too long, and the copy of an old report is
    no sign of it. Then it reported, but only the next poll shows that. The reply
    (http_after_mqtt_0012.json) brings it back, though its copy came first.
    """
    reply = _capture("LeakSensor-1/http_after_mqtt_0012.json")["response"]["data"]
    now = datetime.now(UTC)
    coordinator = make_coordinator()
    sensor = make_device(device_id="LeakSensor-1", device_type="LeakSensor", model="YS7903-UC")
    coordinator._devices[sensor.device_id] = sensor
    reported_at = now - timedelta(hours=13)

    async def get_state(_device: Device) -> dict:
        answer = {**reply, "online": True, "reportAt": reported_at.isoformat()}
        copy = {"deviceId": sensor.device_id, "event": "LeakSensor.getState", "data": answer}
        before = YoLocalEntity(coordinator, sensor).available
        _deliver(coordinator, copy, datetime.now(UTC))
        assert YoLocalEntity(coordinator, sensor).available is before
        return answer

    coordinator._client = SimpleNamespace(get_state=get_state, host="127.0.0.1")
    asyncio.run(refresh_states(coordinator))
    assert not YoLocalEntity(coordinator, sensor).available
    assert coordinator.last_contact_at(sensor.device_id) == reported_at
    reported_at = now
    asyncio.run(refresh_states(coordinator))
    assert YoLocalEntity(coordinator, sensor).available


@pytest.mark.parametrize("attempt", [1, 3])
def test_a_failed_command_does_not_take_an_outlet_offline_that_reports_meanwhile(
    attempt: int,
) -> None:
    """The command fails, but the outlet was heard since its first attempt."""
    coordinator = make_coordinator()
    outlet = _outlet()
    coordinator._devices[outlet.device_id] = outlet
    coordinator._states[outlet.device_id] = {"online": True, "state": {"state": "open"}}
    attempts = 0

    async def set_state(_device: Device, _params: dict) -> dict:
        nonlocal attempts
        attempts += 1
        if attempts == attempt:
            _deliver(coordinator, _switched(outlet, "open"), datetime.now(UTC))
        raise _unreachable("Outlet.setState")

    coordinator._client = SimpleNamespace(set_state=set_state, host="127.0.0.1")
    with pytest.raises(ApiError):
        asyncio.run(coordinator.async_send_command(outlet.device_id, {"state": "close"}))

    assert attempts == 3
    assert YoLocalEntity(coordinator, outlet).available


def test_a_failed_poll_does_not_take_a_sensor_offline_that_sends_records_meanwhile() -> None:
    """A THSensor's recorded measurements show that it is there, like any report."""
    coordinator = make_coordinator()
    coordinator.hass.bus = SimpleNamespace(async_fire=lambda *_args: None)
    sensor = make_device(device_type="THSensor", model="YS8003-UC")
    coordinator._devices[sensor.device_id] = sensor
    coordinator._states[sensor.device_id] = {"online": True, "state": {"temperature": 20.0}}

    async def get_state(_device: Device) -> dict:
        now = datetime.now(UTC)
        record = {"time": now.isoformat(), "temperature": 21.5, "humidity": 40.0}
        _deliver(
            coordinator,
            {
                "deviceId": sensor.device_id,
                "event": "THSensor.DataRecord",
                "data": {"records": [record]},
            },
            now,
        )
        raise _unreachable("THSensor.getState")

    coordinator._client = SimpleNamespace(get_state=get_state, host="127.0.0.1")
    asyncio.run(refresh_states(coordinator))

    assert coordinator.get_state(sensor.device_id)["state"]["temperature"] == 21.5
    assert YoLocalEntity(coordinator, sensor).available


# --- Settings of a lock that is replaced -------------------------------------


@pytest.mark.parametrize(
    "replaced", ["during the write", "after the write", "during the readback"]
)
def test_a_settings_write_ends_when_its_lock_is_replaced(replaced: str) -> None:
    """The lock leaves the hub and comes back while its new setting is confirmed.

    Nothing more is sent for the old one, and its reply doesn't overwrite what
    the hub says about the replacement.
    """
    coordinator = make_coordinator()
    lock = _lock()
    coordinator._devices[lock.device_id] = lock
    coordinator._states[lock.device_id] = {"online": True, "state": {}}
    hub_devices = [lock]
    calls: list[str] = []

    def settings(auto_lock: int) -> dict:
        return {**LOCK_V2_GET_STATE, "attributes": {"autoLock": auto_lock}}

    async def replace_lock() -> None:
        hub_devices.clear()
        await coordinator._async_refresh_devices()
        hub_devices.append(lock)
        await coordinator._async_refresh_devices()

    async def get_devices() -> list[Device]:
        return list(hub_devices)

    async def call_method(_device: Device, method: str, _params: dict) -> dict:
        calls.append(method)
        if replaced == "during the write":
            await replace_lock()
            raise _unreachable(method)
        if replaced == "after the write":
            await replace_lock()
            calls.clear()
        return {}

    async def get_state(_device: Device) -> dict:
        calls.append("getState")
        if calls.count("getState") == 1 and replaced == "during the readback":
            await replace_lock()
            return settings(30)
        return settings(10)

    coordinator._client = SimpleNamespace(
        get_devices=get_devices, get_state=get_state, call_method=call_method, host="127.0.0.1"
    )
    error, message = HomeAssistantError, "was removed before the change was confirmed"
    if replaced == "during the write":
        error, message = ApiError, "000201"
    with pytest.raises(error, match=message):
        asyncio.run(coordinator.async_set_attributes(lock.device_id, {"autoLock": 30}))

    if replaced == "after the write":
        assert calls == []
    else:
        assert calls.count("setAttributes") == 1
    state = coordinator.get_state(lock.device_id)["state"]
    assert state["attributes"] == {"autoLock": 10}


@pytest.mark.parametrize("hub_ahead", [60, -60])
def test_a_confirmed_setting_is_ordered_against_reports_on_the_hub_clock(
    hub_ahead: int,
) -> None:
    """The hub's clock is a minute off; what it stamped before or after decides."""
    coordinator = make_coordinator()
    coordinator._hub_clock = make_hub_clock(ahead=hub_ahead)
    lock = _lock()
    coordinator._devices[lock.device_id] = lock
    coordinator._states[lock.device_id] = {"online": True, "state": {}}

    async def call_method(_device: Device, _method: str, _params: dict) -> dict:
        return {}

    async def get_state(_device: Device) -> dict:
        return {**LOCK_V2_GET_STATE, "attributes": {"autoLock": 30}}

    coordinator._client = SimpleNamespace(
        get_state=get_state, call_method=call_method, host="127.0.0.1"
    )
    asyncio.run(coordinator.async_set_attributes(lock.device_id, {"autoLock": 30}))
    confirmed_at = datetime.now(UTC) + timedelta(seconds=hub_ahead)

    def report(auto_lock: int, seconds: int) -> int:
        payload = {
            "deviceId": lock.device_id,
            "event": "LockV2.setAttributes",
            "data": {"attributes": {"autoLock": auto_lock}},
        }
        _deliver(coordinator, payload, confirmed_at + timedelta(seconds=seconds))
        return coordinator.get_state(lock.device_id)["state"]["attributes"]["autoLock"]

    assert report(10, seconds=-5) == 30
    assert report(60, seconds=5) == 60


@pytest.mark.parametrize("update", ["before the write", "during the readback"])
@pytest.mark.parametrize("answered", ["first", "last"])
def test_a_confirmed_setting_does_not_replace_what_a_later_read_showed(
    update: str, answered: str
) -> None:
    """Someone changes the setting after the readback, and a poll sent later shows it.

    The poll's reply can come before the readback's or after it. An MQTT update
    from before all that makes no difference, even one that arrives in between.
    """
    coordinator, hub = _with_hub(_lock(), {})
    change = {
        "deviceId": "LockV2-1",
        "event": "LockV2.setAttributes",
        "data": {"attributes": {"soundLevel": 3}},
    }
    changed_at = datetime.now(UTC) - timedelta(seconds=5)

    async def scenario() -> None:
        polling, confirmed = asyncio.Event(), asyncio.Event()
        polls: list[asyncio.Task] = []

        async def answer(method: str, _params: dict) -> dict:
            if method == "LockV2.setAttributes":
                return {}
            if polls:
                polling.set()
                if answered == "last":
                    await confirmed.wait()
                return {**LOCK_V2_GET_STATE, "attributes": {"soundLevel": 1}}
            if update == "during the readback":
                _deliver(coordinator, change, changed_at)
            polls.append(asyncio.create_task(coordinator._async_update_data()))
            await polling.wait()
            if answered == "first":
                await polls[0]
            return {**LOCK_V2_GET_STATE, "attributes": {"soundLevel": 2}}

        hub.answer = answer
        await coordinator.async_set_attributes("LockV2-1", {"soundLevel": 2})
        confirmed.set()
        await polls[0]

    if update == "before the write":
        _deliver(coordinator, change, changed_at)
    asyncio.run(scenario())

    state = coordinator.get_state("LockV2-1")["state"]
    assert state["attributes"]["soundLevel"] == 1


@pytest.mark.parametrize(
    "sent", ["during the readback", "during the readback, undated", "before the readback"]
)
def test_a_confirmed_setting_does_not_replace_a_newer_one(sent: str) -> None:
    """Someone else changes a setting while the lock's reply with it is on its way.

    Sent during the readback, the MQTT update with that change holds; the other
    setting is shown as confirmed. Sent before it, it is merely late: the lock
    had the confirmed value after that. Without a time it can't be shown to be.
    """
    coordinator, hub = _with_hub(_lock(), {"attributes": {"soundLevel": 3, "autoLock": 0}})

    async def answer(method: str, params: dict) -> dict:
        if method == "Home.getDeviceList":
            return {"devices": []}
        if method == "LockV2.setAttributes":
            return {}
        sent_at = datetime.now(UTC) - timedelta(seconds=1)
        if sent == "during the readback":
            sent_at = moments_later()
        elif sent == "during the readback, undated":
            sent_at = None
        change = {
            "deviceId": "LockV2-1",
            "event": "LockV2.setAttributes",
            "data": {"attributes": {"soundLevel": 1}},
        }
        _deliver(coordinator, change, sent_at)
        state = coordinator.get_state("LockV2-1")["state"]
        assert state["attributes"] == {"soundLevel": 1, "autoLock": 0}
        return {**LOCK_V2_GET_STATE, "attributes": {"soundLevel": 2, "autoLock": 30}}

    async def scenario() -> None:
        await coordinator._client.get_devices()
        await coordinator.async_set_attributes("LockV2-1", {"soundLevel": 2, "autoLock": 30})

    hub.answer = answer
    earlier = {"deviceId": "LockV2-1", "event": "LockV2.setAttributes"}
    _deliver(
        coordinator,
        {**earlier, "data": {"attributes": {"soundLevel": 3}}},
        datetime.now(UTC) - timedelta(seconds=5),
    )
    asyncio.run(scenario())

    sound_level = 2 if sent == "before the readback" else 1
    state = coordinator.get_state("LockV2-1")["state"]
    assert state["attributes"] == {"soundLevel": sound_level, "autoLock": 30}


# --- MQTT updates that arrive out of order -----------------------------------


def _meter(alias: str, model: str) -> tuple:
    coordinator = make_coordinator()
    meter = make_device(device_id=alias, device_type="WaterMeterController", model=model)
    coordinator._devices[meter.device_id] = meter
    return coordinator, meter


@pytest.mark.parametrize("late", [2, 30])
def test_a_late_mqtt_update_does_not_undo_a_later_one(late: int) -> None:
    """Replays WaterMeterController-1's two setting changes in reverse order.

    mqtt_set_meter_attributes_2.json turned "close on leak" on 0.7 s after _1.
    The older update comes in over a slower connection. It doesn't change that
    back, but still brings a setting that the newer one didn't report. That in
    turn holds against an update that is older still. What is not a setting
    applies as it arrives.
    """
    first = _capture("WaterMeterController-1/mqtt_set_meter_attributes_1.json")["mqtt_payload"]
    second = _capture("WaterMeterController-1/mqtt_set_meter_attributes_2.json")["mqtt_payload"]
    now = datetime.now(UTC)
    coordinator, meter = _meter("WaterMeterController-1", "YS5009-UC")
    first["data"].update(attributes={**first["data"]["attributes"], "leakPlan": 1}, battery=3)
    attributes = {**first["data"]["attributes"], "leakPlan": 2}
    oldest = {**first, "data": {"attributes": attributes, "battery": 4}}

    older = now - timedelta(milliseconds=second["time"] - first["time"])
    _deliver(coordinator, second, now)
    _deliver(coordinator, first, older, MqttConnection())
    _deliver(coordinator, oldest, now - timedelta(seconds=late), MqttConnection())

    state = coordinator.get_state(meter.device_id)["state"]
    assert state["attributes"] == {**second["data"]["attributes"], "leakPlan": 1}
    assert state["attributes"]["autoCloseValve"]["leakDetection"] is True
    assert state["battery"] == 4


def test_updates_arriving_in_any_order_leave_the_last_one_sent() -> None:
    """The one sent last arrives first, the other two over a slower connection."""
    payload = _capture("WaterMeterController-1/mqtt_set_meter_attributes_2.json")["mqtt_payload"]
    coordinator, meter = _meter("WaterMeterController-1", "YS5009-UC")
    now = datetime.now(UTC)
    slower: MqttConnection = MqttConnection()

    for seconds, leak_detection, connection in (
        (3, True, None),
        (1, True, slower),
        (2, False, slower),
    ):
        attributes = payload["data"]["attributes"]
        close_on = {**attributes["autoCloseValve"], "leakDetection": leak_detection}
        data = {**payload["data"], "attributes": {**attributes, "autoCloseValve": close_on}}
        sent_at = now + timedelta(seconds=seconds - 3)
        _deliver(coordinator, {**payload, "data": data}, sent_at, connection)

    state = coordinator.get_state(meter.device_id)["state"]
    assert state["attributes"]["autoCloseValve"]["leakDetection"] is True


@pytest.mark.parametrize("set_back", [1, 5, 3600])
@pytest.mark.parametrize("arrives_on", [[0], [0, 1], [1, 0]])
def test_a_setting_still_applies_after_the_hub_clock_was_set_back_unnoticed(
    set_back: int, arrives_on: list[int]
) -> None:
    """Replays WaterMeterController-1's two setting changes in the order they were sent.

    The hub's clock is set back in between, and no reply has shown that yet. But
    the second one comes after the first on the same connection, so it is the
    later one. A connection to the hub's other address brings both as well.
    """
    first = _capture("WaterMeterController-1/mqtt_set_meter_attributes_1.json")["mqtt_payload"]
    second = _capture("WaterMeterController-1/mqtt_set_meter_attributes_2.json")["mqtt_payload"]
    coordinator, meter = _meter("WaterMeterController-1", "YS5009-UC")
    now = datetime.now(UTC)
    earlier = now - timedelta(milliseconds=second["time"] - first["time"])

    connections: list[MqttConnection] = [MqttConnection(), MqttConnection()]

    for connection in connections:
        _deliver(coordinator, first, earlier + timedelta(seconds=set_back), connection)
    for index in arrives_on:
        _deliver(coordinator, second, now, connections[index])

    state = coordinator.get_state(meter.device_id)["state"]
    assert state["attributes"] == second["data"]["attributes"]
    assert state["attributes"]["autoCloseValve"]["leakDetection"] is True


def test_a_late_mqtt_update_does_not_hold_back_a_newer_reply() -> None:
    """An update can say when the device reported; that still counts if it is late.

    The reply to a poll holds a newer report than both updates that arrive while
    the poll waits, the second of them late.
    """
    now = datetime.now(UTC)
    coordinator, meter = _meter("WaterMeterController-1", "YS5009-UC")

    def report(data: dict, seconds: int, connection: MqttConnection | None = None) -> None:
        payload = {"deviceId": meter.device_id, "event": "WaterMeterController.StatusChange"}
        sent_at = now + timedelta(seconds=seconds)
        _deliver(coordinator, {**payload, "data": data}, sent_at, connection)

    async def get_state(_device: Device) -> dict:
        report({"attributes": {"leakPlan": 2}}, seconds=-2)
        reported_at = (now - timedelta(seconds=3)).isoformat()
        late = {"attributes": {"leakPlan": 1}, "valve": "open", "reportAt": reported_at}
        report(late, seconds=-3, connection=MqttConnection())
        return {"online": True, "reportAt": now.isoformat(), "state": {"valve": "close"}}

    coordinator._client = SimpleNamespace(get_state=get_state, host="127.0.0.1")
    asyncio.run(refresh_states(coordinator))

    state = coordinator.get_state(meter.device_id)["state"]
    assert state == {"attributes": {"leakPlan": 2}, "valve": "close"}


def test_a_late_dry_report_does_not_hold_back_a_reply_with_the_leak() -> None:
    """Replays LeakSensor-1's leak (mqtt_0012.json) and a report from before it.

    The older report arrives last, while a poll waits, and shows the sensor dry.
    The poll's reply (http_after_mqtt_0012.json) says when the leak was reported.
    """
    alert = _capture("LeakSensor-1/mqtt_0012.json")["mqtt_payload"]
    dry = _capture("LeakSensor-1/mqtt_0013.json")["mqtt_payload"]
    reply = _capture("LeakSensor-1/http_after_mqtt_0012.json")["response"]["data"]
    now = datetime.now(UTC)
    coordinator = make_coordinator()
    sensor = make_device(
        device_id=alert["deviceId"], device_type="LeakSensor", model="YS7903-UC"
    )
    coordinator._devices[sensor.device_id] = sensor

    def shown() -> str:
        state = coordinator.get_state(sensor.device_id)
        return coordinator._state_command_value(state, "state")

    async def get_state(_device: Device) -> dict:
        _deliver(coordinator, dry, now - timedelta(seconds=2), MqttConnection())
        assert shown() == "normal"
        return {**reply, "reportAt": now.isoformat()}

    _deliver(coordinator, alert, now)
    coordinator._client = SimpleNamespace(get_state=get_state, host="127.0.0.1")
    asyncio.run(refresh_states(coordinator))

    assert shown() == "alert"


@pytest.mark.parametrize("late", ["MQTT report", "reply", "MQTT report without the unit"])
def test_a_late_flow_rate_is_not_shown_in_the_unit_set_since(late: str) -> None:
    """The unit in WaterMeterController-2's report (mqtt_0006.json) is changed.

    A report, or the reply to a poll, from before the change still has the rate
    in the old unit. Its unit is out of date, and so is its rate.
    """
    report = _capture("WaterMeterController-2/mqtt_0006.json")["mqtt_payload"]
    reply = _capture("WaterMeterController-2/http_after_mqtt_0006.json")["response"]["data"]
    coordinator, meter = _meter("WaterMeterController-2", "YS5018-UC")
    now = datetime.now(UTC)
    attributes = report["data"]["attributes"]
    changed = {**attributes, "meterUnit": attributes["meterUnit"] + 1}

    def deliver(
        event: str, data: dict, seconds: int, connection: MqttConnection | None = None
    ) -> None:
        payload = {"deviceId": meter.device_id, "event": f"WaterMeterController.{event}"}
        sent_at = now + timedelta(seconds=seconds)
        _deliver(coordinator, {**payload, "data": data}, sent_at, connection)

    def poll(answer: dict, meanwhile: Callable[[], None]) -> None:
        async def get_state(_device: Device) -> dict:
            meanwhile()
            return answer

        coordinator._client = SimpleNamespace(get_state=get_state, host="127.0.0.1")
        asyncio.run(refresh_states(coordinator))

    def shown() -> tuple[int, int | None]:
        state = coordinator.get_state(meter.device_id)["state"]
        return state["attributes"]["meterUnit"], state.get("flowRate")

    deliver("Report", report["data"], -3)
    assert shown() == (attributes["meterUnit"], 29)
    if late == "reply":
        poll(reply, lambda: deliver("setAttributes", {"attributes": changed}, 0))
    else:
        deliver("setAttributes", {"attributes": changed}, 0)
        no_unit = {"meterStepFactor": attributes["meterStepFactor"]}
        attributes = attributes if late == "MQTT report" else no_unit
        deliver("Report", {**report["data"], "attributes": attributes}, -1, MqttConnection())
    assert shown() == (changed["meterUnit"], None)

    # A reply in the new unit has a rate to show, whatever comes in late during the
    # read. So has a report in it, even one that a newer setting has overtaken.
    old_rate = {**report["data"], "attributes": attributes}
    poll({**reply, "attributes": changed}, lambda: deliver("Report", old_rate, -2, MqttConnection()))
    assert shown() == (changed["meterUnit"], 29)
    deliver("setAttributes", {"attributes": changed}, 2)
    faster = {**report["data"]["state"], "flowRate": 31}
    deliver("Report", {**report["data"], "attributes": changed, "state": faster}, 1, MqttConnection())
    assert shown() == (changed["meterUnit"], 31)


@pytest.mark.parametrize(
    ("ahead", "noticed"),
    [(5, True), (3600, True), (0.5, False), (5, False), (30, False)],
)
def test_updates_still_apply_after_the_hub_clock_was_set_back(
    ahead: int, noticed: bool
) -> None:
    """A leak alert must not wait until the hub's clock passes its old time.

    LeakSensor-1 reports dry (mqtt_0013.json) while the hub's clock is ahead.
    The clock is corrected, and then the sensor reports a leak (mqtt_0012.json),
    after a reply that showed the correction or before one could.
    """
    alert = _capture("LeakSensor-1/mqtt_0012.json")["mqtt_payload"]
    dry = _capture("LeakSensor-1/mqtt_0013.json")["mqtt_payload"]
    now = datetime.now(UTC)
    coordinator = make_coordinator()
    coordinator._hub_clock = make_hub_clock(ahead=ahead)
    sensor = make_device(
        device_id=alert["deviceId"], device_type="LeakSensor", model="YS7903-UC"
    )
    coordinator._devices[sensor.device_id] = sensor

    _deliver(coordinator, dry, now + timedelta(seconds=ahead))
    if noticed:
        asked_at = monotonic()
        coordinator._hub_clock.note_reply(datetime.now(UTC), asked_at, monotonic())
    _deliver(coordinator, alert, now)

    state = coordinator.get_state(sensor.device_id)
    assert coordinator._state_command_value(state, "state") == "alert"


@pytest.mark.parametrize(("ahead", "noticed"), [(3600, True), (3600, False), (5, False)])
def test_a_lock_is_still_heard_after_the_hub_clock_was_set_back(
    ahead: int, noticed: bool
) -> None:
    """The lock is unlocked right after that, whether or not a reply showed it by then.

    An event from before the lock was unlocked, late on another connection,
    still doesn't count.
    """
    coordinator = make_coordinator()
    coordinator._hub_clock = make_hub_clock(ahead=ahead)
    lock = _lock()
    coordinator._devices[lock.device_id] = lock
    now = datetime.now(UTC)

    def event(
        state: str, seconds: float, connection: MqttConnection | None = None
    ) -> None:
        payload = {"deviceId": lock.device_id, "event": "LockV2.StatusChange"}
        data = {"state": {"lock": state}}
        sent_at = now + timedelta(seconds=seconds)
        _deliver(coordinator, {**payload, "data": data}, sent_at, connection)

    event("locked", ahead)
    if noticed:
        asked_at = monotonic()
        coordinator._hub_clock.note_reply(datetime.now(UTC), asked_at, monotonic())
    event("unlocked", 0)
    event("locked", -1, MqttConnection())

    assert coordinator.get_state(lock.device_id)["state"]["lock"] == "unlocked"


def test_a_poll_still_applies_after_the_hub_clock_was_set_back() -> None:
    """The reply's report is from after the setting change, whatever the clocks say."""
    changed = _capture("WaterMeterController-1/mqtt_set_meter_attributes_1.json")["mqtt_payload"]
    later = _capture("WaterMeterController-1/mqtt_set_meter_attributes_2.json")["mqtt_payload"]
    coordinator, meter = _meter("WaterMeterController-1", "YS5009-UC")
    coordinator._hub_clock = make_hub_clock(ahead=3600)
    now = datetime.now(UTC)

    _deliver(coordinator, changed, now + timedelta(hours=1))
    asked_at = monotonic()
    coordinator._hub_clock.note_reply(datetime.now(UTC), asked_at, monotonic())

    async def get_state(_device: Device) -> dict:
        attributes = later["data"]["attributes"]
        return {"online": True, "reportAt": now.isoformat(), "state": {"attributes": attributes}}

    coordinator._client = SimpleNamespace(get_state=get_state, host="127.0.0.1")
    asyncio.run(refresh_states(coordinator))

    attributes = coordinator.get_state(meter.device_id)["state"]["attributes"]
    assert attributes["autoCloseValve"]["leakDetection"] is True


@pytest.mark.parametrize(
    ("set_back", "minutes", "ended_by"),
    [
        ("before the first poll", 50, "MQTT"),
        ("before the leak", 50, "MQTT"),
        ("after the leak", 50, "MQTT"),
        ("after the leak", -10, "MQTT"),
        ("after the leak", -10, "a poll"),
    ],
)
def test_an_old_report_does_not_end_a_leak_when_the_hub_clock_is_set(
    set_back: str, minutes: int, ended_by: str
) -> None:
    """The hub answers every poll with the last report it saved, from before the leak.

    Simulated with LeakSensor-1's payloads: a dry report (http_after_mqtt_0013.json),
    then the leak (mqtt_0012.json), and the dry report again. Setting the clock back
    an hour, which a reply shows, doesn't make that report any newer. Its time can
    be ``minutes`` ahead of the corrected clock. A new report does end the leak.
    """
    alert = _capture("LeakSensor-1/mqtt_0012.json")["mqtt_payload"]
    dry = _capture("LeakSensor-1/http_after_mqtt_0013.json")
    now = datetime.now(UTC)
    coordinator = make_coordinator()
    coordinator._hub_clock = make_hub_clock(ahead=3600)
    sensor = make_device(
        device_id=alert["deviceId"], device_type="LeakSensor", model="YS7903-UC"
    )
    coordinator._devices[sensor.device_id] = sensor
    reported_at = (now + timedelta(minutes=minutes)).isoformat()

    async def get_state(_device: Device) -> dict:
        return {**dry["response"]["data"], "reportAt": reported_at}

    def shown() -> str:
        state = coordinator.get_state(sensor.device_id)
        return coordinator._state_command_value(state, "state")

    def poll() -> None:
        asyncio.run(refresh_states(coordinator))

    def set_clock_back() -> None:
        asked_at = monotonic()
        coordinator._hub_clock.note_reply(datetime.now(UTC), asked_at, monotonic())
        assert coordinator._hub_clock.changes == 1

    coordinator._client = SimpleNamespace(get_state=get_state, host="127.0.0.1")
    if set_back != "before the first poll":
        poll()
        assert shown() == "normal"
    if set_back == "after the leak":
        _deliver(coordinator, alert, now + timedelta(hours=1))
        poll()
        assert shown() == "alert"
        set_clock_back()
    else:
        set_clock_back()
        _deliver(coordinator, alert, now)

    poll()
    assert shown() == "alert"
    if ended_by == "MQTT":
        _deliver(coordinator, dry["mqtt_payload"], now + timedelta(seconds=1))
    else:
        reported_at = now.isoformat()
        poll()
    assert shown() == "normal"


@pytest.mark.parametrize("set_back", [5, 60, 3600])
@pytest.mark.parametrize("leak", ["before that", "after that", "after that, without a time"])
def test_a_report_first_polled_after_the_hub_clock_was_set_does_not_end_a_leak(
    leak: str, set_back: int
) -> None:
    """As above, but only MQTT has shown the dry report before (mqtt_0013.json).

    That tells that it is from before the clock was set, and from before the leak.
    """
    alert = _capture("LeakSensor-1/mqtt_0012.json")["mqtt_payload"]
    dry = _capture("LeakSensor-1/http_after_mqtt_0013.json")
    now = datetime.now(UTC)
    coordinator = make_coordinator()
    coordinator._hub_clock = make_hub_clock(ahead=set_back)
    sensor = make_device(
        device_id=alert["deviceId"], device_type="LeakSensor", model="YS7903-UC"
    )
    coordinator._devices[sensor.device_id] = sensor
    reported_at = now + timedelta(seconds=set_back - 20)

    async def get_state(_device: Device) -> dict:
        return {**dry["response"]["data"], "reportAt": reported_at.isoformat()}

    coordinator._client = SimpleNamespace(get_state=get_state, host="127.0.0.1")
    _deliver(coordinator, dry["mqtt_payload"], reported_at + timedelta(milliseconds=15))
    if leak == "before that":
        _deliver(coordinator, alert, reported_at + timedelta(seconds=10))
    asked_at = monotonic()
    coordinator._hub_clock.note_reply(datetime.now(UTC), asked_at, monotonic())
    assert coordinator._hub_clock.changes == 1
    if leak == "after that":
        _deliver(coordinator, alert, datetime.now(UTC))
    elif leak != "before that":
        _deliver(coordinator, {key: value for key, value in alert.items() if key != "time"})

    asyncio.run(refresh_states(coordinator))

    state = coordinator.get_state(sensor.device_id)
    assert coordinator._state_command_value(state, "state") == "alert"


@pytest.mark.parametrize("polled", ["once MQTT has shown it", "before that too"])
def test_a_report_from_before_the_hub_clock_was_set_does_not_end_a_leak(
    monkeypatch, polled: str
) -> None:
    """MQTT brings the dry report and the leak after it late (mqtt_0013/0012.json).

    The first poll can take the dry report for one from after the clock was set. The
    leak, 2 s later, has a time that the clock has yet to reach.
    """
    dry = _capture("LeakSensor-1/http_after_mqtt_0013.json")
    alert = _capture("LeakSensor-1/mqtt_0012.json")["mqtt_payload"]
    hub = _Timeline(monkeypatch, ahead=10)
    hub.at(0).reply()
    connection = hub.clock.new_connection()
    sensor = make_device(
        device_id=alert["deviceId"], device_type="LeakSensor", model="YS7903-UC"
    )
    hub.coordinator._devices = {sensor.device_id: sensor}
    reported_at = hub.at(1).sends("locked")[1]
    leaked_at = hub.at(3).sends("locked")[1]
    hub.at(4).ahead = 0
    hub.at(5).reply()

    async def get_state(_device: Device) -> dict:
        return {**dry["response"]["data"], "reportAt": reported_at.isoformat()}

    def shown() -> str:
        state = hub.coordinator.get_state(sensor.device_id)
        return hub.coordinator._state_command_value(state, "state")

    hub.coordinator._client = SimpleNamespace(get_state=get_state, host="127.0.0.1")
    if polled == "before that too":
        hub.at(11.5)
        asyncio.run(refresh_states(hub.coordinator))
        assert shown() == "normal"
    hub.at(12).brings(connection, (dry["mqtt_payload"], reported_at), (alert, leaked_at))
    assert shown() == "alert"

    hub.at(14)
    asyncio.run(refresh_states(hub.coordinator))

    assert shown() == "alert"


@pytest.mark.parametrize("since", ["nothing", "MQTT reconnected", "Home Assistant restarted"])
def test_a_message_sent_again_does_not_look_like_the_hub_clock_was_set_back(
    since: str,
) -> None:
    """Simulated with WaterMeterController-1's two setting changes.

    The hub sends the first one again after the second. That is ignored, and hub
    times still show that a message on the slower connection is late.
    """
    first = _capture("WaterMeterController-1/mqtt_set_meter_attributes_1.json")["mqtt_payload"]
    second = _capture("WaterMeterController-1/mqtt_set_meter_attributes_2.json")["mqtt_payload"]
    coordinator, meter = _meter("WaterMeterController-1", "YS5009-UC")
    now = datetime.now(UTC)
    messages: MqttConnection = MqttConnection()

    _deliver(coordinator, first, now - timedelta(seconds=5), messages)
    if since == "Home Assistant restarted":  # Only which messages it handled is saved.
        coordinator._hub_clock, messages = make_hub_clock(), MqttConnection()
    _deliver(coordinator, second, now, messages)
    if since == "MQTT reconnected":
        messages = coordinator._hub_clock.new_connection()
    _deliver(coordinator, first, now - timedelta(seconds=5), messages)
    # Nor does one that is too old to count, whether it has arrived before or not.
    _deliver(coordinator, first, now - timedelta(minutes=31), messages)
    _deliver(coordinator, first, now - timedelta(seconds=1), MqttConnection())

    assert coordinator._hub_clock.changes == 0
    state = coordinator.get_state(meter.device_id)["state"]
    assert state["attributes"] == second["data"]["attributes"]


class _Timeline:
    """A lock and a meter whose hub clock is set while messages are under way.

    Simulated with captured payloads. ``at`` moves the time on to that many seconds
    from the start; the hub's clock is ``ahead`` seconds ahead of Home Assistant's.
    """

    def __init__(self, monkeypatch, ahead: float) -> None:
        self.ahead = ahead
        self._now, self._start, self._began = 0.0, monotonic(), datetime.now(UTC)
        for module in ("api.client", "coordinator"):
            monkeypatch.setattr(
                f"custom_components.yolocal.{module}.monotonic", lambda: self._start + self._now
            )
        monkeypatch.setattr(
            "custom_components.yolocal.coordinator.dt_util.utcnow",
            lambda: self._began + timedelta(seconds=self._now),
        )
        self.coordinator, self._meter = _meter("WaterMeterController-1", "YS5009-UC")
        self.coordinator._hub_clock = self.clock = HubClock()
        self._lock = make_device(device_id="LockV2-2", device_type="LockV2", model="YS7618-UC")
        self.coordinator._devices[self._lock.device_id] = self._lock
        self._outlet = make_device(device_id="Outlet-1", device_type="Outlet", model="YS6614-UC")
        self.coordinator._devices[self._outlet.device_id] = self._outlet

    def at(self, seconds: float) -> _Timeline:
        self._now = seconds
        return self

    def reply(self, *, took: float = 0) -> None:
        """Let a reply show the hub's time, stamped when its request went out."""
        now = self._start + self._now
        stamped = self._began + timedelta(seconds=self._now - took + self.ahead)
        self.clock.note_reply(stamped, now - took, now)

    def answers(self, *, clock_known: bool = True) -> None:
        """Stamp the reply to a request now, and pass that on as YoLinkClient does."""
        self.reply()
        stamped = self._began + timedelta(seconds=self._now + self.ahead)
        _reply_listener.get()(stamped if clock_known else None)

    def sends(self, message: str) -> tuple[dict, datetime]:
        """Return a message with the time that the hub stamps it with now."""
        payload = {
            "locked": lambda: lock_v2_capture("LockV2-2", "mqtt_0071.json"),
            "unlocked": lambda: lock_v2_capture("LockV2-2", "mqtt_0075.json"),
            "off": lambda: _capture("Outlet-1/mqtt_0030.json")["mqtt_payload"],
            "on": lambda: _capture("Outlet-1/mqtt_0031.json")["mqtt_payload"],
        }.get(message, lambda: _capture(f"WaterMeterController-1/{message}.json")["mqtt_payload"])
        return payload(), self._began + timedelta(seconds=self._now + self.ahead)

    def brings(
        self, connection: MqttConnection, *messages: tuple[dict, datetime | None]
    ) -> None:
        for payload, sent_at in messages:
            _deliver(self.coordinator, payload, sent_at, connection)

    @property
    def lock(self) -> str:
        return self.coordinator.get_state(self._lock.device_id)["state"]["lock"]

    @property
    def outlet(self) -> str:
        return self.coordinator.get_state(self._outlet.device_id)["state"]["state"]

    @property
    def attributes(self) -> dict:
        return self.coordinator.get_state(self._meter.device_id)["state"]["attributes"]


@pytest.mark.parametrize("set_back", [2.5, 5, 60, 3600])
@pytest.mark.parametrize("noticed", ["before the reconnect", "after it", "by MQTT"])
@pytest.mark.parametrize("late", ["meter", "lock"])
def test_a_message_delayed_since_the_hub_clock_was_set_does_not_undo_a_later_one(
    monkeypatch, late: str, noticed: str, set_back: float
) -> None:
    """The slower connection to the hub brings four messages after the last was seen.

    The first is from before the hub's clock was set back, so its time can be later
    than all the others. That is still one change of the clock, and the lock was
    unlocked before it was locked. The faster connection, which had to reconnect,
    brought only the last message.
    """
    hub = _Timeline(monkeypatch, ahead=set_back)
    hub.at(0).reply()
    slower = hub.clock.new_connection()
    first, second = "mqtt_set_meter_attributes_1", "mqtt_set_meter_attributes_2"
    messages = [hub.at(1).sends(first if late == "meter" else "unlocked")]
    hub.at(2).ahead = 0
    if noticed == "before the reconnect":
        hub.at(2.5).reply()
    messages.append(hub.at(3).sends(second))
    messages.append(hub.at(4).sends("unlocked"))
    faster = hub.at(4.5).clock.new_connection()
    messages.append(hub.at(5).sends("locked"))
    hub.brings(faster, messages[-1])
    if noticed == "after it":
        hub.at(5.5).reply()

    hub.at(6).brings(slower, *messages)

    assert hub.lock == "locked"
    assert hub.attributes == _capture(f"WaterMeterController-1/{second}.json")[
        "mqtt_payload"
    ]["data"]["attributes"]
    assert hub.clock.changes == 1
    hub.at(7).reply()
    assert hub.clock.changes == 1


@pytest.mark.parametrize("set_back", [2.5, 5, 60, 3600])
@pytest.mark.parametrize("noticed", ["before the reconnect", "after it", "by MQTT"])
def test_an_outlet_report_delayed_since_the_hub_clock_was_set_does_not_undo_a_later_one(
    monkeypatch, noticed: str, set_back: float
) -> None:
    """As above, for an outlet that was off until it was switched on by hand."""
    hub = _Timeline(monkeypatch, ahead=set_back)
    hub.at(0).reply()
    slower = hub.clock.new_connection()
    messages = [hub.at(1).sends("on")]
    hub.at(2).ahead = 0
    if noticed == "before the reconnect":
        hub.at(2.5).reply()
    messages.append(hub.at(4).sends("off"))
    faster = hub.at(4.5).clock.new_connection()
    messages.append(hub.at(5).sends("on"))
    hub.brings(faster, messages[-1])
    if noticed == "after it":
        hub.at(5.5).reply()

    hub.at(6).brings(slower, *messages)
    assert hub.outlet == "open"
    assert hub.clock.changes == 1

    hub.at(7).brings(slower, hub.sends("off"))
    assert hub.outlet == "closed"


@pytest.mark.parametrize("set_back", [5, 60])
@pytest.mark.parametrize("event", ["StatusChange", "setState"])
@pytest.mark.parametrize("read_at", [1.5, 4])
@pytest.mark.parametrize("clock_known", [True, False])
def test_an_outlet_report_from_before_the_hub_clock_was_set_does_not_undo_a_read(
    monkeypatch, clock_known: bool, read_at: float, event: str, set_back: int
) -> None:
    """The outlet itself answered the read, before or after that change, but later."""
    hub = _Timeline(monkeypatch, ahead=set_back)
    hub.at(0).reply()
    slower = hub.clock.new_connection()
    payload, sent_at = hub.at(1).sends("off")
    late = {**payload, "event": f"Outlet.{event}"}, sent_at

    async def get_state(_device: Device) -> dict:
        hub.answers(clock_known=clock_known)
        return {"online": True, "state": {"state": "open"}}

    def read() -> None:
        hub.coordinator._client = SimpleNamespace(get_state=get_state, host="127.0.0.1")
        hub.coordinator._devices = {"Outlet-1": hub._outlet}
        asyncio.run(refresh_states(hub.coordinator))

    if read_at < 2:
        hub.at(read_at)
        read()
    hub.at(2).ahead = 0
    hub.at(3).reply()
    if read_at > 3:
        hub.at(read_at)
        read()
    hub.at(5).brings(slower, late)
    assert hub.outlet == "open"

    hub.at(6.5).brings(slower, hub.sends("off"))
    assert hub.outlet == "closed"


def test_an_outlet_report_made_during_a_read_that_shows_the_hub_clock_was_set_counts(
    monkeypatch,
) -> None:
    """The outlet is switched off by hand after it answered, before that reply is in."""
    hub = _Timeline(monkeypatch, ahead=1)
    hub.at(0).reply()
    connection = hub.clock.new_connection()

    async def get_state(_device: Device) -> dict:
        hub.at(2.1).brings(connection, hub.sends("off"))
        assert hub.clock.changes == 0
        hub.at(2.2).answers()
        assert hub.clock.changes == 1
        return {"online": True, "state": {"state": "open"}}

    hub.coordinator._devices = {"Outlet-1": hub._outlet}
    hub.at(2).ahead = 0
    hub.coordinator._client = SimpleNamespace(get_state=get_state, host="127.0.0.1")
    asyncio.run(refresh_states(hub.coordinator))

    assert hub.outlet == "closed"


@pytest.mark.parametrize("set_back", [5, 60])
def test_an_outlet_answer_is_ordered_against_messages_since_the_hub_clock_was_set(
    monkeypatch, set_back: int
) -> None:
    """The reply to a command shows it on, and the slower connection has yet to show that change.

    What the outlet reported before it is older. It is newer if it can be from after
    the answer, like the report that it was switched off by hand.
    """
    hub = _Timeline(monkeypatch, ahead=set_back)
    hub.at(0).reply()
    slower = hub.clock.new_connection()

    async def set_state(_device: Device, params: dict) -> dict:
        hub.answers()
        return params

    late = hub.at(1).sends("off")
    hub.at(2).ahead = 0
    hub.at(3).reply()
    hub.at(4).coordinator._client = SimpleNamespace(set_state=set_state, host="127.0.0.1")
    on = {"state": "open"}
    asyncio.run(hub.coordinator.async_send_command("Outlet-1", on, read_delay=3))
    for read in hub.coordinator.hass._scheduled_coroutines:
        read.close()
    assert hub.outlet == "open"

    hub.at(5).brings(slower, late)
    assert hub.outlet == "open"
    hub.at(6.5).brings(slower, hub.sends("off"))
    assert hub.outlet == "closed"


@pytest.mark.parametrize("set_back", [2, 60])
def test_a_message_from_before_the_hub_clock_was_set_does_not_undo_a_later_one(
    monkeypatch, set_back: int
) -> None:
    """Both were sent before that, but the earlier one arrives after a reply showed it."""
    hub = _Timeline(monkeypatch, ahead=set_back)
    hub.at(0).reply()
    slower, faster = hub.clock.new_connection(), hub.clock.new_connection()
    unlocked, locked = hub.at(1).sends("unlocked"), hub.at(2).sends("locked")
    hub.brings(faster, locked)
    hub.at(3).ahead = 0
    hub.at(4).reply()

    hub.at(5).brings(slower, unlocked, locked)

    assert hub.lock == "locked"


@pytest.mark.parametrize("set_back", [5, 60])
def test_a_confirmed_setting_is_ordered_against_messages_since_the_hub_clock_was_set(
    monkeypatch, set_back: int
) -> None:
    """Both are sent before the slower connection has shown that change.

    One from before it is older than the readback that confirmed the setting. One
    sent after the readback is newer, even if its time alone could be from before.
    """
    hub = _Timeline(monkeypatch, ahead=set_back)
    hub.at(0).reply()
    slower = hub.clock.new_connection()
    changed = lock_v2_capture("LockV2-2", "set_attributes/07_mqtt_setAttributes.json")
    levels = {"soundLevel": 1}, {"soundLevel": 2}, {"soundLevel": 3}
    before, confirmed, after = levels

    def sends(level: dict) -> tuple[dict, datetime]:
        return {**changed, "data": {"attributes": level}}, hub.sends("locked")[1]

    async def call_method(_device: Device, _method: str, _params: dict) -> dict:
        return {}

    async def get_state(_device: Device) -> dict:
        return {**LOCK_V2_GET_STATE, "attributes": confirmed}

    hub.at(1)
    late = sends(before)
    hub.at(2).ahead = 0
    hub.at(3).reply()
    hub.at(4).coordinator._client = SimpleNamespace(
        get_state=get_state, call_method=call_method, host="127.0.0.1"
    )
    asyncio.run(hub.coordinator.async_set_attributes("LockV2-2", confirmed))

    def shown() -> dict:
        return hub.coordinator.get_state("LockV2-2")["state"]["attributes"]

    hub.at(5).brings(slower, late)
    assert shown() == confirmed
    hub.at(6.5).brings(slower, sends(after))
    assert shown() == after


def test_a_setting_changed_during_the_readback_that_shows_the_hub_clock_was_set_is_kept(
    monkeypatch,
) -> None:
    """MQTT brings it before anything has shown that change, right after the reply was made."""
    hub = _Timeline(monkeypatch, ahead=1)
    hub.at(0).reply()
    connection = hub.clock.new_connection()
    changed = lock_v2_capture("LockV2-2", "set_attributes/07_mqtt_setAttributes.json")

    async def call_method(_device: Device, _method: str, _params: dict) -> dict:
        hub.at(2).ahead = 0
        return {}

    async def get_state(_device: Device) -> dict:
        message = {**changed, "data": {"attributes": {"soundLevel": 3}}}
        hub.at(2.1).brings(connection, (message, hub.sends("locked")[1]))
        assert hub.clock.changes == 0
        hub.at(2.2).reply(took=0.2)
        assert hub.clock.changes == 1
        return {**LOCK_V2_GET_STATE, "attributes": {"soundLevel": 2}}

    hub.at(1).coordinator._client = SimpleNamespace(
        get_state=get_state, call_method=call_method, host="127.0.0.1"
    )
    asyncio.run(hub.coordinator.async_set_attributes("LockV2-2", {"soundLevel": 2}))

    state = hub.coordinator.get_state("LockV2-2")["state"]
    assert state["attributes"] == {"soundLevel": 3}


@pytest.mark.parametrize("set_back", [5, 60])
@pytest.mark.parametrize("timed", [True, False])
def test_a_setting_from_before_the_hub_clock_was_set_does_not_replace_a_confirmed_one(
    monkeypatch, timed: bool, set_back: int
) -> None:
    """The slower connection brings it during the readback of the setting made since.

    Without a time, it can't be shown to be from before that.
    """
    hub = _Timeline(monkeypatch, ahead=set_back)
    hub.at(0).reply()
    slower = hub.clock.new_connection()
    changed = lock_v2_capture("LockV2-2", "set_attributes/07_mqtt_setAttributes.json")
    del changed["time"]

    def sends(sound_level: int) -> tuple[dict, datetime]:
        attributes = {"attributes": {"soundLevel": sound_level}}
        return {**changed, "data": attributes}, hub.sends("locked")[1]

    hub.at(1).brings(slower, sends(1))
    hub.at(1.5)
    late, sent_at = sends(3)
    hub.at(2).ahead = 0
    hub.at(3).reply()

    async def call_method(_device: Device, _method: str, _params: dict) -> dict:
        return {}

    async def get_state(_device: Device) -> dict:
        hub.at(4.1).brings(slower, (late, sent_at if timed else None))
        return {**LOCK_V2_GET_STATE, "attributes": {"soundLevel": 2}}

    hub.at(4).coordinator._client = SimpleNamespace(
        get_state=get_state, call_method=call_method, host="127.0.0.1"
    )
    asyncio.run(hub.coordinator.async_set_attributes("LockV2-2", {"soundLevel": 2}))

    state = hub.coordinator.get_state("LockV2-2")["state"]
    assert state["attributes"] == {"soundLevel": 2 if timed else 3}


@pytest.mark.parametrize("set_back", [5, 60])
def test_a_poll_does_not_undo_a_setting_changed_since_the_hub_clock_was_set(
    monkeypatch, set_back: int
) -> None:
    """The hub repeats a report from before that, which MQTT also brought late."""
    hub = _Timeline(monkeypatch, ahead=set_back)
    hub.at(0).reply()
    slower = hub.clock.new_connection()
    report = hub.at(1).sends("mqtt_set_meter_attributes_1")
    hub.at(2).ahead = 0
    hub.at(2.5).reply()
    changed = hub.at(3).sends("mqtt_set_meter_attributes_2")
    hub.at(7).brings(slower, report, changed)

    async def get_state(_device: Device) -> dict:
        payload, sent_at = report
        attributes = payload["data"]["attributes"]
        return {"online": True, "reportAt": sent_at.isoformat(), "state": {"attributes": attributes}}

    del hub.coordinator._devices["LockV2-2"]
    hub.at(8).coordinator._client = SimpleNamespace(get_state=get_state, host="127.0.0.1")
    asyncio.run(refresh_states(hub.coordinator))

    assert hub.attributes == changed[0]["data"]["attributes"]


@pytest.mark.parametrize("set_back", [2, 60])
def test_a_lock_event_counts_after_the_hub_clock_was_set_back_twice(
    monkeypatch, set_back: int
) -> None:
    """The second time follows on a message that is sure to be from after the first."""
    hub = _Timeline(monkeypatch, ahead=2 * set_back)
    connection = hub.at(0).clock.new_connection()
    hub.reply()
    hub.at(1).brings(connection, hub.sends("locked"))
    for seconds, event in [(2, "unlocked"), (3, "locked")]:
        hub.at(seconds).ahead -= set_back
        hub.brings(connection, hub.sends(event))
        assert hub.lock == event
    assert hub.clock.changes == 2


def test_a_late_reply_does_not_restore_the_flow_after_the_stop_report() -> None:
    """Replays the end of a faucet run on WaterMeterController-2 (YS5018-UC).

    The meter answers a poll while water runs (http_after_mqtt_0006.json), but
    its stop report (mqtt_0010.json) arrives before that reply does.
    """
    running = _capture("WaterMeterController-2/http_after_mqtt_0006.json")["response"]["data"]
    stopped = _capture("WaterMeterController-2/mqtt_0010.json")["mqtt_payload"]
    assert (running["state"]["flowRate"], stopped["data"]["state"]["flowRate"]) == (29, 0)
    coordinator, meter = _meter("WaterMeterController-2", "YS5018-UC")

    async def get_state(_device: Device) -> dict:
        _deliver(coordinator, stopped, datetime.now(UTC))
        return running

    coordinator._client = SimpleNamespace(get_state=get_state, host="127.0.0.1")
    asyncio.run(refresh_states(coordinator))

    state = coordinator.get_state(meter.device_id)["state"]
    assert state["flowRate"] == 0
    assert state["waterFlowing"] is False
    assert state["meter"] == stopped["data"]["state"]["meter"]

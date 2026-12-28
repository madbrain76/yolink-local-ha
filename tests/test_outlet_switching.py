"""Outlet switching: the outlet's own answer sets the state, one read follows later."""

from __future__ import annotations

import asyncio
import itertools
import json
from collections.abc import Coroutine
from contextvars import Context
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from yolink_test_helpers import (
    deliver_mqtt_report,
    make_app_eui,
    make_coordinator,
    make_device,
    run_background_tasks,
)

import custom_components.yolocal.api.client as client_module
import custom_components.yolocal.coordinator as coordinator_module
import custom_components.yolocal.switch as switch_module
from custom_components.yolocal.api.client import ApiError, HubClock, YoLinkClient
from custom_components.yolocal.api.mqtt import DeviceEvent
from custom_components.yolocal.switch import YoLocalSwitch

CAPTURES = Path(__file__).parents[1] / "captures/devices/Outlet-1"
BUSY = ApiError("000201", "Cannot connect to the device", "Outlet.setState")
REJECTED = ApiError("010203", "Method is not supported", "Outlet.setState")


def _ms(when: datetime) -> int:
    return int(when.timestamp() * 1000)


class _HubReply:
    """The hub's HTTP reply to one request, once ``body`` is ready."""

    status = 200

    def __init__(self, body: Coroutine[None, None, dict]) -> None:
        self._body = body

    async def __aenter__(self) -> _HubReply:
        # The hub is another machine: what happens there isn't part of the request.
        self._answer = await asyncio.create_task(self._body, context=Context())
        return self

    async def __aexit__(self, *_args: object) -> None:
        return None

    def raise_for_status(self) -> None:
        return None

    async def json(self) -> dict:
        return self._answer


class Rig:
    """An outlet switch, its coordinator and the real client, on a scripted hub.

    Each setState runs the next entry of ``script``: an exception to raise, or a
    function to call first, which may be async and may return an exception.
    Without one, the hub accepts the command and passes on no answer. The hub
    takes a few milliseconds before and after each entry, so what the outlet
    reports meanwhile is from after the request and from before the reply. It
    stamps the reply when it is ready, as the real one does.
    """

    def __init__(self, state: str = "closed", clock: HubClock | None = None) -> None:
        """Start with an outlet in ``state``; earlier replies have shown the hub's time."""
        self.coordinator = make_coordinator()
        if clock is not None:
            self.coordinator._hub_clock = clock
        run_background_tasks(self.coordinator)
        self.device = make_device(device_type="Outlet", model="YS6614-UC")
        self.device_id = self.device.device_id
        self.hub_devices = [self.device]
        self.coordinator._devices[self.device_id] = self.device
        self.coordinator._states[self.device_id] = {
            "online": True, "state": {"state": state}
        }
        self.entity = YoLocalSwitch(self.coordinator, self.device)
        self.shown: list[bool | None] = []
        publish = self.coordinator.async_set_updated_data

        def record(data: dict) -> None:
            publish(data)
            self.shown.append(self.entity.is_on)

        self.coordinator.async_set_updated_data = record
        self.calls: list[str] = []
        self.arrived = asyncio.Event()
        self.script: list[object] = []
        self.msgids = itertools.count()
        self.read_state = state
        self.coordinator._client = YoLinkClient(
            "127.0.0.1", self, self, clock=self.coordinator._hub_clock
        )

    async def get_token(self) -> str:
        """Give the client a token, as its token manager."""
        return "token"

    def post(self, _url: str, *, json: dict, **_kwargs: object) -> _HubReply:
        """Take a request, as the client's HTTP session."""
        return _HubReply(self._reply(json))

    async def _reply(self, request: dict) -> dict:
        method = request["method"].partition(".")[2]
        if method == "setState":
            self.calls.append(request["params"]["state"])
            answer = self.switch
        elif method == "getState":
            self.calls.append("read")
            answer = self.read
        else:
            answer = self.list_devices
        self.arrived.set()
        body = {"code": "000000", "method": request["method"]}
        await asyncio.sleep(0.003)
        try:
            data = await answer()
        except ApiError as err:
            body.update(code=err.code, desc=err.desc)
        else:
            if "code" in data:
                return data  # A captured reply, with its own time.
            body["data"] = data
        await asyncio.sleep(0.003)
        body["time"] = _ms(datetime.now(UTC))
        return body

    async def list_devices(self) -> dict:
        """List the outlet, unless it was removed."""
        return {
            "devices": [
                {
                    "deviceId": device.device_id,
                    "name": device.name,
                    "token": device.token,
                    "type": device.device_type,
                    "appEui": make_app_eui("6614"),
                }
                for device in self.hub_devices
            ]
        }

    async def read(self) -> dict:
        """Answer a read with ``read_state``."""
        return {"state": self.read_state, "power": 0}

    async def switch(self) -> dict:
        """Run the next entry of the script."""
        step = self.script.pop(0) if self.script else None
        if callable(step):
            step = step()
        if asyncio.iscoroutine(step):
            step = await step
        if isinstance(step, Exception):
            raise step
        return step or {}

    async def sent(self, *calls: str) -> None:
        """Wait until exactly these requests have reached the hub."""
        while len(self.calls) < len(calls):
            self.arrived.clear()
            await self.arrived.wait()
        assert self.calls == list(calls)

    @property
    def online(self) -> bool | None:
        """Return the outlet's cached availability."""
        return self.coordinator.get_state(self.device_id).get("online")

    def report(self, state: str, age: float = 0, event: str = "StatusChange") -> None:
        """Deliver a state report the outlet made ``age`` seconds ago, as in mqtt_0031.

        Its answer to a command (``event="setState"``) looks the same.
        """
        payload = json.loads((CAPTURES / "mqtt_0031.json").read_text())["mqtt_payload"]
        made_at = datetime.now(UTC) - timedelta(seconds=age)
        payload.update(
            deviceId=self.device_id,
            event=f"Outlet.{event}",
            msgid=f"report-{next(self.msgids)}",
            time=_ms(made_at),
        )
        payload["data"]["state"] = state
        self.coordinator._on_device_event(DeviceEvent.from_payload(payload))

    def report_power(self) -> None:
        """Deliver a report without the switch position."""
        deliver_mqtt_report(self.coordinator, self.device, power=57, outlet_state=None)

    def busy(
        self,
        *reports: str,
        age: float = 0,
        late: bool = False,
        event: str = "StatusChange",
    ) -> object:
        """Return a script entry: 000201, with reports just before or after it."""

        def deliver() -> None:
            for state in reports:
                self.report(state, age, event)

        def step() -> Exception:
            if late:
                asyncio.get_running_loop().call_soon(deliver)
            else:
                deliver()
            return BUSY

        return step


@pytest.fixture(autouse=True)
def fast_timers(monkeypatch):
    """Shorten the retry pause and the delay of the read."""
    monkeypatch.setattr(switch_module, "OUTLET_READ_DELAY", 0.02)
    real_sleep = asyncio.sleep
    fake = SimpleNamespace(**{k: getattr(asyncio, k) for k in dir(asyncio)})
    fake.sleep = lambda delay: real_sleep(0.01 if delay >= 1 else delay)
    monkeypatch.setattr(coordinator_module, "asyncio", fake)


# --- The state shown is the outlet's ------------------------------------------


@pytest.mark.parametrize("path", ["reply", "MQTT event, then reply"])
def test_action_returns_with_the_state_the_outlet_answered(path: str) -> None:
    """The answer shows the new state; the read that brings the power comes later."""

    async def run() -> None:
        rig = Rig()
        rig.read_state = "open"

        def answer() -> dict:
            assert rig.shown == []  # Nothing is shown before the outlet answers.
            if path != "reply":
                rig.report("open")
            return {"state": "open", "loraInfo": {"signal": -23}}

        rig.script = [answer]
        await rig.entity.async_turn_on()
        assert rig.entity.is_on is True
        assert rig.shown == [True]
        assert rig.calls == ["open"]
        await asyncio.sleep(0.08)
        assert rig.calls == ["open", "read"]
        assert set(rig.shown) == {True}

    asyncio.run(run())


def test_rejected_command_is_never_shown() -> None:
    """An automation must not see an outlet turn on that never did."""

    async def run() -> None:
        rig = Rig()
        rig.script = [REJECTED]
        with pytest.raises(ApiError):
            await rig.entity.async_turn_on()
        await asyncio.sleep(0.08)
        assert True not in rig.shown

    asyncio.run(run())


@pytest.mark.parametrize("actual", ["open", "closed"])
def test_state_is_read_when_the_outlet_reports_nothing(actual: str) -> None:
    """Accepted without an answer, the command shows only once the outlet is read."""

    async def run() -> None:
        rig = Rig()
        rig.read_state = actual
        await rig.entity.async_turn_on()
        assert rig.entity.is_on is False
        await asyncio.sleep(0.08)
        assert rig.entity.is_on is (actual == "open")

    asyncio.run(run())


def test_reply_does_not_overwrite_a_newer_report() -> None:
    """ON's reply comes after OFF's report: the outlet is off."""

    async def run() -> None:
        rig = Rig()
        off_reported = asyncio.Event()

        async def slow_reply() -> dict:
            await off_reported.wait()
            return {"state": "open"}

        def off() -> dict:
            rig.report("open")
            rig.report("closed")
            return {"state": "closed"}

        rig.script = [slow_reply, off]
        first = asyncio.ensure_future(rig.entity.async_turn_on())
        await rig.sent("open")
        await rig.entity.async_turn_off()
        off_reported.set()
        await first
        assert rig.entity.is_on is False
        assert rig.shown == [True, False]

    asyncio.run(run())


def test_replies_of_overlapping_commands_apply_in_the_order_sent() -> None:
    """Without MQTT, OFF's reply comes after ON's and is the one that counts."""

    async def run() -> None:
        rig = Rig()
        off_sent = asyncio.Event()

        async def on() -> dict:
            await off_sent.wait()
            return {"state": "open"}

        async def off() -> dict:
            off_sent.set()
            await first
            return {"state": "closed"}

        rig.script = [on, off]
        first = asyncio.ensure_future(rig.entity.async_turn_on())
        await rig.sent("open")
        await rig.entity.async_turn_off()
        assert rig.shown == [True, False]

    asyncio.run(run())


def test_answer_brings_a_silent_outlet_back_for_good() -> None:
    """An outlet that answers a command was heard from, with or without MQTT."""

    async def run() -> None:
        rig = Rig()
        long_ago = (datetime.now(UTC) - timedelta(hours=2)).isoformat()
        rig.coordinator._states[rig.device_id].update(online=False, lastSeenAt=long_ago)
        rig.coordinator._contacts[rig.device_id] = {"at": long_ago, "source": "mqtt_event"}
        rig.coordinator._live_reads_failing.add(rig.device_id)
        rig.script = [{"state": "open"}]
        await rig.entity.async_turn_on()
        assert rig.online is True
        rig.coordinator._enforce_live_read_deadlines()
        assert rig.online is True

        saved = rig.coordinator._contact_store_data()

        async def load() -> dict:
            return saved

        restarted = make_coordinator()
        restarted._contact_store = SimpleNamespace(async_load=load)
        await restarted._async_load_contact_state()
        assert restarted.last_contact_at(rig.device_id) is not None

    asyncio.run(run())


def test_answer_wins_over_a_read_sent_before_the_command() -> None:
    """A poll that was in flight during the command still shows the old state."""

    async def run() -> None:
        rig = Rig()
        read_sent, release = asyncio.Event(), asyncio.Event()

        async def slow_read() -> dict:
            read_sent.set()
            await release.wait()
            return {"state": "closed", "power": 0}

        rig.read = slow_read
        rig.script = [{"state": "open"}]
        await rig.coordinator._async_update_data()
        await read_sent.wait()
        await rig.entity.async_turn_on()
        release.set()
        await rig.coordinator._live_lane
        assert rig.entity.is_on is True

    asyncio.run(run())


# --- 000201 from a busy outlet ------------------------------------------------


def test_captured_busy_exchange_is_one_successful_command(monkeypatch) -> None:
    """Replays Outlet-1/http_set_state_busy.json.

    OFF succeeds. ON, sent a second later, gets 000201 after 4 s, and half a
    second after that the outlet reports that it is on.
    """
    steps = json.loads((CAPTURES / "http_set_state_busy.json").read_text())["steps"]
    off_event, off_reply, on_reply, on_event = steps
    clock = [datetime.fromisoformat(off_reply["sent_at"])]
    monkeypatch.setattr(coordinator_module.dt_util, "utcnow", lambda: clock[0])
    for module in (client_module, coordinator_module):
        monkeypatch.setattr(module, "monotonic", lambda: clock[0].timestamp())

    async def run() -> None:
        rig = Rig("open", HubClock())

        def deliver(step: dict) -> None:
            clock[0] = datetime.fromisoformat(step["received_at"])
            payload = {**step["mqtt_payload"], "deviceId": rig.device_id}
            rig.coordinator._on_device_event(DeviceEvent.from_payload(payload))

        def answer_off() -> dict:
            deliver(off_event)
            clock[0] = datetime.fromisoformat(off_reply["answered_at"])
            return off_reply["response"]

        def fail_on() -> dict:
            clock[0] = datetime.fromisoformat(on_reply["answered_at"])
            asyncio.get_running_loop().call_later(0.005, deliver, on_event)
            return on_reply["response"]

        rig.script = [answer_off, fail_on]
        await rig.entity.async_turn_off()
        assert rig.entity.is_on is False
        clock[0] = datetime.fromisoformat(on_reply["sent_at"])
        await rig.entity.async_turn_on()
        assert rig.entity.is_on is True
        assert rig.calls == ["closed", "open"]
        assert rig.online is True

    asyncio.run(run())


@pytest.mark.parametrize(("age", "writes"), [(5, 2), (0, 1)])
def test_only_a_report_made_after_the_command_stops_the_retry(age: float, writes: int) -> None:
    """A report made 5 s before the command can arrive while it fails."""

    async def run() -> None:
        rig = Rig()
        rig.script = [rig.busy("open", age=age)]
        await rig.entity.async_turn_on()
        assert rig.calls == ["open"] * writes

    asyncio.run(run())


@pytest.mark.parametrize("on_command", ["done", "still in progress"])
def test_quick_off_is_confirmed_by_the_change_the_outlet_reports(on_command: str) -> None:
    """ON then OFF: the cache still says off, but the reports show on, then off."""

    async def run() -> None:
        rig = Rig()
        off_done = asyncio.Event()

        async def on() -> dict:
            if on_command == "still in progress":
                await off_done.wait()
            return {}

        rig.script = [on, rig.busy("open", "closed")]
        first = asyncio.ensure_future(rig.entity.async_turn_on())
        await rig.sent("open")
        await rig.entity.async_turn_off()
        off_done.set()
        await first
        assert rig.calls == ["open", "closed"]
        assert rig.entity.is_on is False
        assert rig.online is True

    asyncio.run(run())


@pytest.mark.parametrize("event", ["StatusChange", "setState"])
@pytest.mark.parametrize(
    ("reports", "writes"),
    [
        (["open"], 4),  # Can be the first ON, reported late.
        (["open", "closed"], 4),  # The first ON and the OFF, reported late.
        (["open", "closed", "open"], 3),  # All three.
    ],
)
def test_third_quick_press_is_not_confirmed_by_the_first(
    reports: list[str], writes: int, event: str
) -> None:
    """ON, OFF, ON while the first two are still in progress, the last gets 000201."""

    async def run() -> None:
        rig = Rig()
        last_done = asyncio.Event()

        async def slow() -> dict:
            await last_done.wait()
            return {}

        rig.script = [slow, slow, rig.busy(*reports, event=event), {"state": "open"}]
        first = asyncio.ensure_future(rig.entity.async_turn_on())
        await rig.sent("open")
        second = asyncio.ensure_future(rig.entity.async_turn_off())
        await rig.sent("open", "closed")
        await rig.entity.async_turn_on()
        last_done.set()
        await asyncio.gather(first, second)
        assert rig.calls == ["open", "closed", "open", "open"][:writes]
        assert rig.entity.is_on is True

    asyncio.run(run())


def test_outlet_reported_back_in_its_old_state_is_switched_again() -> None:
    """The outlet's latest report counts: on, then off, is not what ON asked for."""

    async def run() -> None:
        rig = Rig()
        rig.script = [rig.busy("open", "closed"), {"state": "open"}]
        await rig.entity.async_turn_on()
        assert rig.calls == ["open", "open"]
        assert rig.entity.is_on is True

    asyncio.run(run())


def test_report_of_an_unchanged_state_does_not_stop_the_retry() -> None:
    """A report of the state the outlet already had proves nothing."""

    async def run() -> None:
        rig = Rig("open")
        rig.script = [rig.busy("open")]
        await rig.entity.async_turn_on()
        assert rig.calls == ["open", "open"]

    asyncio.run(run())


def test_answer_of_an_outlet_already_in_the_requested_state_stops_the_retry() -> None:
    """ON for an outlet that is on, just after a poll: it answers, a little late."""

    async def run() -> None:
        rig = Rig("open")
        rig.script = [rig.busy("open", late=True, event="setState")]
        await rig.entity.async_turn_on()
        assert rig.calls == ["open"]
        assert rig.online is True

    asyncio.run(run())


@pytest.mark.parametrize(("state", "writes"), [("closed", 1), ("open", 2)])
def test_power_report_says_nothing_about_the_switch(state: str, writes: int) -> None:
    """It neither takes a change back nor makes an unchanged state look like one."""

    async def run() -> None:
        rig = Rig(state)

        def busy() -> Exception:
            rig.report_power()
            rig.report("open")
            rig.report_power()
            return BUSY

        rig.script = [busy]
        await rig.entity.async_turn_on()
        assert rig.calls == ["open"] * writes

    asyncio.run(run())


def test_read_reply_does_not_stop_the_retry() -> None:
    """Only the outlet's own report counts: a read may predate the delivery."""

    async def run() -> None:
        rig = Rig()
        rig.read_state = "open"

        async def busy_during_a_poll() -> Exception:
            await rig.coordinator._async_update_data()  # Its live read runs on.
            return BUSY

        rig.script = [busy_during_a_poll]
        await rig.entity.async_turn_on()
        assert rig.calls == ["open", "read", "open"]

    asyncio.run(run())


def test_last_attempt_waits_for_the_late_report_too() -> None:
    """The report comes after the 000201, also when no retry is left."""

    async def run() -> None:
        rig = Rig()
        rig.script = [BUSY, BUSY, rig.busy("open", late=True)]
        await rig.entity.async_turn_on()
        assert rig.calls == ["open"] * 3
        assert rig.entity.is_on is True
        assert rig.online is True

    asyncio.run(run())


def test_silent_outlet_fails_and_goes_offline() -> None:
    """Without any report, 000201 on every attempt is a failure as before."""

    async def run() -> None:
        rig = Rig()
        rig.script = [BUSY, BUSY, BUSY]
        with pytest.raises(ApiError):
            await rig.entity.async_turn_on()
        assert rig.calls == ["open"] * 3
        assert rig.online is False

    asyncio.run(run())


# --- The read that follows ----------------------------------------------------


def test_quick_presses_share_one_read_after_the_last_command() -> None:
    """The read would keep the outlet busy, so it never goes out between commands."""

    async def run() -> None:
        rig = Rig()

        async def slow() -> dict:
            await asyncio.sleep(0.05)
            return {"state": "closed"}

        rig.script = [{"state": "open"}, slow]
        await rig.entity.async_turn_on()
        await rig.entity.async_turn_off()  # Longer than the delay of ON's read.
        assert rig.calls == ["open", "closed"]
        await asyncio.sleep(0.08)
        assert rig.calls == ["open", "closed", "read"]

    asyncio.run(run())


def test_overlapping_commands_are_read_after_the_one_that_ends_last() -> None:
    """The older command ends last here; the read waits for it."""

    async def run() -> None:
        rig = Rig()

        async def slow() -> dict:
            await asyncio.sleep(0.05)
            return {}

        rig.script = [slow, {"state": "closed"}]
        first = asyncio.ensure_future(rig.entity.async_turn_on())
        await rig.sent("open")
        await rig.entity.async_turn_off()
        await first
        assert "read" not in rig.calls
        await asyncio.sleep(0.08)
        assert rig.calls == ["open", "closed", "read"]

    asyncio.run(run())


def test_rejected_command_keeps_the_read_of_the_one_before() -> None:
    """OFF still gets its power reading when an ON right after it is rejected."""

    async def run() -> None:
        rig = Rig("open")
        rig.read_state = "closed"
        rig.script = [{"state": "closed"}, REJECTED]
        await rig.entity.async_turn_off()
        with pytest.raises(ApiError):
            await rig.entity.async_turn_on()
        await asyncio.sleep(0.08)
        assert rig.calls == ["closed", "open", "read"]
        assert rig.coordinator.get_state(rig.device_id)["state"]["power"] == 0

    asyncio.run(run())


@pytest.mark.parametrize("removed", ["during the command", "before the read"])
@pytest.mark.parametrize("comes_back", [False, True])
def test_no_read_once_the_outlet_was_removed(removed: str, comes_back: bool) -> None:
    """Neither the command nor its read reaches past a removal, or a replacement."""

    async def run() -> None:
        rig = Rig()

        async def remove() -> None:
            rig.hub_devices.clear()
            await rig.coordinator._async_refresh_devices()
            if comes_back:
                rig.hub_devices.append(rig.device)
                await rig.coordinator._async_refresh_devices()
                await rig.sent(*rig.calls[:1], "read")
                rig.calls.remove("read")  # The first read of the new device.

        async def removed_meanwhile() -> dict:
            await remove()
            return {"state": "open"}

        if removed == "during the command":
            rig.script = [removed_meanwhile]
            await rig.entity.async_turn_on()
        else:
            await rig.entity.async_turn_on()
            read = rig.coordinator._delayed_reads[rig.device_id]
            await remove()
            await asyncio.sleep(0)
            assert read.cancelled()
        assert rig.coordinator._delayed_reads == {}
        await asyncio.sleep(0.08)
        assert rig.calls == ["open"]
        assert rig.entity.is_on is (False if comes_back else None)

    asyncio.run(run())


@pytest.mark.parametrize("unloaded", ["during the command", "before the read"])
def test_no_read_once_yolink_is_unloaded(unloaded: str) -> None:
    """Unloading cancels the read, and a command that ends later starts none."""

    async def run() -> None:
        rig = Rig()

        async def close() -> None:
            return None

        rig.coordinator._session = SimpleNamespace(close=close)

        async def unloaded_meanwhile() -> dict:
            await rig.coordinator.async_shutdown()
            return {"state": "open"}

        if unloaded == "during the command":
            rig.script = [unloaded_meanwhile]
            await rig.entity.async_turn_on()
        else:
            await rig.entity.async_turn_on()
            read = rig.coordinator._delayed_reads[rig.device_id]
            await rig.coordinator.async_shutdown()
            await asyncio.sleep(0)
            assert read.cancelled()
        assert rig.coordinator._delayed_reads == {}
        await asyncio.sleep(0.08)
        assert rig.calls == ["open"]

    asyncio.run(run())

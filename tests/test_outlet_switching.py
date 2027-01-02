"""Outlet switching: the outlet's own answer sets the state, one read follows later."""

from __future__ import annotations

import asyncio
import itertools
import json
from collections.abc import Callable, Coroutine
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
    make_hub_clock,
    run_background_tasks,
)

import custom_components.yolocal.api.client as client_module
import custom_components.yolocal.coordinator as coordinator_module
import custom_components.yolocal.switch as switch_module
from custom_components.yolocal.api.client import (
    ApiError,
    HubClock,
    MqttConnection,
    YoLinkClient,
)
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

    def __init__(
        self, body: Coroutine[None, None, dict], about_to_send: Callable[[], None]
    ) -> None:
        self._body, self._about_to_send = body, about_to_send

    async def __aenter__(self) -> _HubReply:
        try:
            self._about_to_send()
        except BaseException:
            self._body.close()
            raise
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
    stamps the reply when it is ready, as the real one does, by its own clock,
    which is ``ahead`` of Home Assistant's; with None, it leaves the time out.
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
        self.ahead: timedelta | None = timedelta(0)
        self.held: dict[int, asyncio.Event] = {}
        self.stamped: set[int] = set()
        self.connected = True
        self.coordinator._client = YoLinkClient(
            "127.0.0.1", self, self, clock=self.coordinator._hub_clock
        )

    async def get_token(self) -> str:
        """Give the client a token, as its token manager."""
        return "token"

    def post(
        self, _url: str, *, json: dict, trace_request_ctx: Callable[[], None], **_kwargs: object
    ) -> _HubReply:
        """Take a request, as the client's HTTP session."""
        if not self.connected:
            raise TimeoutError
        return _HubReply(self._reply(json), trace_request_ctx)

    async def _reply(self, request: dict) -> dict:
        method, number = request["method"].partition(".")[2], len(self.calls)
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
        if self.ahead is not None:
            body["time"] = _ms(datetime.now(UTC) + self.ahead)
        self.stamped.add(number)
        self.arrived.set()
        if (release := self.held.get(number)) is not None:
            await release.wait()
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

    def hold_reply(self, number: int) -> asyncio.Event:
        """Keep the reply to a command or read on its way until the event is set.

        They are numbered as in ``calls``, and the hub has stamped the reply.
        """
        return self.held.setdefault(number, asyncio.Event())

    async def poll(self) -> None:
        """Run a regular refresh, up to the outlet's answer to its read."""
        await self.coordinator._async_update_data()
        await self.coordinator._live_lane

    async def sent(self, *calls: str) -> None:
        """Wait until exactly these requests have reached the hub."""
        while len(self.calls) < len(calls):
            self.arrived.clear()
            await self.arrived.wait()
        assert self.calls == list(calls)

    async def answered(self, number: int) -> None:
        """Wait until the hub has stamped its reply to a command or read.

        They are numbered as in ``calls``. What the hub stamps next is later.
        """
        while number not in self.stamped:
            self.arrived.clear()
            await self.arrived.wait()
        await asyncio.sleep(0.003)

    @property
    def online(self) -> bool | None:
        """Return the outlet's cached availability."""
        return self.coordinator.get_state(self.device_id).get("online")

    def report(self, state: str, age: float = 0, event: str = "StatusChange") -> None:
        """Deliver a report that the outlet made ``age`` seconds ago."""
        self.deliver(self.make_report(state, age, event))

    def deliver(self, report: DeviceEvent, *, late: bool = False) -> None:
        """Deliver a report over MQTT.

        One that comes in after what was sent later arrives over the connection to
        the hub's other address: on one connection, MQTT keeps the order.
        """
        self.coordinator._on_device_event(report, MqttConnection() if late else None)

    def make_report(
        self, state: str, age: float = 0, event: str = "StatusChange"
    ) -> DeviceEvent:
        """Make a state report, as in mqtt_0031.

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
        return DeviceEvent.from_payload(payload)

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


@pytest.mark.parametrize("ahead", [timedelta(0), None], ids=["time", "no time"])
@pytest.mark.parametrize("path", ["reply", "MQTT event, then reply"])
def test_action_returns_with_the_state_the_outlet_answered(
    path: str, ahead: timedelta | None
) -> None:
    """The answer shows the new state; the read that brings the power comes later."""

    async def run() -> None:
        rig = Rig()
        rig.ahead = ahead
        await rig.poll()
        rig.read_state = "open"
        rig.shown.clear()

        def answer() -> dict:
            assert rig.shown == []  # Nothing is shown before the outlet answers.
            if path != "reply":
                rig.report("open")
            return {"state": "open", "loraInfo": {"signal": -23}}

        rig.script = [answer]
        await rig.entity.async_turn_on()
        assert rig.entity.is_on is True
        assert rig.shown == [True]
        assert rig.calls == ["read", "open"]
        await asyncio.sleep(0.08)
        assert rig.calls == ["read", "open", "read"]
        assert set(rig.shown) == {True}

    asyncio.run(run())


def test_answer_is_newer_than_a_report_made_before_it() -> None:
    """The outlet reports that it is off just before it carries out ON."""

    async def run() -> None:
        rig = Rig()

        async def answer() -> dict:
            rig.report("closed")
            await asyncio.sleep(0.003)
            return {"state": "open"}

        rig.script = [answer]
        await rig.entity.async_turn_on()
        assert rig.entity.is_on is True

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


@pytest.mark.parametrize("shown", ["closed", "open"])
@pytest.mark.parametrize("actual", ["open", "closed"])
@pytest.mark.parametrize("data", [{}, None])
def test_state_is_read_when_the_outlet_reports_nothing(
    shown: str, actual: str, data: dict | None
) -> None:
    """Accepted without an answer: then the action reads the outlet before it returns.

    That the switch showed the requested state already is no answer.
    """

    async def run() -> None:
        rig = Rig(shown)
        rig.read_state = actual
        rig.script = [{"code": "000000", "data": data}]
        await rig.entity.async_turn_on()
        assert rig.shown[-1] is (actual == "open")
        assert rig.calls == ["open", "read"]
        await asyncio.sleep(0.08)  # It may have been busy, or not switched yet.
        assert rig.calls == ["open", "read", "read"]

    asyncio.run(run())


@pytest.mark.parametrize("shown", ["closed", "open"])
def test_no_read_at_once_when_the_answer_only_comes_over_mqtt(shown: str) -> None:
    """The hub's reply leaves it out, but the outlet has answered."""

    async def run() -> None:
        rig = Rig(shown)

        def on() -> dict:
            rig.report("open", event="setState")
            return {}

        rig.script = [on]
        await rig.entity.async_turn_on()
        assert rig.entity.is_on is True
        assert rig.calls == ["open"]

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
        assert restarted.last_contact_at(rig.device_id) > datetime.fromisoformat(long_ago)

    asyncio.run(run())


def test_answer_wins_over_a_read_answered_before_it() -> None:
    """A poll's reply that was on its way during the command still shows the old state."""

    async def run() -> None:
        rig = Rig()
        release = rig.hold_reply(0)
        poll = asyncio.ensure_future(rig.poll())
        await rig.sent("read")
        await rig.answered(0)
        rig.script = [{"state": "open"}]
        await rig.entity.async_turn_on()
        release.set()
        await poll
        assert rig.entity.is_on is True

    asyncio.run(run())


# --- Replies and reports that arrive late --------------------------------------


@pytest.mark.parametrize("switched_on", ["by ON in progress", "by ON", "by hand"])
@pytest.mark.parametrize("reply_time", ["known", "missing", "hub's clock set back"])
def test_action_returns_with_its_own_answer_after_a_late_report(
    switched_on: str, reply_time: str
) -> None:
    """The outlet's report that it is on arrives once OFF was sent, then OFF's answer."""

    async def run() -> None:
        rig = Rig()
        off_done = asyncio.Event()
        late: DeviceEvent | None = None

        async def on() -> dict:
            nonlocal late
            if switched_on == "by ON in progress":
                await off_done.wait()
            else:
                late = rig.make_report("open", event="setState")
            return {"state": "open"}

        def off() -> dict:
            rig.deliver(late or rig.make_report("open", event="setState"))
            if reply_time == "missing":
                rig.ahead = None
            elif reply_time != "known":
                rig.ahead = timedelta(hours=-1)
            return {"state": "closed"}

        rig.script = [off]
        if switched_on == "by hand":
            late = rig.make_report("open")
            await asyncio.sleep(0.003)
        else:
            rig.script.insert(0, on)
            first = asyncio.ensure_future(rig.entity.async_turn_on())
            await rig.sent("open")
            if switched_on == "by ON":
                await first
        await rig.entity.async_turn_off()
        assert rig.entity.is_on is False
        assert "read" not in rig.calls  # The answer showed it.
        off_done.set()
        if switched_on != "by hand":
            await first
        assert [state for state, _ in itertools.groupby(rig.shown)] == [True, False]

    asyncio.run(run())


def test_answer_shows_after_late_reports_of_the_same_state_and_another() -> None:
    """The outlet was switched on and off by hand before ON, which it answers."""

    async def run() -> None:
        rig = Rig()
        late = [rig.make_report(state) for state in ("open", "closed")]

        def on() -> dict:
            for report in late:
                rig.deliver(report)
            return {"state": "open"}

        rig.script = [on]
        await asyncio.sleep(0.003)
        await rig.entity.async_turn_on()
        assert rig.entity.is_on is True

    asyncio.run(run())


def test_answer_shows_after_the_reports_of_two_commands_before_it() -> None:
    """OFF, ON and OFF overlap. The MQTT events of the first two come in, then the last reply."""

    async def run() -> None:
        rig = Rig("open")
        done = asyncio.Event()

        async def step(state: str) -> dict:
            await done.wait()
            return {"state": state}

        def last() -> dict:
            rig.report("closed", event="setState")
            rig.report("open", event="setState")
            return {"state": "closed"}

        rig.script = [lambda: step("closed"), lambda: step("open"), last]
        off = asyncio.ensure_future(rig.entity.async_turn_off())
        await rig.sent("closed")
        on = asyncio.ensure_future(rig.entity.async_turn_on())
        await rig.sent("closed", "open")
        await rig.entity.async_turn_off()
        assert rig.entity.is_on is False
        done.set()
        await asyncio.gather(off, on)
        assert rig.entity.is_on is False

    asyncio.run(run())


@pytest.mark.parametrize("method", ["setState", "getState"])
def test_report_does_not_undo_a_later_answer_without_a_time(method: str) -> None:
    """The hub's clock was set back an hour ago, and only the last reply has no time."""

    async def run() -> None:
        rig = Rig(clock=make_hub_clock(ahead=3600))
        await rig.poll()
        assert rig.coordinator._hub_clock.changes == 1
        late = rig.make_report("closed")
        await asyncio.sleep(0.02)
        rig.ahead, rig.read_state, rig.script = None, "open", [{"state": "open"}]
        await (rig.poll() if method == "getState" else rig.entity.async_turn_on())
        assert rig.entity.is_on is True

        rig.deliver(late, late=True)
        assert rig.entity.is_on is True

    asyncio.run(run())


@pytest.mark.parametrize("method", ["setState", "getState"])
def test_report_made_between_two_attempts_does_not_undo_the_answer(method: str) -> None:
    """Only the 000201 to the first attempt carries a time, and the report arrives late."""

    async def run() -> None:
        rig = Rig()
        late: list[DeviceEvent] = []

        def answer() -> dict:
            if not late:
                late.append(rig.make_report("closed", age=-0.005, event="setState"))
                raise BUSY
            rig.ahead = None
            return {"state": "open"}

        async def read() -> dict:
            return answer()

        rig.read, rig.script = read, [answer, answer]
        await (rig.poll() if method == "getState" else rig.entity.async_turn_on())
        assert len(rig.calls) == 2
        assert rig.entity.is_on is True

        rig.deliver(late[0], late=True)
        assert rig.entity.is_on is True

    asyncio.run(run())


def test_answer_to_the_retry_shows_after_the_event_of_the_first_attempt() -> None:
    """The hub's time isn't known, so the event can be from before the first attempt.

    A late report shows the outlet off before the retry, which the outlet answers.
    """

    async def run() -> None:
        rig = Rig(clock=HubClock())
        rig.ahead = None
        rig.script = [rig.busy("open", "closed", event="setState"), {"state": "open"}]
        await rig.entity.async_turn_on()
        assert rig.calls[:2] == ["open", "open"]
        assert rig.entity.is_on is True

    asyncio.run(run())


@pytest.mark.parametrize("ahead", [timedelta(0), None], ids=["time", "no time"])
@pytest.mark.parametrize("shown_by", ["read", "report"])
def test_late_reply_does_not_overwrite_a_newer_state(
    ahead: timedelta | None, shown_by: str
) -> None:
    """ON's reply is on its way while the outlet is switched off by hand."""

    async def run() -> None:
        rig = Rig()
        rig.ahead = ahead
        rig.script = [{"state": "open"}]
        release = rig.hold_reply(0)
        command = asyncio.ensure_future(rig.entity.async_turn_on())
        await rig.sent("open")
        await rig.answered(0)
        if shown_by == "read":
            await rig.poll()
        else:
            rig.report("closed")
        release.set()
        await command
        assert True not in rig.shown
        assert rig.entity.is_on is False

    asyncio.run(run())


@pytest.mark.parametrize("arrive", list(itertools.permutations(["ON", "ON's event", "read"])))
@pytest.mark.parametrize("answered_last", ["ON", "read"])
def test_answers_count_in_the_order_the_hub_sent_them(
    answered_last: str, arrive: tuple[str, ...]
) -> None:
    """A read is sent, then ON. Both answers, and ON's MQTT copy, arrive in any order.

    The outlet is off when it answers the read. If it does that last, someone has
    switched it off since.
    """

    async def run() -> None:
        rig = Rig()
        first_answered = asyncio.Event()
        events: list[DeviceEvent] = []

        async def turn(name: str) -> None:
            if name == answered_last:
                await first_answered.wait()

        async def read() -> dict:
            if rig.calls.count("read") > 1:
                return {}  # What follows the command shows nothing more.
            await turn("read")
            return {"state": "closed", "power": 0}

        async def on() -> dict:
            await turn("ON")
            events.append(rig.make_report("open", event="setState"))
            return {"state": "open"}

        rig.read, rig.script = read, [on]
        held = {"read": rig.hold_reply(0), "ON": rig.hold_reply(1)}
        poll = asyncio.ensure_future(rig.poll())
        await rig.sent("read")
        command = asyncio.ensure_future(rig.entity.async_turn_on())
        await rig.sent("read", "open")
        await rig.answered(1 if answered_last == "read" else 0)
        first_answered.set()
        await rig.answered(0 if answered_last == "read" else 1)
        for name in arrive:
            if name == "ON's event":
                rig.deliver(events[0])
            else:
                held[name].set()
                await (poll if name == "read" else command)
        assert rig.entity.is_on is (answered_last == "ON")

    asyncio.run(run())


def test_late_reply_does_not_overwrite_a_read_that_was_answered_after_it() -> None:
    """A read is sent before ON, but the outlet answers it after ON, and is off.

    ON's reply arrives last. As it doesn't settle the state, the outlet is read
    once more before the action returns.
    """

    async def run() -> None:
        rig = Rig()
        on_answered = asyncio.Event()

        async def slow_read() -> dict:
            await on_answered.wait()
            return {"state": "closed", "power": 0}

        rig.read = slow_read
        poll = asyncio.ensure_future(rig.poll())
        await rig.sent("read")
        rig.script = [{"state": "open"}]
        release = rig.hold_reply(1)
        command = asyncio.ensure_future(rig.entity.async_turn_on())
        await rig.sent("read", "open")
        await rig.answered(1)
        on_answered.set()
        await poll
        release.set()
        await command
        assert True not in rig.shown
        assert rig.entity.is_on is False
        assert rig.calls == ["read", "open", "read"]

    asyncio.run(run())


def test_late_reply_does_not_overwrite_a_command_that_was_answered_after_it() -> None:
    """ON and OFF overlap. OFF was sent last, but the outlet carried it out first."""

    async def run() -> None:
        rig = Rig()
        off_answered = asyncio.Event()

        async def on() -> dict:
            await off_answered.wait()
            return {"state": "open"}

        rig.script, rig.read_state = [on, {"state": "closed"}], "open"
        first = asyncio.ensure_future(rig.entity.async_turn_on())
        await rig.sent("open")
        release = rig.hold_reply(1)
        second = asyncio.ensure_future(rig.entity.async_turn_off())
        await rig.sent("open", "closed")
        await rig.answered(1)
        off_answered.set()
        await first
        release.set()
        await second
        assert False not in rig.shown
        assert rig.entity.is_on is True
        assert rig.calls == ["open", "closed", "read"]

    asyncio.run(run())


@pytest.mark.parametrize("report", ["older", "newer"])
def test_answer_is_ordered_against_the_report_that_a_read_returns(report: str) -> None:
    """The hub answers a read, sent after ON, from a report before or after ON's answer."""

    async def run() -> None:
        rig = Rig()

        async def read() -> dict:
            age = timedelta(minutes=10) if report == "older" else timedelta(0)
            return {"state": "closed", "reportAt": (datetime.now(UTC) - age).isoformat()}

        rig.read, rig.script = read, [{"state": "open"}]
        release = rig.hold_reply(0)
        command = asyncio.ensure_future(rig.entity.async_turn_on())
        await rig.sent("open")
        await rig.answered(0)
        await rig.poll()
        release.set()
        await command
        assert rig.entity.is_on is (report == "older")

    asyncio.run(run())


def test_answer_is_newer_than_a_report_from_before_the_hub_clock_was_set_back() -> None:
    """Reads return a report that the outlet made while the hub's clock was ahead."""

    async def run() -> None:
        rig = Rig(clock=make_hub_clock(ahead=3600))
        rig.ahead = timedelta(hours=1)
        made_at = datetime.now(UTC) + timedelta(minutes=50)

        async def read() -> dict:
            return {"state": "closed", "reportAt": made_at.isoformat()}

        rig.read, rig.script = read, [{"state": "open"}]
        await rig.poll()
        rig.ahead = timedelta(0)
        await rig.poll()
        assert rig.coordinator._hub_clock.changes == 1
        await rig.entity.async_turn_on()
        assert rig.entity.is_on is True
        assert rig.calls == ["read", "read", "open"]

    asyncio.run(run())


@pytest.mark.parametrize("last", ["read", "command"])
def test_read_answered_before_the_command_does_not_hide_its_result(last: str) -> None:
    """The hub answers a read, sent just after ON, before the outlet is on."""

    async def run() -> None:
        rig = Rig()
        read_answered = asyncio.Event()

        async def on() -> dict:
            await read_answered.wait()
            return {"state": "open"}

        rig.script = [on]
        release = rig.hold_reply(1)
        command = asyncio.ensure_future(rig.entity.async_turn_on())
        await rig.sent("open")
        poll = asyncio.ensure_future(rig.poll())
        await rig.sent("open", "read")
        await rig.answered(1)
        if last == "command":
            release.set()
            await poll
        read_answered.set()
        await command
        release.set()
        await poll
        assert rig.entity.is_on is True

    asyncio.run(run())


def test_report_during_a_read_stays_newer_than_its_reply() -> None:
    """ON's report arrives, then the reply to ON, then that to a read in flight.

    The read says off. The replies carry no time, so nothing shows that it is newer
    than the report.
    """

    async def run() -> None:
        rig = Rig()
        rig.ahead = None
        read_sent = asyncio.Event()

        async def on() -> dict:
            await read_sent.wait()
            rig.report("open")
            return {"state": "open"}

        async def slow_read() -> dict:
            read_sent.set()
            await command
            return {"state": "closed", "power": 0}

        rig.script, rig.read = [on], slow_read
        command = asyncio.ensure_future(rig.entity.async_turn_on())
        await rig.sent("open")
        await rig.poll()
        assert rig.entity.is_on is True

    asyncio.run(run())


@pytest.mark.parametrize(
    ("on_command", "ahead"),
    [("still in progress", timedelta(0)), ("done", timedelta(0)), ("done", None)],
    ids=["ON in progress", "ON done", "no time in replies"],
)
def test_late_report_does_not_undo_a_later_answer(
    on_command: str, ahead: timedelta | None
) -> None:
    """ON and OFF are both answered over HTTP before ON's MQTT report arrives."""

    async def run() -> None:
        rig = Rig()
        rig.ahead = ahead
        off_sent = asyncio.Event()
        reports: list[DeviceEvent] = []

        async def on() -> dict:
            if on_command != "done":
                await off_sent.wait()
            reports.append(rig.make_report("open"))
            return {"state": "open"}

        async def off() -> dict:
            off_sent.set()
            await first
            return {"state": "closed"}

        rig.script = [on, off]
        first = asyncio.ensure_future(rig.entity.async_turn_on())
        await rig.sent("open")
        if on_command == "done":
            await first
        await rig.entity.async_turn_off()
        rig.deliver(reports[0])
        assert [state for state, _ in itertools.groupby(rig.shown)] == [True, False]

        rig.report("open")  # Switched on again.
        assert rig.entity.is_on is True

    asyncio.run(run())


@pytest.mark.parametrize("arrives", ["during the read", "after it"])
def test_late_report_does_not_undo_a_later_read(arrives: str) -> None:
    """The outlet reports on; it is off when read; that report arrives late."""

    async def run() -> None:
        rig = Rig()
        late = rig.make_report("open")
        await asyncio.sleep(0.003)
        rig.report_power()
        await asyncio.sleep(0.003)
        poll = asyncio.ensure_future(rig.poll())
        await rig.sent("read")
        if arrives == "during the read":
            rig.deliver(late, late=True)
            assert rig.entity.is_on is True
        await poll
        if arrives == "after it":
            rig.shown.clear()
            rig.deliver(late, late=True)
            assert True not in rig.shown
        assert rig.entity.is_on is False
        # It is still something the outlet sent.
        assert rig.coordinator.last_contact_at(rig.device_id) is not None

    asyncio.run(run())


@pytest.mark.parametrize("age", [12, 120])
@pytest.mark.parametrize("shown_by", ["answer", "read"])
def test_report_changes_nothing_however_late_it_is(shown_by: str, age: int) -> None:
    """The outlet reported off, then ON was answered or a read showed it on."""

    async def run() -> None:
        rig = Rig()
        late = rig.make_report("closed", age)
        rig.read_state, rig.script = "open", [{"state": "open"}]
        if shown_by == "answer":
            await rig.entity.async_turn_on()
        else:
            await rig.poll()
        assert rig.entity.is_on is True
        rig.deliver(late)
        assert rig.entity.is_on is True
        assert False not in rig.shown

    asyncio.run(run())


@pytest.mark.parametrize("set_back", [5, 12, 3600])
@pytest.mark.parametrize("shown_by", ["answer", "read"])
def test_report_shows_after_the_hub_clock_was_set_back(shown_by: str, set_back: int) -> None:
    """The outlet is switched off by hand, right after that and before any reply.

    The hub publishes the outlet's answers over MQTT too, as in the recorded
    exchange. The report that follows one there has an earlier time, but is newer.
    """

    async def run() -> None:
        rig = Rig(clock=make_hub_clock(ahead=set_back))
        rig.ahead = timedelta(seconds=set_back)

        def answer_to(method: str) -> dict:
            rig.report("open", age=-set_back, event=method)
            return {"state": "open"}

        async def read() -> dict:
            return answer_to("getState")

        rig.read, rig.script = read, [lambda: answer_to("setState")]
        if shown_by == "answer":
            await rig.entity.async_turn_on()
        else:
            await rig.poll()
        assert rig.entity.is_on is True
        rig.report("closed")
        assert rig.entity.is_on is False

    asyncio.run(run())


@pytest.mark.parametrize("method", ["setState", "getState"])
def test_report_shows_if_the_hub_clock_was_set_back_during_a_request(method: str) -> None:
    """The hub stamps its answer, sets its clock back, and only then is the answer in.

    That can't tell on which clock it was stamped. The outlet is switched off by
    hand afterwards, at a time that is earlier than the answer's.
    """

    async def run() -> None:
        rig = Rig(clock=make_hub_clock(ahead=3600))
        rig.ahead = timedelta(hours=1)
        rig.read_state, rig.script = "open", [{"state": "open"}]
        rig.held[0] = asyncio.Event()
        request = asyncio.ensure_future(
            rig.poll() if method == "getState" else rig.entity.async_turn_on()
        )
        await rig.sent("read" if method == "getState" else "open")
        await rig.answered(0)
        rig.ahead = timedelta(0)
        await rig.coordinator._client.get_devices()
        assert rig.coordinator._hub_clock.changes == 1
        rig.held[0].set()
        await request
        assert rig.entity.is_on is True

        rig.report("closed", event="setState")
        assert rig.entity.is_on is False
        assert rig.coordinator._hub_clock.changes == 1

    asyncio.run(run())


@pytest.mark.parametrize("method", ["setState", "getState"])
def test_late_report_from_before_the_hub_clock_was_set_back_shows_if_it_followed_the_answer(
    method: str,
) -> None:
    """The outlet is switched off by hand after its answer, which is still on its way.

    Then the hub sets its clock back, and another reply shows that. The answer comes
    in, and after it the report, over the slower connection.
    """

    async def run() -> None:
        rig = Rig(clock=make_hub_clock(ahead=3600))
        rig.ahead = timedelta(hours=1)
        rig.read_state, rig.script = "open", [{"state": "open"}]
        release = rig.hold_reply(0)
        request = asyncio.ensure_future(
            rig.poll() if method == "getState" else rig.entity.async_turn_on()
        )
        await rig.sent("read" if method == "getState" else "open")
        await rig.answered(0)
        by_hand = rig.make_report("closed", age=-3600)
        rig.ahead = timedelta(0)
        await rig.coordinator._client.get_devices()
        assert rig.coordinator._hub_clock.changes == 1
        release.set()
        await request
        assert rig.entity.is_on is True

        rig.deliver(by_hand, late=True)
        assert rig.entity.is_on is False

    asyncio.run(run())


def test_answer_does_not_undo_what_followed_its_mqtt_event() -> None:
    """The outlet turns on for a command and is switched off by hand right after.

    Both reports arrive before the reply to the command, and only that shows that
    the hub's clock was set ahead before all three.
    """

    async def run() -> None:
        rig = Rig(clock=make_hub_clock(ahead=0))
        rig.ahead = timedelta(seconds=5)

        def on() -> dict:
            rig.report("open", age=-5, event="setState")
            return {"state": "open"}

        rig.script, release = [on], rig.hold_reply(0)
        turn_on = asyncio.ensure_future(rig.entity.async_turn_on())
        await rig.sent("open")
        await rig.answered(0)
        assert rig.entity.is_on is True
        rig.report("closed", age=-5)
        assert rig.coordinator._hub_clock.changes == 0
        release.set()
        await turn_on
        assert rig.coordinator._hub_clock.changes == 1
        assert rig.entity.is_on is False

    asyncio.run(run())


def test_answer_counts_if_an_earlier_command_can_have_caused_the_report() -> None:
    """OFF is sent while ON is in progress; then ON's report comes in, and OFF's answer.

    Another reply shows meanwhile that the hub's clock was set back, so OFF's answer
    can't be ordered by its time.
    """

    async def run() -> None:
        rig = Rig()
        off_done = asyncio.Event()

        async def on() -> dict:
            await off_done.wait()
            return {"state": "open"}

        async def off() -> dict:
            rig.report("open", event="setState")
            rig.ahead = timedelta(hours=-1)
            await rig.coordinator._client.get_devices()
            return {"state": "closed"}

        rig.script = [on, off]
        turn_on = asyncio.ensure_future(rig.entity.async_turn_on())
        await rig.sent("open")
        await rig.entity.async_turn_off()
        assert rig.coordinator._hub_clock.changes == 1
        assert rig.entity.is_on is False
        off_done.set()
        await turn_on
        assert rig.entity.is_on is False

    asyncio.run(run())


def test_answer_does_not_undo_a_report_that_shows_the_hub_clock_was_set_back() -> None:
    """The outlet turns on for a command and is switched off by hand right after.

    Both reports arrive before the reply to the command. The hub's clock was set
    back shortly before that, which the first of them shows.
    """

    async def run() -> None:
        rig = Rig(clock=make_hub_clock(ahead=5))
        rig.ahead = timedelta(seconds=5)
        rig.report("closed", age=-5)

        def on() -> dict:
            rig.ahead = timedelta(0)
            rig.report("open", event="setState")
            return {"state": "open"}

        rig.script, rig.held[0] = [on], asyncio.Event()
        turn_on = asyncio.ensure_future(rig.entity.async_turn_on())
        await rig.sent("open")
        await rig.answered(0)
        assert rig.entity.is_on is True
        rig.report("closed")
        rig.held[0].set()
        await turn_on
        assert rig.coordinator._hub_clock.changes == 1
        assert rig.entity.is_on is False

    asyncio.run(run())


@pytest.mark.parametrize(
    ("replies", "power"),
    [
        ([{"state": "closed"}], 57),
        ([{"state": "closed", "power": 0}], 0),
        ([{"state": "closed", "power": 0}, {"state": "closed"}], 0),
    ],
    ids=["read without the power", "read", "read, then one without the power"],
)
def test_late_power_report_counts_unless_a_later_read_showed_the_power(
    replies: list[dict], power: int
) -> None:
    """A read replaces what the outlet reported before it, but only what it shows."""

    async def run() -> None:
        rig = Rig()
        made_at = datetime.now(UTC)
        await asyncio.sleep(0.003)

        async def read() -> dict:
            return replies.pop(0)

        rig.read = read
        while replies:
            await rig.poll()
        deliver_mqtt_report(
            rig.coordinator, rig.device, power=57, outlet_state=None, reported_at=made_at
        )
        state = rig.coordinator.get_state(rig.device_id)["state"]
        assert (state["state"], state["power"]) == ("closed", power)

    asyncio.run(run())


@pytest.mark.parametrize(
    "why",
    [
        "made during the read",
        "hub's clock set ahead",
        "read answered from an older report",
    ],
)
def test_report_is_not_taken_for_older_than_a_read_without_proof(why: str) -> None:
    """Then the latest to arrive counts, as for reports among themselves."""

    async def run() -> None:
        rig = Rig()
        report = rig.make_report("open")

        async def read() -> dict:
            made_at = datetime.now(UTC) - timedelta(minutes=10)
            return {"state": "closed", "reportAt": made_at.isoformat()}

        if why.startswith("read answered"):
            rig.read = read
        await asyncio.sleep(0.003)
        poll = asyncio.ensure_future(rig.poll())
        await rig.sent("read")
        if why in ("made during the read", "hub's clock set ahead"):
            report = rig.make_report("open")
        await poll
        if why.startswith("hub's clock"):
            rig.ahead = timedelta(seconds=5)
            await rig.coordinator._client.get_devices()
        rig.deliver(report)
        assert rig.entity.is_on is True

    asyncio.run(run())


def test_late_alert_shows_although_the_leak_sensor_was_read_since() -> None:
    """The hub answers for a sleeping sensor, from a report that can be older."""

    async def run() -> None:
        rig = Rig()
        sensor = make_device(device_type="LeakSensor", model="YS7903-UC")
        rig.coordinator._devices[sensor.device_id] = sensor
        rig.coordinator._states[sensor.device_id] = {"online": True, "state": "normal"}
        rig.read_state = "normal"
        alert = DeviceEvent.from_payload(
            {
                "deviceId": sensor.device_id,
                "event": "LeakSensor.Alert",
                "time": _ms(datetime.now(UTC)),
                "data": {"state": "alert"},
            }
        )
        await asyncio.sleep(0.003)
        await rig.coordinator._async_update_data()
        assert rig.calls == ["read"]
        rig.deliver(alert)
        state = rig.coordinator.get_state(sensor.device_id)["state"]
        assert state in ("alert", {"state": "alert"})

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
        rig.script = [rig.busy("open", age=age), {"state": "open"}]
        await rig.entity.async_turn_on()
        assert rig.calls == ["open"] * writes

    asyncio.run(run())


def test_report_from_before_the_command_does_not_stop_the_retry() -> None:
    """The hub's clock is only known to within the 200 ms that a reply took.

    A report from 100 ms before ON can then look like one from after it.
    """

    async def run() -> None:
        rig = Rig(clock=HubClock())
        slow_reply = rig.hold_reply(0)
        poll = asyncio.ensure_future(rig.poll())
        await asyncio.sleep(0.2)
        slow_reply.set()
        await poll
        rig.script = [rig.busy("open", age=0.1), {"state": "open"}]
        await rig.entity.async_turn_on()
        assert rig.calls == ["read", "open", "open"]

    asyncio.run(run())


def test_report_does_not_stop_the_retry_if_the_hub_clock_was_set() -> None:
    """A report from 5 s before ON looks new, as the hub's clock was set 5 s ahead."""

    async def run() -> None:
        rig = Rig()

        def busy() -> Exception:
            rig.report("open")
            rig.ahead = timedelta(seconds=5)  # The 000201 shows the clock change.
            return BUSY

        rig.script = [busy, {"state": "open"}]
        await rig.entity.async_turn_on()
        assert rig.calls == ["open", "open"]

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


def test_quick_off_is_confirmed_although_the_reply_to_on_came_first() -> None:
    """ON's MQTT event, a few milliseconds older than the reply, then adds nothing."""

    async def run() -> None:
        rig = Rig()
        off_sent = asyncio.Event()
        reports: list[DeviceEvent] = []

        async def on() -> dict:
            await off_sent.wait()
            await asyncio.sleep(0.003)
            reports.append(rig.make_report("open", event="setState"))
            await asyncio.sleep(0.003)
            return {"state": "open"}

        async def off() -> Exception:
            off_sent.set()
            await first
            rig.deliver(reports[0])
            rig.report("closed")
            return BUSY

        rig.script = [on, off]
        first = asyncio.ensure_future(rig.entity.async_turn_on())
        await rig.sent("open")
        await rig.entity.async_turn_off()
        assert rig.calls == ["open", "closed"]
        assert rig.entity.is_on is False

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


@pytest.mark.parametrize("event", ["StatusChange", "setState"])
def test_third_quick_press_is_not_confirmed_by_reordered_reports(event: str) -> None:
    """ON, OFF, ON: the reports of the first two arrive in the wrong order."""

    async def run() -> None:
        rig = Rig()
        last_done = asyncio.Event()

        async def slow() -> dict:
            await last_done.wait()
            return {}

        async def third() -> Exception:
            on = rig.make_report("open", event=event)
            await asyncio.sleep(0.003)
            rig.report("closed", event=event)
            rig.deliver(on, late=True)
            return BUSY

        rig.script = [slow, slow, third, {"state": "open"}]
        first = asyncio.ensure_future(rig.entity.async_turn_on())
        await rig.sent("open")
        second = asyncio.ensure_future(rig.entity.async_turn_off())
        await rig.sent("open", "closed")
        await rig.entity.async_turn_on()
        last_done.set()
        await asyncio.gather(first, second)
        assert rig.calls == ["open", "closed", "open", "open"]
        assert rig.entity.is_on is True

    asyncio.run(run())


def test_command_keeps_its_answer_after_an_opposite_one_went_out() -> None:
    """ON gets 000201, and OFF is sent. The outlet's answer that it is on is ON's."""

    async def run() -> None:
        rig = Rig()
        off_sent = asyncio.Event()

        async def on() -> Exception:
            await off_sent.wait()
            rig.report("open", event="setState")
            return BUSY

        async def off() -> dict:
            off_sent.set()
            await first
            return {"state": "closed"}

        rig.script = [on, off]
        first = asyncio.ensure_future(rig.entity.async_turn_on())
        await rig.sent("open")
        await rig.entity.async_turn_off()
        assert rig.calls == ["open", "closed"]
        assert rig.entity.is_on is False

    asyncio.run(run())


@pytest.mark.parametrize("state", ["closed", "open"])
@pytest.mark.parametrize("answered", ["before the second goes out", "after that"])
def test_command_does_not_take_the_answer_to_an_equal_one_for_its_own(
    state: str, answered: str
) -> None:
    """ON twice, overlapping, and the first gets 000201.

    An answer from before the second goes out is the first's, which then succeeds.
    After that it can be the second's: the first fails, and the switch shows on.
    """

    async def run() -> None:
        rig = Rig(state)
        first_arrived, second_done = asyncio.Event(), asyncio.Event()

        async def first_on() -> Exception:
            if answered == "before the second goes out":
                rig.report("open", event="setState")
            first_arrived.set()
            await second_done.wait()
            return BUSY

        def second_on() -> dict:
            rig.report("open", event="setState")
            return {"state": "open"}

        rig.script = [first_on, second_on]
        first = asyncio.ensure_future(rig.entity.async_turn_on())
        await first_arrived.wait()
        await asyncio.sleep(0.003)
        await rig.entity.async_turn_on()
        second_done.set()
        if answered == "before the second goes out":
            await first
        else:
            with pytest.raises(ApiError, match="000201"):
                await first
        assert rig.calls == ["open", "open"]
        assert rig.entity.is_on is True
        assert rig.online is True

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
        rig.script = [rig.busy("open"), {"state": "open"}]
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

        rig.script = [busy, {"state": "open"}]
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

        rig.script = [busy_during_a_poll, {"state": "open"}]
        await rig.entity.async_turn_on()
        assert rig.calls == ["open", "read", "open"]

    asyncio.run(run())


def test_last_attempt_waits_for_the_late_report_too() -> None:
    """The report comes after the 000201, also when no retry is left."""

    async def run() -> None:
        rig = Rig()
        rig.coordinator._live_reads_failing.add(rig.device_id)
        rig.coordinator._note_poll_failure(rig.device_id)
        rig.script = [BUSY, BUSY, rig.busy("open", late=True)]
        await rig.entity.async_turn_on()
        # It answers again, so polling doesn't wait any longer.
        assert not rig.coordinator._live_reads_failing
        assert not rig.coordinator._poll_backed_off(rig.device_id)
        assert rig.calls == ["open"] * 3
        assert rig.entity.is_on is True
        assert rig.online is True

    asyncio.run(run())


def test_silent_outlet_fails_and_goes_offline() -> None:
    """Without any report, 000201 on every attempt is a failure as before."""

    async def run() -> None:
        rig = Rig()
        rig.script = [{"state": "closed"}, BUSY, BUSY, BUSY]
        await rig.entity.async_turn_off()
        await asyncio.sleep(0.08)
        with pytest.raises(ApiError):
            await rig.entity.async_turn_on()
        assert rig.online is False
        # A read would hold up those of the other devices for nothing.
        await asyncio.sleep(0.08)
        assert rig.calls == ["closed", "read", "open", "open", "open"]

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


def test_unanswered_command_waits_for_the_older_one_before_its_read() -> None:
    """OFF is accepted without an answer while ON is still in progress."""

    async def run() -> None:
        rig = Rig("open")
        off_done = asyncio.Event()

        async def slow() -> dict:
            await off_done.wait()
            return {}

        rig.script = [slow, {}]
        first = asyncio.ensure_future(rig.entity.async_turn_on())
        await rig.sent("open")
        await rig.entity.async_turn_off()
        assert rig.calls == ["open", "closed"]
        off_done.set()
        await first
        await asyncio.sleep(0.08)
        assert rig.calls == ["open", "closed", "read"]

    asyncio.run(run())


def test_command_during_an_immediate_read_leaves_one_read_for_later() -> None:
    """ON is accepted without an answer and read; OFF is done before that ends."""

    async def run() -> None:
        rig = Rig()
        rig.script = [{}, {"state": "closed"}]
        release = rig.hold_reply(1)
        first = asyncio.ensure_future(rig.entity.async_turn_on())
        await rig.sent("open", "read")
        await rig.entity.async_turn_off()
        release.set()
        await first
        await asyncio.sleep(0.1)
        assert rig.calls == ["open", "read", "closed", "read"]

    asyncio.run(run())


@pytest.mark.parametrize("ending", ["timeout", "cancelled"])
def test_outlet_is_read_when_the_command_may_have_worked(ending: str) -> None:
    """Nothing shows what became of ON; the read tells."""

    async def run() -> None:
        rig = Rig()

        async def no_answer() -> Exception:
            if ending == "cancelled":
                command.cancel()
            return TimeoutError()

        rig.script = [no_answer, no_answer]
        command = asyncio.ensure_future(rig.entity.async_turn_on())
        with pytest.raises((TimeoutError, asyncio.CancelledError)):
            await command
        rig.read_state = "open"
        await asyncio.sleep(0.08)
        assert rig.calls[-1] == "read"
        assert rig.entity.is_on is True

    asyncio.run(run())


def test_outlet_is_read_when_only_the_resend_was_refused() -> None:
    """The hub never answered the first ON, so that one may still have worked."""

    async def run() -> None:
        rig = Rig()
        rig.script = [TimeoutError(), REJECTED]
        with pytest.raises(ApiError):
            await rig.entity.async_turn_on()
        assert rig.calls == ["open", "read", "open"]
        rig.read_state = "open"
        await asyncio.sleep(0.08)
        assert rig.calls == ["open", "read", "open", "read"]
        assert rig.entity.is_on is True

    asyncio.run(run())


def test_no_read_after_a_command_that_was_never_sent() -> None:
    """Without a connection to the hub, ON can't have changed anything."""

    async def run() -> None:
        rig = Rig()
        rig.connected = False
        with pytest.raises(TimeoutError):
            await rig.entity.async_turn_on()
        rig.connected = True
        await asyncio.sleep(0.08)
        assert rig.calls == []

    asyncio.run(run())


def test_command_drops_a_read_that_waits_for_its_turn() -> None:
    """The delay is over, but another device is being read: nothing went out yet."""

    async def run() -> None:
        rig = Rig()
        rig.script = [{"state": "open"}, {"state": "closed"}]
        async with rig.coordinator._live_read_lock:
            await rig.entity.async_turn_on()
            await asyncio.sleep(0.05)
            _ticket, read = rig.coordinator._delayed_reads[rig.device_id]
            command = asyncio.ensure_future(rig.entity.async_turn_off())
            await rig.sent("open", "closed")
            assert read.cancelled()
        await command
        assert rig.calls == ["open", "closed"]
        await asyncio.sleep(0.08)
        assert rig.calls == ["open", "closed", "read"]

    asyncio.run(run())


def test_command_during_the_read_stops_its_retries() -> None:
    """The read that follows OFF replaces them."""

    async def run() -> None:
        rig = Rig()
        answers = [BUSY]

        async def read() -> dict:
            if answers:
                raise answers.pop()
            return {"state": "closed", "power": 0}

        rig.read = read
        rig.script = [{"state": "open"}, {"state": "closed"}]
        release = rig.hold_reply(1)
        await rig.entity.async_turn_on()
        await rig.sent("open", "read")
        await rig.entity.async_turn_off()
        release.set()
        await asyncio.sleep(0.1)
        assert rig.calls == ["open", "read", "closed", "read"]

    asyncio.run(run())


def test_command_during_the_read_leaves_the_read_to_finish() -> None:
    """The hub is busy with the read either way, so other reads must wait for it."""

    async def run() -> None:
        rig = Rig()
        rig.read_state = "open"
        rig.script = [{"state": "open"}, {"state": "closed"}]
        release = rig.hold_reply(1)
        await rig.entity.async_turn_on()
        await rig.sent("open", "read")
        await rig.entity.async_turn_off()
        rig.read_state = "closed"
        poll = asyncio.ensure_future(rig.poll())
        await asyncio.sleep(0.01)
        assert rig.calls == ["open", "read", "closed"]
        assert rig.entity.is_on is False
        release.set()
        await poll
        assert rig.calls[:4] == ["open", "read", "closed", "read"]
        assert [state for state, _ in itertools.groupby(rig.shown)] == [True, False]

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
            rig.script = [{"state": "open"}]
            await rig.entity.async_turn_on()
            _ticket, read = rig.coordinator._delayed_reads[rig.device_id]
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
            rig.script = [{"state": "open"}]
            await rig.entity.async_turn_on()
            _ticket, read = rig.coordinator._delayed_reads[rig.device_id]
            await rig.coordinator.async_shutdown()
            await asyncio.sleep(0)
            assert read.cancelled()
        assert rig.coordinator._delayed_reads == {}
        await asyncio.sleep(0.08)
        assert rig.calls == ["open"]

    asyncio.run(run())

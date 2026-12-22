"""Tests for fast outlet switching: instant state, no immediate read-back."""

from __future__ import annotations

import asyncio
import itertools
from types import SimpleNamespace

import pytest
from yolink_test_helpers import make_coordinator, make_device

import custom_components.yolocal.coordinator as coordinator_module
import custom_components.yolocal.switch as switch_module
from custom_components.yolocal.api.client import ApiError
from custom_components.yolocal.api.mqtt import DeviceEvent
from custom_components.yolocal.switch import YoLocalSwitch

BUSY = ApiError("000201", "Cannot connect to the device", "Outlet.setState")


class Rig:
    """An outlet switch on a coordinator with a scripted hub."""

    def __init__(self, state: str = "closed") -> None:
        self.coordinator = make_coordinator()
        self.device = make_device(device_type="Outlet", display_type="Outlet")
        self.coordinator._devices[self.device.device_id] = self.device
        self.coordinator._states[self.device.device_id] = {"state": {"state": state}}
        self.coordinator.hass.async_create_background_task = (
            lambda coro, _name: asyncio.get_running_loop().create_task(coro)
        )
        self.entity = YoLocalSwitch(self.coordinator, self.device)
        self.coordinator.register_device_event_listener(
            self.device.device_id, self.entity._handle_device_event
        )
        self.written: list[bool | None] = []
        self.entity.async_write_ha_state = lambda: self.written.append(self.entity.is_on)
        self.calls: list[str] = []
        self.msgids = itertools.count()
        self.read_state = state

        async def get_state(_device):
            self.calls.append("read")
            return {"state": {"state": self.read_state}}

        async def set_state(_device, params):
            self.calls.append(params["state"])
            return {}

        self.coordinator._client = SimpleNamespace(set_state=set_state, get_state=get_state)

    def report(self, state: str) -> None:
        """Deliver the outlet's own report over MQTT."""
        self.coordinator._on_device_event(
            DeviceEvent.from_payload(
                {
                    "deviceId": self.device.device_id,
                    "event": "Outlet.StatusChange",
                    "msgid": f"report-{next(self.msgids)}",
                    "data": {"state": state, "loraInfo": {"signal": 0}},
                }
            )
        )


@pytest.fixture(autouse=True)
def fast_timers(monkeypatch):
    """Shorten the waits."""
    monkeypatch.setattr(switch_module, "READ_DELAY", 0.02)
    real_sleep = asyncio.sleep
    fake = SimpleNamespace(**{k: getattr(asyncio, k) for k in dir(asyncio)})
    fake.sleep = lambda delay: real_sleep(0.01 if delay >= 1 else delay)
    monkeypatch.setattr(coordinator_module, "asyncio", fake)


def test_shows_request_at_once_and_reads_only_later() -> None:
    """The report confirms the command; the read that brings the power comes later."""

    async def run() -> None:
        rig = Rig()
        await rig.entity.async_turn_on()
        assert rig.written == [True]
        rig.report("open")
        assert rig.calls == ["open"]
        assert rig.entity._requested is None
        assert rig.entity.is_on is True
        rig.read_state = "open"
        await asyncio.sleep(0.08)
        assert rig.calls == ["open", "read"]
        assert rig.entity.is_on is True

    asyncio.run(run())


def test_unrelated_update_keeps_pending_state() -> None:
    """A coordinator update for another device must not flip the switch back."""

    async def run() -> None:
        rig = Rig()
        await rig.entity.async_turn_on()
        rig.entity._handle_coordinator_update()
        assert rig.entity.is_on is True
        await rig.entity.async_will_remove_from_hass()

    asyncio.run(run())


@pytest.mark.parametrize("actual", ["open", "closed"])
def test_reads_real_state_when_no_report_arrives(actual: str) -> None:
    """Without MQTT the real state is read and shown."""

    async def run() -> None:
        rig = Rig()
        rig.read_state = actual
        await rig.entity.async_turn_on()
        await asyncio.sleep(0.08)
        assert rig.calls == ["open", "read"]
        assert rig.entity.is_on is (actual == "open")
        assert rig.entity._requested is None

    asyncio.run(run())


def test_failed_command_reverts_and_raises() -> None:
    """A rejected command must not leave a wrong state behind."""

    async def run() -> None:
        rig = Rig()

        async def set_state(_device, _params):
            raise ApiError("010203", "Method is not supported", "Outlet.setState")

        rig.coordinator._client.set_state = set_state
        with pytest.raises(ApiError):
            await rig.entity.async_turn_on()
        assert rig.entity.is_on is False
        assert rig.entity._confirm_task is None

    asyncio.run(run())


def test_busy_outlet_report_prevents_resend() -> None:
    """000201 followed by the outlet's report is a success, not a retry."""

    async def run() -> None:
        rig = Rig()

        async def set_state(_device, params):
            rig.calls.append(params["state"])
            asyncio.get_running_loop().call_soon(rig.report, params["state"])
            raise BUSY

        rig.coordinator._client.set_state = set_state
        await rig.entity.async_turn_on()
        assert rig.calls == ["open"]
        assert rig.entity.is_on is True
        assert rig.entity._requested is None
        await rig.entity.async_will_remove_from_hass()

    asyncio.run(run())


def test_busy_outlet_is_retried_when_state_already_matched() -> None:
    """A cached state that already matched proves nothing, so retry."""

    async def run() -> None:
        rig = Rig(state="open")

        async def set_state(_device, params):
            rig.calls.append(params["state"])
            if len(rig.calls) == 1:
                raise BUSY
            return {}

        rig.coordinator._client.set_state = set_state
        await rig.entity.async_turn_on()
        assert rig.calls == ["open", "open"]
        await rig.entity.async_will_remove_from_hass()

    asyncio.run(run())


def test_poll_reply_during_the_pause_does_not_prevent_the_retry() -> None:
    """Only the outlet's own report counts: a read may predate the delivery."""

    async def run() -> None:
        rig = Rig()

        async def set_state(_device, params):
            rig.calls.append(params["state"])
            if len(rig.calls) == 1:
                asyncio.get_running_loop().call_soon(
                    lambda: asyncio.ensure_future(
                        rig.coordinator.async_read_back(rig.device.device_id)
                    )
                )
                raise BUSY
            return {}

        rig.read_state = "open"
        rig.coordinator._client.set_state = set_state
        await rig.entity.async_turn_on()
        assert rig.calls == ["open", "read", "open"]
        await rig.entity.async_will_remove_from_hass()

    asyncio.run(run())


def test_newer_command_owns_the_pending_state() -> None:
    """The late failure and report of an older command must not win."""

    async def run() -> None:
        rig = Rig()
        gate = asyncio.Event()

        async def set_state(_device, params):
            rig.calls.append(params["state"])
            if params["state"] == "open":
                await gate.wait()
                raise ApiError("010203", "failed", "Outlet.setState")
            return {}

        rig.coordinator._client.set_state = set_state
        older = asyncio.create_task(rig.entity.async_turn_on())
        await asyncio.sleep(0)
        await rig.entity.async_turn_off()
        rig.report("open")
        assert rig.entity.is_on is False
        gate.set()
        with pytest.raises(ApiError):
            await older
        assert rig.entity.is_on is False
        rig.report("closed")
        assert rig.entity._requested is None

    asyncio.run(run())


def test_quick_off_after_on_is_not_confirmed_by_the_old_state() -> None:
    """Another device's update must not settle a request the cache already matched."""

    async def run() -> None:
        rig = Rig(state="closed")
        rig.read_state = "closed"
        await rig.entity.async_turn_on()
        await rig.entity.async_turn_off()
        rig.entity._handle_coordinator_update()  # e.g. a door sensor reported
        rig.report("open")  # the first command's late report
        assert rig.entity.is_on is False
        await asyncio.sleep(0.08)  # the second report is lost: the outlet is read
        assert rig.calls == ["open", "closed", "read"]
        assert rig.entity.is_on is False

    asyncio.run(run())


def test_failed_command_after_an_unconfirmed_one_reads_the_outlet() -> None:
    """The cached state predates the first command, so it is not trusted."""

    async def run() -> None:
        rig = Rig(state="closed")
        rig.read_state = "open"
        await rig.entity.async_turn_on()

        async def set_state(_device, _params):
            raise ApiError("010203", "failed", "Outlet.setState")

        rig.coordinator._client.set_state = set_state
        with pytest.raises(ApiError):
            await rig.entity.async_turn_off()
        await asyncio.sleep(0.08)
        assert rig.calls == ["open", "read"]
        assert rig.entity.is_on is True

    asyncio.run(run())


def test_report_during_the_last_attempt_is_a_success() -> None:
    """The outlet reported the change, so 000201 on the final try is no failure."""

    async def run() -> None:
        rig = Rig()

        async def set_state(_device, params):
            rig.calls.append(params["state"])
            if len(rig.calls) == 3:
                rig.report("open")
            raise BUSY

        rig.coordinator._client.set_state = set_state
        await rig.entity.async_turn_on()
        assert rig.calls == ["open"] * 3
        assert rig.entity.is_on is True
        assert rig.coordinator.get_state(rig.device.device_id).get("online") is True

    asyncio.run(run())


def test_report_of_an_unchanged_state_does_not_prevent_the_retry() -> None:
    """A periodic report of the state the outlet already had proves nothing."""

    async def run() -> None:
        rig = Rig(state="open")

        async def set_state(_device, params):
            rig.calls.append(params["state"])
            if len(rig.calls) == 1:
                rig.report("open")
                raise BUSY
            return {}

        rig.coordinator._client.set_state = set_state
        await rig.entity.async_turn_on()
        assert rig.calls == ["open", "open"]
        await rig.entity.async_will_remove_from_hass()

    asyncio.run(run())

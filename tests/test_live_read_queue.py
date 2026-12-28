"""Live-read queue: ordering, refresh and shutdown, offline deadlines, the shared lock.

The hub answers getState for outlets and water meter controllers over the radio,
one query at a time, and sensors from its report cache. These tests cover how
the coordinator keeps those reads from delaying or overwriting other updates.
Every read takes a ticket when it is queued; whatever path issued it (polling,
discovery or a command), its reply is applied only under that ticket.
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from time import monotonic
from types import SimpleNamespace

import aiohttp
import pytest
from test_api_client import FakeApiResponse, FakeSession, FakeTokenManager
from yolink_test_helpers import (
    deliver_mqtt_report,
    make_coordinator,
    make_device,
    make_device_id,
    make_hub_clock,
    refresh_states,
    run_background_tasks,
)

from custom_components.yolocal.api.client import ApiError, HubClock, YoLinkClient
from custom_components.yolocal.api.device import Device
from custom_components.yolocal.api.mqtt import DeviceEvent
from custom_components.yolocal.coordinator import _CommandEvidence, create_coordinator
from custom_components.yolocal.entity import YoLocalEntity
from custom_components.yolocal.sensor import YoLocalBatterySensor

# The tests patch asyncio.sleep (the coordinator's retry delay); scenarios that
# must hand control to other tasks use the real one.
_yield = asyncio.sleep
CAPTURES = Path(__file__).parents[1] / "captures/devices"
UNREACHABLE = ApiError("000201", "Cannot connect to the device", "Outlet.getState")
BUSY = ApiError("020104", "Device is busy, try again later.", "Outlet.getState")


def _pin_clock(monkeypatch, start: datetime) -> list[datetime]:
    """Pin the coordinator clock; the returned one-item list holds the current time."""
    clock = [start]
    monkeypatch.setattr(
        "custom_components.yolocal.coordinator.dt_util.utcnow", lambda: clock[0]
    )

    async def no_sleep(_delay: float) -> None:
        return None

    monkeypatch.setattr("custom_components.yolocal.coordinator.asyncio.sleep", no_sleep)
    return clock


async def _let_tasks_run() -> None:
    for _ in range(20):
        await _yield(0)


def _outlet(label: str = "outlet") -> Device:
    return make_device(device_id=make_device_id(label), device_type="Outlet", model="YS6614-UC")


def _leak_sensor() -> Device:
    return make_device(
        device_id=make_device_id("leak"), device_type="LeakSensor", model="YS7903-UC"
    )


def _record_notifications(coordinator) -> list[dict]:
    notified: list[dict] = []
    original_notify = coordinator.async_set_updated_data

    def record_notify(data: dict) -> None:
        notified.append(data)
        original_notify(data)

    coordinator.async_set_updated_data = record_notify
    return notified


def _outlet_read_echo(outlet: Device, state: str) -> DeviceEvent:
    """The hub's MQTT copy of its reply to an Outlet getState (as in Outlet-1/mqtt_0032)."""
    return DeviceEvent.from_payload(
        {
            "deviceId": outlet.device_id,
            "event": "Outlet.getState",
            "msgid": "1794014372441",
            "time": int(datetime.now(UTC).timestamp() * 1000),
            "data": {"state": state, "power": 755, "watt": 14040},
        }
    )


# --- Ordering: a reply never replaces a newer update -------------------------


def test_timestamp_free_read_does_not_overwrite_a_newer_mqtt_event(monkeypatch) -> None:
    """An outlet report that arrives while its read is in flight wins over that read."""
    now = datetime.now(UTC)
    _pin_clock(monkeypatch, now)
    coordinator = make_coordinator()
    outlet = _outlet()
    coordinator._devices[outlet.device_id] = outlet
    coordinator._states[outlet.device_id] = {
        "online": True,
        "lastContactAt": now.isoformat(),
        "state": {"state": "open", "power": 1},
    }
    report_during_read = True

    async def get_state(_device: Device) -> dict[str, object]:
        if report_during_read:
            deliver_mqtt_report(coordinator, outlet, reported_at=now, power=99)
        return {"state": {"state": "open", "power": 5}}

    coordinator._client = SimpleNamespace(get_state=get_state, host="127.0.0.1")

    refreshed = asyncio.run(refresh_states(coordinator))
    assert refreshed[outlet.device_id]["state"]["power"] == 99

    report_during_read = False
    refreshed = asyncio.run(refresh_states(coordinator))
    assert refreshed[outlet.device_id]["state"]["power"] == 5


@pytest.mark.parametrize("echo", ["before the reply", "after the reply"])
def test_read_echo_does_not_undo_a_status_change_that_arrived_during_the_read(
    monkeypatch, echo: str
) -> None:
    """The hub's MQTT copy of an outlet read is not applied.

    The outlet is switched off at its button while a poll is in flight. Its
    reply, and the hub's MQTT echo of it (Outlet-1/mqtt_0032), still show it on.
    The reply is ordered against the switch-off; the echo, whether it comes just
    before the HTTP reply or after it, is ignored.
    """
    _pin_clock(monkeypatch, datetime.now(UTC))
    coordinator = make_coordinator()
    outlet = _outlet()
    coordinator._devices[outlet.device_id] = outlet
    coordinator._states[outlet.device_id] = {"online": True, "state": {"state": "open"}}

    async def get_state(_device: Device) -> dict[str, object]:
        coordinator._on_device_event(
            DeviceEvent.from_payload(
                {
                    "deviceId": outlet.device_id,
                    "event": "Outlet.StatusChange",
                    "msgid": "1794014376091",
                    "time": int(datetime.now(UTC).timestamp() * 1000),
                    "data": {"loraInfo": {"signal": 0}, "state": "close"},
                }
            )
        )
        if echo == "before the reply":
            coordinator._on_device_event(_outlet_read_echo(outlet, "open"))
        return {"state": "open", "power": 755, "watt": 14040}

    coordinator._client = SimpleNamespace(get_state=get_state, host="127.0.0.1")
    asyncio.run(refresh_states(coordinator))
    if echo == "after the reply":
        coordinator._on_device_event(_outlet_read_echo(outlet, "open"))

    assert coordinator._state_command_value(
        coordinator.get_state(outlet.device_id), "state"
    ) == "close"


def test_late_read_echo_does_not_undo_a_newer_update(monkeypatch) -> None:
    """An echo can't be matched to its read, so a late one is ignored as well.

    A poll reads the outlet on, without an echo yet. The outlet is then switched
    off at its button, and the next read fails; while it is in flight, the first
    read's echo (on) arrives. The outlet still shows off.
    """
    _pin_clock(monkeypatch, datetime.now(UTC))
    coordinator = make_coordinator()
    outlet = _outlet()
    coordinator._devices[outlet.device_id] = outlet
    coordinator._states[outlet.device_id] = {"online": True, "state": {"state": "open"}}
    reads = 0

    async def get_state(_device: Device) -> dict[str, object]:
        nonlocal reads
        reads += 1
        if reads == 1:
            return {"state": "open", "power": 755, "watt": 14040}
        coordinator._on_device_event(_outlet_read_echo(outlet, "open"))
        raise UNREACHABLE

    coordinator._client = SimpleNamespace(get_state=get_state, host="127.0.0.1")
    asyncio.run(refresh_states(coordinator))
    coordinator._on_device_event(
        DeviceEvent.from_payload(
            {
                "deviceId": outlet.device_id,
                "event": "Outlet.StatusChange",
                "msgid": "1794014376091",
                "time": int(datetime.now(UTC).timestamp() * 1000),
                "data": {"loraInfo": {"signal": 0}, "state": "close"},
            }
        )
    )
    asyncio.run(refresh_states(coordinator))

    assert reads > 1  # The second read was sent (and retried).
    assert coordinator._state_command_value(
        coordinator.get_state(outlet.device_id), "state"
    ) == "close"


def test_reply_to_a_later_read_is_kept_over_an_earlier_reply_applied_late(
    monkeypatch,
) -> None:
    """A refresh applies its cached reads together, once the slowest is back.

    The siren's poll reply (normal) waits there for a slow sensor while the
    siren is switched on and the command's follow-up read is sent. The poll
    reply is applied first, but it answers an earlier read, so the follow-up
    reply (alert) still applies.
    """
    _pin_clock(monkeypatch, datetime.now(UTC))
    coordinator = make_coordinator()
    siren = make_device(
        device_id=make_device_id("siren"), device_type="Siren", model="YS7104-UC"
    )
    sensor = _leak_sensor()
    coordinator._devices[siren.device_id] = siren
    coordinator._devices[sensor.device_id] = sensor
    coordinator._states[siren.device_id] = {"online": True, "state": "normal"}

    async def scenario() -> None:
        polled = asyncio.Event()
        release_sensor = asyncio.Event()
        follow_up_sent = asyncio.Event()
        release_follow_up = asyncio.Event()
        siren_reads = 0

        async def get_state(device: Device) -> dict[str, object]:
            nonlocal siren_reads
            if device.device_id == sensor.device_id:
                await release_sensor.wait()
                return {"state": "normal"}
            siren_reads += 1
            if siren_reads == 1:
                polled.set()
                return {"state": "normal"}
            follow_up_sent.set()
            await release_follow_up.wait()
            return {"state": "alert"}

        async def set_state(_device: Device, _params: dict) -> dict:
            return {}

        coordinator._client = SimpleNamespace(
            get_state=get_state, set_state=set_state, host="127.0.0.1"
        )
        refresh = asyncio.ensure_future(coordinator._async_update_data())
        await asyncio.wait_for(polled.wait(), timeout=1)
        command = asyncio.ensure_future(
            coordinator.async_send_command(siren.device_id, {"state": {"alarm": True}})
        )
        await asyncio.wait_for(follow_up_sent.wait(), timeout=1)
        release_sensor.set()
        await asyncio.wait_for(refresh, timeout=1)
        assert coordinator.get_state(siren.device_id)["state"] == "normal"
        release_follow_up.set()
        await asyncio.wait_for(command, timeout=1)

    asyncio.run(scenario())

    assert coordinator.get_state(siren.device_id)["state"] == "alert"


@pytest.mark.parametrize("reply", ["unreachable", "transport error", "timestamp-free"])
def test_discovery_read_keeps_newer_mqtt_state(monkeypatch, reply: str) -> None:
    """A discovered outlet's initial read cannot clear or replace an MQTT update.

    The report arrives while the initial read is in flight; whether that read
    fails or returns a reply without a report time, the report is kept.
    """
    now = datetime.now(UTC)
    _pin_clock(monkeypatch, now)
    coordinator = make_coordinator()
    outlet = _outlet()

    async def get_devices() -> list[Device]:
        return [outlet]

    async def get_state(_device: Device) -> dict[str, object]:
        deliver_mqtt_report(coordinator, outlet, reported_at=now, power=99)
        if reply == "unreachable":
            raise UNREACHABLE
        if reply == "transport error":
            raise TimeoutError
        return {"state": {"state": "open", "power": 5}}

    coordinator._client = SimpleNamespace(
        get_devices=get_devices, get_state=get_state, host="127.0.0.1"
    )

    assert asyncio.run(coordinator._async_refresh_devices()) is True

    state = coordinator.get_state(outlet.device_id)
    assert state["online"] is True
    assert state["state"]["power"] == 99


def test_timestamp_free_command_readback_keeps_newer_mqtt_state(monkeypatch) -> None:
    """The read after a command cannot replace an MQTT report that arrived during it."""
    now = datetime.now(UTC)
    _pin_clock(monkeypatch, now)
    coordinator = make_coordinator()
    outlet = _outlet()
    coordinator._devices[outlet.device_id] = outlet
    coordinator._states[outlet.device_id] = {
        "online": True,
        "state": {"state": "open", "power": 1},
    }

    async def set_state(_device: Device, _params: dict) -> dict:
        return {}

    async def get_state(_device: Device) -> dict[str, object]:
        deliver_mqtt_report(coordinator, outlet, reported_at=now, power=99, outlet_state="close")
        return {"state": {"state": "open", "power": 5}}

    coordinator._client = SimpleNamespace(
        get_state=get_state, set_state=set_state, host="127.0.0.1"
    )

    asyncio.run(coordinator.async_send_command(outlet.device_id, {"state": "close"}))

    state = coordinator.get_state(outlet.device_id)["state"]
    assert state == {"power": 99, "state": "close", "watt": 0}


@pytest.mark.parametrize("readback", ["timestamp-free", "unreachable"])
def test_transport_recovery_does_not_resend_a_command_mqtt_already_shows(
    monkeypatch, readback: str
) -> None:
    """After a setState timeout, the newest state decides whether to send it again.

    MQTT reports the requested state while the follow-up read is in flight. That
    read then returns an older, timestamp-free state or fails; either way the
    report is kept and the command is not sent a second time.
    """
    now = datetime.now(UTC)
    _pin_clock(monkeypatch, now)
    coordinator = make_coordinator()
    outlet = _outlet()
    coordinator._devices[outlet.device_id] = outlet
    coordinator._states[outlet.device_id] = {
        "online": True,
        "state": {"state": "open", "power": 1},
    }
    commands: list[dict] = []
    reads = 0

    async def set_state(_device: Device, params: dict) -> dict:
        commands.append(params)
        if len(commands) == 1:
            raise TimeoutError
        return {}

    async def get_state(_device: Device) -> dict[str, object]:
        nonlocal reads
        reads += 1
        if reads == 1:
            deliver_mqtt_report(
                coordinator,
                outlet,
                reported_at=now + timedelta(seconds=1),
                power=2,
                outlet_state="close",
            )
            if readback == "unreachable":
                raise UNREACHABLE
            return {"state": {"state": "open", "power": 1}}
        return {"state": {"state": "close", "power": 2}}

    coordinator._client = SimpleNamespace(
        get_state=get_state,
        set_state=set_state,
        switch_host=lambda: None,
        host="127.0.0.1",
    )

    asyncio.run(coordinator.async_send_command(outlet.device_id, {"state": "close"}))

    assert commands == [{"state": "close"}]
    assert coordinator.get_state(outlet.device_id)["state"]["state"] == "close"


# --- Refresh and shutdown never wait for the radio queue ---------------------


def test_refresh_applies_cached_reads_without_waiting_for_live_reads(monkeypatch) -> None:
    """A refresh returns with sensor updates applied while an outlet read is in flight.

    The live lane then applies and announces the outlet's result on its own.
    """
    now = datetime.now(UTC)
    _pin_clock(monkeypatch, now)
    coordinator = make_coordinator()
    run_background_tasks(coordinator)
    outlet = _outlet()
    sensor = _leak_sensor()
    coordinator._devices[outlet.device_id] = outlet
    coordinator._devices[sensor.device_id] = sensor
    coordinator._states[outlet.device_id] = {"online": True, "state": {}}
    coordinator._states[sensor.device_id] = {"online": True}
    notified = _record_notifications(coordinator)

    async def scenario() -> None:
        release_outlet = asyncio.Event()

        async def get_state(device: Device) -> dict[str, object]:
            if device.device_id == outlet.device_id:
                await release_outlet.wait()
                return {"state": {"state": "open", "power": 7}}
            return {"state": "normal", "reportAt": now.isoformat()}

        coordinator._client = SimpleNamespace(get_state=get_state, host="127.0.0.1")

        refreshed = await asyncio.wait_for(coordinator._async_update_data(), timeout=1)

        assert refreshed[sensor.device_id]["state"] == "normal"
        assert refreshed[outlet.device_id]["state"] == {}
        lane = coordinator._live_lane
        assert coordinator._live_lane_running()
        release_outlet.set()
        await lane
        assert coordinator.get_state(outlet.device_id)["state"]["power"] == 7
        assert notified[-1][outlet.device_id]["state"]["power"] == 7
        assert coordinator._live_lane is None

    asyncio.run(scenario())


def test_refresh_does_not_wait_for_a_busy_live_lane(monkeypatch) -> None:
    """Offline deadlines and cached polls run on schedule while a live read hangs.

    The second outlet's reads fail until it is backed off, and its grace period
    runs out while the first outlet's read is stuck. It goes offline at the
    next refresh anyway, the leak sensor is polled at every refresh, and no
    second lane starts meanwhile.
    """
    start = datetime.now(UTC)
    clock = _pin_clock(monkeypatch, start)
    coordinator = make_coordinator()
    run_background_tasks(coordinator)
    stuck = _outlet("stuck")
    silent = _outlet("silent")
    sensor = _leak_sensor()
    for device in (stuck, silent, sensor):
        coordinator._devices[device.device_id] = device
    coordinator._states[stuck.device_id] = {"online": True, "state": {}}
    coordinator._states[silent.device_id] = {
        "online": True,
        "lastContactAt": (start - timedelta(minutes=25)).isoformat(),
        "state": {"state": "open"},
    }
    coordinator._states[sensor.device_id] = {"online": True}
    reads: list[str] = []
    hang = False

    async def scenario() -> None:
        nonlocal hang
        release_stuck = asyncio.Event()

        async def get_state(device: Device) -> dict[str, object]:
            reads.append(device.device_id)
            if device.device_id == stuck.device_id:
                if hang:
                    await release_stuck.wait()
                return {"state": {"state": "open", "power": 1 if hang else 0}}
            if device.device_id == silent.device_id:
                raise UNREACHABLE
            return {"state": "normal", "reportAt": clock[0].isoformat()}

        coordinator._client = SimpleNamespace(get_state=get_state, host="127.0.0.1")

        # Two failed rounds inside its grace period; the second starts a backoff.
        for minute in (0, 1):
            clock[0] = start + timedelta(minutes=minute)
            states = await refresh_states(coordinator)
            assert states[silent.device_id]["online"] is True
        assert coordinator._poll_backed_off(silent.device_id)

        hang = True
        reads.clear()
        clock[0] = start + timedelta(minutes=6)  # 31 minutes of silence, backed off
        refreshed = await asyncio.wait_for(coordinator._async_update_data(), timeout=1)
        lane = coordinator._live_lane
        await _let_tasks_run()
        assert refreshed[silent.device_id]["online"] is False
        assert reads == [stuck.device_id, sensor.device_id]

        clock[0] = start + timedelta(minutes=8)
        await asyncio.wait_for(coordinator._async_update_data(), timeout=1)
        assert reads == [stuck.device_id, sensor.device_id, sensor.device_id]
        assert coordinator._live_lane is lane

        release_stuck.set()
        await lane
        assert coordinator.get_state(stuck.device_id)["state"]["power"] == 1

    asyncio.run(scenario())


def test_shutdown_stops_the_live_lane_before_the_final_save(monkeypatch) -> None:
    """Unloading cancels and awaits the live lane, so it cannot publish during the save.

    The stuck read would finish while the contact store saves; it is cancelled
    first. An MQTT report arriving during the save is not applied either, so
    nothing changes or is announced once shutdown has begun.
    """
    now = datetime.now(UTC)
    _pin_clock(monkeypatch, now)
    coordinator = make_coordinator()
    run_background_tasks(coordinator)
    outlet = _outlet()
    coordinator._devices[outlet.device_id] = outlet
    coordinator._states[outlet.device_id] = {"online": True, "state": {}}
    events: list[str] = []
    original_notify = coordinator.async_set_updated_data

    def record_notify(data: dict) -> None:
        events.append("publish")
        original_notify(data)

    coordinator.async_set_updated_data = record_notify

    async def scenario() -> None:
        release_read = asyncio.Event()

        async def get_state(_device: Device) -> dict[str, object]:
            try:
                await release_read.wait()
            except asyncio.CancelledError:
                events.append("read cancelled")
                raise
            return {"state": {"state": "open", "power": 3}}

        async def save(_data: dict) -> None:
            events.append("save")
            release_read.set()
            deliver_mqtt_report(coordinator, outlet, reported_at=now, power=8)
            await _let_tasks_run()
            events.append("saved")

        coordinator._client = SimpleNamespace(get_state=get_state, host="127.0.0.1")
        coordinator._contact_store = SimpleNamespace(
            async_save=save, async_delay_save=lambda *_args: None
        )
        coordinator._contact_store_enabled = True
        coordinator._session = SimpleNamespace(close=lambda: _yield(0))

        refresh = asyncio.ensure_future(coordinator._async_update_data())
        await _let_tasks_run()
        await coordinator.async_shutdown()
        await refresh

    asyncio.run(scenario())

    assert events == ["read cancelled", "save", "saved"]
    assert coordinator.get_state(outlet.device_id)["state"] == {}
    assert coordinator._live_lane is None


# --- Offline deadline and grace ----------------------------------------------


def test_backed_off_outlet_goes_offline_once_its_grace_period_passes(monkeypatch) -> None:
    """A device skipped by the backoff still goes offline after 30 minutes of silence."""
    now = datetime.now(UTC)
    _pin_clock(monkeypatch, now)
    coordinator = make_coordinator()
    outlet = _outlet()
    coordinator._devices[outlet.device_id] = outlet
    coordinator._states[outlet.device_id] = {
        "online": True,
        "lastContactAt": (now - timedelta(minutes=84)).isoformat(),
        "state": {"state": "open"},
    }
    coordinator._live_reads_failing.add(outlet.device_id)
    coordinator._poll_backoff[outlet.device_id] = (5, now + timedelta(minutes=30))
    reads: list[str] = []

    async def get_state(device: Device) -> dict[str, object]:
        reads.append(device.device_id)
        raise UNREACHABLE

    coordinator._client = SimpleNamespace(get_state=get_state, host="127.0.0.1")

    refreshed = asyncio.run(refresh_states(coordinator))

    assert reads == []
    assert refreshed[outlet.device_id]["online"] is False


def test_recently_heard_backed_off_outlet_stays_online(monkeypatch) -> None:
    """The deadline check does not take a device offline inside its grace period."""
    now = datetime.now(UTC)
    _pin_clock(monkeypatch, now)
    coordinator = make_coordinator()
    outlet = _outlet()
    coordinator._devices[outlet.device_id] = outlet
    coordinator._states[outlet.device_id] = {
        "online": True,
        "lastContactAt": (now - timedelta(minutes=10)).isoformat(),
        "state": {"state": "open"},
    }
    coordinator._live_reads_failing.add(outlet.device_id)
    coordinator._poll_backoff[outlet.device_id] = (3, now + timedelta(minutes=20))
    coordinator._client = SimpleNamespace(host="127.0.0.1")

    refreshed = asyncio.run(refresh_states(coordinator))

    assert refreshed[outlet.device_id]["online"] is True


def test_successful_read_defers_offline_without_counting_as_contact(monkeypatch) -> None:
    """A timestamp-free read keeps an outlet with no saved contact online for its grace.

    It is not recorded as radio contact, so once the grace period has passed with
    only failed reads, the outlet goes offline.
    """
    start = datetime.now(UTC)
    clock = _pin_clock(monkeypatch, start)
    coordinator = make_coordinator()
    outlet = _outlet()
    coordinator._devices[outlet.device_id] = outlet
    reachable = True

    async def get_state(_device: Device) -> dict[str, object]:
        if reachable:
            return {"state": {"state": "open", "power": 3}}
        raise UNREACHABLE

    coordinator._client = SimpleNamespace(get_state=get_state, host="127.0.0.1")

    refreshed = asyncio.run(refresh_states(coordinator))
    assert refreshed[outlet.device_id]["online"] is True
    assert outlet.device_id not in coordinator._contacts
    assert "lastContactAt" not in refreshed[outlet.device_id]

    reachable = False
    clock[0] = start + timedelta(minutes=5)
    refreshed = asyncio.run(refresh_states(coordinator))
    assert refreshed[outlet.device_id]["online"] is True

    clock[0] = start + timedelta(minutes=31)
    refreshed = asyncio.run(refresh_states(coordinator))
    assert refreshed[outlet.device_id]["online"] is False
    assert outlet.device_id not in coordinator._contacts


def test_read_echo_does_not_count_as_contact_either(monkeypatch) -> None:
    """The hub's MQTT echo of a successful read is no more contact than the read.

    The outlet last reported two hours ago. A read succeeds and is echoed on
    MQTT, then the next read fails: the outlet goes offline, as without the echo.
    """
    start = datetime.now(UTC)
    clock = _pin_clock(monkeypatch, start)
    coordinator = make_coordinator()
    outlet = _outlet()
    coordinator._devices[outlet.device_id] = outlet
    last_report = start - timedelta(hours=2)
    coordinator._record_contact(outlet.device_id, last_report, "mqtt_event")
    coordinator._states[outlet.device_id] = {
        "online": True,
        "lastContactAt": last_report.isoformat(),
        "state": {"state": "open"},
    }
    reachable = True

    async def get_state(_device: Device) -> dict[str, object]:
        if not reachable:
            raise UNREACHABLE
        coordinator._on_device_event(_outlet_read_echo(outlet, "open"))
        return {"state": "open", "power": 755, "watt": 14040}

    coordinator._client = SimpleNamespace(get_state=get_state, host="127.0.0.1")
    refreshed = asyncio.run(refresh_states(coordinator))
    assert refreshed[outlet.device_id]["online"] is True
    assert coordinator.last_contact_at(outlet.device_id) == last_report

    reachable = False
    clock[0] = start + timedelta(minutes=5)
    refreshed = asyncio.run(refresh_states(coordinator))
    assert refreshed[outlet.device_id]["online"] is False


def test_rejected_and_empty_replies_do_not_extend_the_offline_grace(monkeypatch) -> None:
    """Only applied, non-empty replies can defer going offline after failed reads.

    An older reply, a reply superseded by an update that is not radio contact,
    and an empty reply all leave the grace running from the last contact, so
    after three 000201 rounds the outlet is offline 31 minutes after it.
    """
    start = datetime.now(UTC)
    clock = _pin_clock(monkeypatch, start)
    coordinator = make_coordinator()
    outlet = _outlet()
    coordinator._devices[outlet.device_id] = outlet
    coordinator._contacts[outlet.device_id] = {"at": start.isoformat(), "source": "reportAt"}
    coordinator._states[outlet.device_id] = {
        "online": True,
        "reportAt": start.isoformat(),
        "lastContactAt": start.isoformat(),
        "state": {"state": "open", "power": 1},
    }

    async def older_reply(_device: Device) -> dict[str, object]:
        return {
            "reportAt": (start - timedelta(hours=1)).isoformat(),
            "state": {"state": "open", "power": 2},
        }

    async def superseded_reply(_device: Device) -> dict[str, object]:
        # A report carrying "online" updates the state but is not contact.
        deliver_mqtt_report(coordinator, outlet, online=True, reported_at=clock[0], power=3)
        return {"state": {"state": "open", "power": 4}}

    async def empty_reply(_device: Device) -> dict[str, object]:
        return {}

    async def unreachable(_device: Device) -> dict[str, object]:
        raise UNREACHABLE

    for minute, get_state in (
        (5, older_reply),
        (10, superseded_reply),
        (15, empty_reply),
        (20, unreachable),
        (25, unreachable),
    ):
        clock[0] = start + timedelta(minutes=minute)
        coordinator._client = SimpleNamespace(get_state=get_state, host="127.0.0.1")
        refreshed = asyncio.run(refresh_states(coordinator))
        assert outlet.device_id not in coordinator._last_good_read
        assert refreshed[outlet.device_id]["online"] is True

    clock[0] = start + timedelta(minutes=31)
    refreshed = asyncio.run(refresh_states(coordinator))
    assert refreshed[outlet.device_id]["online"] is False
    assert coordinator.last_contact_at(outlet.device_id) == start


@pytest.mark.parametrize(("heard_at_minute", "online_at_65"), [(None, False), (50, True)])
def test_reads_defer_offline_at_most_one_grace_period_past_the_last_contact(
    monkeypatch, heard_at_minute: int | None, online_at_65: bool
) -> None:
    """Reads alone keep a silent outlet available for at most twice its grace.

    The hub may answer an outlet read from its cache, so ten minutes of good
    reads after a contact cannot postpone the offline decision indefinitely:
    with the last contact at minute 0, the reads count only up to minute 30,
    and a failed read at minute 65 takes the outlet offline. A contact at
    minute 50 restarts the grace.
    """
    start = datetime.now(UTC)
    clock = _pin_clock(monkeypatch, start)
    coordinator = make_coordinator()
    outlet = _outlet()
    coordinator._devices[outlet.device_id] = outlet
    deliver_mqtt_report(coordinator, outlet, reported_at=start, power=0)
    reachable = True

    async def get_state(_device: Device) -> dict[str, object]:
        if reachable:
            return {"state": {"state": "open", "power": 5}}
        raise UNREACHABLE

    coordinator._client = SimpleNamespace(get_state=get_state, host="127.0.0.1")
    for minute in range(5, 55, 5):
        clock[0] = start + timedelta(minutes=minute)
        if minute == heard_at_minute:
            deliver_mqtt_report(coordinator, outlet, reported_at=clock[0], power=minute)
        refreshed = asyncio.run(refresh_states(coordinator))
        assert refreshed[outlet.device_id]["online"] is True

    reachable = False
    clock[0] = start + timedelta(minutes=55)
    refreshed = asyncio.run(refresh_states(coordinator))
    assert refreshed[outlet.device_id]["online"] is True

    clock[0] = start + timedelta(minutes=65)
    refreshed = asyncio.run(refresh_states(coordinator))
    assert refreshed[outlet.device_id]["online"] is online_at_65


def test_device_busy_backs_off_without_marking_offline(monkeypatch) -> None:
    """020104 slows polling down but is not evidence that the device is offline."""
    start = datetime.now(UTC)
    clock = _pin_clock(monkeypatch, start)
    coordinator = make_coordinator()
    outlet = _outlet()
    coordinator._devices[outlet.device_id] = outlet
    coordinator._states[outlet.device_id] = {"online": True, "state": {"state": "open"}}
    reads = 0

    async def get_state(_device: Device) -> dict[str, object]:
        nonlocal reads
        reads += 1
        raise BUSY

    coordinator._client = SimpleNamespace(get_state=get_state, host="127.0.0.1")

    refreshed = asyncio.run(refresh_states(coordinator))
    assert refreshed[outlet.device_id]["online"] is True
    assert coordinator._poll_backoff[outlet.device_id][0] == 1

    clock[0] = start + timedelta(minutes=5)
    refreshed = asyncio.run(refresh_states(coordinator))
    assert refreshed[outlet.device_id]["online"] is True
    failures, until = coordinator._poll_backoff[outlet.device_id]
    assert failures == 2
    assert until > clock[0]
    assert outlet.device_id not in coordinator._live_reads_failing

    clock[0] = start + timedelta(minutes=10)
    asyncio.run(refresh_states(coordinator))
    assert reads == 2  # backed off: not read again yet


# --- One lock, and tickets across removal ------------------------------------


def test_discovery_and_command_readbacks_take_the_live_read_lock(monkeypatch) -> None:
    """Initial reads of discovered devices and command follow-up reads wait their turn."""
    now = datetime.now(UTC)
    _pin_clock(monkeypatch, now)
    coordinator = make_coordinator()
    outlet = _outlet()
    reads: list[str] = []
    commands: list[dict] = []

    async def get_devices() -> list[Device]:
        return [outlet]

    async def get_state(device: Device) -> dict[str, object]:
        reads.append(device.device_id)
        return {"state": {"state": "open", "power": 2}}

    async def set_state(_device: Device, params: dict) -> dict:
        commands.append(params)
        return {}

    coordinator._client = SimpleNamespace(
        get_devices=get_devices, get_state=get_state, set_state=set_state, host="127.0.0.1"
    )

    async def scenario() -> None:
        await coordinator._live_read_lock.acquire()
        discovery = asyncio.ensure_future(coordinator._async_refresh_devices())
        await _let_tasks_run()
        assert reads == []
        coordinator._live_read_lock.release()
        assert await discovery is True
        assert reads == [outlet.device_id]

        await coordinator._live_read_lock.acquire()
        command = asyncio.ensure_future(
            coordinator.async_send_command(outlet.device_id, {"state": "close"})
        )
        await _let_tasks_run()
        assert commands == [{"state": "close"}]
        assert reads == [outlet.device_id]
        coordinator._live_read_lock.release()
        await command
        assert reads == [outlet.device_id, outlet.device_id]

    asyncio.run(scenario())


def test_removing_a_device_clears_its_backoff_and_a_readd_is_polled(monkeypatch) -> None:
    """A device removed while backed off is polled straight away when it returns."""
    now = datetime.now(UTC)
    _pin_clock(monkeypatch, now)
    coordinator = make_coordinator()
    outlet = _outlet()
    coordinator._devices[outlet.device_id] = outlet
    coordinator._states[outlet.device_id] = {"online": True, "state": {"state": "open"}}
    coordinator._poll_backoff[outlet.device_id] = (6, now + timedelta(hours=1))
    coordinator._last_good_read[outlet.device_id] = now
    coordinator._live_reads_failing.add(outlet.device_id)
    hub_devices: list[Device] = []
    reads: list[str] = []

    async def get_devices() -> list[Device]:
        return list(hub_devices)

    async def get_state(device: Device) -> dict[str, object]:
        reads.append(device.device_id)
        return {"state": {"state": "open", "power": len(reads)}}

    coordinator._client = SimpleNamespace(
        get_devices=get_devices, get_state=get_state, host="127.0.0.1"
    )

    assert asyncio.run(coordinator._async_refresh_devices()) is True
    assert outlet.device_id not in coordinator._poll_backoff
    assert outlet.device_id not in coordinator._last_good_read
    assert outlet.device_id not in coordinator._live_reads_failing

    hub_devices.append(outlet)
    assert asyncio.run(coordinator._async_refresh_devices()) is True
    assert reads == [outlet.device_id]  # initial read of the re-added device

    refreshed = asyncio.run(refresh_states(coordinator))
    assert reads == [outlet.device_id, outlet.device_id]
    assert refreshed[outlet.device_id]["state"]["power"] == 2


def test_queued_result_for_a_removed_device_is_discarded(monkeypatch) -> None:
    """A read that finishes after its device left does not bring the device back."""
    now = datetime.now(UTC)
    _pin_clock(monkeypatch, now)
    coordinator = make_coordinator()
    outlet = _outlet()
    coordinator._devices[outlet.device_id] = outlet
    coordinator._states[outlet.device_id] = {"online": True, "state": {"state": "open"}}

    async def get_devices() -> list[Device]:
        return []

    async def get_state(_device: Device) -> dict[str, object]:
        await coordinator._async_refresh_devices()  # the device leaves mid-read
        return {"state": {"state": "open", "power": 9}}

    coordinator._client = SimpleNamespace(
        get_devices=get_devices, get_state=get_state, host="127.0.0.1"
    )

    refreshed = asyncio.run(refresh_states(coordinator))

    assert outlet.device_id not in refreshed
    assert outlet.device_id not in coordinator._states
    assert outlet.device_id not in coordinator._last_good_read


def test_queued_result_from_before_a_remove_and_readd_is_discarded(monkeypatch) -> None:
    """A read started before a removal and re-add cannot overwrite the new device's state.

    The stale reply carries a newer report time than the re-added device's
    initial read, so only the device generation can tell it apart.
    """
    now = datetime.now(UTC)
    _pin_clock(monkeypatch, now)
    coordinator = make_coordinator()
    sensor = _leak_sensor()
    coordinator._devices[sensor.device_id] = sensor
    coordinator._states[sensor.device_id] = {"online": True, "state": "normal"}
    hub_devices: list[Device] = []
    polls = 0

    async def get_devices() -> list[Device]:
        return list(hub_devices)

    async def get_state(_device: Device) -> dict[str, object]:
        nonlocal polls
        polls += 1
        if polls == 1:
            await coordinator._async_refresh_devices()  # removed
            hub_devices.append(sensor)
            await coordinator._async_refresh_devices()  # re-added: initial read below
            return {"state": "alert", "reportAt": now.isoformat()}
        return {"state": "normal", "reportAt": (now - timedelta(minutes=10)).isoformat()}

    coordinator._client = SimpleNamespace(
        get_devices=get_devices, get_state=get_state, host="127.0.0.1"
    )

    refreshed = asyncio.run(refresh_states(coordinator))

    assert polls == 2
    assert refreshed[sensor.device_id]["state"] == "normal"


def test_queued_read_is_not_sent_after_its_device_is_removed_and_added_again(
    monkeypatch,
) -> None:
    """A queued outlet read keeps the generation it was queued with.

    The second outlet is removed and added back while its read waits behind the
    first outlet's. The old queue entry is dropped without being sent, so the
    replacement keeps its own initial read, even though the old entry's reply
    would carry a newer report time.
    """
    now = datetime.now(UTC)
    _pin_clock(monkeypatch, now)
    coordinator = make_coordinator()
    run_background_tasks(coordinator)
    first = _outlet("first")
    second = _outlet("second")
    hub_devices = [first, second]
    for device in hub_devices:
        coordinator._devices[device.device_id] = device
        coordinator._states[device.device_id] = {"online": True, "state": {"power": 0}}
    reads: list[str] = []

    async def scenario() -> None:
        release_first = asyncio.Event()

        async def get_devices() -> list[Device]:
            return list(hub_devices)

        async def get_state(device: Device) -> dict[str, object]:
            reads.append(device.device_id)
            if device.device_id == first.device_id:
                await release_first.wait()
                return {"state": {"state": "open", "power": 1}}
            return {
                "reportAt": (now + timedelta(seconds=len(reads))).isoformat(),
                "state": {"state": "open", "power": 10 + len(reads)},
            }

        coordinator._client = SimpleNamespace(
            get_devices=get_devices, get_state=get_state, host="127.0.0.1"
        )

        refresh = asyncio.ensure_future(coordinator._async_update_data())
        await _let_tasks_run()
        lane = coordinator._live_lane
        assert reads == [first.device_id]

        hub_devices.remove(second)
        assert await coordinator._async_refresh_devices() is True
        hub_devices.append(second)
        readd = asyncio.ensure_future(coordinator._async_refresh_devices())
        await _let_tasks_run()
        release_first.set()
        assert await readd is True
        await lane
        await refresh

    asyncio.run(scenario())

    assert reads == [first.device_id, second.device_id]
    assert coordinator.get_state(second.device_id)["state"]["power"] == 12


def test_in_flight_reply_for_a_replaced_outlet_extends_no_grace(monkeypatch) -> None:
    """A reply that arrives after its outlet was removed and added back changes nothing.

    The replacement's own initial read fails, so it is left with an empty
    placeholder: the old reply is neither applied nor counted toward its grace.
    """
    now = datetime.now(UTC)
    _pin_clock(monkeypatch, now)
    coordinator = make_coordinator()
    run_background_tasks(coordinator)
    outlet = _outlet()
    hub_devices = [outlet]
    coordinator._devices[outlet.device_id] = outlet
    coordinator._states[outlet.device_id] = {"online": True, "state": {"power": 0}}
    reads = 0

    async def scenario() -> None:
        nonlocal reads
        release_poll = asyncio.Event()

        async def get_devices() -> list[Device]:
            return list(hub_devices)

        async def get_state(_device: Device) -> dict[str, object]:
            nonlocal reads
            reads += 1
            if reads == 1:
                await release_poll.wait()
                return {"state": {"state": "open", "power": 7}}
            raise UNREACHABLE

        coordinator._client = SimpleNamespace(
            get_devices=get_devices, get_state=get_state, host="127.0.0.1"
        )

        refresh = asyncio.ensure_future(coordinator._async_update_data())
        await _let_tasks_run()
        lane = coordinator._live_lane
        hub_devices.clear()
        assert await coordinator._async_refresh_devices() is True
        hub_devices.append(outlet)
        readd = asyncio.ensure_future(coordinator._async_refresh_devices())
        await _let_tasks_run()
        release_poll.set()
        await lane
        await refresh
        assert await readd is True

    asyncio.run(scenario())

    assert reads == 2
    assert coordinator.get_state(outlet.device_id) == {}
    assert outlet.device_id not in coordinator._last_good_read
    assert outlet.device_id not in coordinator._poll_backoff
    assert outlet.device_id not in coordinator._live_reads_failing


# --- Review follow-ups -------------------------------------------------------


def test_failing_outlet_without_cached_state_goes_offline_at_its_deadline(
    monkeypatch,
) -> None:
    """After a restart, a failing outlet known only from the saved contact goes offline.

    Its failed reads keep it online inside the grace period without storing any
    state, and the deadline still takes it offline once the grace has passed
    while it is backed off.
    """
    start = datetime.now(UTC)
    clock = _pin_clock(monkeypatch, start)
    coordinator = make_coordinator()
    outlet = _outlet()
    coordinator._devices[outlet.device_id] = outlet
    coordinator._contacts[outlet.device_id] = {
        "at": (start - timedelta(minutes=25)).isoformat(),
        "source": "mqtt_event",
    }

    async def get_state(_device: Device) -> dict[str, object]:
        raise UNREACHABLE

    coordinator._client = SimpleNamespace(get_state=get_state, host="127.0.0.1")
    for minute in (0, 1):
        clock[0] = start + timedelta(minutes=minute)
        assert outlet.device_id not in asyncio.run(refresh_states(coordinator))
    assert coordinator._poll_backed_off(outlet.device_id)

    clock[0] = start + timedelta(minutes=6)
    refreshed = asyncio.run(refresh_states(coordinator))

    assert refreshed[outlet.device_id]["online"] is False


def test_offline_deadline_is_published_before_the_cached_reads_finish(monkeypatch) -> None:
    """A slow cached read doesn't hold back an outlet's silence deadline.

    The deadline is no sign of a working hub, so an update error stays.
    """
    now = datetime.now(UTC)
    _pin_clock(monkeypatch, now)
    coordinator = make_coordinator()
    outlet = _outlet()
    sensor = _leak_sensor()
    silent_since = (now - timedelta(hours=2)).isoformat()
    for device in (outlet, sensor):
        coordinator._devices[device.device_id] = device
    coordinator._states[outlet.device_id] = {
        "online": True, "lastSeenAt": silent_since, "state": {"state": "open"}
    }
    coordinator._live_reads_failing.add(outlet.device_id)
    coordinator.async_set_update_error(ConnectionError())
    seen: list[bool] = []
    coordinator.async_add_listener(
        lambda: seen.append(coordinator.get_state(outlet.device_id)["online"])
    )

    async def scenario() -> None:
        release_sensor = asyncio.Event()

        async def get_state(_device: Device) -> dict[str, object]:
            await release_sensor.wait()
            return {"state": {"state": "normal"}}

        coordinator._client = SimpleNamespace(get_state=get_state, host="127.0.0.1")
        refresh = asyncio.ensure_future(coordinator._async_update_data())
        await _let_tasks_run()
        assert not refresh.done()
        assert seen == [False]
        assert coordinator.last_update_success is False
        release_sensor.set()
        await refresh

    asyncio.run(scenario())


def test_applied_command_readback_resets_the_poll_backoff(monkeypatch) -> None:
    """An answered command follow-up read ends the failing streak and its backoff."""
    now = datetime.now(UTC)
    _pin_clock(monkeypatch, now)
    coordinator = make_coordinator()
    outlet = _outlet()
    coordinator._devices[outlet.device_id] = outlet
    coordinator._states[outlet.device_id] = {"online": True, "state": {"state": "open"}}
    coordinator._poll_backoff[outlet.device_id] = (4, now + timedelta(minutes=40))
    coordinator._live_reads_failing.add(outlet.device_id)

    async def set_state(_device: Device, _params: dict) -> dict:
        return {}

    async def get_state(_device: Device) -> dict[str, object]:
        return {"state": {"state": "close", "power": 1}}

    coordinator._client = SimpleNamespace(
        get_state=get_state, set_state=set_state, host="127.0.0.1"
    )

    asyncio.run(coordinator.async_send_command(outlet.device_id, {"state": "close"}))

    assert outlet.device_id not in coordinator._poll_backoff
    assert outlet.device_id not in coordinator._live_reads_failing
    assert coordinator._last_good_read[outlet.device_id] == now


def test_transport_recovery_does_not_resend_to_a_removed_device(monkeypatch) -> None:
    """A command is not sent again once its device left the hub during recovery."""
    now = datetime.now(UTC)
    _pin_clock(monkeypatch, now)
    coordinator = make_coordinator()
    outlet = _outlet()
    coordinator._devices[outlet.device_id] = outlet
    coordinator._states[outlet.device_id] = {"online": True, "state": {"state": "open"}}
    commands: list[dict] = []
    reads: list[str] = []

    async def get_devices() -> list[Device]:
        return []

    async def set_state(_device: Device, params: dict) -> dict:
        commands.append(params)
        raise TimeoutError

    async def get_state(device: Device) -> dict[str, object]:
        reads.append(device.device_id)
        return {"state": {"state": "open"}}

    async def remove_during_recovery_delay(_delay: float) -> None:
        await coordinator._async_refresh_devices()

    monkeypatch.setattr(
        "custom_components.yolocal.coordinator.asyncio.sleep", remove_during_recovery_delay
    )
    coordinator._client = SimpleNamespace(
        get_devices=get_devices,
        get_state=get_state,
        set_state=set_state,
        switch_host=lambda: None,
        host="127.0.0.1",
    )

    with pytest.raises(TimeoutError):
        asyncio.run(
            coordinator._async_send_command_with_transport_recovery(outlet, {"state": "close"})
        )

    assert commands == [{"state": "close"}]
    assert reads == []


def test_busy_reply_from_a_sensor_is_logged_and_not_backed_off(monkeypatch, caplog) -> None:
    """020104 backs off only live-read devices; for a sensor it is a logged failure."""
    now = datetime.now(UTC)
    _pin_clock(monkeypatch, now)
    coordinator = make_coordinator()
    sensor = _leak_sensor()
    coordinator._devices[sensor.device_id] = sensor
    coordinator._states[sensor.device_id] = {"online": True, "state": "normal"}

    async def get_state(_device: Device) -> dict[str, object]:
        raise BUSY

    coordinator._client = SimpleNamespace(get_state=get_state, host="127.0.0.1")

    with caplog.at_level("WARNING", logger="custom_components.yolocal.coordinator"):
        asyncio.run(refresh_states(coordinator))

    assert "getState request failed" in caplog.text
    assert "error_code=020104" in caplog.text
    assert sensor.device_id not in coordinator._poll_backoff


def test_live_lane_continues_after_one_device_fails_unexpectedly(monkeypatch, caplog) -> None:
    """An unexpected fault for one outlet is logged and the rest of the pass still runs."""
    now = datetime.now(UTC)
    _pin_clock(monkeypatch, now)
    coordinator = make_coordinator()
    first = _outlet("first")
    second = _outlet("second")
    for device in (first, second):
        coordinator._devices[device.device_id] = device
        coordinator._states[device.device_id] = {"online": True, "state": {"power": 0}}

    async def get_state(_device: Device) -> dict[str, object]:
        return {"state": {"state": "open", "power": 6}}

    coordinator._client = SimpleNamespace(get_state=get_state, host="127.0.0.1")
    apply_poll_result = coordinator._apply_poll_result

    def fail_for_first(result) -> bool:
        if result.ticket.device_id == first.device_id:
            raise RuntimeError("unexpected")
        return apply_poll_result(result)

    coordinator._apply_poll_result = fail_for_first

    with caplog.at_level("WARNING", logger="custom_components.yolocal.coordinator"):
        refreshed = asyncio.run(refresh_states(coordinator))

    assert refreshed[second.device_id]["state"]["power"] == 6
    assert "Failed to refresh YoLink live-read device" in caplog.text


# --- Commands stay with their device and need fresh evidence -----------------


def _recovering_outlet(monkeypatch, cached: dict) -> tuple:
    """An outlet whose first setState times out, with a hub that lists it."""
    now = datetime.now(UTC)
    _pin_clock(monkeypatch, now)
    coordinator = make_coordinator()
    outlet = _outlet()
    coordinator._devices[outlet.device_id] = outlet
    coordinator._states[outlet.device_id] = cached
    hub_devices = [outlet]

    async def get_devices() -> list[Device]:
        return list(hub_devices)

    return now, coordinator, outlet, hub_devices, get_devices


@pytest.mark.parametrize("readback", ["reply", "transport error"])
def test_transport_recovery_does_not_resend_after_a_removal_during_verification(
    monkeypatch, readback: str
) -> None:
    """The outlet leaves while the check read is in flight: no second setState.

    The check read was sent while the outlet was still listed, so only the
    generation taken before the first setState shows that the command's device
    is gone, whether the read then returns a reply or fails.
    """
    _now, coordinator, outlet, hub_devices, get_devices = _recovering_outlet(
        monkeypatch, {"online": True, "state": {"state": "open"}}
    )
    commands: list[dict] = []

    async def set_state(_device: Device, params: dict) -> dict:
        commands.append(params)
        raise TimeoutError

    async def get_state(_device: Device) -> dict[str, object]:
        hub_devices.clear()
        await coordinator._async_refresh_devices()
        if readback == "transport error":
            raise TimeoutError
        return {"state": {"state": "open"}}

    coordinator._client = SimpleNamespace(
        get_devices=get_devices,
        get_state=get_state,
        set_state=set_state,
        switch_host=lambda: None,
        host="127.0.0.1",
    )

    with pytest.raises(TimeoutError):
        asyncio.run(coordinator.async_send_command(outlet.device_id, {"state": "close"}))

    assert commands == [{"state": "close"}]


def test_transport_recovery_leaves_an_outlet_added_back_during_the_delay_alone(
    monkeypatch,
) -> None:
    """A command whose outlet is removed and added back is neither checked nor resent.

    The replacement keeps the state its own initial read gave it: the old
    command's check read and second setState would both have used it.
    """
    _now, coordinator, outlet, hub_devices, get_devices = _recovering_outlet(
        monkeypatch, {"online": True, "state": {"state": "open", "power": 1}}
    )
    commands: list[dict] = []
    reads = 0

    async def set_state(_device: Device, params: dict) -> dict:
        commands.append(params)
        raise TimeoutError

    async def get_state(_device: Device) -> dict[str, object]:
        nonlocal reads
        reads += 1
        return {"state": {"state": "open", "power": 10 + reads}}

    async def remove_and_add_back(_delay: float) -> None:
        hub_devices.clear()
        await coordinator._async_refresh_devices()
        hub_devices.append(outlet)
        await coordinator._async_refresh_devices()

    monkeypatch.setattr("custom_components.yolocal.coordinator.asyncio.sleep", remove_and_add_back)
    coordinator._client = SimpleNamespace(
        get_devices=get_devices,
        get_state=get_state,
        set_state=set_state,
        switch_host=lambda: None,
        host="127.0.0.1",
    )

    with pytest.raises(TimeoutError):
        asyncio.run(
            coordinator._async_send_command_with_transport_recovery(outlet, {"state": "close"})
        )

    assert commands == [{"state": "close"}]
    assert reads == 1  # only the replacement's initial read
    assert coordinator.get_state(outlet.device_id)["state"]["power"] == 11


def test_set_state_retry_stops_when_the_outlet_is_replaced(monkeypatch) -> None:
    """A 000201 setState is retried only while the outlet is still the same one.

    The outlet is removed and added back between attempts; the command is not
    resent, and its final failure doesn't mark the replacement offline.
    """
    _now, coordinator, outlet, hub_devices, get_devices = _recovering_outlet(
        monkeypatch, {"online": True, "state": {"state": "open"}}
    )
    commands: list[dict] = []

    async def set_state(_device: Device, params: dict) -> dict:
        commands.append(params)
        raise ApiError("000201", "Cannot connect to the device", "Outlet.setState")

    async def get_state(_device: Device) -> dict[str, object]:
        return {"state": {"state": "open", "power": 3}}

    async def remove_and_add_back(_delay: float) -> None:
        hub_devices.clear()
        await coordinator._async_refresh_devices()
        hub_devices.append(outlet)
        await coordinator._async_refresh_devices()

    monkeypatch.setattr("custom_components.yolocal.coordinator.asyncio.sleep", remove_and_add_back)
    coordinator._client = SimpleNamespace(
        get_devices=get_devices, get_state=get_state, set_state=set_state, host="127.0.0.1"
    )

    with pytest.raises(ApiError):
        asyncio.run(coordinator.async_send_command(outlet.device_id, {"state": "close"}))

    assert commands == [{"state": "close"}]
    assert coordinator.get_state(outlet.device_id)["online"] is True


@pytest.mark.parametrize("path", ["poll", "command follow-up"])
def test_get_state_retry_stops_once_the_outlet_left(monkeypatch, path: str) -> None:
    """A read that got 000201 is not retried for an outlet that left meanwhile.

    The ticket is checked before every retry, so a removed outlet stops using
    the shared live-read lock after its first attempt.
    """
    _now, coordinator, outlet, hub_devices, get_devices = _recovering_outlet(
        monkeypatch, {"online": True, "state": {"state": "open"}}
    )
    reads = 0

    async def set_state(_device: Device, _params: dict) -> dict:
        return {}

    async def get_state(_device: Device) -> dict[str, object]:
        nonlocal reads
        reads += 1
        raise UNREACHABLE

    async def remove_before_retry(_delay: float) -> None:
        hub_devices.clear()
        await coordinator._async_refresh_devices()

    monkeypatch.setattr("custom_components.yolocal.coordinator.asyncio.sleep", remove_before_retry)
    coordinator._client = SimpleNamespace(
        get_devices=get_devices, get_state=get_state, set_state=set_state, host="127.0.0.1"
    )

    if path == "poll":
        asyncio.run(refresh_states(coordinator))
    else:
        asyncio.run(coordinator.async_send_command(outlet.device_id, {"state": "close"}))

    assert reads == 1
    assert outlet.device_id not in coordinator._states


@pytest.mark.parametrize(
    ("during_recovery", "expected_commands"),
    [
        # A power-only report changes the state version but says nothing about
        # the switch; the old, matching position in the cache is no evidence.
        ("power-only report", 2),
        # A report that carries the switch position confirms the command.
        ("report with the switch", 1),
    ],
)
def test_transport_recovery_confirms_only_from_fresh_switch_fields(
    monkeypatch, during_recovery: str, expected_commands: int
) -> None:
    """After setState and its check read both time out, only a fresh switch value counts."""
    now, coordinator, outlet, _hub_devices, get_devices = _recovering_outlet(
        monkeypatch, {"online": True, "state": {"state": "close", "power": 1}}
    )
    commands: list[dict] = []

    async def set_state(_device: Device, params: dict) -> dict:
        commands.append(params)
        if len(commands) == 1:
            deliver_mqtt_report(
                coordinator,
                outlet,
                reported_at=now + timedelta(seconds=1),
                power=2,
                outlet_state=None if during_recovery == "power-only report" else "close",
            )
            raise TimeoutError
        return {}

    async def get_state(_device: Device) -> dict[str, object]:
        raise TimeoutError

    coordinator._client = SimpleNamespace(
        get_devices=get_devices,
        get_state=get_state,
        set_state=set_state,
        switch_host=lambda: None,
        host="127.0.0.1",
    )

    asyncio.run(
        coordinator._async_send_command_with_transport_recovery(outlet, {"state": "close"})
    )

    assert commands == [{"state": "close"}] * expected_commands


def test_report_during_a_resend_that_times_out_confirms_the_command(monkeypatch) -> None:
    """The resend's reply is lost too, but the outlet reports the new state."""
    _now, coordinator, outlet, _hub_devices, get_devices = _recovering_outlet(
        monkeypatch, {"online": True, "state": {"state": "open"}}
    )
    commands: list[dict] = []

    async def set_state(_device: Device, params: dict) -> dict:
        commands.append(params)
        if len(commands) == 2:
            coordinator._on_device_event(_switch_event(outlet, "closed"))
        raise TimeoutError

    async def get_state(_device: Device) -> dict[str, object]:
        raise TimeoutError

    coordinator._client = SimpleNamespace(
        get_devices=get_devices,
        get_state=get_state,
        set_state=set_state,
        switch_host=lambda: None,
        host="127.0.0.1",
    )

    assert asyncio.run(
        coordinator._async_send_command_with_transport_recovery(outlet, {"state": "close"})
    ) == {}
    assert commands == [{"state": "close"}] * 2


def test_transport_recovery_confirms_from_its_own_check_read(monkeypatch) -> None:
    """A check read that is applied and shows the command confirms it."""
    _now, coordinator, outlet, _hub_devices, get_devices = _recovering_outlet(
        monkeypatch, {"online": True, "state": {"state": "open", "power": 1}}
    )
    commands: list[dict] = []

    async def set_state(_device: Device, params: dict) -> dict:
        commands.append(params)
        raise TimeoutError

    async def get_state(_device: Device) -> dict[str, object]:
        return {"state": {"state": "close", "power": 1}}

    coordinator._client = SimpleNamespace(
        get_devices=get_devices,
        get_state=get_state,
        set_state=set_state,
        switch_host=lambda: None,
        host="127.0.0.1",
    )

    assert asyncio.run(
        coordinator._async_send_command_with_transport_recovery(outlet, {"state": "close"})
    ) == {}
    assert commands == [{"state": "close"}]


def test_transport_recovery_confirms_from_a_check_read_a_report_supersedes(
    monkeypatch,
) -> None:
    """The check read confirms a command even if its reply is not applied.

    A power-only report arrives while the check read is in flight, so the cache
    keeps the report over the reply, which has no report time. The reply still
    shows the outlet after the command was sent, so the command is not resent.
    """
    now, coordinator, outlet, _hub_devices, get_devices = _recovering_outlet(
        monkeypatch, {"online": True, "state": {"state": "open", "power": 754}}
    )
    commands: list[dict] = []

    async def set_state(_device: Device, params: dict) -> dict:
        commands.append(params)
        if len(commands) == 1:
            raise TimeoutError
        return {}

    async def get_state(_device: Device) -> dict[str, object]:
        deliver_mqtt_report(coordinator, outlet, reported_at=now, power=0, outlet_state=None)
        return {"state": "close", "power": 0, "watt": 14040}

    coordinator._client = SimpleNamespace(
        get_devices=get_devices,
        get_state=get_state,
        set_state=set_state,
        switch_host=lambda: None,
        host="127.0.0.1",
    )

    assert asyncio.run(
        coordinator._async_send_command_with_transport_recovery(outlet, {"state": "close"})
    ) == {}
    assert commands == [{"state": "close"}]


def test_transport_recovery_does_not_count_a_read_sent_before_the_retry(
    monkeypatch,
) -> None:
    """Only reads sent after the latest setState attempt count.

    The first setState gets 000201 (the hub could not reach the outlet), and a
    poll during the retry delay shows the outlet off. The retry and the check
    read then time out: the poll predates the only write that may have arrived,
    so the command is sent once more.
    """
    _now, coordinator, outlet, _hub_devices, get_devices = _recovering_outlet(
        monkeypatch, {"online": True, "state": {"state": "open"}}
    )
    commands: list[dict] = []
    reads: list[str] = []

    async def sleep_and_poll(delay: float) -> None:
        if delay == 1 and not reads:
            await refresh_states(coordinator)

    monkeypatch.setattr("custom_components.yolocal.coordinator.asyncio.sleep", sleep_and_poll)

    async def set_state(_device: Device, params: dict) -> dict:
        commands.append(params)
        if len(commands) == 1:
            raise ApiError("000201", "Cannot connect to the device", "Outlet.setState")
        if len(commands) == 2:
            raise TimeoutError
        return {}

    async def get_state(_device: Device) -> dict[str, object]:
        if not reads:
            reads.append("poll")
            return {"state": "close", "power": 0, "watt": 14040}
        reads.append("check")
        raise TimeoutError

    coordinator._client = SimpleNamespace(
        get_devices=get_devices,
        get_state=get_state,
        set_state=set_state,
        switch_host=lambda: None,
        host="127.0.0.1",
    )

    asyncio.run(
        coordinator._async_send_command_with_transport_recovery(outlet, {"state": "close"})
    )

    assert reads == ["poll", "check"]
    assert commands == [{"state": "close"}] * 3


def test_transport_recovery_does_not_count_a_read_sent_before_the_command(
    monkeypatch,
) -> None:
    """A poll sent before setState that answers afterward does not confirm it.

    Its reply can show the outlet as it was before the command could act. With
    the write and its check read both timing out, the command is sent again.
    """
    _now, coordinator, outlet, _hub_devices, get_devices = _recovering_outlet(
        monkeypatch, {"online": True, "state": {"state": "open"}}
    )
    run_background_tasks(coordinator)
    commands: list[dict] = []
    reads = 0

    async def scenario() -> None:
        nonlocal reads
        poll_sent = asyncio.Event()
        release_poll = asyncio.Event()

        async def get_state(_device: Device) -> dict[str, object]:
            nonlocal reads
            reads += 1
            if reads == 1:
                poll_sent.set()
                await release_poll.wait()
                return {"state": {"state": "close"}}
            raise TimeoutError

        async def set_state(_device: Device, params: dict) -> dict:
            commands.append(params)
            if len(commands) == 1:
                release_poll.set()
                raise TimeoutError
            return {}

        coordinator._client = SimpleNamespace(
            get_devices=get_devices,
            get_state=get_state,
            set_state=set_state,
            switch_host=lambda: None,
            host="127.0.0.1",
        )
        await coordinator._async_update_data()
        await asyncio.wait_for(poll_sent.wait(), timeout=1)
        await coordinator._async_send_command_with_transport_recovery(
            outlet, {"state": "close"}
        )

    asyncio.run(scenario())

    # The poll's reply was applied (and the check read sent); it just proves nothing.
    assert coordinator.get_state(outlet.device_id)["state"]["state"] == "close"
    assert reads == 2
    assert commands == [{"state": "close"}] * 2


def test_transport_recovery_does_not_count_an_mqtt_read_echo(monkeypatch) -> None:
    """An MQTT getState echo does not confirm a command either.

    The hub publishes its answer to a read on MQTT too, and that read may have
    been sent before the command. With the write and the check read both timing
    out, an echo showing the requested state is ignored and the command is sent
    once more.
    """
    now, coordinator, outlet, _hub_devices, get_devices = _recovering_outlet(
        monkeypatch, {"online": True, "state": {"state": "open"}}
    )
    commands: list[dict] = []

    async def set_state(_device: Device, params: dict) -> dict:
        commands.append(params)
        if len(commands) == 1:
            coordinator._on_device_event(
                DeviceEvent.from_payload(
                    {
                        "deviceId": outlet.device_id,
                        "event": "Outlet.getState",
                        "msgid": "1794014372441",
                        "time": int(now.timestamp() * 1000),
                        "data": {"state": "close", "power": 755, "watt": 14040},
                    }
                )
            )
            raise TimeoutError
        return {}

    async def get_state(_device: Device) -> dict[str, object]:
        raise TimeoutError

    coordinator._client = SimpleNamespace(
        get_devices=get_devices,
        get_state=get_state,
        set_state=set_state,
        switch_host=lambda: None,
        host="127.0.0.1",
    )

    asyncio.run(
        coordinator._async_send_command_with_transport_recovery(outlet, {"state": "close"})
    )

    assert coordinator._state_command_value(
        coordinator.get_state(outlet.device_id), "state"
    ) == "open"
    assert commands == [{"state": "close"}] * 2


def test_poll_reply_still_counts_when_its_mqtt_echo_arrives_first(monkeypatch) -> None:
    """A read's own MQTT echo does not discard the HTTP reply to that read.

    The echo carries the same answer, so it supersedes nothing in flight: the
    reply is applied and counts as an answered read.
    """
    _pin_clock(monkeypatch, datetime.now(UTC))
    coordinator = make_coordinator()
    outlet = _outlet()
    coordinator._devices[outlet.device_id] = outlet
    coordinator._states[outlet.device_id] = {"online": True, "state": {"state": "open"}}

    async def get_state(_device: Device) -> dict[str, object]:
        coordinator._on_device_event(_outlet_read_echo(outlet, "close"))
        return {"state": "close", "power": 755, "watt": 14040}

    coordinator._client = SimpleNamespace(get_state=get_state, host="127.0.0.1")
    asyncio.run(refresh_states(coordinator))

    assert outlet.device_id in coordinator._last_good_read


def test_transport_recovery_confirms_from_a_check_read_echoed_first(monkeypatch) -> None:
    """The check read confirms a timed-out command even when its echo comes first."""
    _now, coordinator, outlet, _hub_devices, get_devices = _recovering_outlet(
        monkeypatch, {"online": True, "state": {"state": "open"}}
    )
    commands: list[dict] = []

    async def set_state(_device: Device, params: dict) -> dict:
        commands.append(params)
        if len(commands) == 1:
            raise TimeoutError
        return {"resent": True}

    async def get_state(_device: Device) -> dict[str, object]:
        coordinator._on_device_event(_outlet_read_echo(outlet, "close"))
        return {"state": "close", "power": 755, "watt": 14040}

    coordinator._client = SimpleNamespace(
        get_devices=get_devices,
        get_state=get_state,
        set_state=set_state,
        switch_host=lambda: None,
        host="127.0.0.1",
    )

    asyncio.run(
        coordinator._async_send_command_with_transport_recovery(outlet, {"state": "close"})
    )
    assert commands == [{"state": "close"}]


def test_overlapping_commands_each_keep_their_confirmation(monkeypatch) -> None:
    """A command that finishes first leaves an earlier command's evidence alone.

    "open" times out and waits for its check read; meanwhile "close" succeeds.
    The check read then shows "open", which confirms the first command, so it
    is not sent a second time.
    """
    _now, coordinator, outlet, _hub_devices, get_devices = _recovering_outlet(
        monkeypatch, {"online": True, "state": {"state": "close"}}
    )
    commands: list[str] = []

    async def scenario() -> None:
        check_read_sent = asyncio.Event()
        release_check_read = asyncio.Event()

        async def set_state(_device: Device, params: dict) -> dict:
            commands.append(params["state"])
            if commands == ["open"]:
                raise TimeoutError
            return {}

        async def get_state(_device: Device) -> dict[str, object]:
            check_read_sent.set()
            await release_check_read.wait()
            return {"state": {"state": "open"}}

        coordinator._client = SimpleNamespace(
            get_devices=get_devices,
            get_state=get_state,
            set_state=set_state,
            switch_host=lambda: None,
            host="127.0.0.1",
        )
        first = asyncio.ensure_future(
            coordinator._async_send_command_with_transport_recovery(
                outlet, {"state": "open"}
            )
        )
        await asyncio.wait_for(check_read_sent.wait(), timeout=1)
        await coordinator._async_send_command_with_transport_recovery(
            outlet, {"state": "close"}
        )
        release_check_read.set()
        assert await asyncio.wait_for(first, timeout=1) == {}

    asyncio.run(scenario())

    assert commands == ["open", "close"]
    assert coordinator._command_evidence == {}


def test_set_state_retry_stops_once_a_newer_command_was_sent(monkeypatch) -> None:
    """A 000201 retry is not sent over a newer command for the same field.

    "open" gets 000201 and waits to retry; meanwhile "close" succeeds. The
    retry would undo it, so "open" fails with its error instead.
    """
    _now, coordinator, outlet, _hub_devices, get_devices = _recovering_outlet(
        monkeypatch, {"online": True, "state": {"state": "close"}}
    )
    commands: list[str] = []

    async def scenario() -> None:
        retry_waiting = asyncio.Event()
        newer_sent = asyncio.Event()

        async def retry_delay(_delay: float) -> None:
            retry_waiting.set()
            await newer_sent.wait()

        monkeypatch.setattr("custom_components.yolocal.coordinator.asyncio.sleep", retry_delay)

        async def set_state(_device: Device, params: dict) -> dict:
            commands.append(params["state"])
            if commands == ["open"]:
                raise ApiError("000201", "Cannot connect to the device", "Outlet.setState")
            return {}

        coordinator._client = SimpleNamespace(
            get_devices=get_devices,
            set_state=set_state,
            switch_host=lambda: None,
            host="127.0.0.1",
        )
        first = asyncio.ensure_future(
            coordinator._async_send_command_with_transport_recovery(
                outlet, {"state": "open"}
            )
        )
        await asyncio.wait_for(retry_waiting.wait(), timeout=1)
        await coordinator._async_send_command_with_transport_recovery(
            outlet, {"state": "close"}
        )
        newer_sent.set()
        await asyncio.wait({first}, timeout=1)
        assert first.done()
        assert isinstance(first.exception(), ApiError)

    asyncio.run(scenario())

    assert commands == ["open", "close"]
    assert coordinator.get_state(outlet.device_id)["online"] is True


@pytest.mark.parametrize("last_attempt", ["third attempt", "resend after a timeout"])
def test_failure_of_an_overtaken_command_leaves_the_outlet_online(
    monkeypatch, last_attempt: str
) -> None:
    """A final 000201 marks nothing offline once a newer command has started.

    The last attempt at "close" is in flight when "open" succeeds, then gets
    000201. The outlet has just answered "open", so "close" fails on its own.
    """
    _now, coordinator, outlet, _hub_devices, get_devices = _recovering_outlet(
        monkeypatch, {"online": True, "state": {"state": "open"}}
    )
    last = 3 if last_attempt == "third attempt" else 2
    commands: list[str] = []

    async def scenario() -> None:
        last_attempt_sent = asyncio.Event()
        newer_done = asyncio.Event()

        async def set_state(_device: Device, params: dict) -> dict:
            commands.append(params["state"])
            if params["state"] == "open":
                return {}
            if len(commands) == last:
                last_attempt_sent.set()
                await newer_done.wait()
            elif last_attempt == "resend after a timeout":
                raise TimeoutError
            raise ApiError("000201", "Cannot connect to the device", "Outlet.setState")

        async def get_state(_device: Device) -> dict[str, object]:
            return {"state": {"state": "open"}}

        coordinator._client = SimpleNamespace(
            get_devices=get_devices,
            get_state=get_state,
            set_state=set_state,
            switch_host=lambda: None,
            host="127.0.0.1",
        )
        first = asyncio.ensure_future(
            coordinator.async_send_command(outlet.device_id, {"state": "close"})
        )
        await asyncio.wait_for(last_attempt_sent.wait(), timeout=1)
        await coordinator.async_send_command(outlet.device_id, {"state": "open"})
        newer_done.set()
        with pytest.raises(ApiError):
            await asyncio.wait_for(first, timeout=1)

    asyncio.run(scenario())

    assert commands == ["close"] * last + ["open"]
    assert coordinator.get_state(outlet.device_id)["online"] is True


def test_unconfirmed_command_is_not_resent_over_a_newer_one(monkeypatch) -> None:
    """A newer command for the same field stops an older one from being resent.

    "close" times out and waits for its check read; meanwhile "open" succeeds.
    The check read shows "open", so "close" is unconfirmed, but sending it
    again would undo the newer command: it fails with its own error instead.
    """
    _now, coordinator, outlet, _hub_devices, get_devices = _recovering_outlet(
        monkeypatch, {"online": True, "state": {"state": "open"}}
    )
    commands: list[str] = []

    async def scenario() -> None:
        check_read_sent = asyncio.Event()
        release_check_read = asyncio.Event()

        async def set_state(_device: Device, params: dict) -> dict:
            commands.append(params["state"])
            if commands == ["close"]:
                raise TimeoutError
            return {}

        async def get_state(_device: Device) -> dict[str, object]:
            check_read_sent.set()
            await release_check_read.wait()
            return {"state": {"state": "open"}}

        coordinator._client = SimpleNamespace(
            get_devices=get_devices,
            get_state=get_state,
            set_state=set_state,
            switch_host=lambda: None,
            host="127.0.0.1",
        )
        first = asyncio.ensure_future(
            coordinator._async_send_command_with_transport_recovery(
                outlet, {"state": "close"}
            )
        )
        await asyncio.wait_for(check_read_sent.wait(), timeout=1)
        await coordinator._async_send_command_with_transport_recovery(
            outlet, {"state": "open"}
        )
        release_check_read.set()
        await asyncio.wait({first}, timeout=1)
        assert first.done()
        assert isinstance(first.exception(), TimeoutError)

    asyncio.run(scenario())

    assert commands == ["close", "open"]
    assert coordinator._command_evidence == {}


# --- A reply with a report time vs an update without one ---------------------


@pytest.mark.parametrize("path", ["poll", "command follow-up"])
def test_timed_reply_does_not_overwrite_an_untimed_mqtt_update_in_flight(
    monkeypatch, path: str
) -> None:
    """MQTT `close` without a report time beats an HTTP `open` with an old one.

    The report arrives while the read is in flight. The reply's report time is
    ten minutes old; nothing establishes it as newer than the report, so the
    report is kept on both the poll and the command follow-up path.
    """
    now = datetime.now(UTC)
    _pin_clock(monkeypatch, now)
    coordinator = make_coordinator()
    outlet = _outlet()
    coordinator._devices[outlet.device_id] = outlet
    coordinator._states[outlet.device_id] = {
        "online": True,
        "reportAt": (now - timedelta(minutes=20)).isoformat(),
        "state": {"state": "open", "power": 1},
    }

    async def set_state(_device: Device, _params: dict) -> dict:
        return {}

    async def get_state(_device: Device) -> dict[str, object]:
        deliver_mqtt_report(coordinator, outlet, reported_at=now, power=2, outlet_state="close")
        return {
            "reportAt": (now - timedelta(minutes=10)).isoformat(),
            "state": {"state": "open", "power": 5},
        }

    coordinator._client = SimpleNamespace(
        get_state=get_state, set_state=set_state, host="127.0.0.1"
    )

    if path == "poll":
        asyncio.run(refresh_states(coordinator))
    else:
        asyncio.run(coordinator.async_send_command(outlet.device_id, {"state": "close"}))

    assert coordinator.get_state(outlet.device_id)["state"]["state"] == "close"


def test_timed_reply_still_orders_against_a_timed_update_in_flight(monkeypatch) -> None:
    """When both carry report times, the newer one wins as before."""
    now = datetime.now(UTC)
    _pin_clock(monkeypatch, now)
    coordinator = make_coordinator()
    sensor = _leak_sensor()
    coordinator._devices[sensor.device_id] = sensor
    coordinator._states[sensor.device_id] = {
        "online": True,
        "reportAt": (now - timedelta(minutes=20)).isoformat(),
        "state": {"state": "normal"},
    }

    async def get_state(_device: Device) -> dict[str, object]:
        coordinator._on_device_event(
            DeviceEvent.from_payload(
                {
                    "deviceId": sensor.device_id,
                    "event": "LeakSensor.Report",
                    "time": int(now.timestamp() * 1000),
                    "data": {
                        "reportAt": (now - timedelta(minutes=15)).isoformat(),
                        "state": "normal",
                    },
                }
            )
        )
        return {
            "reportAt": (now - timedelta(minutes=5)).isoformat(),
            "state": {"state": "alert"},
        }

    coordinator._client = SimpleNamespace(get_state=get_state, host="127.0.0.1")

    asyncio.run(refresh_states(coordinator))

    assert coordinator.get_state(sensor.device_id)["state"]["state"] == "alert"


# --- One malformed reply affects only its own device ------------------------


def test_discovery_still_announces_devices_when_one_initial_state_is_malformed(
    monkeypatch, caplog
) -> None:
    """A reply that fails to normalize gives its device a placeholder, not a stuck scan.

    Both new devices are announced, the other one gets its state, and the next
    scan has nothing left to announce.
    """
    now = datetime.now(UTC)
    _pin_clock(monkeypatch, now)
    coordinator = make_coordinator()
    good = _leak_sensor()
    bad = _outlet("malformed")
    announced: list[list[str]] = []
    coordinator.register_device_registry_listener(
        lambda added, _removed: announced.append(sorted(d.device_id for d in added))
    )

    async def get_devices() -> list[Device]:
        return [good, bad]

    async def get_state(device: Device) -> dict[str, object]:
        if device.device_id == bad.device_id:
            return {"state": {"state": "open"}, "malformed": True}
        return {"reportAt": now.isoformat(), "state": {"state": "normal"}}

    normalize = coordinator._normalize_http_state

    def normalize_or_fail(state: dict, device: Device | None = None) -> dict:
        if state.get("malformed"):
            raise ValueError("malformed getState")
        return normalize(state, device)

    coordinator._normalize_http_state = normalize_or_fail
    coordinator._client = SimpleNamespace(
        get_devices=get_devices, get_state=get_state, host="127.0.0.1"
    )

    assert asyncio.run(coordinator._async_refresh_devices()) is True

    assert announced == [sorted([good.device_id, bad.device_id])]
    assert coordinator.get_state(good.device_id)["state"]["state"] == "normal"
    assert coordinator.get_state(bad.device_id) == {}
    assert "error_type=ValueError" in caplog.text
    assert asyncio.run(coordinator._async_refresh_devices()) is False


def test_refresh_applies_other_devices_when_one_reply_is_malformed(monkeypatch) -> None:
    """A cached read that fails to normalize doesn't stop the rest of the refresh."""
    now = datetime.now(UTC)
    _pin_clock(monkeypatch, now)
    coordinator = make_coordinator()
    good = _leak_sensor()
    bad = make_device(device_id=make_device_id("bad"), device_type="DoorSensor")
    for device in (good, bad):
        coordinator._devices[device.device_id] = device
        coordinator._states[device.device_id] = {"online": True, "state": {"state": "normal"}}

    async def get_state(device: Device) -> dict[str, object]:
        if device.device_id == bad.device_id:
            return {"malformed": True}
        return {"reportAt": now.isoformat(), "state": {"state": "alert"}}

    normalize = coordinator._normalize_http_state

    def normalize_or_fail(state: dict, device: Device | None = None) -> dict:
        if state.get("malformed"):
            raise ValueError("malformed getState")
        return normalize(state, device)

    coordinator._normalize_http_state = normalize_or_fail
    coordinator._client = SimpleNamespace(get_state=get_state, host="127.0.0.1")

    refreshed = asyncio.run(refresh_states(coordinator))

    assert refreshed[good.device_id]["state"]["state"] == "alert"
    assert refreshed[bad.device_id] == {"online": True, "state": {"state": "normal"}}


# --- Only the device's own updates supersede a reply ------------------------


def test_offline_deadline_during_a_read_does_not_discard_its_reply(monkeypatch) -> None:
    """The silence deadline is the coordinator's own mark, not a newer update.

    The outlet's deadline passes while its read is in flight (the next refresh
    starts). Its timestamp-free reply then shows it answered: it is applied, so
    the outlet is back online and its backoff and failing streak end.
    """
    now = datetime.now(UTC)
    clock = _pin_clock(monkeypatch, now)
    coordinator = make_coordinator()
    outlet = _outlet()
    coordinator._devices[outlet.device_id] = outlet
    coordinator._states[outlet.device_id] = {
        "online": True,
        "lastContactAt": (now - timedelta(minutes=29)).isoformat(),
        "state": {"state": "open", "power": 1},
    }
    coordinator._live_reads_failing.add(outlet.device_id)
    coordinator._poll_backoff[outlet.device_id] = (5, now - timedelta(seconds=1))

    async def get_state(_device: Device) -> dict[str, object]:
        # The read is slow: the grace runs out and the next refresh starts.
        clock[0] = now + timedelta(minutes=2)
        coordinator._enforce_live_read_deadlines()
        assert coordinator.get_state(outlet.device_id)["online"] is False
        return {"state": {"state": "open", "power": 5}}

    coordinator._client = SimpleNamespace(get_state=get_state, host="127.0.0.1")

    refreshed = asyncio.run(refresh_states(coordinator))

    assert refreshed[outlet.device_id]["online"] is True
    assert refreshed[outlet.device_id]["state"]["power"] == 5
    assert outlet.device_id not in coordinator._poll_backoff
    assert outlet.device_id not in coordinator._live_reads_failing


def test_device_added_back_starts_without_the_old_untimed_update(monkeypatch) -> None:
    """A removed sensor's untimed MQTT update doesn't make its replacement's reply lose."""
    now = datetime.now(UTC)
    _pin_clock(monkeypatch, now)
    coordinator = make_coordinator()
    sensor = _leak_sensor()
    coordinator._devices[sensor.device_id] = sensor
    coordinator._states[sensor.device_id] = {"online": True, "state": {"state": "normal"}}
    hub_devices: list[Device] = []

    def report(data: dict) -> None:
        coordinator._on_device_event(
            DeviceEvent.from_payload(
                {
                    "deviceId": sensor.device_id,
                    "event": "LeakSensor.Report",
                    "time": int(now.timestamp() * 1000),
                    "data": data,
                }
            )
        )

    async def get_devices() -> list[Device]:
        return list(hub_devices)

    coordinator._client = SimpleNamespace(get_devices=get_devices, host="127.0.0.1")
    report({"state": "normal", "battery": 4})  # no report time
    assert asyncio.run(coordinator._async_refresh_devices()) is True  # removed

    async def get_state(_device: Device) -> dict[str, object]:
        report({"reportAt": (now - timedelta(minutes=10)).isoformat(), "state": "normal"})
        return {
            "reportAt": (now - timedelta(minutes=5)).isoformat(),
            "state": {"state": "alert"},
        }

    coordinator._client.get_state = get_state
    hub_devices.append(sensor)
    assert asyncio.run(coordinator._async_refresh_devices()) is True

    assert coordinator.get_state(sensor.device_id)["state"]["state"] == "alert"


# --- A newer update takes only the fields it reported ------------------------


def _switch_event(outlet: Device, state: str, **data: object) -> DeviceEvent:
    """An Outlet.StatusChange, which carries no report time.

    The hub stamps it a tenth of a second from now: a device takes that long to
    answer a command, and a stamp from the moment of sending would prove nothing.
    """
    return DeviceEvent.from_payload(
        {
            "deviceId": outlet.device_id,
            "event": "Outlet.StatusChange",
            "time": int(datetime.now(UTC).timestamp() * 1000) + 100,
            "data": {"state": state, **data},
        }
    )


def test_startup_reply_keeps_the_fields_an_mqtt_event_did_not_report(monkeypatch) -> None:
    """An alert during the first read doesn't cost a door sensor its diagnostics.

    Replays DoorSensor-1/http_after_mqtt_0010.json with its MQTT alert arriving
    while the read is in flight. The alert reports state, battery and version;
    the reply still sets the delays, the alert interval and battery support.
    """
    capture = json.loads(
        (CAPTURES / "DoorSensor-1/http_after_mqtt_0010.json").read_text()
    )
    _pin_clock(monkeypatch, datetime.fromisoformat(capture["captured_at"]))
    coordinator = make_coordinator()
    door = make_device(device_id="DoorSensor-1", device_type="DoorSensor", model="YS7704-UC")
    coordinator._devices[door.device_id] = door
    alert = capture["mqtt_payload"]
    alert["data"]["state"] = "closed"  # Differs from the reply, to show which one wins.

    async def get_state(_device: Device) -> dict[str, object]:
        coordinator._on_device_event(DeviceEvent.from_payload(alert))
        return capture["response"]["data"]

    coordinator._client = SimpleNamespace(get_state=get_state, host="127.0.0.1")
    asyncio.run(refresh_states(coordinator))

    nested = coordinator.get_state(door.device_id)["state"]
    assert (nested["delay"], nested["alertInterval"], nested["openRemindDelay"]) == (0, 0, 0)
    assert nested["state"] == "closed"
    assert door.device_id in coordinator._battery_device_ids


def test_reply_keeps_battery_support_when_an_event_reported_all_its_fields(
    monkeypatch,
) -> None:
    """Battery support is learned from a reply even if none of its values apply."""
    _pin_clock(monkeypatch, datetime.now(UTC))
    coordinator = make_coordinator()
    sensor = _leak_sensor()
    coordinator._devices[sensor.device_id] = sensor

    async def get_state(_device: Device) -> dict[str, object]:
        coordinator._on_device_event(
            DeviceEvent.from_payload(
                {
                    "deviceId": sensor.device_id,
                    "event": "LeakSensor.Alert",
                    "data": {"state": "alert", "battery": 3},
                }
            )
        )
        return {"state": {"state": "normal", "battery": 4}}

    coordinator._client = SimpleNamespace(get_state=get_state, host="127.0.0.1")
    asyncio.run(refresh_states(coordinator))

    assert coordinator.get_state(sensor.device_id)["state"] == {"state": "alert", "battery": 3}
    assert sensor.device_id in coordinator._battery_device_ids


def test_partial_block_in_an_update_keeps_the_rest_of_the_reply_block(monkeypatch) -> None:
    """Fields inside a settings block are ordered one by one, in both directions."""
    _pin_clock(monkeypatch, datetime.now(UTC))
    coordinator = make_coordinator()
    valve = make_device(device_type="WaterMeterController", model="YS5009-UC")
    coordinator._devices[valve.device_id] = valve

    async def get_state(_device: Device) -> dict[str, object]:
        coordinator._on_device_event(
            DeviceEvent.from_payload(
                {
                    "deviceId": valve.device_id,
                    "event": "WaterMeterController.Report",
                    "data": {"attributes": {"meterUnit": 3, "leakPlan": 1}},
                }
            )
        )
        return {
            "state": {"meter": 7},
            "attributes": {"meterUnit": 0, "meterStepFactor": 10},
        }

    coordinator._client = SimpleNamespace(get_state=get_state, host="127.0.0.1")
    asyncio.run(refresh_states(coordinator))

    nested = coordinator.get_state(valve.device_id)["state"]
    assert nested["meter"] == 7
    assert nested["attributes"] == {"meterUnit": 3, "meterStepFactor": 10, "leakPlan": 1}


def test_flat_reply_field_loses_to_its_nested_mqtt_twin(monkeypatch) -> None:
    """An outlet reply carries power beside state, its MQTT reports inside it."""
    _pin_clock(monkeypatch, datetime.now(UTC))
    coordinator = make_coordinator()
    outlet = _outlet()
    coordinator._devices[outlet.device_id] = outlet
    coordinator._states[outlet.device_id] = {"online": True, "state": {"power": 5, "state": "closed"}}

    async def get_state(_device: Device) -> dict[str, object]:
        coordinator._on_device_event(_switch_event(outlet, "open", power=9))
        return {"state": "closed", "power": 7, "watt": 14040}

    coordinator._client = SimpleNamespace(get_state=get_state, host="127.0.0.1")
    asyncio.run(refresh_states(coordinator))

    state = coordinator.get_state(outlet.device_id)
    assert state["state"] == {"state": "open", "power": 9, "watt": 14040}


@pytest.mark.parametrize(
    ("scenario", "expected_commands"),
    [("contradicted before the check reply", 2), ("changed after a confirming report", 1)],
)
def test_transport_recovery_weighs_newer_reports_of_the_commanded_field(
    monkeypatch, scenario: str, expected_commands: int
) -> None:
    """A check reply loses to a newer switch report; a confirmed command is done.

    A reply showing the command's value is no proof once a newer report says
    otherwise, so the command is sent again. A report that showed the value
    first is proof: a later change was made after the command took effect, and
    sending it again would undo that change.
    """
    _now, coordinator, outlet, _hub_devices, get_devices = _recovering_outlet(
        monkeypatch, {"online": True, "state": {"state": "open"}}
    )
    commands: list[dict] = []

    async def set_state(_device: Device, params: dict) -> dict:
        commands.append(params)
        if len(commands) == 1:
            if scenario == "changed after a confirming report":
                coordinator._on_device_event(_switch_event(outlet, "closed", power=1))
                coordinator._on_device_event(_switch_event(outlet, "open", power=2))
            raise TimeoutError
        return {}

    async def get_state(_device: Device) -> dict[str, object]:
        if scenario == "changed after a confirming report":
            return {"state": "open", "power": 2}
        coordinator._on_device_event(_switch_event(outlet, "open"))
        return {"state": "closed", "power": 0}

    coordinator._client = SimpleNamespace(
        get_devices=get_devices,
        get_state=get_state,
        set_state=set_state,
        switch_host=lambda: None,
        host="127.0.0.1",
    )
    asyncio.run(
        coordinator._async_send_command_with_transport_recovery(outlet, {"state": "close"})
    )

    assert commands == [{"state": "close"}] * expected_commands


def test_partly_applied_reply_does_not_revive_a_device_reported_offline(monkeypatch) -> None:
    """An MQTT offline report wins over the availability implied by an older read."""
    now = datetime.now(UTC)
    _pin_clock(monkeypatch, now)
    coordinator = make_coordinator()
    sensor = _leak_sensor()
    coordinator._devices[sensor.device_id] = sensor

    async def get_state(_device: Device) -> dict[str, object]:
        coordinator._on_device_event(
            DeviceEvent.from_payload(
                {
                    "deviceId": sensor.device_id,
                    "event": "LeakSensor.Report",
                    "data": {"online": False, "state": "normal"},
                }
            )
        )
        return {
            "online": True,
            "reportAt": now.isoformat(),
            "state": {"state": "normal", "interval": 5},
        }

    coordinator._client = SimpleNamespace(get_state=get_state, host="127.0.0.1")
    asyncio.run(refresh_states(coordinator))

    state = coordinator.get_state(sensor.device_id)
    assert state["state"]["interval"] == 5
    assert state["online"] is False


def test_reply_fills_a_value_that_a_later_partial_block_dropped(monkeypatch) -> None:
    """Two updates in one read: the second block replaced the first one's values."""
    _pin_clock(monkeypatch, datetime.now(UTC))
    coordinator = make_coordinator()
    valve = make_device(device_type="WaterMeterController", model="YS5009-UC")
    coordinator._devices[valve.device_id] = valve

    async def get_state(_device: Device) -> dict[str, object]:
        for msgid, alarm in enumerate(({"openReminder": False}, {"leak": False})):
            coordinator._on_device_event(
                DeviceEvent.from_payload(
                    {
                        "deviceId": valve.device_id,
                        "event": "WaterMeterController.Report",
                        "msgid": f"m{msgid}",
                        "data": {"alarm": alarm},
                    }
                )
            )
        return {"state": {"meter": 7}, "alarm": {"openReminder": False}}

    coordinator._client = SimpleNamespace(get_state=get_state, host="127.0.0.1")
    asyncio.run(refresh_states(coordinator))

    nested = coordinator.get_state(valve.device_id)["state"]
    assert nested["alarm"] == {"openReminder": False, "leak": False}


@pytest.mark.parametrize(
    ("reported", "expected_commands"), [("before the command", 2), ("after the command", 1)]
)
def test_check_read_answered_from_an_older_report_confirms_nothing(
    monkeypatch, reported: str, expected_commands: int
) -> None:
    """The hub can answer for a YS5009-UC from the last report it has.

    Replays WaterMeterController-1/http_cached_state.json (valve open). Its report
    time tells whether it says anything about an "open" that timed out.
    """
    capture = json.loads(
        (CAPTURES / "WaterMeterController-1/http_cached_state.json").read_text()
    )
    reply = capture["response"]["data"]
    now = datetime.fromisoformat(reply["reportAt"]) + timedelta(hours=2)
    _pin_clock(monkeypatch, now)
    if reported == "after the command":
        reply["reportAt"] = (datetime.now(UTC) + timedelta(seconds=2)).isoformat()
    coordinator = make_coordinator()
    valve = make_device(device_type="WaterMeterController", model="YS5009-UC")
    coordinator._devices[valve.device_id] = valve
    coordinator._states[valve.device_id] = {"online": True, "state": {"valve": "close"}}
    commands: list[dict] = []

    async def set_state(_device: Device, params: dict) -> dict:
        commands.append(params)
        if len(commands) == 1:
            raise TimeoutError
        return {}

    async def get_state(_device: Device) -> dict[str, object]:
        return reply

    coordinator._client = SimpleNamespace(
        get_state=get_state, set_state=set_state, switch_host=lambda: None, host="127.0.0.1"
    )
    asyncio.run(
        coordinator._async_send_command_with_transport_recovery(valve, {"valve": "open"})
    )

    assert commands == [{"valve": "open"}] * expected_commands


@pytest.mark.parametrize("source", ["MQTT report", "check read"])
@pytest.mark.parametrize("hub_ahead", [0, 60, -60])
@pytest.mark.parametrize(("made", "expected_commands"), [(-5, 2), (1, 1)])
def test_command_is_confirmed_only_by_a_report_made_after_it(
    monkeypatch, source: str, hub_ahead: int, made: int, expected_commands: int
) -> None:
    """When the report was made decides, on the hub's clock, not when it arrives.

    A "close" times out and a report with the valve closed arrives, by MQTT
    during the command or as the hub's saved answer to the check read. Made 5 s
    before the command it proves nothing, made 1 s after it it does. The hub's
    clock can be a minute off Home Assistant's either way.
    """
    now = datetime.now(UTC)
    _pin_clock(monkeypatch, now)
    coordinator = make_coordinator()
    coordinator._hub_clock = make_hub_clock(ahead=hub_ahead)
    valve = make_device(device_type="WaterMeterController", model="YS5009-UC")
    coordinator._devices[valve.device_id] = valve
    coordinator._states[valve.device_id] = {"online": True, "state": {"valve": "open"}}
    made_at = now + timedelta(seconds=hub_ahead + made)
    commands: list[dict] = []

    async def set_state(_device: Device, params: dict) -> dict:
        commands.append(params)
        if len(commands) > 1:
            return {}
        if source == "MQTT report":
            coordinator._on_device_event(
                DeviceEvent.from_payload(
                    {
                        "deviceId": valve.device_id,
                        "event": "WaterMeterController.StatusChange",
                        "time": int(made_at.timestamp() * 1000),
                        "data": {"state": {"valve": "close"}},
                    }
                )
            )
        raise TimeoutError

    async def get_state(_device: Device) -> dict[str, object]:
        if source == "MQTT report":
            raise UNREACHABLE
        return {"reportAt": made_at.isoformat(), "state": {"valve": "close"}}

    coordinator._client = SimpleNamespace(
        get_state=get_state, set_state=set_state, switch_host=lambda: None, host="127.0.0.1"
    )
    asyncio.run(
        coordinator._async_send_command_with_transport_recovery(valve, {"valve": "close"})
    )

    assert commands == [{"valve": "close"}] * expected_commands


def test_coordinator_places_reports_on_the_clock_its_client_learns(monkeypatch) -> None:
    """The first request of a coordinator, the device list, shows it the hub's time."""
    now = datetime.now(UTC)
    session = FakeSession(
        [
            FakeApiResponse({"access_token": "token", "expires_in": 7200}),
            FakeApiResponse(
                {
                    "code": "000000",
                    "time": int(now.timestamp() * 1000) + 90_000,
                    "data": {"devices": []},
                }
            ),
        ]
    )
    monkeypatch.setattr(
        "custom_components.yolocal.coordinator.aiohttp.ClientSession", lambda: session
    )

    async def scenario() -> datetime:
        coordinator = await create_coordinator(
            SimpleNamespace(), "127.0.0.1", "client", "secret", "entry", "net"
        )
        await coordinator._client.get_devices()
        return coordinator._hub_clock.latest_time_at(monotonic())

    ahead = asyncio.run(scenario()) - now
    assert timedelta(seconds=89.9) < ahead < timedelta(seconds=95)


def test_dated_report_confirms_nothing_while_the_hub_clock_is_unknown(monkeypatch) -> None:
    """Without a reply that shows the hub's time, a report can't be placed."""
    now = datetime.now(UTC)
    _pin_clock(monkeypatch, now)
    coordinator = make_coordinator()
    coordinator._hub_clock = HubClock()
    outlet = _outlet()
    coordinator._devices[outlet.device_id] = outlet
    evidence = _CommandEvidence({"state": "open"}, after=0, sent_at=monotonic())
    coordinator._command_evidence[outlet.device_id] = [evidence]

    coordinator._on_device_event(_switch_event(outlet, "open"))
    assert not evidence.confirmed

    coordinator._hub_clock = make_hub_clock()
    coordinator._on_device_event(_switch_event(outlet, "open", power=1))
    assert evidence.confirmed


def test_saved_hub_reply_does_not_undo_what_the_valve_sent_after_its_report(
    monkeypatch,
) -> None:
    """The hub keeps answering from the last full report after a setting changed.

    Replays a YS5009-UC that reported, then confirmed "close on leak" 2 s later.
    A poll minutes later still returns the report from before the change. The
    changed setting is kept until a newer full report, also when an update with
    only two other settings follows it, and so is a valve that moved in between.
    The rest of the reply still applies.
    """

    def capture(name: str) -> dict:
        return json.loads((CAPTURES / "WaterMeterController-1" / name).read_text())

    report = capture("mqtt_sleeping_report.json")["mqtt_payload"]
    changed = capture("mqtt_set_meter_attributes_2.json")["mqtt_payload"]
    two_settings = {
        **capture("mqtt_set_attributes.json")["mqtt_payload"], "time": changed["time"] + 500
    }
    reported_at = datetime.fromtimestamp(report["time"] / 1000, UTC)
    clock = _pin_clock(monkeypatch, reported_at)
    coordinator = make_coordinator()
    valve = make_device(
        device_id="WaterMeterController-1", device_type="WaterMeterController", model="YS5009-UC"
    )
    coordinator._devices[valve.device_id] = valve
    moved = {
        "deviceId": valve.device_id,
        "event": "WaterMeterController.StatusChange",
        "time": changed["time"] + 1000,
        "data": {"state": {"valve": "close"}},
    }
    for payload in (report, changed, two_settings, moved):
        coordinator._on_device_event(DeviceEvent.from_payload(payload))
    reply = {
        "online": True,
        "reportAt": (reported_at - timedelta(milliseconds=19)).isoformat(),
        "state": {**report["data"], "battery": 3},
    }

    async def get_state(_device: Device) -> dict[str, object]:
        return reply

    coordinator._client = SimpleNamespace(get_state=get_state, host="127.0.0.1")

    def poll() -> dict:
        clock[0] += timedelta(minutes=5)
        asyncio.run(refresh_states(coordinator))
        return coordinator.get_state(valve.device_id)

    state = poll()
    assert state["state"]["attributes"]["autoCloseValve"]["leakDetection"] is True
    assert state["state"]["valve"] == "close"
    assert state["state"]["dailyUsage"] == report["data"]["dailyUsage"]
    assert state["state"]["battery"] == 3  # Not held back by its own MQTT copy.
    assert valve.device_id in coordinator._last_good_read

    reply["reportAt"] = (reported_at + timedelta(hours=4)).isoformat()
    state = poll()
    assert state["state"]["valve"] == "open"
    assert state["state"]["attributes"]["autoCloseValve"]["leakDetection"] is False


# --- Every request is ordered by its own send time ---------------------------


@pytest.mark.parametrize("retry", ["000201", "transport error"])
def test_retried_read_is_newer_than_an_event_from_the_retry_delay(
    monkeypatch, retry: str
) -> None:
    """A reply is ordered by the request it answers, not by the first attempt.

    The first request fails, the outlet reports on during the retry delay, and
    the second request, sent afterwards, reads it off. Both retry loops count:
    the coordinator's after 000201 and the HTTP client's after a transport error.
    """
    _pin_clock(monkeypatch, datetime.now(UTC))
    coordinator = make_coordinator()
    outlet = _outlet()
    coordinator._devices[outlet.device_id] = outlet
    coordinator._states[outlet.device_id] = {"online": True, "state": {"state": "closed"}}
    first = (
        FakeApiResponse({"code": "000201", "desc": "Cannot connect to the device"})
        if retry == "000201"
        else aiohttp.ClientConnectionError()
    )
    reply = FakeApiResponse({"code": "000000", "data": {"state": "closed", "power": 0}})
    coordinator._client = YoLinkClient(
        "127.0.0.1", FakeTokenManager(), FakeSession([first, reply])
    )

    async def event_during_delay(_delay: float) -> None:
        coordinator._on_device_event(_switch_event(outlet, "open", power=9))

    monkeypatch.setattr(
        "custom_components.yolocal.coordinator.asyncio.sleep", event_during_delay
    )
    asyncio.run(refresh_states(coordinator))

    state = coordinator.get_state(outlet.device_id)
    assert coordinator._state_command_value(state, "state") == "closed"


def test_transport_retry_is_not_sent_for_a_device_that_left(monkeypatch) -> None:
    """The HTTP client's own retry stops too once the outlet is removed.

    The first request fails in transport and the outlet leaves the hub during
    the client's retry delay, so its second request is never sent.
    """
    _now, coordinator, outlet, hub_devices, get_devices = _recovering_outlet(
        monkeypatch, {"online": True, "state": {"state": "closed"}}
    )
    session = FakeSession(
        [
            aiohttp.ClientConnectionError(),
            FakeApiResponse({"code": "000000", "data": {"state": "open"}}),
        ]
    )
    coordinator._client = YoLinkClient("127.0.0.1", FakeTokenManager(), session)
    coordinator._client.get_devices = get_devices

    async def remove_during_delay(_delay: float) -> None:
        hub_devices.clear()
        await coordinator._async_refresh_devices()

    monkeypatch.setattr(
        "custom_components.yolocal.coordinator.asyncio.sleep", remove_during_delay
    )
    asyncio.run(refresh_states(coordinator))

    assert len(session.posts) == 1
    assert outlet.device_id not in coordinator._states


# --- Startup -----------------------------------------------------------------


@pytest.mark.parametrize(("hours", "available"), [(13, False), (1, True)])
def test_saved_contact_decides_availability_before_the_first_live_read(
    hours: int, available: bool
) -> None:
    """After a restart, a valve waiting for its first read keeps its availability.

    Heard from 13 hours ago, it is unavailable with an empty battery at once,
    not only after the background lane has read it.
    """
    coordinator = make_coordinator()
    valve = make_device(device_type="WaterMeterController", model="YS5009-UC")
    coordinator._devices[valve.device_id] = valve
    coordinator._battery_device_ids.add(valve.device_id)
    coordinator._contacts[valve.device_id] = {
        "at": (datetime.now(UTC) - timedelta(hours=hours)).isoformat(),
        "source": "mqtt_event",
    }
    asyncio.run(coordinator._async_update_data())  # The live lane is queued, not run.
    coordinator._live_lane.coro.close()

    assert valve.device_id not in coordinator._states
    battery = YoLocalBatterySensor(coordinator, valve)
    assert YoLocalEntity(coordinator, valve).available is available
    assert battery.native_value == (None if available else 0)

"""Live-read queue: ordering, startup, offline deadlines, the shared lock, and removal.

The hub answers getState for outlets and water meter controllers over the radio,
one query at a time, and sensors from its report cache. These tests cover how
the coordinator keeps those reads from delaying or overwriting other updates.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from yolink_test_helpers import (
    deliver_mqtt_report,
    make_coordinator,
    make_device,
    make_device_id,
)

from custom_components.yolocal.api.client import ApiError
from custom_components.yolocal.api.device import Device

# The tests patch asyncio.sleep (the coordinator's retry delay); scenarios that
# must hand control to other tasks use the real one.
_yield = asyncio.sleep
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


def _outlet(label: str = "outlet") -> Device:
    return make_device(device_id=make_device_id(label), device_type="Outlet", model="YS6614-UC")


def _leak_sensor() -> Device:
    return make_device(
        device_id=make_device_id("leak"), device_type="LeakSensor", model="YS7903-UC"
    )


def test_timestamp_free_read_does_not_overwrite_a_newer_mqtt_event(monkeypatch) -> None:
    """An outlet report that arrives while its read is queued wins over that read."""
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

    refreshed = asyncio.run(coordinator._async_update_data())
    assert refreshed[outlet.device_id]["state"]["power"] == 99

    report_during_read = False
    refreshed = asyncio.run(coordinator._async_update_data())
    assert refreshed[outlet.device_id]["state"]["power"] == 5


def test_cached_reads_are_applied_while_live_reads_are_still_queued(monkeypatch) -> None:
    """A sensor update reaches listeners before a slow outlet read finishes."""
    now = datetime.now(UTC)
    _pin_clock(monkeypatch, now)
    coordinator = make_coordinator()
    outlet = _outlet()
    sensor = _leak_sensor()
    coordinator._devices[outlet.device_id] = outlet
    coordinator._devices[sensor.device_id] = sensor
    coordinator._states[outlet.device_id] = {"online": True, "state": {}}
    coordinator._states[sensor.device_id] = {"online": True}
    notified: list[dict] = []
    original_notify = coordinator.async_set_updated_data

    def record_notify(data: dict) -> None:
        notified.append(data)
        original_notify(data)

    coordinator.async_set_updated_data = record_notify

    async def scenario() -> None:
        release_outlet = asyncio.Event()

        async def get_state(device: Device) -> dict[str, object]:
            if device.device_id == outlet.device_id:
                await release_outlet.wait()
                return {"state": {"state": "open", "power": 7}}
            return {"state": "normal", "reportAt": now.isoformat()}

        coordinator._client = SimpleNamespace(get_state=get_state, host="127.0.0.1")
        refresh = asyncio.ensure_future(coordinator._async_update_data())
        for _ in range(20):
            await _yield(0)
        assert not refresh.done()
        assert coordinator.get_state(sensor.device_id)["state"] == "normal"
        assert notified and notified[-1][sensor.device_id]["state"] == "normal"
        assert notified[-1][outlet.device_id]["state"] == {}
        release_outlet.set()
        refreshed = await refresh
        assert refreshed[outlet.device_id]["state"]["power"] == 7

    asyncio.run(scenario())


def test_first_refresh_does_not_wait_for_live_reads(monkeypatch) -> None:
    """At startup the live lane runs in the background; cached reads are applied at once."""
    now = datetime.now(UTC)
    _pin_clock(monkeypatch, now)
    coordinator = make_coordinator()
    outlet = _outlet()
    sensor = _leak_sensor()
    for device in (outlet, sensor):
        coordinator._devices[device.device_id] = device
    reads: list[str] = []

    async def get_state(device: Device) -> dict[str, object]:
        reads.append(device.device_id)
        if device.device_id == outlet.device_id:
            return {"state": {"state": "open", "power": 3}}
        return {"state": "normal", "reportAt": now.isoformat()}

    coordinator._client = SimpleNamespace(get_state=get_state, host="127.0.0.1")
    coordinator._defer_live_reads = True  # what _async_setup sets for the first refresh

    refreshed = asyncio.run(coordinator._async_update_data())

    assert reads == [sensor.device_id]
    assert refreshed[sensor.device_id]["state"] == "normal"
    assert outlet.device_id not in refreshed
    live_lane = coordinator.hass._scheduled_coroutines[-1]

    asyncio.run(live_lane)

    assert reads == [sensor.device_id, outlet.device_id]
    assert coordinator.get_state(outlet.device_id)["state"]["power"] == 3
    assert coordinator._live_lane is None
    assert coordinator._defer_live_reads is False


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
    coordinator._poll_backoff[outlet.device_id] = (5, now + timedelta(minutes=30))
    reads: list[str] = []

    async def get_state(device: Device) -> dict[str, object]:
        reads.append(device.device_id)
        raise UNREACHABLE

    coordinator._client = SimpleNamespace(get_state=get_state, host="127.0.0.1")

    refreshed = asyncio.run(coordinator._async_update_data())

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
    coordinator._poll_backoff[outlet.device_id] = (3, now + timedelta(minutes=20))
    coordinator._client = SimpleNamespace(host="127.0.0.1")

    refreshed = asyncio.run(coordinator._async_update_data())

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

    refreshed = asyncio.run(coordinator._async_update_data())
    assert refreshed[outlet.device_id]["online"] is True
    assert outlet.device_id not in coordinator._contacts
    assert "lastContactAt" not in refreshed[outlet.device_id]

    reachable = False
    clock[0] = start + timedelta(minutes=5)
    refreshed = asyncio.run(coordinator._async_update_data())
    assert refreshed[outlet.device_id]["online"] is True

    clock[0] = start + timedelta(minutes=31)
    refreshed = asyncio.run(coordinator._async_update_data())
    assert refreshed[outlet.device_id]["online"] is False
    assert outlet.device_id not in coordinator._contacts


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

    refreshed = asyncio.run(coordinator._async_update_data())
    assert refreshed[outlet.device_id]["online"] is True
    assert coordinator._poll_backoff[outlet.device_id][0] == 1

    clock[0] = start + timedelta(minutes=5)
    refreshed = asyncio.run(coordinator._async_update_data())
    assert refreshed[outlet.device_id]["online"] is True
    failures, until = coordinator._poll_backoff[outlet.device_id]
    assert failures == 2
    assert until > clock[0]

    clock[0] = start + timedelta(minutes=10)
    asyncio.run(coordinator._async_update_data())
    assert reads == 2  # backed off: not read again yet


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
        for _ in range(20):
            await _yield(0)
        assert reads == []
        coordinator._live_read_lock.release()
        assert await discovery is True
        assert reads == [outlet.device_id]

        await coordinator._live_read_lock.acquire()
        command = asyncio.ensure_future(
            coordinator.async_send_command(outlet.device_id, {"state": "close"})
        )
        for _ in range(20):
            await _yield(0)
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

    hub_devices.append(outlet)
    assert asyncio.run(coordinator._async_refresh_devices()) is True
    assert reads == [outlet.device_id]  # initial read of the re-added device

    refreshed = asyncio.run(coordinator._async_update_data())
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

    refreshed = asyncio.run(coordinator._async_update_data())

    assert outlet.device_id not in refreshed
    assert outlet.device_id not in coordinator._states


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

    refreshed = asyncio.run(coordinator._async_update_data())

    assert polls == 2
    assert refreshed[sensor.device_id]["state"] == "normal"

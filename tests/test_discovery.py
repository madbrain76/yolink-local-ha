"""Device discovery, registry updates, and hub health."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import aiohttp
from homeassistant.helpers import device_registry as dr
from yolink_test_helpers import make_coordinator, make_device, make_device_id

from custom_components.yolocal.api.device import Device
from custom_components.yolocal.api.mqtt import DeviceEvent
from custom_components.yolocal.const import DOMAIN
from custom_components.yolocal.coordinator import YoLocalCoordinator


def test_async_setup_removes_stale_registry_devices() -> None:
    """Startup should purge registry devices no longer present on the hub."""
    coordinator = make_coordinator()
    active = make_device(device_id=make_device_id("active"), device_type="DoorSensor")
    stale_device_id = make_device_id("stale")

    registry = dr.async_get(coordinator.hass)
    registry.devices[frozenset({(DOMAIN, stale_device_id)})] = SimpleNamespace(
        id="stale-device-id",
        identifiers={(DOMAIN, stale_device_id)},
        config_entry_id="entry",
    )
    from homeassistant.helpers import entity_registry as er

    entity_registry = er.async_get(coordinator.hass)
    entity_registry.entities["sensor.stale_battery"] = SimpleNamespace(
        entity_id="sensor.stale_battery",
        unique_id=f"{stale_device_id}_battery",
        config_entry_id="entry",
    )
    entity_registry.entities["binary_sensor.stale_sensor"] = SimpleNamespace(
        entity_id="binary_sensor.stale_sensor",
        unique_id=stale_device_id,
        config_entry_id="entry",
    )

    async def get_devices() -> list[Device]:
        return [active]

    async def get_state(_device: Device) -> dict[str, object]:
        return {
            "reportAt": "2026-03-09T12:00:00+00:00",
            "state": {"battery": 4, "state": "closed"},
        }

    async def connect_mqtt() -> None:
        return None

    coordinator._client = SimpleNamespace(
        get_devices=get_devices,
        get_state=get_state,
        host="127.0.0.1",
    )
    coordinator._connect_mqtt = connect_mqtt

    asyncio.run(coordinator._async_setup())

    assert registry.async_get_device(identifiers={(DOMAIN, stale_device_id)}) is None
    assert entity_registry.async_get("sensor.stale_battery") is None
    assert entity_registry.async_get("binary_sensor.stale_sensor") is None
    for coro in coordinator.hass._scheduled_coroutines:
        coro.close()


def _unknown_device_event(device_id: str, msgid: str) -> DeviceEvent:
    """Build an MQTT report for a device the coordinator has never seen."""
    return DeviceEvent.from_payload(
        {
            "deviceId": device_id,
            "event": "THSensor.Report",
            "msgid": msgid,
            "time": int(datetime.now(UTC).timestamp() * 1000),
            "data": {"temperature": 20.0, "humidity": 40.0},
        }
    )


def _run_until_discovery_stops(
    coordinator: YoLocalCoordinator,
    refresh: Callable[[], Awaitable[bool]],
    hint: Callable[[], None],
    settle: float = 0.05,
) -> None:
    """Drive the discovery loop with one hint, then stop it."""
    passes = asyncio.Event()

    async def counting_refresh() -> bool:
        result = await refresh()
        passes.set()
        return result

    async def scenario() -> None:
        coordinator._async_refresh_devices = counting_refresh
        task = asyncio.create_task(coordinator._async_device_discovery_loop())
        await asyncio.sleep(0)
        hint()
        try:
            await asyncio.wait_for(passes.wait(), timeout=2)
            await asyncio.sleep(settle)
        finally:
            coordinator._shutdown = True
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

    asyncio.run(scenario())


def test_unknown_device_event_triggers_immediate_discovery() -> None:
    """A report from an unlearned device must not wait out the timer."""
    coordinator = make_coordinator()
    calls = 0

    async def refresh() -> bool:
        nonlocal calls
        calls += 1
        return False

    _run_until_discovery_stops(
        coordinator,
        refresh,
        lambda: coordinator._on_device_event(
            _unknown_device_event(make_device_id("ghost"), "hint-1")
        ),
    )
    assert calls == 1


def test_discovery_hint_burst_causes_a_single_pass() -> None:
    """A hub flushing queued reports must not queue a pass per report."""
    coordinator = make_coordinator()
    calls = 0

    async def refresh() -> bool:
        nonlocal calls
        calls += 1
        return False

    def hint() -> None:
        for index in range(5):
            coordinator._on_device_event(
                _unknown_device_event(make_device_id(f"ghost{index}"), f"burst-{index}")
            )

    _run_until_discovery_stops(coordinator, refresh, hint)
    assert calls == 1


def test_discovery_hints_respect_minimum_spacing(monkeypatch) -> None:
    """Two hints in quick succession cannot cause back-to-back passes."""
    monkeypatch.setattr(
        "custom_components.yolocal.coordinator.DEVICE_DISCOVERY_MIN_SPACING",
        timedelta(seconds=0.3),
    )
    coordinator = make_coordinator()
    calls = 0
    first_pass = asyncio.Event()

    async def refresh() -> bool:
        nonlocal calls
        calls += 1
        first_pass.set()
        return False

    async def scenario() -> None:
        coordinator._async_refresh_devices = refresh
        task = asyncio.create_task(coordinator._async_device_discovery_loop())
        await asyncio.sleep(0)
        coordinator._on_device_event(
            _unknown_device_event(make_device_id("ghost-a"), "hint-a")
        )
        try:
            await asyncio.wait_for(first_pass.wait(), timeout=2)
            coordinator._on_device_event(
                _unknown_device_event(make_device_id("ghost-b"), "hint-b")
            )
            await asyncio.sleep(0.05)
            assert calls == 1, "second hint bypassed the spacing guard"
            await asyncio.sleep(0.5)
            assert calls == 2, "a spaced hint never produced a second pass"
        finally:
            coordinator._shutdown = True
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

    asyncio.run(scenario())


def test_repeated_unknown_device_events_hint_once() -> None:
    """Continued reports from a device we cannot learn must not spam."""
    coordinator = make_coordinator()
    hints = 0

    def request() -> None:
        nonlocal hints
        hints += 1

    coordinator._request_device_discovery = request
    device_id = make_device_id("ghost")
    for index in range(3):
        coordinator._on_device_event(_unknown_device_event(device_id, f"same-{index}"))

    assert hints == 1
    assert coordinator._discovery_hinted == {device_id}


def test_discovery_hint_clears_once_the_device_is_known() -> None:
    """A learned device must be able to hint again after a later removal."""
    coordinator = make_coordinator()
    device = make_device(device_type="THSensor")
    coordinator._devices[device.device_id] = device
    coordinator._discovery_hinted.add(device.device_id)

    async def get_devices() -> list[Device]:
        return [device]

    coordinator._client = SimpleNamespace(get_devices=get_devices, host="127.0.0.1")
    asyncio.run(coordinator._async_refresh_devices())

    assert device.device_id not in coordinator._discovery_hinted


def test_async_refresh_devices_notifies_listeners_for_new_device() -> None:
    """Device additions should notify listeners and seed initial state."""
    listener_calls: list[tuple[list[str], list[str]]] = []

    coordinator = make_coordinator()
    existing = make_device(device_id=make_device_id("existing"), device_type="DoorSensor")
    added = make_device(device_id=make_device_id("added"), device_type="DoorSensor")
    coordinator._devices = {existing.device_id: existing}
    coordinator._states[existing.device_id] = {"state": {"battery": 1}}
    coordinator.register_device_registry_listener(
        lambda added_devices, removed_devices: listener_calls.append(
            (
                [device.device_id for device in added_devices],
                [device.device_id for device in removed_devices],
            )
        )
    )

    async def get_devices() -> list[Device]:
        return [existing, added]

    async def get_state(device: Device) -> dict[str, object]:
        if device.device_id == added.device_id:
            return {
                "reportAt": "2026-03-09T12:00:00+00:00",
                "state": {"battery": 4, "state": "closed"},
            }
        raise AssertionError("unexpected get_state call")

    coordinator._client = SimpleNamespace(
        get_devices=get_devices,
        get_state=get_state,
        host="127.0.0.1",
    )

    refreshed = asyncio.run(coordinator._async_refresh_devices())

    assert refreshed is True
    assert coordinator._states[existing.device_id]["state"]["battery"] == 1
    assert coordinator._states[added.device_id]["state"]["battery"] == 4
    assert set(coordinator._devices) == {existing.device_id, added.device_id}
    assert listener_calls == [([added.device_id], [])]


def test_async_refresh_devices_notifies_listeners_for_removed_device() -> None:
    """Device removals should notify listeners and drop stale cached state."""
    listener_calls: list[tuple[list[str], list[str]]] = []

    coordinator = make_coordinator()
    kept = make_device(device_id=make_device_id("kept"), device_type="DoorSensor")
    removed = make_device(device_id=make_device_id("removed"), device_type="DoorSensor")
    coordinator._devices = {
        kept.device_id: kept,
        removed.device_id: removed,
    }
    coordinator._states[kept.device_id] = {"state": {"battery": 1}}
    coordinator._states[removed.device_id] = {"state": {"battery": 4}}
    coordinator.register_device_registry_listener(
        lambda added_devices, removed_devices: listener_calls.append(
            (
                [device.device_id for device in added_devices],
                [device.device_id for device in removed_devices],
            )
        )
    )

    async def get_devices() -> list[Device]:
        return [kept]

    coordinator._client = SimpleNamespace(
        get_devices=get_devices,
        get_state=None,
        host="127.0.0.1",
    )

    refreshed = asyncio.run(coordinator._async_refresh_devices())

    assert refreshed is True
    assert removed.device_id not in coordinator._states
    assert set(coordinator._devices) == {kept.device_id}
    assert listener_calls == [([], [removed.device_id])]


def test_async_refresh_devices_removes_device_registry_entry() -> None:
    """Removed devices should be deleted from the HA device registry."""
    coordinator = make_coordinator()
    kept = make_device(device_id=make_device_id("kept-reg"), device_type="DoorSensor")
    removed = make_device(
        device_id=make_device_id("removed-reg"),
        device_type="DoorSensor",
    )
    coordinator._devices = {
        kept.device_id: kept,
        removed.device_id: removed,
    }

    registry = dr.async_get(coordinator.hass)
    removed_identifiers = frozenset({(DOMAIN, removed.device_id)})
    registry.devices[removed_identifiers] = SimpleNamespace(
        id="device-registry-id",
        identifiers={(DOMAIN, removed.device_id)},
        config_entry_id="entry",
    )

    async def get_devices() -> list[Device]:
        return [kept]

    coordinator._client = SimpleNamespace(
        get_devices=get_devices,
        get_state=None,
        host="127.0.0.1",
    )

    refreshed = asyncio.run(coordinator._async_refresh_devices())

    assert refreshed is True
    assert registry.async_get_device(identifiers={(DOMAIN, removed.device_id)}) is None


def test_async_refresh_devices_debounces_hub_health_failure() -> None:
    """A single device-list failure should not mark the coordinator unhealthy."""
    coordinator = make_coordinator()
    failure = aiohttp.ClientConnectionError("all hosts offline")

    async def get_devices() -> list[Device]:
        raise failure

    coordinator._client = SimpleNamespace(
        get_devices=get_devices,
        get_state=None,
        host="127.0.0.1",
    )

    first_refreshed = asyncio.run(coordinator._async_refresh_devices())

    assert first_refreshed is False
    assert coordinator.last_update_success is True
    assert coordinator.last_exception is None

    second_refreshed = asyncio.run(coordinator._async_refresh_devices())

    assert second_refreshed is False
    assert coordinator.last_update_success is False
    assert coordinator.last_exception is failure


def test_async_refresh_devices_clears_unhealthy_status_after_hub_recovery() -> None:
    """A later successful device-list call should clear the coordinator error."""
    coordinator = make_coordinator()
    coordinator.async_set_update_error(aiohttp.ClientConnectionError("offline"))
    device = make_device(device_id=make_device_id("recovered"), device_type="DoorSensor")
    coordinator._devices = {device.device_id: device}
    coordinator._states = {device.device_id: {"state": {"battery": 4}}}

    async def get_devices() -> list[Device]:
        return [device]

    coordinator._client = SimpleNamespace(
        get_devices=get_devices,
        get_state=None,
        host="127.0.0.1",
    )

    refreshed = asyncio.run(coordinator._async_refresh_devices())

    assert refreshed is False
    assert coordinator.last_update_success is True
    assert coordinator.last_exception is None
    assert coordinator.data == coordinator._states


def test_state_refresh_failure_does_not_mark_hub_unhealthy() -> None:
    """Per-device state refresh failures should not mark hub health bad."""
    coordinator = make_coordinator()

    async def update_data() -> dict[str, dict[str, object]]:
        raise aiohttp.ClientConnectionError("state refresh failed")

    sleep_calls = 0

    async def fake_sleep(_interval: float) -> None:
        nonlocal sleep_calls
        sleep_calls += 1
        if sleep_calls > 1:
            raise RuntimeError("stop")

    original_sleep = asyncio.sleep
    coordinator._async_update_data = update_data
    asyncio.sleep = fake_sleep
    try:
        try:
            asyncio.run(coordinator._async_state_refresh_loop())
        except RuntimeError as exc:
            assert str(exc) == "stop"
    finally:
        asyncio.sleep = original_sleep

    assert coordinator.last_update_success is True
    assert coordinator.last_exception is None


def test_device_discovery_loop_keeps_running_after_change(monkeypatch) -> None:
    """Discovery keeps polling through a membership change and a fault."""
    monkeypatch.setattr(
        "custom_components.yolocal.coordinator.DEVICE_DISCOVERY_INTERVAL",
        timedelta(seconds=0),
    )
    monkeypatch.setattr(
        "custom_components.yolocal.coordinator.DEVICE_DISCOVERY_MIN_SPACING",
        timedelta(seconds=0),
    )
    coordinator = make_coordinator()
    # A membership change, an unchanged pass, then an unexpected fault.
    refresh_results: list[object] = [True, False, RuntimeError("boom"), False]
    refresh_calls: list[str] = []

    enough = asyncio.Event()

    async def fake_refresh_devices() -> bool:
        # An interval of zero leaves no other suspension point, so the stub
        # must yield or the loop starves the task watching it.
        await asyncio.sleep(0)
        refresh_calls.append("called")
        if len(refresh_calls) >= 4:
            enough.set()
        result = refresh_results[min(len(refresh_calls) - 1, len(refresh_results) - 1)]
        if isinstance(result, Exception):
            raise result
        return bool(result)

    coordinator._async_refresh_devices = fake_refresh_devices

    async def scenario() -> None:
        task = asyncio.create_task(coordinator._async_device_discovery_loop())
        try:
            await asyncio.wait_for(enough.wait(), timeout=5)
        finally:
            coordinator._shutdown = True
            coordinator._request_device_discovery()
            with suppress(asyncio.CancelledError, TimeoutError):
                await asyncio.wait_for(task, timeout=2)

    asyncio.run(scenario())

    assert len(refresh_calls) >= 4, "the loop died on a refresh fault"

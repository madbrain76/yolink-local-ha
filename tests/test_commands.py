"""Command state readback, retries, and failure handling."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import aiohttp
from yolink_test_helpers import (
    deliver_mqtt_report,
    make_coordinator,
    make_device,
    make_device_id,
)

from custom_components.yolocal.api.client import ApiError
from custom_components.yolocal.api.device import Device
from custom_components.yolocal.entity import YoLocalEntity


def test_async_send_command_refreshes_state_and_notifies_coordinator() -> None:
    """Command refresh should publish the authoritative post-command state."""
    coordinator = make_coordinator()
    device = make_device(device_id=make_device_id("outlet"), device_type="Outlet")
    coordinator._devices[device.device_id] = device
    coordinator._states[device.device_id] = {"state": {"state": "closed"}}

    calls: list[tuple[str, object]] = []

    async def set_state(_device: Device, params: dict[str, object]) -> dict[str, object]:
        calls.append(("set_state", params))
        return {"ok": True}

    async def get_state(_device: Device) -> dict[str, object]:
        calls.append(("get_state", None))
        return {
            "reportAt": "2026-05-22T12:00:00+00:00",
            "state": {"state": "open"},
        }

    coordinator._client = SimpleNamespace(set_state=set_state, get_state=get_state)

    result = asyncio.run(
        coordinator.async_send_command(device.device_id, {"state": "open"})
    )

    assert result == {"ok": True}
    assert calls == [("set_state", {"state": "open"}), ("get_state", None)]
    assert coordinator.get_state(device.device_id)["state"]["state"] == "open"
    assert coordinator.data == coordinator._states


def test_async_send_command_retries_transient_failure_before_offline() -> None:
    """Command failures should be retried before marking a device offline."""
    coordinator = make_coordinator()
    device = make_device(device_id=make_device_id("outlet"), device_type="Outlet")
    coordinator._devices[device.device_id] = device
    coordinator._states[device.device_id] = {
        "online": True,
        "state": {"power": 57, "state": "open", "watt": 0},
    }
    calls: list[tuple[str, object]] = []

    async def set_state(_device: Device, params: dict[str, object]) -> dict[str, object]:
        calls.append(("set_state", params))
        if len(calls) == 1:
            raise ApiError("000201", "Cannot connect to the device", "Outlet.setState")
        return {"ok": True}

    async def get_state(_device: Device) -> dict[str, object]:
        calls.append(("get_state", None))
        return {"state": {"power": 12, "state": "closed", "watt": 0}}

    coordinator._client = SimpleNamespace(set_state=set_state, get_state=get_state)

    result = asyncio.run(
        coordinator.async_send_command(device.device_id, {"state": "closed"})
    )

    assert result == {"ok": True}
    assert calls == [
        ("set_state", {"state": "closed"}),
        ("set_state", {"state": "closed"}),
        ("get_state", None),
    ]
    assert coordinator.get_state(device.device_id).get("online", True) is True
    assert coordinator.get_state(device.device_id)["state"]["state"] == "closed"


def test_async_send_command_marks_offline_after_repeated_transient_failures() -> None:
    """Repeated command radio failures should mark the device offline."""
    coordinator = make_coordinator()
    device = make_device(device_id=make_device_id("outlet"), device_type="Outlet")
    coordinator._devices[device.device_id] = device
    coordinator._states[device.device_id] = {
        "online": True,
        "state": {"power": 57, "state": "open", "watt": 0},
    }
    calls = 0

    async def set_state(_device: Device, _params: dict[str, object]) -> dict[str, object]:
        nonlocal calls
        calls += 1
        raise ApiError("000201", "Cannot connect to the device", "Outlet.setState")

    coordinator._client = SimpleNamespace(set_state=set_state)

    try:
        asyncio.run(coordinator.async_send_command(device.device_id, {"state": "closed"}))
    except ApiError as err:
        assert err.code == "000201"
    else:
        raise AssertionError("expected ApiError")

    assert calls == 3
    assert coordinator.get_state(device.device_id)["online"] is False
    assert coordinator.get_state(device.device_id)["state"]["state"] == "open"


def test_async_send_command_accepts_matching_state_after_transport_error() -> None:
    """A transport error should be suppressed when read-back shows target state."""
    coordinator = make_coordinator()
    device = make_device(device_id=make_device_id("outlet-recovered"), device_type="Outlet")
    coordinator._devices[device.device_id] = device
    coordinator._states[device.device_id] = {"state": {"state": "closed"}}
    calls: list[tuple[str, object]] = []
    sleeps: list[float] = []

    async def set_state(_device: Device, params: dict[str, object]) -> dict[str, object]:
        calls.append(("set_state", params))
        raise aiohttp.ClientConnectionError()

    async def get_state(_device: Device) -> dict[str, object]:
        calls.append(("get_state", None))
        return {"state": {"state": "open"}}

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    original_sleep = asyncio.sleep
    coordinator._client = SimpleNamespace(set_state=set_state, get_state=get_state)
    asyncio.sleep = fake_sleep
    try:
        result = asyncio.run(
            coordinator.async_send_command(device.device_id, {"state": "open"})
        )
    finally:
        asyncio.sleep = original_sleep

    assert result == {}
    assert calls == [
        ("set_state", {"state": "open"}),
        ("get_state", None),
        ("get_state", None),
    ]
    assert sleeps == [2.0]
    assert coordinator.get_state(device.device_id)["state"]["state"] == "open"


def test_async_send_command_retries_transport_error_when_readback_fails() -> None:
    """A transport error should retry once when read-back cannot verify success."""
    coordinator = make_coordinator()
    device = make_device(device_id=make_device_id("outlet-readback-fail"), device_type="Outlet")
    coordinator._devices[device.device_id] = device
    coordinator._states[device.device_id] = {"state": {"state": "closed"}}
    calls: list[tuple[str, object]] = []

    async def set_state(_device: Device, params: dict[str, object]) -> dict[str, object]:
        calls.append(("set_state", params))
        if len([call for call in calls if call[0] == "set_state"]) == 1:
            raise aiohttp.ClientConnectionError()
        return {"ok": True}

    async def get_state(_device: Device) -> dict[str, object]:
        calls.append(("get_state", None))
        if len([call for call in calls if call[0] == "get_state"]) == 1:
            raise aiohttp.ClientConnectionError()
        return {"state": {"state": "open"}}

    async def fake_sleep(_delay: float) -> None:
        return None

    original_sleep = asyncio.sleep
    coordinator._client = SimpleNamespace(set_state=set_state, get_state=get_state)
    asyncio.sleep = fake_sleep
    try:
        result = asyncio.run(
            coordinator.async_send_command(device.device_id, {"state": "open"})
        )
    finally:
        asyncio.sleep = original_sleep

    assert result == {"ok": True}
    assert calls == [
        ("set_state", {"state": "open"}),
        ("get_state", None),
        ("set_state", {"state": "open"}),
        ("get_state", None),
    ]
    assert coordinator.get_state(device.device_id)["state"]["state"] == "open"


def test_async_send_command_retries_transport_error_when_state_not_target() -> None:
    """A transport error should retry once when read-back is not at target state."""
    coordinator = make_coordinator()
    device = make_device(device_id=make_device_id("outlet-retry-transport"), device_type="Outlet")
    coordinator._devices[device.device_id] = device
    coordinator._states[device.device_id] = {"state": {"state": "closed"}}
    calls: list[tuple[str, object]] = []

    async def set_state(_device: Device, params: dict[str, object]) -> dict[str, object]:
        calls.append(("set_state", params))
        if len([call for call in calls if call[0] == "set_state"]) == 1:
            raise aiohttp.ClientConnectionError()
        return {"ok": True}

    async def get_state(_device: Device) -> dict[str, object]:
        calls.append(("get_state", None))
        if len([call for call in calls if call[0] == "get_state"]) == 1:
            return {"state": {"state": "closed"}}
        return {"state": {"state": "open"}}

    async def fake_sleep(_delay: float) -> None:
        return None

    original_sleep = asyncio.sleep
    coordinator._client = SimpleNamespace(set_state=set_state, get_state=get_state)
    asyncio.sleep = fake_sleep
    try:
        result = asyncio.run(
            coordinator.async_send_command(device.device_id, {"state": "open"})
        )
    finally:
        asyncio.sleep = original_sleep

    assert result == {"ok": True}
    assert calls == [
        ("set_state", {"state": "open"}),
        ("get_state", None),
        ("set_state", {"state": "open"}),
        ("get_state", None),
    ]
    assert coordinator.get_state(device.device_id)["state"]["state"] == "open"


def test_async_send_command_matches_valve_close_report_after_transport_error() -> None:
    """Manipulator close command should match reported state=closed."""
    coordinator = make_coordinator()
    device = make_device(device_id=make_device_id("valve-recovered"), device_type="Manipulator")
    coordinator._devices[device.device_id] = device
    coordinator._states[device.device_id] = {"state": {"state": "open"}}

    async def set_state(_device: Device, _params: dict[str, object]) -> dict[str, object]:
        raise aiohttp.ClientConnectionError()

    async def get_state(_device: Device) -> dict[str, object]:
        return {"state": {"state": "closed"}}

    async def fake_sleep(_delay: float) -> None:
        return None

    original_sleep = asyncio.sleep
    coordinator._client = SimpleNamespace(set_state=set_state, get_state=get_state)
    asyncio.sleep = fake_sleep
    try:
        result = asyncio.run(
            coordinator.async_send_command(device.device_id, {"state": "close"})
        )
    finally:
        asyncio.sleep = original_sleep

    assert result == {}
    assert coordinator.get_state(device.device_id)["state"]["state"] == "closed"


def test_async_send_command_marks_offline_despite_recent_contact() -> None:
    """A device that ignores three commands is failing, however recently it spoke.

    The read-path contact grace must not leak onto commands: a setState that
    cannot reach the device is direct evidence, and the automation needs both
    the raise and an offline device.
    """
    coordinator = make_coordinator()
    device = make_device(device_id=make_device_id("outlet"), device_type="Outlet")
    coordinator._devices[device.device_id] = device
    deliver_mqtt_report(coordinator, device)
    assert YoLocalEntity(coordinator, device).available is True
    calls = 0

    async def set_state(_device: Device, _params: dict[str, object]) -> dict[str, object]:
        nonlocal calls
        calls += 1
        raise ApiError("000201", "Cannot connect to the device", "Outlet.setState")

    coordinator._client = SimpleNamespace(set_state=set_state, host="127.0.0.1")

    try:
        asyncio.run(coordinator.async_send_command(device.device_id, {"state": "closed"}))
    except ApiError as err:
        assert err.code == "000201"
    else:
        raise AssertionError("expected ApiError")

    assert calls == 3
    assert coordinator.get_state(device.device_id)["online"] is False
    assert YoLocalEntity(coordinator, device).available is False

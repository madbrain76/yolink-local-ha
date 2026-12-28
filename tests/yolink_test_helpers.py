"""Shared YoLink device, coordinator, and event builders."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from custom_components.yolocal.api.client import HubClock
from custom_components.yolocal.api.device import Device
from custom_components.yolocal.api.mqtt import DeviceEvent
from custom_components.yolocal.coordinator import YoLocalCoordinator


def make_device_id(label: str = "device") -> str:
    """Create a generic test device id."""
    return f"test-{label}"


def make_app_eui(model_num: str) -> str:
    """Create a synthetic appEui with the requested model number."""
    return f"000000{model_num}000000"


def make_device(
    *,
    device_id: str = make_device_id(),
    device_type: str = "THSensor",
    display_type: str | None = None,
    model: str | None = "YS8001-UC",
) -> Device:
    """Create a test device."""
    return Device(
        device_id=device_id,
        name="Test Device",
        token="token",
        device_type=device_type,
        display_type=display_type or device_type,
        model=model,
    )


def make_hub_clock(*, ahead: float = 0) -> HubClock:
    """Create a hub clock that a reply showed to be ``ahead`` seconds ahead of HA's."""
    clock = HubClock()
    now = datetime.now(UTC)
    clock.note_reply(now + timedelta(seconds=ahead), now, now)
    return clock


def make_coordinator() -> YoLocalCoordinator:
    """Create a coordinator with stub dependencies."""
    scheduled_coroutines: list[object] = []

    def async_create_task(coro):
        scheduled_coroutines.append(coro)
        return SimpleNamespace(coro=coro, done=lambda: False, cancel=lambda: None)

    def async_create_background_task(coro, _name):
        scheduled_coroutines.append(coro)
        return SimpleNamespace(coro=coro, done=lambda: False, cancel=lambda: None)

    hass = SimpleNamespace(
        async_create_task=async_create_task,
        async_create_background_task=async_create_background_task,
        _scheduled_coroutines=scheduled_coroutines,
    )
    token_manager = SimpleNamespace(client_id="client")
    client = SimpleNamespace(host="127.0.0.1")
    session = SimpleNamespace()
    return YoLocalCoordinator(
        hass=hass,
        client=client,
        token_manager=token_manager,
        session=session,
        config_entry_id="entry",
        net_id="net",
        hub_clock=make_hub_clock(),
    )


def run_background_tasks(coordinator: YoLocalCoordinator) -> None:
    """Start background tasks on the running loop, as Home Assistant does.

    ``make_coordinator`` holds them unstarted instead; tests that need the live
    lane to run alongside a refresh, or to be cancelled, use real tasks.
    """
    coordinator.hass.async_create_background_task = lambda coro, _name: (
        asyncio.ensure_future(coro)
    )


async def refresh_states(coordinator: YoLocalCoordinator) -> dict[str, dict]:
    """Run one refresh and the live reads it queued, then return the cached states.

    A refresh applies cached reads before it returns, but outlets and water
    meter controllers are read in a background lane it does not wait for.
    """
    await coordinator._async_update_data()
    lane = coordinator._live_lane
    if lane is not None:
        await (lane if isinstance(lane, asyncio.Future) else lane.coro)
    return coordinator._states.copy()


def deliver_mqtt_report(
    coordinator: YoLocalCoordinator,
    device: Device,
    *,
    online: bool | None = None,
    reported_at: datetime | None = None,
    power: int = 57,
    outlet_state: str | None = "open",
) -> None:
    """Deliver a wire-format MQTT report through the real payload parser.

    ``outlet_state=None`` sends a power-only report without the switch position.
    """
    reported_at = reported_at or datetime.now(UTC)
    state: dict[str, object] = {"power": power, "watt": 0}
    if outlet_state is not None:
        state["state"] = outlet_state
    raw: dict[str, object] = {
        "deviceId": device.device_id,
        "event": "report",
        "time": int(reported_at.timestamp() * 1000),
        "data": {"state": state},
    }
    if online is not None:
        raw["online"] = online
    coordinator._on_device_event(DeviceEvent.from_payload(raw))

"""Shared YoLink device, coordinator, and event builders."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace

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
    )


def deliver_mqtt_report(
    coordinator: YoLocalCoordinator,
    device: Device,
    *,
    online: bool | None = None,
    reported_at: datetime | None = None,
    power: int = 57,
) -> None:
    """Deliver a wire-format MQTT report through the real payload parser."""
    reported_at = reported_at or datetime.now(UTC)
    raw: dict[str, object] = {
        "deviceId": device.device_id,
        "event": "report",
        "time": int(reported_at.timestamp() * 1000),
        "data": {"state": {"power": power, "state": "open", "watt": 0}},
    }
    if online is not None:
        raw["online"] = online
    coordinator._on_device_event(DeviceEvent.from_payload(raw))

"""Signal strength of every device and the YS5018-UC temperature."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from lock_v2_helpers import lock_v2_capture
from yolink_test_helpers import make_coordinator, make_device

import custom_components.yolocal.coordinator as coordinator_module
import custom_components.yolocal.sensor as sensor_module
from custom_components.yolocal.api.client import MqttConnection
from custom_components.yolocal.api.mqtt import DeviceEvent
from custom_components.yolocal.sensor import (
    YoLocalSignalStrengthSensor,
    YoLocalTemperatureSensor,
    build_sensor_entities,
)

CAPTURES = Path(__file__).resolve().parents[1] / "captures/devices"


def _coordinator_with(device, payload: dict):
    """Return a coordinator that holds one device and one getState reply."""
    coordinator = make_coordinator()
    coordinator._devices[device.device_id] = device
    coordinator._states[device.device_id] = coordinator._normalize_http_state(payload, device)
    return coordinator


def _capture(name: str) -> dict:
    return json.loads((CAPTURES / name).read_text())["response"]["data"]


def _temperature_sensors(device, payload: dict) -> list[YoLocalTemperatureSensor]:
    return [
        entity
        for entity in build_sensor_entities(_coordinator_with(device, payload), device)
        if isinstance(entity, YoLocalTemperatureSensor)
    ]


def test_ys5018_temperature_from_the_capture() -> None:
    """The YS5018-UC sends its temperature next to `state`, in Celsius."""
    device = make_device(device_type="WaterMeterController", model="YS5018-UC")
    [sensor] = _temperature_sensors(device, _capture("WaterMeterController-2/http_initial.json"))
    assert sensor.unique_id == f"{device.device_id}_temperature"
    assert sensor.native_value == 25.2


@pytest.mark.parametrize("model", ["YS5009-UC", None])
def test_other_water_meters_have_no_temperature(model) -> None:
    """No other water meter is known to send one."""
    device = make_device(device_type="WaterMeterController", model=model)
    payload = _capture("WaterMeterController-1/http_cached_state.json")
    assert _temperature_sensors(device, payload) == []


def test_temperature_does_not_depend_on_the_conversion_models(monkeypatch) -> None:
    """How a meter converts its readings says nothing about a temperature."""
    monkeypatch.setattr(sensor_module, "STEPS_PER_UNIT_MODELS", ("YS5018", "YS5099"))
    payload = _capture("WaterMeterController-2/http_initial.json")
    converts = make_device(device_type="WaterMeterController", model="YS5099-UC")
    assert _temperature_sensors(converts, payload) == []
    monkeypatch.setattr(sensor_module, "STEPS_PER_UNIT_MODELS", ())
    measures = make_device(device_type="WaterMeterController", model="YS5018-UC")
    assert len(_temperature_sensors(measures, payload)) == 1


def _signal_sensor(coordinator, device) -> YoLocalSignalStrengthSensor:
    [sensor] = [
        entity
        for entity in build_sensor_entities(coordinator, device)
        if isinstance(entity, YoLocalSignalStrengthSensor)
    ]
    assert sensor.unique_id == f"{device.device_id}_signal_strength"
    return sensor


def _signal(device_type: str, payload: dict, model: str | None = None):
    device = make_device(device_type=device_type, model=model)
    return _signal_sensor(_coordinator_with(device, payload), device).native_value


def test_signal_strength_is_enabled_by_default() -> None:
    """New signal-strength entities are enabled automatically."""
    device = make_device(device_type="LeakSensor")
    sensor = _signal_sensor(_coordinator_with(device, {"state": {"state": "normal"}}), device)
    assert sensor._attr_entity_registry_enabled_default is True


def test_signal_strength_from_each_payload_shape() -> None:
    """The signal is read wherever the hub puts loraInfo, and 0 is no measurement."""
    flowsmart = _capture("WaterMeterController-2/http_initial.json")
    assert _signal("WaterMeterController", flowsmart, "YS5018-UC") == -38
    # Battery devices answer from the hub's cache, one level down.
    assert _signal("LeakSensor", {"state": {"state": "normal", "loraInfo": {"signal": -46}}}) == -46
    # An outlet's reply is flat.
    assert _signal("Outlet", {"state": "open", "loraInfo": {"signal": -21}}) == -21
    assert _signal("Outlet", _capture("Outlet-1/http_initial.json")) is None


@pytest.mark.parametrize("lora_info", [None, {}, {"signal": None}, {"signal": True}, "x"])
def test_signal_strength_without_a_number_is_unknown(lora_info) -> None:
    """Nothing is guessed from a missing or malformed value."""
    assert _signal("LeakSensor", {"state": {"state": "normal", "loraInfo": lora_info}}) is None


def _set_time_of(monkeypatch, payload: dict) -> None:
    """Set the clock to a captured report's time, so it is not an old replay."""
    now = datetime.fromtimestamp(payload["time"] / 1000, UTC)
    monkeypatch.setattr(coordinator_module.dt_util, "utcnow", lambda: now)


def _poll(coordinator, device, payload: dict) -> None:
    """Apply a getState reply over the cached state, as a poll does."""
    coordinator._update_device_state(
        device.device_id,
        coordinator._merge_state_payload(
            coordinator.get_state(device.device_id),
            coordinator._normalize_http_state(payload, device),
        ),
    )


def test_poll_after_an_mqtt_report_updates_the_signal(monkeypatch) -> None:
    """MQTT and getState carry loraInfo at different levels; the last one counts."""
    report = json.loads((CAPTURES / "GarageDoor-1/mqtt_0004.json").read_text())["mqtt_payload"]
    _set_time_of(monkeypatch, report)
    device = make_device(device_id=report["deviceId"], device_type="GarageDoor")
    coordinator = _coordinator_with(device, {})
    sensor = _signal_sensor(coordinator, device)

    coordinator._on_device_event(DeviceEvent.from_payload(report))
    assert sensor.native_value == -40
    _poll(coordinator, device, _capture("GarageDoor-1/controller_get_state.json"))
    assert sensor.native_value == -47
    assert coordinator.get_state(device.device_id)["state"]["state"] == "closed"
    coordinator._on_device_event(DeviceEvent.from_payload({**report, "msgid": "later"}))
    assert sensor.native_value == -40


@pytest.mark.parametrize(
    "reply",
    [
        {"state": {"state": "normal", "loraInfo": {"signal": -47}}},
        {"state": {"state": "normal"}, "loraInfo": {"signal": -47}},
        {"state": "normal", "loraInfo": {"signal": -47}},
        {"loraInfo": {"signal": -47}},
    ],
    ids=["nested", "beside-dict", "beside-string", "no-state"],
)
@pytest.mark.parametrize("device_type", ["LeakSensor", "GarageDoor", "Outlet"])
def test_poll_updates_the_signal_from_every_reply_shape(device_type, reply) -> None:
    """The cached signal is replaced wherever the reply puts loraInfo."""
    device = make_device(device_type=device_type)
    coordinator = _coordinator_with(device, {})
    sensor = _signal_sensor(coordinator, device)
    coordinator._states[device.device_id] = coordinator._merge_device_state(
        device.device_id, {"state": "normal", "loraInfo": {"signal": -40}}
    )
    assert sensor.native_value == -40
    _poll(coordinator, device, reply)
    assert sensor.native_value == -47
    _poll(coordinator, device, {"state": {"state": "normal"}})  # says nothing about it
    assert sensor.native_value == -47


@pytest.mark.parametrize("device_type", ["LeakSensor", "GarageDoor", "Outlet", "LockV2"])
def test_lora_info_beside_state_wins_over_a_nested_one(device_type) -> None:
    """No capture has both; every device type picks the same one."""
    reply = {
        "state": {"state": "normal", "loraInfo": {"signal": -90}},
        "loraInfo": {"signal": -40},
    }
    assert _signal(device_type, reply) == -40


def _lock_v2_2(monkeypatch, payload: dict):
    """Return a coordinator with the captured lock, at the time of `payload`."""
    _set_time_of(monkeypatch, payload)
    device = make_device(device_id=payload["deviceId"], device_type="LockV2", model="YS7618-UC")
    return _coordinator_with(device, _capture("LockV2-2/http_initial.json")), device


def test_older_lock_report_keeps_the_newer_signal(monkeypatch) -> None:
    """Captured reports arrive in reverse, the older one over a slower connection.

    Neither the lock state nor the signal goes back.
    """
    newer = lock_v2_capture("LockV2-2", "mqtt_0075.json")
    older = lock_v2_capture("LockV2-2", "mqtt_0071.json")
    assert older["time"] < newer["time"]
    coordinator, device = _lock_v2_2(monkeypatch, newer)
    sensor = _signal_sensor(coordinator, device)
    assert sensor.native_value == -64

    for payload in (newer, older):
        coordinator._on_device_event(DeviceEvent.from_payload(payload), connection=MqttConnection())
        assert coordinator.get_state(device.device_id)["state"]["lock"] == "unlocked"
        assert sensor.native_value == -57


def test_lock_reports_in_order_update_the_signal(monkeypatch) -> None:
    """The ordering check lets each newer report through."""
    newer = lock_v2_capture("LockV2-2", "mqtt_0075.json")
    coordinator, device = _lock_v2_2(monkeypatch, newer)
    sensor = _signal_sensor(coordinator, device)
    for name, signal in (("mqtt_0071.json", -60), ("mqtt_0075.json", -57)):
        event = DeviceEvent.from_payload(lock_v2_capture("LockV2-2", name))
        coordinator._on_device_event(event)
        assert sensor.native_value == signal


def test_older_lock_report_without_a_state_keeps_the_newer_signal(monkeypatch) -> None:
    """A signal is ordered even when the report has neither lock nor door."""
    newer = lock_v2_capture("LockV2-2", "mqtt_0075.json")
    older = {
        **lock_v2_capture("LockV2-2", "mqtt_0071.json"),
        "data": {"loraInfo": {"signal": -60}},
    }
    coordinator, device = _lock_v2_2(monkeypatch, newer)
    sensor = _signal_sensor(coordinator, device)
    for payload in (newer, older):
        coordinator._on_device_event(DeviceEvent.from_payload(payload), connection=MqttConnection())
        assert sensor.native_value == -57


def test_lock_read_sent_before_a_report_keeps_the_newer_signal(monkeypatch) -> None:
    """A getState reply that was already on its way does not replace the signal."""
    report = lock_v2_capture("LockV2-2", "mqtt_0075.json")
    coordinator, device = _lock_v2_2(monkeypatch, report)
    sensor = _signal_sensor(coordinator, device)
    reply = coordinator._normalize_http_state(_capture("LockV2-2/http_initial.json"), device)

    def apply_reply_to_a_read_sent_at(sent: float) -> None:
        coordinator._states[device.device_id] = coordinator._merge_state_payload(
            coordinator.get_state(device.device_id),
            coordinator._drop_superseded_lock_fields(device, reply, sent),
        )

    before = coordinator_module.monotonic()
    coordinator._on_device_event(DeviceEvent.from_payload(report))
    apply_reply_to_a_read_sent_at(before)
    assert sensor.native_value == -57
    apply_reply_to_a_read_sent_at(coordinator_module.monotonic())
    assert sensor.native_value == -64

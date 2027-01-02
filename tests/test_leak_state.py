"""Leak states: what counts as wet, dry or unknown, and how Home Assistant classes it."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from homeassistant.components.binary_sensor import BinarySensorDeviceClass
from homeassistant.helpers.entity import EntityCategory
from yolink_test_helpers import make_coordinator, make_device

from custom_components.yolocal.binary_sensor import (
    YoLocalBinarySensor,
    YoLocalWaterMeterAlarmSensor,
)

CAPTURES = Path(__file__).resolve().parents[1] / "captures/devices"


def _coordinator_with(device, payload: dict):
    """Return a coordinator that holds one device and one getState reply."""
    coordinator = make_coordinator()
    coordinator._devices[device.device_id] = device
    coordinator._states[device.device_id] = coordinator._normalize_http_state(payload, device)
    return coordinator


def test_only_the_leak_alarm_is_a_moisture_sensor() -> None:
    """A valve's leak is shown with the leak sensors; its other alarms stay diagnostics."""
    coordinator = make_coordinator()
    device = make_device(device_type="WaterMeterController")
    entities = {
        key: YoLocalWaterMeterAlarmSensor(coordinator, device, key, key)
        for key in (
            "leak",
            "overrunAmount24H",
            "overrunDurationOnce",
            "overrunTimes24H",
            "reminder",
            "valveError",
        )
    }

    leak = entities.pop("leak")
    assert leak._attr_device_class == BinarySensorDeviceClass.MOISTURE
    assert leak._attr_entity_category is None
    # The unique ID decides which entity Home Assistant keeps: it must not change.
    assert leak.unique_id == f"{device.device_id}_alarm_leak"
    for entity in entities.values():
        assert entity._attr_device_class == BinarySensorDeviceClass.PROBLEM
        assert entity._attr_entity_category == EntityCategory.DIAGNOSTIC


def _leak_capture(name: str, device: str = "LeakSensor-1") -> dict:
    return json.loads((CAPTURES / device / name).read_text())


@pytest.mark.parametrize(
    ("name", "wet"), [("mqtt_0012.json", True), ("mqtt_0013.json", False)]
)
def test_captured_leak_reports_are_wet_or_dry(name, wet) -> None:
    """A real sensor sends "alert" when wet and "normal" when dry, in reports and reads."""
    report = _leak_capture(name)["mqtt_payload"]
    device = make_device(device_type="LeakSensor")
    coordinator = _coordinator_with(device, _leak_capture("http_initial.json")["response"]["data"])
    sensor = YoLocalBinarySensor(coordinator, device)
    assert sensor.is_on is False
    coordinator._states[device.device_id] = coordinator._merge_device_state(
        device.device_id, report["data"]
    )
    assert sensor.is_on is wet
    read = _leak_capture(f"http_after_{name}")["response"]["data"]
    assert YoLocalBinarySensor(_coordinator_with(device, read), device).is_on is wet


@pytest.mark.parametrize(
    ("name", "wet"), [("mqtt_0001.json", False), ("mqtt_0002.json", True)]
)
def test_captured_water_exhausted_monitor_reports_are_wet_or_dry(name, wet) -> None:
    """In WaterPeak mode a real sensor sends "full" with water present and "dry" without."""
    report = _leak_capture(name, "LeakSensor-2")["mqtt_payload"]
    device = make_device(device_type="LeakSensor")
    initial = _leak_capture("http_initial.json", "LeakSensor-2")["response"]["data"]
    coordinator = _coordinator_with(device, initial)
    sensor = YoLocalBinarySensor(coordinator, device)
    assert sensor.is_on is True
    coordinator._states[device.device_id] = coordinator._merge_device_state(
        device.device_id, report["data"]
    )
    assert sensor.is_on is wet
    read = _leak_capture(f"http_after_{name}", "LeakSensor-2")["response"]["data"]
    assert YoLocalBinarySensor(_coordinator_with(device, read), device).is_on is wet


@pytest.mark.parametrize("state", ["", "ALERT", "error", None, 0, False, []])
def test_unrecognized_leak_state_is_unknown_not_dry(state) -> None:
    """Only the captured dry state reads as dry."""
    device = make_device(device_type="LeakSensor")
    sensor = YoLocalBinarySensor(_coordinator_with(device, {"state": {"state": state}}), device)
    assert sensor.is_on is None
    # A later known state is read again.
    sensor.coordinator._states[device.device_id] = {"state": {"state": "normal"}}
    assert sensor.is_on is False


@pytest.mark.parametrize("payload", [{}, {"state": {"battery": 4}}, {"online": True}])
@pytest.mark.parametrize(
    "device_type", ["DoorSensor", "LeakSensor", "MotionSensor", "VibrationSensor"]
)
def test_a_state_that_was_not_reported_is_unknown(device_type, payload) -> None:
    """Without a state the sensor is neither closed, dry nor quiet."""
    device = make_device(device_type=device_type)
    assert YoLocalBinarySensor(_coordinator_with(device, payload), device).is_on is None


@pytest.mark.parametrize(
    ("device_type", "on_state"),
    [("DoorSensor", "open"), ("MotionSensor", "alert"), ("VibrationSensor", "alert")],
)
def test_other_sensors_read_their_states_as_before(device_type, on_state) -> None:
    """The recognized dry state is a leak sensor rule; the others are on or off."""
    device = make_device(device_type=device_type)

    def is_on(state: str) -> bool | None:
        coordinator = _coordinator_with(device, {"state": {"state": state}})
        return YoLocalBinarySensor(coordinator, device).is_on

    assert is_on(on_state) is True
    assert is_on("closed") is False
    assert is_on("normal") is False

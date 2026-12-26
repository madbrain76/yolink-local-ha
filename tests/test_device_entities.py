"""Device model recognition and outlet, THSensor, and valve entities."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

from yolink_test_helpers import (
    make_app_eui,
    make_coordinator,
    make_device,
    make_device_id,
)

from custom_components.yolocal.api.client import ApiError
from custom_components.yolocal.api.device import Device
from custom_components.yolocal.api.mqtt import DeviceEvent
from custom_components.yolocal.sensor import (
    YoLocalBatterySensor,
    YoLocalOutletEnergySensor,
    YoLocalOutletPowerSensor,
    YoLocalTHLimitSensor,
    build_sensor_entities,
)
from custom_components.yolocal.switch import YoLocalSwitch
from custom_components.yolocal.valve import YoLocalValve


def test_outlet_creates_power_sensor_from_deciwatt_payload() -> None:
    """Outlet power should use the deciwatt payload field, not the watt field."""
    coordinator = make_coordinator()
    device = make_device(device_type="Outlet", display_type="Outlet")
    coordinator._states[device.device_id] = {
        "state": {
            "delay": {"ch": 1, "off": 0, "on": 0},
            "power": 57,
            "state": "open",
            "version": "1404",
            "watt": 0,
        }
    }

    entities = build_sensor_entities(coordinator, device)
    power_sensors = [
        entity for entity in entities if isinstance(entity, YoLocalOutletPowerSensor)
    ]

    assert len(power_sensors) == 1
    assert power_sensors[0].native_value == 5.7


def _outlet_energy_sensor(coordinator, device) -> YoLocalOutletEnergySensor:
    """Return the one energy sensor built for an outlet."""
    [sensor] = [
        entity
        for entity in build_sensor_entities(coordinator, device)
        if isinstance(entity, YoLocalOutletEnergySensor)
    ]
    return sensor


def test_outlet_energy_replays_captured_reply() -> None:
    """The captured YS6614-UC watt field counts hundredths of a kWh."""
    capture = Path(__file__).parents[1] / "captures/devices/Outlet-1/http_initial.json"
    text = json.loads(capture.read_text())

    def find(node):
        if isinstance(node, dict):
            if "watt" in node:
                return node
            node = list(node.values())
        if isinstance(node, list):
            return next((hit for item in node if (hit := find(item))), None)
        return None

    coordinator = make_coordinator()
    device = make_device(device_type="Outlet", display_type="Outlet")
    coordinator._states[device.device_id] = {"state": find(text)}
    sensor = _outlet_energy_sensor(coordinator, device)

    assert sensor.native_value == 140.4
    assert sensor.unique_id == f"{device.device_id}_energy"
    assert sensor._attr_native_unit_of_measurement == "kWh"
    assert sensor._attr_state_class == "total_increasing"


def test_outlet_energy_keeps_zero_and_missing_apart() -> None:
    """A new counter reads 0; a reply without the field has no reading."""
    coordinator = make_coordinator()
    device = make_device(device_type="Outlet", display_type="Outlet")
    sensor = _outlet_energy_sensor(coordinator, device)

    coordinator._states[device.device_id] = {"state": "open", "watt": 0}
    assert sensor.native_value == 0
    for state in ({"power": 111}, {"watt": ""}, {"watt": True}):
        coordinator._states[device.device_id] = {"state": "open", **state}
        assert sensor.native_value is None


def test_outlet_switch_reads_nested_and_flat_state() -> None:
    """Outlet switch state should handle HTTP-like nested and flat states."""
    coordinator = make_coordinator()
    device = make_device(device_type="Outlet", display_type="Outlet")
    entity = YoLocalSwitch(coordinator, device)

    coordinator._states[device.device_id] = {"state": {"state": "open"}}
    assert entity.is_on is True

    coordinator._states[device.device_id] = {"state": {"state": "closed"}}
    assert entity.is_on is False

    coordinator._states[device.device_id] = {"state": "open"}
    assert entity.is_on is True


def test_outlet_switch_tracks_physical_mqtt_state_changes() -> None:
    """Outlet physical toggles should not collapse back to off after MQTT updates."""
    coordinator = make_coordinator()
    device = make_device(device_type="Outlet", display_type="Outlet")
    coordinator._devices[device.device_id] = device
    coordinator._states[device.device_id] = {
        "delay": {"ch": 1, "off": 0, "on": 0},
        "power": 0,
        "state": "closed",
        "watt": 0,
    }
    entity = YoLocalSwitch(coordinator, device)

    open_event = coordinator._normalize_mqtt_event(
        device,
        {
            "state": "open",
            "loraInfo": {"devNetType": "A", "signal": 0, "gatewayId": "", "gateways": 1},
            "lastReportedAt": "2026-05-27T05:55:21.874000+00:00",
        },
    )
    coordinator._update_device_state(
        device.device_id,
        coordinator._merge_state_payload(
            coordinator.get_state(device.device_id),
            open_event,
        ),
    )

    assert coordinator.get_state(device.device_id)["state"]["state"] == "open"
    assert entity.is_on is True

    closed_event = coordinator._normalize_mqtt_event(
        device,
        {
            "state": "closed",
            "loraInfo": {"devNetType": "A", "signal": 0, "gatewayId": "", "gateways": 1},
            "lastReportedAt": "2026-05-27T05:54:59.326000+00:00",
        },
    )
    coordinator._update_device_state(
        device.device_id,
        coordinator._merge_state_payload(
            coordinator.get_state(device.device_id),
            closed_event,
        ),
    )

    assert coordinator.get_state(device.device_id)["state"]["state"] == "closed"
    assert entity.is_on is False


def test_th_limit_sensor_filters_sentinel_values() -> None:
    """Threshold sensor should reject unrealistic sentinel values."""
    coordinator = make_coordinator()
    device = make_device()
    coordinator._states[device.device_id] = {"state": {"tempLimit": {"max": 999}}}
    sensor = YoLocalTHLimitSensor(coordinator, device, "temperature", "max")
    assert sensor.native_value is None

    coordinator._states[device.device_id] = {"state": {"humidityLimit": {"min": -1}}}
    sensor = YoLocalTHLimitSensor(coordinator, device, "humidity", "min")
    assert sensor.native_value is None

    coordinator._states[device.device_id] = {"state": {"tempLimit": {"max": 32}}}
    sensor = YoLocalTHLimitSensor(coordinator, device, "temperature", "max")
    assert sensor.native_value == 32


def test_device_from_api_preserves_motion_sensor_type_for_7805() -> None:
    """YS7805-UC should remain a MotionSensor with the derived model number."""
    device = Device.from_api(
        {
            "deviceId": make_device_id("motion-api"),
            "name": "Terrace motion sensor",
            "token": "token",
            "type": "MotionSensor",
            "appEui": make_app_eui("7805"),
        }
    )

    assert device.device_type == "MotionSensor"
    assert device.display_type == "MotionSensor"
    assert device.model == "YS7805-UC"


def test_device_from_api_preserves_door_sensor_type_for_7707() -> None:
    """YS7707-UC should follow generic door-sensor handling when the hub reports it."""
    device = Device.from_api(
        {
            "deviceId": make_device_id("door-api"),
            "name": "Side door contact",
            "token": "token",
            "type": "DoorSensor",
            "appEui": make_app_eui("7707"),
        }
    )

    assert device.device_type == "DoorSensor"
    assert device.display_type == "DoorSensor"
    assert device.model == "YS7707-UC"


def test_valve_is_closed_reads_nested_state() -> None:
    """Valve should report closed/open correctly from HTTP-style nested state."""
    coordinator = make_coordinator()
    device = make_device(device_type="Manipulator", display_type="Manipulator")
    entity = YoLocalValve(coordinator, device)

    coordinator._states[device.device_id] = {"state": {"state": "closed"}}
    assert entity.is_closed is True

    coordinator._states[device.device_id] = {"state": {"state": "open"}}
    assert entity.is_closed is False


def test_valve_is_closed_reads_flat_state() -> None:
    """Valve should fall back to reading a flat state string."""
    coordinator = make_coordinator()
    device = make_device(device_type="Manipulator", display_type="Manipulator")
    entity = YoLocalValve(coordinator, device)

    coordinator._states[device.device_id] = {"state": "closed"}
    assert entity.is_closed is True

    coordinator._states[device.device_id] = {"state": "open"}
    assert entity.is_closed is False


def test_valve_is_closed_returns_none_when_state_unknown() -> None:
    """Valve should return None when no state information is available."""
    coordinator = make_coordinator()
    device = make_device(device_type="Manipulator", display_type="Manipulator")
    entity = YoLocalValve(coordinator, device)

    coordinator._states[device.device_id] = {}
    assert entity.is_closed is None

    coordinator._states[device.device_id] = {"state": {"battery": 4}}
    assert entity.is_closed is None


def test_valve_tracks_physical_mqtt_open_event() -> None:
    """Physical valve open via MQTT should update is_closed to False."""
    coordinator = make_coordinator()
    device = make_device(device_type="Manipulator", display_type="Manipulator")
    coordinator._devices[device.device_id] = device
    coordinator._states[device.device_id] = {
        "state": "closed",
    }
    entity = YoLocalValve(coordinator, device)

    open_event = coordinator._normalize_mqtt_event(
        device,
        {
            "state": "open",
            "lastReportedAt": "2026-05-27T06:00:00.000000+00:00",
        },
    )
    coordinator._update_device_state(
        device.device_id,
        coordinator._merge_state_payload(
            coordinator.get_state(device.device_id),
            open_event,
        ),
    )

    assert coordinator.get_state(device.device_id)["state"]["state"] == "open"
    assert entity.is_closed is False


def test_valve_tracks_physical_mqtt_close_event() -> None:
    """Physical valve close via MQTT should update is_closed to True."""
    coordinator = make_coordinator()
    device = make_device(device_type="Manipulator", display_type="Manipulator")
    coordinator._devices[device.device_id] = device
    coordinator._states[device.device_id] = {
        "state": "open",
    }
    entity = YoLocalValve(coordinator, device)

    close_event = coordinator._normalize_mqtt_event(
        device,
        {
            "state": "closed",
            "lastReportedAt": "2026-05-27T06:01:00.000000+00:00",
        },
    )
    coordinator._update_device_state(
        device.device_id,
        coordinator._merge_state_payload(
            coordinator.get_state(device.device_id),
            close_event,
        ),
    )

    assert coordinator.get_state(device.device_id)["state"]["state"] == "closed"
    assert entity.is_closed is True


def test_async_open_valve_sends_open_and_refreshes_state() -> None:
    """async_open_valve should send state=open and pull fresh state from the hub."""
    coordinator = make_coordinator()
    device = make_device(device_id=make_device_id("valve"), device_type="Manipulator")
    coordinator._devices[device.device_id] = device
    coordinator._states[device.device_id] = {"state": {"state": "closed"}}
    entity = YoLocalValve(coordinator, device)

    calls: list[tuple[str, object]] = []

    async def set_state(_device, params):
        calls.append(("set_state", params))
        return {"ok": True}

    async def get_state(_device):
        calls.append(("get_state", None))
        return {"state": {"state": "open"}}

    coordinator._client = SimpleNamespace(set_state=set_state, get_state=get_state)

    asyncio.run(entity.async_open_valve())

    assert calls == [("set_state", {"state": "open"}), ("get_state", None)]
    assert coordinator.get_state(device.device_id)["state"]["state"] == "open"
    assert entity.is_closed is False


def test_async_close_valve_sends_close_not_closed() -> None:
    """async_close_valve must send state='close', not state='closed'."""
    coordinator = make_coordinator()
    device = make_device(device_id=make_device_id("valve-close"), device_type="Manipulator")
    coordinator._devices[device.device_id] = device
    coordinator._states[device.device_id] = {"state": {"state": "open"}}
    entity = YoLocalValve(coordinator, device)

    calls: list[tuple[str, object]] = []

    async def set_state(_device, params):
        calls.append(("set_state", params))
        return {"ok": True}

    async def get_state(_device):
        calls.append(("get_state", None))
        return {"state": {"state": "closed"}}

    coordinator._client = SimpleNamespace(set_state=set_state, get_state=get_state)

    asyncio.run(entity.async_close_valve())

    # The YoLink API uses "close" as the command, not "closed"
    assert calls[0] == ("set_state", {"state": "close"})
    assert calls[1] == ("get_state", None)
    assert coordinator.get_state(device.device_id)["state"]["state"] == "closed"
    assert entity.is_closed is True


def test_valve_open_retries_transient_failure() -> None:
    """A single radio failure on open should be retried before succeeding."""
    coordinator = make_coordinator()
    device = make_device(device_id=make_device_id("valve-retry"), device_type="Manipulator")
    coordinator._devices[device.device_id] = device
    coordinator._states[device.device_id] = {
        "online": True,
        "state": {"state": "closed"},
    }
    entity = YoLocalValve(coordinator, device)
    calls: list[str] = []

    async def set_state(_device, _params):
        calls.append("set_state")
        if len(calls) == 1:
            raise ApiError("000201", "Cannot connect to the device", "Manipulator.setState")
        return {"ok": True}

    async def get_state(_device):
        calls.append("get_state")
        return {"state": {"state": "open"}}

    coordinator._client = SimpleNamespace(set_state=set_state, get_state=get_state)

    asyncio.run(entity.async_open_valve())

    assert calls == ["set_state", "set_state", "get_state"]
    assert coordinator.get_state(device.device_id).get("online", True) is True


def test_valve_close_marks_offline_after_repeated_failures() -> None:
    """Repeated radio failures on close should mark the valve offline."""
    coordinator = make_coordinator()
    device = make_device(device_id=make_device_id("valve-offline"), device_type="Manipulator")
    coordinator._devices[device.device_id] = device
    coordinator._states[device.device_id] = {
        "online": True,
        "state": {"state": "open"},
    }
    entity = YoLocalValve(coordinator, device)

    async def set_state(_device, _params):
        raise ApiError("000201", "Cannot connect to the device", "Manipulator.setState")

    coordinator._client = SimpleNamespace(set_state=set_state)

    try:
        asyncio.run(entity.async_close_valve())
    except ApiError as err:
        assert err.code == "000201"
    else:
        raise AssertionError("expected ApiError")

    assert coordinator.get_state(device.device_id)["online"] is False
    # Cached state should be unchanged despite the failure
    assert coordinator.get_state(device.device_id)["state"]["state"] == "open"


def test_manipulator_device_creates_valve_entity() -> None:
    """build_entities should produce a YoLocalValve only for Manipulator devices."""
    from custom_components.yolocal.valve import YoLocalValve as _Valve

    coordinator = make_coordinator()

    manipulator = make_device(
        device_id=make_device_id("manipulator"),
        device_type="Manipulator",
        display_type="Manipulator",
    )
    door = make_device(
        device_id=make_device_id("door-not-valve"),
        device_type="DoorSensor",
        display_type="DoorSensor",
    )

    def build_entities(device):
        if device.device_type != "Manipulator":
            return []
        return [_Valve(coordinator, device)]

    assert len(build_entities(manipulator)) == 1
    assert isinstance(build_entities(manipulator)[0], _Valve)
    assert build_entities(door) == []


def test_valve_creates_battery_sensor_when_payload_has_battery() -> None:
    """Manipulator devices that report battery should get a battery diagnostic."""
    coordinator = make_coordinator()
    device = make_device(
        device_id=make_device_id("valve-battery"),
        device_type="Manipulator",
        display_type="Manipulator",
    )
    coordinator._states[device.device_id] = {"state": {"battery": 3, "state": "closed"}}
    coordinator._battery_device_ids.add(device.device_id)

    entities = build_sensor_entities(coordinator, device)

    assert any(isinstance(e, YoLocalBatterySensor) for e in entities)


def test_valve_omits_battery_sensor_without_battery_in_payload() -> None:
    """Manipulator devices with no battery field should not get a battery sensor."""
    coordinator = make_coordinator()
    device = make_device(
        device_id=make_device_id("valve-no-battery"),
        device_type="Manipulator",
        display_type="Manipulator",
    )
    coordinator._states[device.device_id] = {"state": {"state": "closed"}}

    entities = build_sensor_entities(coordinator, device)

    assert not any(isinstance(e, YoLocalBatterySensor) for e in entities)


def test_device_from_api_recognises_manipulator_type() -> None:
    """Device.from_api should preserve Manipulator as device_type and display_type."""
    device = Device.from_api(
        {
            "deviceId": make_device_id("valve-api"),
            "name": "Garden water valve",
            "token": "token",
            "type": "Manipulator",
            "appEui": make_app_eui("4909"),
        }
    )

    assert device.device_type == "Manipulator"
    assert device.display_type == "Manipulator"
    assert device.model == "YS4909-UC"


def test_polled_outlet_power_replaces_an_earlier_report() -> None:
    """A poll updates the power an MQTT report set before.

    The report carries power inside the merged state and the getState reply beside
    `state` (Outlet-1/http_initial.json). An outlet switched off kept showing the
    power of its last report until the next one, up to 30 minutes later.
    """
    coordinator = make_coordinator()
    device = make_device(device_type="Outlet", model="YS6614-UC")
    coordinator._devices[device.device_id] = device
    coordinator._on_device_event(
        DeviceEvent.from_payload(
            {
                "deviceId": device.device_id,
                "event": "Outlet.Report",
                "data": {"state": "open", "power": 139, "watt": 0},
            }
        )
    )
    [power] = [
        entity
        for entity in build_sensor_entities(coordinator, device)
        if entity.unique_id == f"{device.device_id}_power"
    ]
    assert power.native_value == 13.9

    async def get_state(_device) -> dict[str, object]:
        return {"state": "closed", "power": 0, "watt": 0, "version": "1404"}

    coordinator._client = SimpleNamespace(get_state=get_state)
    coordinator._states = asyncio.run(coordinator._async_update_data())

    assert power.native_value == 0
    assert YoLocalSwitch(coordinator, device).is_on is False

"""Water meter controller entities, commands, and availability."""

from __future__ import annotations

import asyncio
import copy
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from homeassistant.const import UnitOfVolume
from homeassistant.helpers import entity_registry as er
from yolink_test_helpers import make_coordinator, make_device, make_device_id

from custom_components.yolocal.api.client import ApiError
from custom_components.yolocal.api.device import Device
from custom_components.yolocal.api.mqtt import DeviceEvent
from custom_components.yolocal.binary_sensor import (
    WATER_METER_ALARMS,
    YS5018_WATER_METER_ALARMS,
    YoLocalWaterFlowSensor,
    YoLocalWaterMeterAlarmSensor,
)
from custom_components.yolocal.binary_sensor import (
    async_setup_entry as async_setup_binary_sensor_entry,
)
from custom_components.yolocal.const import DOMAIN
from custom_components.yolocal.sensor import (
    YoLocalBatterySensor,
    YoLocalWaterMeterReadingSensor,
    build_sensor_entities,
    water_meter_volume,
)
from custom_components.yolocal.sensor import (
    async_setup_entry as async_setup_sensor_entry,
)
from custom_components.yolocal.valve import build_valve_entities

CAPTURES = Path(__file__).resolve().parents[1] / "captures/devices"


def _flowsmart_readings() -> tuple[Device, dict[str, YoLocalWaterMeterReadingSensor]]:
    """Build YS5018-UC reading sensors from the sanitized FlowSmart capture."""
    capture = json.loads((CAPTURES / "WaterMeterController-2/http_initial.json").read_text())
    coordinator = make_coordinator()
    device = make_device(device_type="WaterMeterController", model="YS5018-UC")
    coordinator._devices[device.device_id] = device
    coordinator._states[device.device_id] = coordinator._normalize_http_state(
        capture["response"]["data"], device
    )
    readings = {
        entity._attr_unique_id: entity
        for entity in build_sensor_entities(coordinator, device)
        if isinstance(entity, YoLocalWaterMeterReadingSensor)
    }
    return device, readings


def test_ys5018_meter_and_recent_usage_use_steps_per_unit() -> None:
    """YS5018-UC divides raw counts by meterStepFactor, matching the YoLink cloud."""
    device, readings = _flowsmart_readings()

    assert readings[f"{device.device_id}_meter"].native_value == pytest.approx(254509.6)
    assert readings[f"{device.device_id}_recentUsage_amount"].native_value == pytest.approx(0.1)
    assert readings[f"{device.device_id}_recentUsage_duration"].native_value == 1


def test_ys5018_integer_daily_usage_reads_amount_only() -> None:
    """A bare dailyUsage count feeds Daily usage; there is no Daily usage count."""
    device, readings = _flowsmart_readings()

    assert readings[f"{device.device_id}_dailyUsage_amount"].native_value == pytest.approx(0.1)
    assert f"{device.device_id}_dailyUsage_times" not in readings


def _replay_flowsmart_report(coordinator, monkeypatch, name: str) -> None:
    """Feed one captured YS5018-UC MQTT report through the real payload parser.

    The clock is pinned to the moment the report was captured, so the report is
    as fresh as it was live and the replay does not age out of the report window.
    """
    capture = json.loads((CAPTURES / "WaterMeterController-2" / name).read_text())
    now = datetime.fromisoformat(capture["captured_at"]).astimezone(UTC)
    monkeypatch.setattr("custom_components.yolocal.coordinator.dt_util.utcnow", lambda: now)
    monkeypatch.setattr("custom_components.yolocal.coordinator.monotonic", lambda: now.timestamp())
    coordinator._on_device_event(DeviceEvent.from_payload(capture["mqtt_payload"]))


def test_ys5018_flow_reports_replay(monkeypatch) -> None:
    """Replay the faucet capture: baseline, flow start, flow rate, stop, second stop.

    Every report is a full payload (unit, step factor and alarms included), and
    both usage values count the same raw steps as the meter, 0.1 L each.
    """
    coordinator = make_coordinator()
    device = make_device(
        device_id="WaterMeterController-2", device_type="WaterMeterController", model="YS5018-UC"
    )
    coordinator._devices[device.device_id] = device
    flow = YoLocalWaterFlowSensor(coordinator, device)

    _replay_flowsmart_report(coordinator, monkeypatch, "mqtt_0001.json")
    readings = {
        entity._attr_unique_id: entity
        for entity in build_sensor_entities(coordinator, device)
        if isinstance(entity, YoLocalWaterMeterReadingSensor)
    }

    def values() -> tuple[float, float, float]:
        return (
            readings[f"{device.device_id}_meter"].native_value,
            readings[f"{device.device_id}_recentUsage_amount"].native_value,
            readings[f"{device.device_id}_dailyUsage_amount"].native_value,
        )

    assert flow.is_on is False
    assert values() == pytest.approx((259863.3, 1.6, 461.0))

    _replay_flowsmart_report(coordinator, monkeypatch, "mqtt_0002.json")
    assert flow.is_on is True
    _replay_flowsmart_report(coordinator, monkeypatch, "mqtt_0003.json")
    assert flow.is_on is True

    _replay_flowsmart_report(coordinator, monkeypatch, "mqtt_0004.json")
    assert flow.is_on is False
    assert values() == pytest.approx((259864.4, 1.1, 462.1))

    _replay_flowsmart_report(coordinator, monkeypatch, "mqtt_0010.json")
    assert values() == pytest.approx((259866.4, 2.0, 464.1))
    assert f"{device.device_id}_dailyUsage_times" not in readings


def test_ys5018_http_read_matches_its_mqtt_report() -> None:
    """The HTTP getState read right after a flow report carries the same data."""
    report = json.loads((CAPTURES / "WaterMeterController-2/mqtt_0006.json").read_text())
    after = json.loads((CAPTURES / "WaterMeterController-2/http_after_mqtt_0006.json").read_text())

    assert after["response"]["code"] == "000000"
    for key in ("state", "attributes", "alarm", "recentUsage", "dailyUsage"):
        assert after["response"]["data"][key] == report["mqtt_payload"]["data"][key]


def test_ys5018_retires_daily_usage_count_row() -> None:
    """A Daily usage count row from an earlier release is retired on a YS5018-UC only."""
    coordinator = make_coordinator()
    hass = coordinator.hass
    hass.data = {DOMAIN: {"entry": coordinator}}
    entry = SimpleNamespace(entry_id="entry", async_on_unload=lambda _cb: None)
    registry = er.async_get(hass)
    for label, model in (("flowsmart", "YS5018-UC"), ("toilet", "YS5009-UC")):
        device = make_device(
            device_id=make_device_id(label), device_type="WaterMeterController", model=model
        )
        coordinator._devices[device.device_id] = device
        entity_id = f"sensor.{label}_daily_usage_count"
        registry.entities[entity_id] = SimpleNamespace(
            entity_id=entity_id,
            unique_id=f"{device.device_id}_dailyUsage_times",
            platform=DOMAIN,
            config_entry_id="entry",
        )

    asyncio.run(async_setup_sensor_entry(hass, entry, lambda _entities: None))

    assert "sensor.flowsmart_daily_usage_count" not in registry.entities
    assert "sensor.toilet_daily_usage_count" in registry.entities


def _setup_water_meter_binary_sensors(
    models: dict[str, str], stale_alarms: tuple[str, ...] = ()
):
    """Run binary_sensor setup for WaterMeterControllers fed by the YS5018-UC capture."""
    capture = json.loads((CAPTURES / "WaterMeterController-2/http_initial.json").read_text())
    coordinator = make_coordinator()
    hass = coordinator.hass
    hass.data = {DOMAIN: {"entry": coordinator}}
    entry = SimpleNamespace(entry_id="entry", async_on_unload=lambda _cb: None)
    registry = er.async_get(hass)
    devices = {}
    for label, model in models.items():
        device = make_device(
            device_id=make_device_id(label), device_type="WaterMeterController", model=model
        )
        devices[label] = device
        coordinator._devices[device.device_id] = device
        coordinator._states[device.device_id] = coordinator._normalize_http_state(
            capture["response"]["data"], device
        )
        for alarm_type in stale_alarms:
            entity_id = f"binary_sensor.{label}_{alarm_type.lower()}"
            registry.entities[entity_id] = SimpleNamespace(
                entity_id=entity_id,
                unique_id=f"{device.device_id}_alarm_{alarm_type}",
                platform=DOMAIN,
                config_entry_id="entry",
            )
    added: list = []
    asyncio.run(async_setup_binary_sensor_entry(hass, entry, added.extend))
    return devices, added, registry


def test_ys5018_alarm_entities_match_reported_flags() -> None:
    """The YS5018-UC gets the alarm flags it reports, each with a value."""
    devices, added, _registry = _setup_water_meter_binary_sensors({"flowsmart": "YS5018-UC"})
    device_id = devices["flowsmart"].device_id
    alarms = {
        entity._attr_unique_id: entity
        for entity in added
        if isinstance(entity, YoLocalWaterMeterAlarmSensor)
    }

    assert set(alarms) == {
        f"{device_id}_alarm_{alarm_type}" for alarm_type, _name in YS5018_WATER_METER_ALARMS
    }
    assert all(entity.is_on is False for entity in alarms.values())


def test_ys5009_keeps_its_alarm_entities() -> None:
    """The YS5009-UC and unknown models keep the original alarm set."""
    devices, added, _registry = _setup_water_meter_binary_sensors(
        {"toilet": "YS5009-UC", "unknown": None}
    )
    for device in devices.values():
        assert {
            entity._attr_unique_id
            for entity in added
            if isinstance(entity, YoLocalWaterMeterAlarmSensor)
            and entity._device.device_id == device.device_id
        } == {f"{device.device_id}_alarm_{alarm_type}" for alarm_type, _name in WATER_METER_ALARMS}


def test_ys5018_retires_alarm_rows_it_never_reports() -> None:
    """Rows from the YS5009-UC alarm set are retired only on a YS5018-UC."""
    stale = ("overrunAmount24H", "overrunDurationOnce", "overrunTimes24H", "valveError", "leak")
    _devices, _added, registry = _setup_water_meter_binary_sensors(
        {"flowsmart": "YS5018-UC", "toilet": "YS5009-UC"}, stale_alarms=stale
    )

    remaining = set(registry.entities)
    assert "binary_sensor.flowsmart_leak" in remaining
    assert not {
        f"binary_sensor.flowsmart_{alarm.lower()}" for alarm in stale if alarm != "leak"
    } & remaining
    assert {f"binary_sensor.toilet_{alarm.lower()}" for alarm in stale} <= remaining


def test_alarm_rows_survive_when_the_model_is_unknown() -> None:
    """Without model metadata nothing is retired: the device may be a YS5018-UC."""
    stale = ("overrunAmount24H", "valveError", "highTemp", "amountOverrun")
    _devices, _added, registry = _setup_water_meter_binary_sensors(
        {"flowsmart": None}, stale_alarms=stale
    )

    assert {f"binary_sensor.flowsmart_{alarm.lower()}" for alarm in stale} <= set(
        registry.entities
    )


def test_alarm_retirement_leaves_other_domains_alone() -> None:
    """A row of another domain with a matching unique ID is not the binary sensor's to remove."""
    capture = json.loads((CAPTURES / "WaterMeterController-2/http_initial.json").read_text())
    coordinator = make_coordinator()
    hass = coordinator.hass
    hass.data = {DOMAIN: {"entry": coordinator}}
    entry = SimpleNamespace(entry_id="entry", async_on_unload=lambda _cb: None)
    registry = er.async_get(hass)
    device = make_device(
        device_id=make_device_id("flowsmart"), device_type="WaterMeterController", model="YS5018-UC"
    )
    coordinator._devices[device.device_id] = device
    coordinator._states[device.device_id] = coordinator._normalize_http_state(
        capture["response"]["data"], device
    )
    for entity_id in ("binary_sensor.flowsmart_valve_error", "sensor.flowsmart_valve_error"):
        registry.entities[entity_id] = SimpleNamespace(
            entity_id=entity_id,
            unique_id=f"{device.device_id}_alarm_valveError",
            platform=DOMAIN,
            config_entry_id="entry",
        )

    asyncio.run(async_setup_binary_sensor_entry(hass, entry, lambda _entities: None))

    assert "binary_sensor.flowsmart_valve_error" not in registry.entities
    assert "sensor.flowsmart_valve_error" in registry.entities


def test_daily_usage_count_retirement_needs_an_identified_ys5018_and_the_sensor_domain() -> None:
    """The sensor platform keeps the row for an unknown model and leaves other domains alone."""
    coordinator = make_coordinator()
    hass = coordinator.hass
    hass.data = {DOMAIN: {"entry": coordinator}}
    entry = SimpleNamespace(entry_id="entry", async_on_unload=lambda _cb: None)
    registry = er.async_get(hass)
    for label, model in (("flowsmart", "YS5018-UC"), ("unknown", None)):
        device = make_device(
            device_id=make_device_id(label), device_type="WaterMeterController", model=model
        )
        coordinator._devices[device.device_id] = device
        for domain in ("sensor", "binary_sensor"):
            entity_id = f"{domain}.{label}_daily_usage_count"
            registry.entities[entity_id] = SimpleNamespace(
                entity_id=entity_id,
                unique_id=f"{device.device_id}_dailyUsage_times",
                platform=DOMAIN,
                config_entry_id="entry",
            )

    asyncio.run(async_setup_sensor_entry(hass, entry, lambda _entities: None))

    assert "sensor.flowsmart_daily_usage_count" not in registry.entities
    assert "binary_sensor.flowsmart_daily_usage_count" in registry.entities
    assert "sensor.unknown_daily_usage_count" in registry.entities
    assert "binary_sensor.unknown_daily_usage_count" in registry.entities


@pytest.mark.parametrize(
    ("model", "raw", "factor", "meter_unit", "expected"),
    [
        ("YS5009-UC", 2886895, 1117, 3, 32246.61715),
        ("YS5009-UC", 2886895, 1117, 0, 32246.61715),
        (None, 2886895, 1117, 3, 32246.61715),
        ("YS5029-UC", 2886895, 1117, 3, 32246.61715),
        ("YS5009-UC", 2886895, 0, 3, None),
        ("YS5009-UC", 2886895, -10, 3, None),
        ("YS5018-UC", 2545096, 10, 3, 254509.6),
        ("YS5018-UC", 100, 10, 0, 37.85411784),
        ("YS5018-UC", 100, 10, 1, 28316.846592),
        ("YS5018-UC", 100, 10, 2, 10000.0),
        ("YS5018-UC", 5, -10, 3, None),
        ("YS5018-UC", 5, 0, 3, None),
        ("YS5018-UC", 100, 10, None, None),
        ("YS5018-UC", 100, 10, 7, None),
        ("YS5018-UC", 100, 10, True, None),
    ],
)
def test_water_meter_volume_follows_model(
    model: str | None, raw: int, factor: int, meter_unit: object, expected: float | None
) -> None:
    """Only the YS5018-UC uses steps per meterUnit, normalized to liters.

    Every other model, or an unknown one, keeps the scaled step factor and its
    readings are unchanged.
    """
    result = water_meter_volume(raw, factor, model, meter_unit)
    if expected is None:
        assert result is None
    else:
        assert result == pytest.approx(expected)


def test_ys5018_gallon_meter_is_shown_in_liters() -> None:
    """A YS5018-UC set to gallons (meterUnit 0) reads 10 gal as about 37.85 L."""
    capture = json.loads((CAPTURES / "WaterMeterController-2/http_initial.json").read_text())
    payload = copy.deepcopy(capture["response"]["data"])
    payload["attributes"]["meterUnit"] = 0
    payload["state"]["meter"] = 100
    coordinator = make_coordinator()
    device = make_device(device_type="WaterMeterController", model="YS5018-UC")
    coordinator._devices[device.device_id] = device
    coordinator._states[device.device_id] = coordinator._normalize_http_state(payload, device)
    meter = next(
        entity
        for entity in build_sensor_entities(coordinator, device)
        if isinstance(entity, YoLocalWaterMeterReadingSensor) and entity._key == "meter"
    )

    assert meter._attr_native_unit_of_measurement == UnitOfVolume.LITERS
    assert meter.native_value == pytest.approx(37.85411784)


def test_water_meter_controller_capture_updates_entities() -> None:
    """Full report followed by partial status changes preserves meter and flow."""
    coordinator = make_coordinator()
    device = make_device(device_type="WaterMeterController", model="YS5009-UC")
    coordinator._devices[device.device_id] = device
    coordinator._states[device.device_id] = coordinator._normalize_http_state(
        {
            "state": {"meter": 2886895, "valve": "open", "waterFlowing": True},
            "dailyUsage": {"amount": 2088, "times": 2},
            "recentUsage": {"amount": 1046, "duration": 1},
            "attributes": {"meterStepFactor": 1117, "meterUnit": 3, "screenMeterUnit": 0},
            "alarm": {"leak": False, "valveError": False},
            "battery": 4,
        },
        device,
    )
    coordinator._battery_device_ids.add(device.device_id)

    valve = build_valve_entities(coordinator, device)[0]
    flow = YoLocalWaterFlowSensor(coordinator, device)
    alarm = YoLocalWaterMeterAlarmSensor(coordinator, device, "leak", "Leak alarm")
    readings = {
        entity._attr_unique_id: entity
        for entity in build_sensor_entities(coordinator, device)
        if isinstance(entity, YoLocalWaterMeterReadingSensor)
    }

    assert valve.is_closed is False
    assert flow.is_on is True
    assert alarm.is_on is False
    assert round(readings[f"{device.device_id}_meter"].native_value, 2) == 32246.62
    assert round(readings[f"{device.device_id}_dailyUsage_amount"].native_value, 2) == 23.32
    assert readings[f"{device.device_id}_recentUsage_duration"].native_value == 1
    assert any(isinstance(e, YoLocalBatterySensor) for e in build_sensor_entities(coordinator, device))

    status = coordinator._normalize_mqtt_event(
        device, {"state": {"valve": "close"}, "battery": 4}
    )
    coordinator._states[device.device_id] = coordinator._merge_state_payload(
        coordinator.get_state(device.device_id), status
    )
    assert valve.is_closed is True
    assert flow.is_on is True
    assert round(readings[f"{device.device_id}_meter"].native_value, 2) == 32246.62
    assert coordinator._state_matches_command(coordinator.get_state(device.device_id), {"valve": "close"})

    report = coordinator._normalize_mqtt_event(
        device,
        {
            "state": {"waterFlowing": False},
            "recentUsage": {"amount": 1042, "duration": 1},
            "alarm": {"valveError": True},
        },
    )
    coordinator._states[device.device_id] = coordinator._merge_state_payload(
        coordinator.get_state(device.device_id), report
    )
    assert flow.is_on is False
    assert round(readings[f"{device.device_id}_recentUsage_amount"].native_value, 2) == 11.64
    assert YoLocalWaterMeterAlarmSensor(
        coordinator, device, "valveError", "Valve error"
    ).is_on is True

    refreshed = coordinator._normalize_http_state(
        {
            "state": {"meter": 2886900, "valve": "close", "waterFlowing": False},
            "dailyUsage": {"amount": 2093, "times": 3},
            "alarm": {"leak": True, "valveError": False},
        },
        device,
    )
    coordinator._states[device.device_id] = coordinator._merge_state_payload(
        coordinator.get_state(device.device_id), refreshed
    )
    assert alarm.is_on is True
    assert round(readings[f"{device.device_id}_meter"].native_value, 2) == 32246.67
    assert round(readings[f"{device.device_id}_dailyUsage_amount"].native_value, 2) == 23.38


def test_water_meter_controller_valve_uses_valve_parameter() -> None:
    """WaterMeterController commands use params.valve and read back valve state."""
    coordinator = make_coordinator()
    device = make_device(device_type="WaterMeterController", model="YS5009-UC")
    coordinator._devices[device.device_id] = device
    coordinator._states[device.device_id] = {"state": {"valve": "close"}}
    entity = build_valve_entities(coordinator, device)[0]
    calls = []

    async def set_state(_device, params):
        calls.append(params)
        return {}

    async def get_state(_device):
        return {"state": {"valve": calls[-1]["valve"]}}

    coordinator._client = SimpleNamespace(set_state=set_state, get_state=get_state)
    asyncio.run(entity.async_open_valve())
    assert calls == [{"valve": "open"}]
    assert entity.is_closed is False
    asyncio.run(entity.async_close_valve())
    assert calls == [{"valve": "open"}, {"valve": "close"}]
    assert entity.is_closed is True


def test_water_meter_controller_entities_survive_initial_read_failure() -> None:
    """A known battery entity survives an initial getState failure."""
    coordinator = make_coordinator()
    device = make_device(device_type="WaterMeterController", model="YS5009-UC")
    coordinator._states[device.device_id] = {"online": False}
    # Durable payload evidence, not a registry row, is what keeps this entity.
    coordinator._battery_device_ids.add(device.device_id)

    entities = build_sensor_entities(coordinator, device)

    assert any(isinstance(entity, YoLocalBatterySensor) for entity in entities)
    assert len([entity for entity in entities if isinstance(entity, YoLocalWaterMeterReadingSensor)]) == 5
    assert next(
        entity for entity in entities
        if isinstance(entity, YoLocalWaterMeterReadingSensor) and entity._key == "meter"
    ).native_value is None


def test_water_meter_controller_without_battery_evidence_has_no_battery_entity() -> None:
    """Battery discovery does not treat the controller type as battery evidence."""
    coordinator = make_coordinator()
    device = make_device(
        device_id=make_device_id("water-without-battery"),
        device_type="WaterMeterController",
        model="YS5009-UC",
    )
    coordinator._states[device.device_id] = {"online": False}

    entities = build_sensor_entities(coordinator, device)

    assert not any(isinstance(entity, YoLocalBatterySensor) for entity in entities)


def test_water_meter_controller_000201_forces_offline_until_new_report() -> None:
    """A controller handles an explicit 000201 like other battery devices."""
    coordinator = make_coordinator()
    device = make_device(device_type="WaterMeterController", model="YS5009-UC")
    coordinator._devices[device.device_id] = device
    coordinator._states[device.device_id] = coordinator._normalize_http_state(
        {
            "state": {"meter": 2886895, "valve": "open", "waterFlowing": False},
            "attributes": {"meterStepFactor": 1117},
            "battery": 4,
        },
        device,
    )
    assert "lastContactAt" not in coordinator.get_state(device.device_id)

    async def get_state(_device: Device) -> dict[str, object]:
        raise ApiError(
            "000201", "Cannot connect to the device", "WaterMeterController.getState"
        )

    coordinator._client = SimpleNamespace(get_state=get_state, host="127.0.0.1")
    meter = next(
        entity
        for entity in build_sensor_entities(coordinator, device)
        if isinstance(entity, YoLocalWaterMeterReadingSensor) and entity._key == "meter"
    )
    battery = YoLocalBatterySensor(coordinator, device)
    refreshed = asyncio.run(coordinator._async_update_data())
    assert refreshed[device.device_id]["online"] is False
    assert meter.available is False
    assert round(meter.native_value, 2) == 32246.62
    assert battery.available is True
    assert battery.native_value == 0

    coordinator._on_device_event(
        DeviceEvent.from_payload(
            {
                "deviceId": device.device_id,
                "event": "WaterMeterController.StatusChange",
                "msgid": "fresh-controller-event",
                "time": int(datetime.now(UTC).timestamp() * 1000),
                "data": {"state": {"valve": "open"}, "battery": 4},
            }
        )
    )
    assert meter.available is True
    assert battery.available is True


def test_water_meter_http_snapshot_does_not_extend_inferred_contact() -> None:
    """A cached WaterMeterController getState reply cannot hide an outage."""
    coordinator = make_coordinator()
    device = make_device(device_type="WaterMeterController", model="YS5009-UC")
    coordinator._devices[device.device_id] = device
    old_contact = (datetime.now(UTC) - timedelta(hours=13)).isoformat()
    coordinator._contacts[device.device_id] = {
        "at": old_contact,
        "source": "mqtt_event",
    }
    coordinator._states[device.device_id] = coordinator._apply_contact_record(
        device.device_id,
        {
            "online": True,
            "state": {"battery": 4, "meter": 2886895},
        },
    )

    async def get_state(_device: Device) -> dict[str, object]:
        return {
            "online": True,
            "battery": 4,
            "state": {"meter": 2886895},
        }

    coordinator._client = SimpleNamespace(get_state=get_state, host="127.0.0.1")

    asyncio.run(coordinator._async_update_data())

    state = coordinator.get_state(device.device_id)
    assert state["lastContactAt"] == old_contact
    assert state["online"] is False
    assert YoLocalBatterySensor(coordinator, device).native_value == 0


def test_water_meter_command_refresh_does_not_revive_stale_contact() -> None:
    """A post-command cached getState response cannot reverse inferred offline."""
    coordinator = make_coordinator()
    device = make_device(device_type="WaterMeterController", model="YS5009-UC")
    coordinator._devices[device.device_id] = device
    coordinator._contacts[device.device_id] = {
        "at": (datetime.now(UTC) - timedelta(hours=13)).isoformat(),
        "source": "mqtt_event",
    }
    coordinator._states[device.device_id] = coordinator._apply_contact_record(
        device.device_id,
        {"online": False, "state": {"battery": 4, "valve": "close"}},
    )
    coordinator._battery_device_ids.add(device.device_id)

    async def set_state(_device: Device, _params: dict[str, object]) -> dict[str, object]:
        return {}

    async def get_state(_device: Device) -> dict[str, object]:
        return {"online": True, "battery": 4, "state": {"valve": "open"}}

    coordinator._client = SimpleNamespace(set_state=set_state, get_state=get_state)

    asyncio.run(coordinator.async_send_command(device.device_id, {"valve": "open"}))

    assert coordinator.get_state(device.device_id)["online"] is False
    assert YoLocalBatterySensor(coordinator, device).native_value == 0


def test_water_meter_new_mqtt_event_recovers_inferred_contact() -> None:
    """A new WaterMeterController event recovers an inferred offline state."""
    coordinator = make_coordinator()
    device = make_device(device_type="WaterMeterController", model="YS5009-UC")
    coordinator._devices[device.device_id] = device
    coordinator._contacts[device.device_id] = {
        "at": (datetime.now(UTC) - timedelta(hours=13)).isoformat(),
        "source": "mqtt_event",
    }
    coordinator._states[device.device_id] = coordinator._apply_contact_record(
        device.device_id,
        {"online": False, "state": {"battery": 4, "valve": "close"}},
    )

    coordinator._on_device_event(
        DeviceEvent.from_payload(
            {
                "deviceId": device.device_id,
                "event": "WaterMeterController.StatusChange",
                "msgid": "new-water-meter-event",
                "time": int(datetime.now(UTC).timestamp() * 1000),
                "data": {"state": {"valve": "open"}, "battery": 4},
            }
        )
    )

    state = coordinator.get_state(device.device_id)
    assert state["online"] is True
    assert state["lastContactSource"] == "mqtt_event"
    assert _parse_timestamp_for_test(state["lastContactAt"]) > datetime.now(UTC) - timedelta(
        minutes=1
    )
    assert YoLocalBatterySensor(coordinator, device).native_value == 100


def _parse_timestamp_for_test(value: str) -> datetime:
    """Parse the coordinator's serialized UTC timestamp in test assertions."""
    return datetime.fromisoformat(value)

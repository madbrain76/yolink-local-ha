"""Water meter controller entities, commands, and availability."""

from __future__ import annotations

import asyncio
import copy
import json
import logging
from datetime import UTC, datetime, timedelta
from itertools import pairwise
from pathlib import Path
from types import SimpleNamespace

import pytest
from homeassistant.const import UnitOfVolume
from homeassistant.helpers import entity_registry as er
from yolink_test_helpers import (
    make_coordinator,
    make_device,
    make_device_id,
    refresh_states,
)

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
from custom_components.yolocal.entity import YoLocalEntity
from custom_components.yolocal.number import (
    async_setup_entry as async_setup_number_entry,
)
from custom_components.yolocal.sensor import (
    YoLocalBatterySensor,
    YoLocalWaterFlowRateSensor,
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
    payload = capture["mqtt_payload"]
    if payload["event"].endswith(".getState"):
        # The baseline is a read echo, which the coordinator ignores: it takes
        # the same data from the HTTP reply.
        device = coordinator._devices[payload["deviceId"]]
        assert coordinator._apply_command_readback(
            device, coordinator._queue_read(device.device_id), payload["data"]
        )
        return
    coordinator._on_device_event(DeviceEvent.from_payload(payload))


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


def _flow_rate_sensors(coordinator, device) -> list[YoLocalWaterFlowRateSensor]:
    """Return the flow rate sensors built for a device."""
    return [
        entity
        for entity in build_sensor_entities(coordinator, device)
        if isinstance(entity, YoLocalWaterFlowRateSensor)
    ]


def test_ys5018_flow_rate_replay(monkeypatch) -> None:
    """The flow rate counts 0.1 L/min: 32 is 3.2 L/min."""
    coordinator = make_coordinator()
    device = make_device(
        device_id="WaterMeterController-2", device_type="WaterMeterController", model="YS5018-UC"
    )
    coordinator._devices[device.device_id] = device
    _replay_flowsmart_report(coordinator, monkeypatch, "mqtt_0001.json")
    [rate] = _flow_rate_sensors(coordinator, device)
    assert rate.unique_id == f"{device.device_id}_flowRate"
    assert rate.native_value == 0

    for name, expected in (
        ("mqtt_0003.json", 3.2),
        ("mqtt_0004.json", 0),
        ("mqtt_0006.json", 2.9),
        ("mqtt_0010.json", 0),
    ):
        _replay_flowsmart_report(coordinator, monkeypatch, name)
        assert rate.native_value == pytest.approx(expected)


def test_ys5018_flow_rate_agrees_with_the_meter_over_a_steady_run(monkeypatch) -> None:
    """Twelve minutes of captured flow: the rate accounts for what the meter counted."""
    coordinator = make_coordinator()
    device = make_device(
        device_id="WaterMeterController-2", device_type="WaterMeterController", model="YS5018-UC"
    )
    coordinator._devices[device.device_id] = device
    [rate] = _flow_rate_sensors(coordinator, device)
    [meter] = [
        entity
        for entity in build_sensor_entities(coordinator, device)
        if entity.unique_id == f"{device.device_id}_meter"
    ]
    samples = []
    for number in range(1, 6):
        name = f"flow_run/mqtt_{number:04d}.json"
        payload = json.loads((CAPTURES / "WaterMeterController-2" / name).read_text())
        message = payload["mqtt_payload"]
        if message["event"].endswith(".getState"):
            # The hub's copy of a poll's reply; the poll itself brings the same data.
            coordinator._states[device.device_id] = coordinator._merge_state_payload(
                coordinator.get_state(device.device_id),
                coordinator._normalize_http_state(message["data"], device),
            )
        else:
            _replay_flowsmart_report(coordinator, monkeypatch, name)
        samples.append((message["time"] / 60_000, rate.native_value, meter.native_value))
    assert [sample[1] for sample in samples] == pytest.approx([0, 7.6, 7.2, 6.9, 0])

    predicted = 0.0
    for (start, before, _), (end, after, _) in pairwise(samples[1:]):
        # The rate in between is the average of both ends; the last one is the stop.
        predicted += (end - start) * ((before + after) / 2 if after else before)
    assert predicted == pytest.approx(samples[-1][2] - samples[1][2], rel=0.03)


@pytest.mark.parametrize("model", ["YS5009-UC", None])
def test_flow_rate_only_for_an_identified_ys5018(model: str | None) -> None:
    """Other models have no confirmed flow rate."""
    device = make_device(device_type="WaterMeterController", model=model)
    assert _flow_rate_sensors(make_coordinator(), device) == []


@pytest.mark.parametrize(
    ("rate", "attributes", "expected"),
    [
        (32, {"meterStepFactor": 10, "meterUnit": 3}, 3.2),
        (None, {"meterStepFactor": 10, "meterUnit": 3}, None),
        (32, None, None),
        # Not confirmed: another unit or step factor.
        (32, {"meterStepFactor": 10, "meterUnit": 0}, None),
        (32, {"meterStepFactor": 100, "meterUnit": 3}, None),
    ],
)
def test_flow_rate_needs_a_rate_and_the_confirmed_setup(rate, attributes, expected) -> None:
    """The flow rate is unknown unless its unit is confirmed."""
    coordinator = make_coordinator()
    device = make_device(device_type="WaterMeterController", model="YS5018-UC")
    coordinator._devices[device.device_id] = device
    coordinator._states[device.device_id] = {
        "state": {"flowRate": rate, "attributes": attributes}
    }
    [sensor] = _flow_rate_sensors(coordinator, device)
    assert sensor.native_value == (None if expected is None else pytest.approx(expected))


def _flowing_meter(attributes: dict | None):
    """Return a coordinator, a YS5018-UC and its flow rate sensor, with water flowing.

    The report is a captured one (``flowRate`` 29); only its attributes differ.
    """
    report = json.loads((CAPTURES / "WaterMeterController-2/mqtt_0006.json").read_text())
    data = dict(report["mqtt_payload"]["data"])
    if attributes is None:
        del data["attributes"]
    else:
        data["attributes"] = {**data["attributes"], **attributes}
    coordinator = make_coordinator()
    device = make_device(device_type="WaterMeterController", model="YS5018-UC")
    coordinator._devices[device.device_id] = device

    def update(payload: dict) -> None:
        coordinator._states[device.device_id] = coordinator._merge_device_state(
            device.device_id, payload
        )

    update(data)
    [sensor] = _flow_rate_sensors(coordinator, device)
    return update, sensor, data


@pytest.mark.parametrize(
    ("before", "change"),
    [
        ({"meterUnit": 0}, {"meterUnit": 3}),
        ({"meterStepFactor": 100}, {"meterStepFactor": 10}),
        ({"meterUnit": 0}, {"meterUnit": 3, "meterStepFactor": 10}),
        (None, {"meterUnit": 3, "meterStepFactor": 10}),
    ],
    ids=["unit", "step-factor", "both-sent", "setup-was-unknown"],
)
def test_flow_rate_from_another_setup_is_not_converted(before, change) -> None:
    """A settings update without a rate must not give the last rate a new unit."""
    update, sensor, data = _flowing_meter(before)
    assert sensor.native_value is None

    update({"attributes": change})
    assert sensor.native_value is None
    update({"attributes": {"leakLimit": 38}})
    assert sensor.native_value is None

    update({"state": {**data["state"], "flowRate": 31}, "attributes": change})
    assert sensor.native_value == pytest.approx(3.1)


def test_flow_rate_reported_with_a_new_setup_is_shown() -> None:
    """A full report brings the rate and the setup it was measured with."""
    update, sensor, data = _flowing_meter({"meterUnit": 0})
    assert sensor.native_value is None
    update(data | {"attributes": {**data["attributes"], "meterUnit": 3}})
    assert sensor.native_value == pytest.approx(2.9)


def test_flow_rate_does_not_return_with_its_old_setup() -> None:
    """After a change and back, the rate stays unknown until the meter reports one."""
    update, sensor, _data = _flowing_meter({})
    assert sensor.native_value == pytest.approx(2.9)
    update({"attributes": {"meterUnit": 0}})
    assert sensor.native_value is None
    update({"attributes": {"meterUnit": 3}})
    assert sensor.native_value is None


@pytest.mark.parametrize(
    "settings", [{"leakLimit": 20}, {"meterUnit": 3}, {"meterUnit": 3, "meterStepFactor": 10}]
)
def test_flow_rate_survives_settings_that_keep_the_setup(settings) -> None:
    """Only a changed unit or step factor makes the last rate unusable."""
    update, sensor, _data = _flowing_meter({})
    update({"attributes": settings})
    assert sensor.native_value == pytest.approx(2.9)
    update({"battery": 4})
    assert sensor.native_value == pytest.approx(2.9)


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

    coordinator._battery_settled.update(coordinator._devices)  # Read once already.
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

    coordinator._battery_settled.update(coordinator._devices)  # Read once already.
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
        (None, 2886895, 1117, 3, None),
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

    Every other named model keeps the scaled step factor and its readings are
    unchanged. Without a model there is no reading.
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
    refreshed = asyncio.run(refresh_states(coordinator))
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

    asyncio.run(refresh_states(coordinator))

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


def _flowsmart_event(capture_name: str, data: dict, *, later_ms: int = 1000) -> DeviceEvent:
    """Build an MQTT report for the FlowSmart capture device with other contents."""
    capture = json.loads((CAPTURES / "WaterMeterController-2" / capture_name).read_text())
    payload = copy.deepcopy(capture["mqtt_payload"])
    payload["event"] = "WaterMeterController.Report"
    payload["time"] += later_ms
    payload["msgid"] = f"{payload['msgid']}-{later_ms}"
    payload["data"] = data
    return DeviceEvent.from_payload(payload)


def _flowsmart_meter_readings(coordinator, device) -> tuple[float, float]:
    readings = {
        entity._key if entity._parent is None else f"{entity._parent}_{entity._key}": entity
        for entity in build_sensor_entities(coordinator, device)
        if isinstance(entity, YoLocalWaterMeterReadingSensor)
    }
    return readings["meter"].native_value, readings["dailyUsage_amount"].native_value


@pytest.mark.parametrize(
    ("partial_attributes", "expected_liters"),
    [
        # The unit is left out: the known liters unit is kept.
        ({"meterStepFactor": 10}, (259863.3, 461.0)),
        # The step factor is left out: the known factor is kept.
        ({"meterUnit": 3}, (259863.3, 461.0)),
        # A changed unit or factor without a new count keeps the last volume.
        ({"meterStepFactor": 10, "meterUnit": 0}, (259863.3, 461.0)),
        ({"meterStepFactor": 100}, (259863.3, 461.0)),
    ],
)
def test_partial_attributes_update_keeps_the_known_meter_unit(
    monkeypatch, partial_attributes: dict, expected_liters: tuple[float, float]
) -> None:
    """An MQTT update that carries attributes but no count never changes a volume."""
    coordinator = make_coordinator()
    device = make_device(
        device_id="WaterMeterController-2", device_type="WaterMeterController", model="YS5018-UC"
    )
    coordinator._devices[device.device_id] = device
    _replay_flowsmart_report(coordinator, monkeypatch, "mqtt_0001.json")
    assert _flowsmart_meter_readings(coordinator, device) == pytest.approx((259863.3, 461.0))

    coordinator._on_device_event(
        _flowsmart_event("mqtt_0001.json", {"attributes": dict(partial_attributes)})
    )

    attributes = coordinator.get_state(device.device_id)["state"]["attributes"]
    assert {key: attributes[key] for key in partial_attributes} == partial_attributes
    assert _flowsmart_meter_readings(coordinator, device) == pytest.approx(expected_liters)


def test_changed_meter_unit_applies_from_the_next_count(monkeypatch) -> None:
    """After a unit change, each volume switches when its own count is reported.

    The YS5018-UC goes from liters to gallons. The cached count keeps reading
    259,863.3 L, so HA counts no usage, until a report brings a new count. A
    later daily usage count converts on its own.
    """
    coordinator = make_coordinator()
    device = make_device(
        device_id="WaterMeterController-2", device_type="WaterMeterController", model="YS5018-UC"
    )
    coordinator._devices[device.device_id] = device
    _replay_flowsmart_report(coordinator, monkeypatch, "mqtt_0001.json")
    assert _flowsmart_meter_readings(coordinator, device) == pytest.approx((259863.3, 461.0))
    coordinator._on_device_event(
        _flowsmart_event("mqtt_0001.json", {"attributes": {"meterUnit": 0}})
    )
    assert _flowsmart_meter_readings(coordinator, device) == pytest.approx((259863.3, 461.0))

    gallons = 3.785411784
    coordinator._on_device_event(
        _flowsmart_event("mqtt_0001.json", {"meter": 686487}, later_ms=2000)
    )
    assert _flowsmart_meter_readings(coordinator, device) == pytest.approx(
        (68648.7 * gallons, 461.0)
    )
    coordinator._on_device_event(
        _flowsmart_event("mqtt_0001.json", {"dailyUsage": 1220}, later_ms=3000)
    )
    assert _flowsmart_meter_readings(coordinator, device) == pytest.approx(
        (68648.7 * gallons, 122.0 * gallons)
    )


def test_repeated_count_with_a_changed_unit_keeps_its_volume(monkeypatch) -> None:
    """A full payload repeating the count under a new unit records no usage either."""
    coordinator = make_coordinator()
    device = make_device(
        device_id="WaterMeterController-2", device_type="WaterMeterController", model="YS5018-UC"
    )
    coordinator._devices[device.device_id] = device
    _replay_flowsmart_report(coordinator, monkeypatch, "mqtt_0001.json")
    assert _flowsmart_meter_readings(coordinator, device) == pytest.approx((259863.3, 461.0))
    capture = json.loads((CAPTURES / "WaterMeterController-2/mqtt_0001.json").read_text())
    payload = copy.deepcopy(capture["mqtt_payload"]["data"])
    payload["attributes"]["meterUnit"] = 0

    for later_ms in (2000, 3000):
        coordinator._on_device_event(
            _flowsmart_event("mqtt_0001.json", copy.deepcopy(payload), later_ms=later_ms)
        )
        assert _flowsmart_meter_readings(coordinator, device) == pytest.approx((259863.3, 461.0))


def test_unchanged_count_keeps_its_volume_across_a_restart(monkeypatch) -> None:
    """A unit change before a restart doesn't turn the old count into usage after it.

    The YS5018-UC reads 254,509.6 L, then a report changes only its unit. The
    same report after the restart still reads 254,509.6 L. The next count uses
    the new unit.
    """
    capture = json.loads((CAPTURES / "WaterMeterController-2/http_initial.json").read_text())
    device_id = make_device_id("flowsmart-unit")
    named = make_device(device_id=device_id, device_type="WaterMeterController", model="YS5018-UC")
    before = make_coordinator()
    _start(before, [named])
    meter = _meter_entity(before, device_id, capture)
    assert meter.native_value == pytest.approx(254509.6)

    capture["response"]["data"]["attributes"]["meterUnit"] = 0
    before._states[device_id] = before._normalize_http_state(capture["response"]["data"], named)
    assert meter.native_value == pytest.approx(254509.6)

    after = make_coordinator()
    after._contact_store.data = json.loads(json.dumps(before._contact_store.data))
    _start(after, [named])
    meter = _meter_entity(after, device_id, capture)
    assert meter.native_value == pytest.approx(254509.6)

    capture["response"]["data"]["state"]["meter"] = 672345
    after._states[device_id] = after._normalize_http_state(capture["response"]["data"], named)
    assert meter.native_value == pytest.approx(67234.5 * 3.785411784)


def test_meter_added_back_after_a_removal_starts_with_the_current_unit() -> None:
    """Removing a device deletes its entities and statistics, and its saved volume."""
    capture = json.loads((CAPTURES / "WaterMeterController-2/http_initial.json").read_text())
    device_id = make_device_id("flowsmart-readded")
    named = make_device(device_id=device_id, device_type="WaterMeterController", model="YS5018-UC")
    coordinator = make_coordinator()
    _start(coordinator, [named])
    assert _meter_entity(coordinator, device_id, capture).native_value == pytest.approx(254509.6)

    capture["response"]["data"]["attributes"]["meterUnit"] = 0
    for listed in ([], [named]):

        async def get_devices(listed=listed) -> list[Device]:
            return listed

        async def get_state(_device: Device) -> dict[str, object]:
            return capture["response"]["data"]

        coordinator._client = SimpleNamespace(
            get_devices=get_devices, get_state=get_state, host="127.0.0.1"
        )
        assert asyncio.run(coordinator._async_refresh_devices()) is True
        while coordinator.hass._scheduled_coroutines:
            coordinator.hass._scheduled_coroutines.pop().close()

    assert device_id not in coordinator._contact_store.data["meter_volumes"]
    meter = _meter_entity(coordinator, device_id, capture)
    assert meter.native_value == pytest.approx(254509.6 * 3.785411784)


@pytest.mark.parametrize("volumes", [None, [], {"meter": [1]}, {"meter": ["1", 2]}, "x"])
def test_malformed_saved_volume_is_ignored(volumes: object) -> None:
    """A damaged store entry costs only the saved volume, not the setup or the reading."""
    capture = json.loads((CAPTURES / "WaterMeterController-2/http_initial.json").read_text())
    device_id = make_device_id("flowsmart-damaged")
    named = make_device(device_id=device_id, device_type="WaterMeterController", model="YS5018-UC")
    coordinator = make_coordinator()
    coordinator._contact_store.data = {"meter_volumes": {device_id: volumes}}
    _start(coordinator, [named])

    meter = _meter_entity(coordinator, device_id, capture)
    assert meter.native_value == pytest.approx(254509.6)


def test_recent_usage_keeps_the_last_run_until_a_new_one_is_reported(monkeypatch) -> None:
    """The meter already rises during a run, while recentUsage is still the last run.

    Replays the end of one run (mqtt_0004), the start of the next (mqtt_0006) and
    its end (mqtt_0010), with a simulated change to gallons in between.
    """
    coordinator = make_coordinator()
    device = make_device(
        device_id="WaterMeterController-2", device_type="WaterMeterController", model="YS5018-UC"
    )
    coordinator._devices[device.device_id] = device
    [recent] = [
        entity
        for entity in build_sensor_entities(coordinator, device)
        if entity.unique_id == f"{device.device_id}_recentUsage_amount"
    ]
    volumes = []
    for later_ms, (name, unit) in enumerate(
        (("mqtt_0004.json", 3), ("mqtt_0006.json", 0), ("mqtt_0010.json", 0)), start=1
    ):
        capture = json.loads((CAPTURES / "WaterMeterController-2" / name).read_text())
        now = datetime.fromisoformat(capture["captured_at"]).astimezone(UTC)
        monkeypatch.setattr(
            "custom_components.yolocal.coordinator.dt_util.utcnow", lambda now=now: now
        )
        data = capture["mqtt_payload"]["data"]
        data["attributes"]["meterUnit"] = unit
        coordinator._on_device_event(_flowsmart_event(name, data, later_ms=later_ms))
        volumes.append(recent.native_value)

    assert volumes == pytest.approx([1.1, 1.1, 2.0 * 3.785411784])


def test_ys5009_factor_change_and_partial_attributes() -> None:
    """The YS5009-UC always converts with the latest known step factor.

    That is main's behaviour, including for an unchanged count. One difference is
    intended: a StatusChange whose attributes leave the factor out, as captured
    when the valve moves (WaterMeterController-1/mqtt_0001.json), keeps the known
    factor. On main the readings turned unknown until the next full report.
    """
    coordinator = make_coordinator()
    device = make_device(device_type="WaterMeterController", model="YS5009-UC")
    coordinator._devices[device.device_id] = device
    report = json.loads((CAPTURES / "WaterMeterController-1/mqtt_0008.json").read_text())
    valve_moved = json.loads((CAPTURES / "WaterMeterController-1/mqtt_0001.json").read_text())

    def feed(data: dict) -> tuple[float, float]:
        coordinator._states[device.device_id] = coordinator._merge_state_payload(
            coordinator.get_state(device.device_id),
            coordinator._normalize_mqtt_event(device, data),
        )
        return _flowsmart_meter_readings(coordinator, device)

    data = report["mqtt_payload"]["data"]
    known = (2886895 * 1117 / 100000, 2088 * 1117 / 100000)
    assert feed(data) == pytest.approx(known)
    assert feed(valve_moved["mqtt_payload"]["data"]) == pytest.approx(known)
    data["attributes"]["meterStepFactor"] = 2000
    assert feed(data) == pytest.approx((2886895 * 2000 / 100000, 2088 * 2000 / 100000))


@pytest.mark.parametrize(
    ("first", "then", "expected"),
    [
        # The first conversion gave no volume, so the corrected one applies.
        ({"meterStepFactor": 0, "meterUnit": 3}, {"meterStepFactor": 10}, 10.0),
        ({"meterStepFactor": 10, "meterUnit": 9}, {"meterUnit": 3}, 10.0),
        ({"meterStepFactor": 10}, {"meterUnit": 3}, 10.0),
        ({"meterStepFactor": 10}, {"meterStepFactor": 100, "meterUnit": 0}, 3.785411784),
    ],
)
def test_count_without_a_volume_takes_a_corrected_conversion(
    first: dict, then: dict, expected: float
) -> None:
    """A count that never had a volume takes the first usable conversion."""
    coordinator = make_coordinator()
    device = make_device(device_type="WaterMeterController", model="YS5018-UC")
    coordinator._devices[device.device_id] = device
    readings = []
    for data in ({"meter": 100, "attributes": first}, {"meter": 100, "attributes": then}):
        coordinator._states[device.device_id] = coordinator._merge_state_payload(
            coordinator.get_state(device.device_id),
            coordinator._normalize_http_state(data, device),
        )
        readings.append(_flowsmart_meter_readings(coordinator, device)[0])

    assert readings == [None, pytest.approx(expected)]


@pytest.mark.parametrize("owner", ["reused by another integration", "other config entry"])
def test_retiring_an_entity_removes_only_its_own_registry_entry(owner: str) -> None:
    """A retired entity is found by unique ID, not by the entity ID it remembers.

    The Daily usage count was renamed and its former ID went to another entity.
    Naming the YS5018-UC removes the renamed row, with its statistics, and
    leaves the other entity alone. A row of another config entry is never its own.
    """
    registry = er.async_get(None)
    cleared: list[list[str]] = []
    coordinator = make_coordinator()
    hass = coordinator.hass
    hass.data = {
        DOMAIN: {"entry": coordinator},
        "recorder_instance": SimpleNamespace(async_clear_statistics=cleared.append),
    }
    device_id = make_device_id("flowsmart-renamed")
    unique_id = f"{device_id}_dailyUsage_times"
    coordinator._devices[device_id] = make_device(
        device_id=device_id, device_type="WaterMeterController", model=None
    )
    added: list = []
    entry = SimpleNamespace(entry_id="entry", async_on_unload=lambda _cb: None)
    asyncio.run(async_setup_sensor_entry(hass, entry, added.extend))
    count = next(entity for entity in added if entity.unique_id == unique_id)
    count.entity_id = "sensor.daily_usage_count"
    own_entry = "entry" if owner == "reused by another integration" else "other-entry"
    rows = {
        "sensor.daily_usage_count": ("other", "unrelated", "other-entry"),
        "sensor.renamed_count": (DOMAIN, unique_id, own_entry),
    }
    for entity_id, (platform, row_unique_id, config_entry_id) in rows.items():
        registry.entities[entity_id] = SimpleNamespace(
            entity_id=entity_id,
            platform=platform,
            unique_id=row_unique_id,
            config_entry_id=config_entry_id,
        )
    named = make_device(device_id=device_id, device_type="WaterMeterController", model="YS5018-UC")

    async def get_devices() -> list[Device]:
        return [named]

    coordinator._client = SimpleNamespace(get_devices=get_devices, host="127.0.0.1")
    try:
        assert asyncio.run(coordinator._async_refresh_devices()) is True
        for coro in hass._scheduled_coroutines:
            asyncio.run(coro)
        remaining = {entity_id for entity_id in rows if registry.async_get(entity_id)}
    finally:
        for entity_id in rows:
            registry.entities.pop(entity_id, None)

    if own_entry == "entry":
        assert remaining == {"sensor.daily_usage_count"}
        assert cleared == [["sensor.renamed_count"]]
    else:
        assert remaining == set(rows)
        assert cleared == []


def test_http_poll_with_partial_attributes_keeps_the_known_meter_unit() -> None:
    """The HTTP merge keeps the unit the same way, since every path merges through it."""
    _device, readings = _flowsmart_readings()
    meter = next(entity for uid, entity in readings.items() if uid.endswith("_meter"))
    coordinator = meter.coordinator
    device_id = meter._device.device_id
    partial = coordinator._normalize_http_state(
        {"attributes": {"meterStepFactor": 10}}, meter._device
    )

    coordinator._states[device_id] = coordinator._merge_state_payload(
        coordinator.get_state(device_id), partial
    )

    assert meter.native_value == pytest.approx(254509.6)


@pytest.mark.parametrize("model", ["YS5009-UC", None])
def test_bare_daily_usage_count_is_read_only_on_the_ys5018(model: str | None) -> None:
    """A bare dailyUsage count has no value for the YS5009-UC or an unknown model, as on main.

    The unknown model's meter has no reading either, unlike on main.
    """
    capture = json.loads((CAPTURES / "WaterMeterController-2/http_initial.json").read_text())
    payload = copy.deepcopy(capture["response"]["data"])
    payload["attributes"]["meterStepFactor"] = 1117
    assert isinstance(payload["dailyUsage"], int)
    coordinator = make_coordinator()
    device = make_device(device_type="WaterMeterController", model=model)
    coordinator._devices[device.device_id] = device
    coordinator._states[device.device_id] = coordinator._normalize_http_state(payload, device)
    readings = {
        entity._attr_unique_id: entity
        for entity in build_sensor_entities(coordinator, device)
        if isinstance(entity, YoLocalWaterMeterReadingSensor)
    }

    assert readings[f"{device.device_id}_dailyUsage_amount"].native_value is None
    assert readings[f"{device.device_id}_dailyUsage_times"].native_value is None
    # The YS5009-UC meter itself still reads; an unknown model's has no reading.
    assert (readings[f"{device.device_id}_meter"].native_value is None) == (model is None)


def test_scan_that_identifies_a_ys5018_refreshes_its_readings_and_entities(monkeypatch) -> None:
    """A later device list naming the model converts readings and swaps entities in place.

    The first list left the model out, so the meter had no reading and the
    device got the YS5009-UC alarm set. Once a scan names the YS5018-UC, the
    same entity objects (same unique IDs, so the same entity IDs) convert as a
    YS5018-UC, the FlowSmart alarms are added, and the rows a YS5018-UC never
    reports go, as they would after a reload.
    """
    capture = json.loads((CAPTURES / "WaterMeterController-2/http_initial.json").read_text())
    coordinator = make_coordinator()
    hass = coordinator.hass
    hass.data = {DOMAIN: {"entry": coordinator}}
    entry = SimpleNamespace(entry_id="entry", async_on_unload=lambda _cb: None)
    device_id = make_device_id("flowsmart")
    unidentified = make_device(device_id=device_id, device_type="WaterMeterController", model=None)
    coordinator._devices[device_id] = unidentified
    coordinator._states[device_id] = coordinator._normalize_http_state(
        capture["response"]["data"], unidentified
    )
    removed: list[str] = []

    async def fake_remove(self) -> None:
        removed.append(self.unique_id)

    monkeypatch.setattr(YoLocalEntity, "async_remove_from_hass", fake_remove)
    added: list = []
    asyncio.run(async_setup_sensor_entry(hass, entry, added.extend))
    asyncio.run(async_setup_binary_sensor_entry(hass, entry, added.extend))
    by_unique_id = {entity.unique_id: entity for entity in added}
    meter = by_unique_id[f"{device_id}_meter"]
    daily = by_unique_id[f"{device_id}_dailyUsage_amount"]
    assert meter.native_value is None  # Not 254.5096 (the YS5009-UC conversion).
    assert daily.native_value is None
    assert f"{device_id}_flowRate" not in by_unique_id  # Its unit is not known yet.
    assert f"{device_id}_alarm_highTemp" not in by_unique_id

    identified = make_device(device_id=device_id, device_type="WaterMeterController", model="YS5018-UC")

    async def get_devices() -> list[Device]:
        return [identified]

    coordinator._client = SimpleNamespace(get_devices=get_devices, host="127.0.0.1")
    assert asyncio.run(coordinator._async_refresh_devices()) is True
    for coro in hass._scheduled_coroutines:
        asyncio.run(coro)

    assert meter.native_value == pytest.approx(254509.6)
    assert daily.native_value == pytest.approx(0.1)
    assert f"{device_id}_flowRate" in {entity.unique_id for entity in added}
    alarms = {
        entity.unique_id
        for entity in added
        if isinstance(entity, YoLocalWaterMeterAlarmSensor) and entity.unique_id not in removed
    }
    assert alarms == {
        f"{device_id}_alarm_{alarm_type}" for alarm_type, _name in YS5018_WATER_METER_ALARMS
    }
    assert set(removed) == {f"{device_id}_dailyUsage_times"} | {
        f"{device_id}_alarm_{alarm_type}"
        for alarm_type, _name in WATER_METER_ALARMS
        if alarm_type not in {alarm for alarm, _name in YS5018_WATER_METER_ALARMS}
    }
    # Entities that apply to both models are the same objects, never rebuilt.
    assert len(added) == len({id(entity) for entity in added})
    # Only a YS5018-UC has a temperature, so that one is new.
    assert f"{device_id}_temperature" not in by_unique_id
    assert f"{device_id}_temperature" in {entity.unique_id for entity in added}
    assert {f"{device_id}_meter", f"{device_id}_alarm_leak"} <= {
        entity.unique_id for entity in added if entity.unique_id not in removed
    }


def test_scan_without_the_model_keeps_the_known_ys5018(monkeypatch) -> None:
    """A later list that leaves the model out changes nothing: no rebuild, same conversion."""
    capture = json.loads((CAPTURES / "WaterMeterController-2/http_initial.json").read_text())
    coordinator = make_coordinator()
    hass = coordinator.hass
    hass.data = {DOMAIN: {"entry": coordinator}}
    entry = SimpleNamespace(entry_id="entry", async_on_unload=lambda _cb: None)
    device_id = make_device_id("flowsmart")
    identified = make_device(device_id=device_id, device_type="WaterMeterController", model="YS5018-UC")
    # A device list named the model.
    coordinator._devices[device_id] = coordinator._keep_known_model(identified)
    coordinator._states[device_id] = coordinator._normalize_http_state(
        capture["response"]["data"], identified
    )
    removed: list[str] = []

    async def fake_remove(self) -> None:
        removed.append(self.unique_id)

    monkeypatch.setattr(YoLocalEntity, "async_remove_from_hass", fake_remove)
    added: list = []
    asyncio.run(async_setup_sensor_entry(hass, entry, added.extend))
    asyncio.run(async_setup_binary_sensor_entry(hass, entry, added.extend))
    built = len(added)
    meter = next(entity for entity in added if entity.unique_id == f"{device_id}_meter")

    async def get_devices() -> list[Device]:
        return [make_device(device_id=device_id, device_type="WaterMeterController", model=None)]

    coordinator._client = SimpleNamespace(get_devices=get_devices, host="127.0.0.1")
    assert asyncio.run(coordinator._async_refresh_devices()) is False
    for coro in hass._scheduled_coroutines:
        asyncio.run(coro)

    assert coordinator.devices[device_id].model == "YS5018-UC"
    assert meter.native_value == pytest.approx(254509.6)
    assert len(added) == built
    assert removed == []


def _start(coordinator, devices: list[Device]) -> None:
    """Run coordinator setup against a hub that lists these devices."""

    async def get_devices() -> list[Device]:
        return list(devices)

    async def connect_mqtt() -> None:
        return None

    coordinator._client = SimpleNamespace(get_devices=get_devices, host="127.0.0.1")
    coordinator._connect_mqtt = connect_mqtt
    asyncio.run(coordinator._async_setup())
    for coro in coordinator.hass._scheduled_coroutines:
        coro.close()
    coordinator.hass._scheduled_coroutines.clear()


def _meter_entity(coordinator, device_id: str, capture: dict):
    """Set up the sensor platform with a cached capture; return the meter entity."""
    coordinator.hass.data = {DOMAIN: {"entry": coordinator}}
    coordinator._states[device_id] = coordinator._normalize_http_state(
        capture["response"]["data"], coordinator.devices[device_id]
    )
    added: list = []
    entry = SimpleNamespace(entry_id="entry", async_on_unload=lambda _cb: None)
    asyncio.run(async_setup_sensor_entry(coordinator.hass, entry, added.extend))
    return next(entity for entity in added if entity.unique_id == f"{device_id}_meter")


def test_restart_keeps_the_confirmed_ys5018_and_its_meter_reading(monkeypatch) -> None:
    """The confirmed model survives a restart, so the same count reads the same.

    Before the restart a device list names the YS5018-UC. The first list after
    it leaves the model out, and a later scan names it again. The meter entity
    shows the same raw count as 254,509.6 L each time: never the YS5009-UC
    reading of 254.5096 L, whose jump back HA would count as new usage.
    """
    capture = json.loads((CAPTURES / "WaterMeterController-2/http_initial.json").read_text())
    device_id = make_device_id("flowsmart-restart")
    named = make_device(device_id=device_id, device_type="WaterMeterController", model="YS5018-UC")
    unnamed = make_device(device_id=device_id, device_type="WaterMeterController", model=None)
    removed: list[str] = []

    async def fake_remove(self) -> None:
        removed.append(self.unique_id)

    monkeypatch.setattr(YoLocalEntity, "async_remove_from_hass", fake_remove)

    before = make_coordinator()
    _start(before, [named])
    assert _meter_entity(before, device_id, capture).native_value == (
        pytest.approx(254509.6)
    )

    after = make_coordinator()
    after._contact_store.data = before._contact_store.data
    _start(after, [unnamed])
    meter = _meter_entity(after, device_id, capture)
    assert meter.native_value == pytest.approx(254509.6)
    assert after.devices[device_id].model == "YS5018-UC"

    async def get_devices() -> list[Device]:
        return [named]

    after._client = SimpleNamespace(get_devices=get_devices, host="127.0.0.1")
    assert asyncio.run(after._async_refresh_devices()) is False
    for coro in after.hass._scheduled_coroutines:
        asyncio.run(coro)
    assert meter.native_value == pytest.approx(254509.6)
    assert removed == []


def test_meter_without_a_known_model_reads_nothing_until_it_is_named(
    monkeypatch, caplog
) -> None:
    """No model named yet, none remembered: no reading rather than a guessed one.

    A new install (or one whose stored model was lost) gets a first device list
    without the model. The meter has no reading until a scan names the
    YS5018-UC, then reads 254,509.6 L. A YS5009-UC reading of 254.5096 L first
    would have been recorded as a jump of about 254,000 L of usage.
    """
    capture = json.loads((CAPTURES / "WaterMeterController-2/http_initial.json").read_text())
    device_id = make_device_id("flowsmart-new")
    monkeypatch.setattr(YoLocalEntity, "async_remove_from_hass", _no_removal)
    coordinator = make_coordinator()
    with caplog.at_level(logging.WARNING, logger="custom_components.yolocal.coordinator"):
        _start(
            coordinator,
            [make_device(device_id=device_id, device_type="WaterMeterController", model=None)],
        )
    meter = _meter_entity(coordinator, device_id, capture)
    assert meter.native_value is None
    assert "did not name the model" in caplog.text

    async def get_devices() -> list[Device]:
        return [
            make_device(device_id=device_id, device_type="WaterMeterController", model="YS5018-UC")
        ]

    coordinator._client = SimpleNamespace(get_devices=get_devices, host="127.0.0.1")
    assert asyncio.run(coordinator._async_refresh_devices()) is True
    for coro in coordinator.hass._scheduled_coroutines:
        asyncio.run(coro)
    assert meter.native_value == pytest.approx(254509.6)


async def _no_removal(_entity) -> None:
    return None


def test_scan_naming_a_lock_model_keeps_its_setting_entities(monkeypatch) -> None:
    """Only water meter controllers are rebuilt when a scan names their model.

    A LockV2 listed without a model, whose cached state holds a partial report
    without its settings (attributes: {}), keeps its Auto-lock delay and Sound
    level once a scan names the model, as it did before model tracking.
    """
    coordinator = make_coordinator()
    hass = coordinator.hass
    hass.data = {DOMAIN: {"entry": coordinator}}
    entry = SimpleNamespace(entry_id="entry", async_on_unload=lambda _cb: None)
    device_id = make_device_id("front-door")
    coordinator._devices[device_id] = make_device(
        device_id=device_id, device_type="LockV2", model=None
    )
    coordinator._states[device_id] = {
        "online": True,
        "state": {"lock": "locked", "attributes": {"autoLock": 30, "soundLevel": 2}},
    }
    removed: list[str] = []

    async def fake_remove(self) -> None:
        removed.append(self.unique_id)

    monkeypatch.setattr(YoLocalEntity, "async_remove_from_hass", fake_remove)
    added: list = []
    asyncio.run(async_setup_number_entry(hass, entry, added.extend))
    assert len(added) == 2

    coordinator._states[device_id] = {
        "online": True,
        "state": {"lock": "locked", "attributes": {}},
    }

    async def get_devices() -> list[Device]:
        return [make_device(device_id=device_id, device_type="LockV2", model="YS7618-UC")]

    coordinator._client = SimpleNamespace(get_devices=get_devices, host="127.0.0.1")
    asyncio.run(coordinator._async_refresh_devices())
    coordinator.async_set_updated_data(coordinator._states.copy())
    for coro in hass._scheduled_coroutines:
        asyncio.run(coro)

    assert coordinator.devices[device_id].model == "YS7618-UC"
    assert removed == []
    assert len(added) == 2


def test_cached_getstate_reply_restores_meter_and_valve_after_a_restart() -> None:
    """A battery valve is known from the first poll, not only from its next report.

    Replays WaterMeterController-1/http_cached_state.json: the hub answers from
    its report cache and wraps the whole report in `state`.
    """
    capture = json.loads(
        (
            Path(__file__).parents[1]
            / "captures/devices/WaterMeterController-1/http_cached_state.json"
        ).read_text()
    )
    coordinator = make_coordinator()
    device = make_device(device_type="WaterMeterController", model="YS5009-UC")
    coordinator._devices[device.device_id] = device
    readings = {
        entity.unique_id.removeprefix(f"{device.device_id}_"): entity
        for entity in build_sensor_entities(coordinator, device)
        if isinstance(entity, YoLocalWaterMeterReadingSensor)
    }
    [valve] = build_valve_entities(coordinator, device)

    async def get_state(_device: Device) -> dict[str, object]:
        return capture["response"]["data"]

    coordinator._client = SimpleNamespace(get_state=get_state)
    asyncio.run(refresh_states(coordinator))

    assert readings["meter"].native_value == 354419 * 1117 / 100000
    assert readings["dailyUsage_amount"].native_value == 0
    assert valve.is_closed is False
    assert YoLocalWaterFlowSensor(coordinator, device).is_on is False
    contact = coordinator.last_contact_at(device.device_id)
    assert contact == datetime.fromisoformat(capture["response"]["data"]["reportAt"])

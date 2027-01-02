"""Battery capability discovery, persistence, and entity creation."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from homeassistant.config_entries import ConfigEntry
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
from custom_components.yolocal.const import DOMAIN
from custom_components.yolocal.entity import (
    YoLocalEntity,
    async_setup_device_entities,
)
from custom_components.yolocal.sensor import (
    YoLocalBatterySensor,
    _sensor_discovery_needed,
    build_sensor_entities,
)
from custom_components.yolocal.sensor import (
    async_setup_entry as async_setup_sensor_entry,
)


def test_outlet_does_not_create_battery_sensor_without_battery_payload() -> None:
    """Powered outlets should not get a synthetic battery diagnostic sensor."""
    coordinator = make_coordinator()
    device = make_device(device_type="Outlet", display_type="Outlet")
    coordinator._states[device.device_id] = {
        "state": {
            "delay": {"ch": 1, "off": 0, "on": 0},
            "power": 0,
            "state": "open",
            "version": "1404",
            "watt": 0,
        }
    }

    entities = build_sensor_entities(coordinator, device)

    assert not any(isinstance(entity, YoLocalBatterySensor) for entity in entities)


def test_battery_sensor_is_created_only_when_payload_has_battery() -> None:
    """Battery sensors should be discovered from payload fields, not device type."""
    coordinator = make_coordinator()
    door = make_device(
        device_id=make_device_id("door-no-battery"),
        device_type="DoorSensor",
        display_type="DoorSensor",
    )
    unknown = make_device(
        device_id=make_device_id("unknown-with-battery"),
        device_type="UnknownDevice",
        display_type="UnknownDevice",
    )
    coordinator._states[unknown.device_id] = {"state": {"battery": 4}}
    coordinator._battery_device_ids.add(unknown.device_id)

    door_entities = build_sensor_entities(coordinator, door)
    unknown_entities = build_sensor_entities(coordinator, unknown)

    assert not any(isinstance(entity, YoLocalBatterySensor) for entity in door_entities)
    assert any(isinstance(entity, YoLocalBatterySensor) for entity in unknown_entities)


def test_battery_sensor_reports_zero_while_device_is_offline() -> None:
    """Keep a battery device at 0% in HA's battery dashboard while offline."""
    coordinator = make_coordinator()
    device = make_device(device_type="MotionSensor", display_type="MotionSensor")
    battery = YoLocalBatterySensor(coordinator, device)
    motion = YoLocalEntity(coordinator, device)

    coordinator._states[device.device_id] = {
        "online": False,
        "state": {"battery": 1},
    }
    assert motion.available is False
    assert battery.available is True
    assert battery.native_value == 0

    coordinator._states[device.device_id] = {
        "online": True,
        "lastReportedAt": (datetime.now(UTC) - timedelta(hours=13)).isoformat(),
        "state": {"battery": 1},
    }
    assert battery.available is True
    assert battery.native_value == 0

    coordinator._states[device.device_id] = {
        "online": True,
        "lastReportedAt": datetime.now(UTC).isoformat(),
        "state": {"battery": 4},
    }
    assert battery.available is True
    assert battery.native_value == 100


def poll_authoritative_state(coordinator, device, payload) -> None:
    """Serve one authoritative getState payload for a device.

    Capability is established only by this channel, so tests that need a battery
    device must go through it rather than through an MQTT report.
    """

    async def _get_state(_device: Device) -> dict[str, object]:
        return dict(payload)

    coordinator._client = SimpleNamespace(get_state=_get_state, host="127.0.0.1")
    asyncio.run(refresh_states(coordinator))


def mqtt_report(coordinator, device, event, data, msgid) -> None:
    """Deliver one hub-pushed MQTT report for a device."""
    coordinator._on_device_event(
        DeviceEvent.from_payload(
            {
                "deviceId": device.device_id,
                "event": event,
                "msgid": msgid,
                "time": int(datetime.now(UTC).timestamp() * 1000),
                "data": dict(data),
            }
        )
    )


def test_battery_entity_added_when_first_payload_arrives_after_setup() -> None:
    """A new offline controller gains a battery entity without a reload."""
    coordinator = make_coordinator()
    device = make_device(
        device_id=make_device_id("late-battery"),
        device_type="WaterMeterController",
        model="YS5009-UC",
    )
    coordinator._devices[device.device_id] = device
    coordinator._states[device.device_id] = {"online": False}
    coordinator.hass.data = {DOMAIN: {"entry": coordinator}}
    entry = ConfigEntry()
    added = []

    asyncio.run(
        async_setup_sensor_entry(
            coordinator.hass,
            entry,
            lambda entities: added.extend(entities),
        )
    )
    assert not any(isinstance(entity, YoLocalBatterySensor) for entity in added)

    # The authoritative read is what records the capability.
    poll_authoritative_state(
        coordinator, device, {"online": True, "battery": 3, "valve": "close"}
    )
    coordinator.async_set_updated_data(coordinator._states.copy())
    coordinator.async_set_updated_data(coordinator._states.copy())

    batteries = [entity for entity in added if isinstance(entity, YoLocalBatterySensor)]
    assert len(batteries) == 1
    assert batteries[0].native_value == 75


def test_registered_battery_entity_is_not_resurrected_without_evidence() -> None:
    """A hub that never reports a level must not keep a stale battery entity."""
    coordinator = make_coordinator()
    device = make_device(device_type="Outlet", model="YS5704-UC")
    coordinator._devices[device.device_id] = device
    coordinator._states[device.device_id] = {
        "online": True,
        "state": "open",
        "power": 753,
        "watt": 14039,
    }
    registry = er.async_get(coordinator.hass)
    entity_id = "sensor.test-device_battery"
    registry.entities[entity_id] = SimpleNamespace(
        entity_id=entity_id,
        unique_id=f"{device.device_id}_battery",
        platform=DOMAIN,
        config_entry_id="entry",
    )

    try:
        entities = build_sensor_entities(coordinator, device)
    finally:
        registry.async_remove(entity_id)

    assert not any(isinstance(entity, YoLocalBatterySensor) for entity in entities)
    assert coordinator.device_has_battery(device.device_id, {}) is False


@pytest.mark.parametrize(
    ("reply", "row_kept", "batteries"),
    [
        ({"online": True, "battery": 3, "valve": "close"}, True, 1),
        ({"online": True, "valve": "close"}, False, 0),
        (None, True, 0),
    ],
    ids=["read shows a battery", "read shows none", "read fails"],
)
def test_battery_row_waits_for_the_first_read_after_setup(
    monkeypatch, reply: dict | None, row_kept: bool, batteries: int
) -> None:
    """A battery row with no saved record is kept until a read settles it.

    Water meter controllers are read in the background after setup, so at setup
    nothing shows yet whether this one reports a battery. Its row is retired
    only once a successful read shows that it does not.
    """

    async def no_sleep(_delay: float) -> None:
        return None

    monkeypatch.setattr("custom_components.yolocal.coordinator.asyncio.sleep", no_sleep)
    coordinator = make_coordinator()
    device = make_device(
        device_id=make_device_id("battery-row-controller"),
        device_type="WaterMeterController",
        model="YS5009-UC",
    )
    coordinator._devices[device.device_id] = device
    coordinator.hass.data = {DOMAIN: {"entry": coordinator}}
    registry = er.async_get(coordinator.hass)
    entity_id = "sensor.water_controller_battery"
    registry.entities[entity_id] = SimpleNamespace(
        entity_id=entity_id,
        unique_id=f"{device.device_id}_battery",
        platform=DOMAIN,
        config_entry_id="entry",
    )
    added: list[object] = []
    try:
        asyncio.run(
            async_setup_sensor_entry(coordinator.hass, ConfigEntry(), added.extend)
        )
        assert entity_id in registry.entities

        if reply is None:

            async def unreachable(_device: Device) -> dict[str, object]:
                raise ApiError("000201", "Cannot connect to the device", "getState")

            coordinator._client = SimpleNamespace(get_state=unreachable)
            asyncio.run(refresh_states(coordinator))
        else:
            poll_authoritative_state(coordinator, device, reply)
        coordinator.async_set_updated_data(coordinator._states.copy())

        assert (entity_id in registry.entities) is row_kept
        assert (
            sum(isinstance(entity, YoLocalBatterySensor) for entity in added) == batteries
        )
    finally:
        registry.entities.pop(entity_id, None)


def test_battery_capability_survives_restart_from_payload_evidence() -> None:
    """One authoritative level keeps the entity across a bare restart."""
    coordinator = make_coordinator()
    device = make_device(device_type="DoorSensor", model="YS7704-UC")
    coordinator._devices[device.device_id] = device
    poll_authoritative_state(
        coordinator,
        device,
        {"online": True, "reportAt": "2026-11-08T12:11:53.897Z",
         "state": {"battery": 3, "state": "closed"}},
    )
    assert device.device_id in coordinator._battery_device_ids

    restored = make_coordinator()
    restored._devices[device.device_id] = device
    restored._contact_store.data = coordinator._contact_store_data()
    asyncio.run(restored._async_load_contact_state())

    assert restored._states.get(device.device_id, {}) == {}
    entities = build_sensor_entities(restored, device)
    assert any(isinstance(entity, YoLocalBatterySensor) for entity in entities)

def test_cached_battery_key_never_becomes_durable_capability() -> None:
    """A stale cached field must not be promoted into permanent capability."""
    coordinator = make_coordinator()
    device = make_device(device_type="Outlet", model="YS6614-UC")
    coordinator._devices[device.device_id] = device
    # Left over from an earlier release; no live payload ever carried this.
    coordinator._states[device.device_id] = {"online": True, "battery": 4}

    async def get_state(_device: Device) -> dict[str, object]:
        return {"online": True, "state": "open", "power": 754, "watt": 14040}

    coordinator._client = SimpleNamespace(get_state=get_state)
    asyncio.run(refresh_states(coordinator))

    assert device.device_id not in coordinator._battery_device_ids
    built = build_sensor_entities(coordinator, device)
    assert not any(isinstance(entity, YoLocalBatterySensor) for entity in built)


def test_authoritative_read_without_battery_clears_capability() -> None:
    """A battery-less getState retires capability, and one with it restores."""
    coordinator = make_coordinator()
    device = make_device(device_type="Outlet", model="YS6614-UC")
    coordinator._devices[device.device_id] = device
    coordinator._battery_device_ids.add(device.device_id)

    async def bare_state(_device: Device) -> dict[str, object]:
        return {"online": True, "state": "open"}

    coordinator._client = SimpleNamespace(get_state=bare_state)
    asyncio.run(refresh_states(coordinator))
    assert device.device_id not in coordinator._battery_device_ids

    async def battery_state(_device: Device) -> dict[str, object]:
        return {"online": True, "battery": 3, "state": "closed"}

    coordinator._client = SimpleNamespace(get_state=battery_state)
    asyncio.run(refresh_states(coordinator))
    assert device.device_id in coordinator._battery_device_ids
    built = build_sensor_entities(coordinator, device)
    assert any(isinstance(entity, YoLocalBatterySensor) for entity in built)


def test_battery_capability_transitions_are_logged(caplog) -> None:
    """The log names the authoritative read behind each capability change."""
    coordinator = make_coordinator()
    device = make_device(device_type="DoorSensor", model="YS7704-UC")
    coordinator._devices[device.device_id] = device
    caplog.set_level(logging.INFO, logger="custom_components.yolocal.coordinator")

    poll_authoritative_state(
        coordinator,
        device,
        {"online": True, "reportAt": "2026-11-08T12:11:53.897Z",
         "state": {"battery": 2, "state": "closed"}},
    )
    assert device.device_id in coordinator._battery_device_ids
    assert "battery capability added" in caplog.text
    assert "source=getState" in caplog.text
    assert "battery" in caplog.text
    # Home Assistant OS only surfaces WARNING and above, so a lower level here
    # would make the evidence unreachable exactly when it is needed.
    assert any(r.levelno == logging.WARNING for r in caplog.records)

    caplog.clear()

    poll_authoritative_state(
        coordinator,
        device,
        {"online": True, "reportAt": "2026-11-08T12:16:53.897Z",
         "state": {"state": "open"}},
    )
    assert device.device_id not in coordinator._battery_device_ids
    assert "battery capability removed" in caplog.text
    assert "source=getState" in caplog.text
    assert any(r.levelno == logging.WARNING for r in caplog.records)

def test_lost_battery_capability_deletes_the_restored_registry_row() -> None:
    """Losing capability removes the row, so the sensor cannot flash back on."""
    coordinator = make_coordinator()
    device = make_device(device_type="Outlet", model="YS6614-UC")
    coordinator._devices[device.device_id] = device
    coordinator._battery_device_ids.add(device.device_id)

    registry = er.async_get(coordinator.hass)
    registry.entities["sensor.theater_pdu_battery"] = SimpleNamespace(
        entity_id="sensor.theater_pdu_battery",
        unique_id=f"{device.device_id}_battery",
        config_entry_id="entry",
    )

    async def bare_state(_device: Device) -> dict[str, object]:
        return {"online": True, "state": "open"}

    coordinator._client = SimpleNamespace(get_state=bare_state)
    asyncio.run(refresh_states(coordinator))

    assert device.device_id not in coordinator._battery_device_ids
    assert registry.async_get("sensor.theater_pdu_battery") is None


def test_sentinel_battery_report_is_not_capability() -> None:
    """The hub's battery: 255 on an outlet means no battery, not a full one."""
    coordinator = make_coordinator()
    device = make_device(device_type="Outlet", model="YS6614-UC")
    coordinator._devices[device.device_id] = device

    coordinator._on_device_event(
        DeviceEvent.from_payload(
            {
                "deviceId": device.device_id,
                "event": "Outlet.Report",
                "msgid": "sentinel-1",
                "time": int(datetime.now(UTC).timestamp() * 1000),
                "data": {
                    "battery": 255,
                    "led": {"status": "off"},
                    "power": 752,
                    "state": "open",
                    "watt": 14288,
                },
            }
        )
    )

    assert device.device_id not in coordinator._battery_device_ids
    built = build_sensor_entities(coordinator, device)
    assert not any(isinstance(entity, YoLocalBatterySensor) for entity in built)


def test_battery_level_sensors_ignore_the_sentinel() -> None:
    """A 255 level must not render as a confident 100 percent."""
    coordinator = make_coordinator()
    device = make_device()

    coordinator._states[device.device_id] = {"online": True, "battery": 255}
    assert YoLocalBatterySensor(coordinator, device).native_value is None

    coordinator._states[device.device_id] = {"online": True, "battery": 4}
    assert YoLocalBatterySensor(coordinator, device).native_value == 100


OUTLET_REPORT_FRAME = {
    "delay": {"ch": 1, "off": 0, "on": 0},
    "led": {"status": "off"},
    "loraInfo": {"devNetType": "A", "gatewayId": "", "gateways": 1, "signal": 0},
    "power": 752,
    "state": "open",
    "time": {},
    "tz": -8,
    "version": "1404",
    "watt": 14288,
}

OUTLET_GET_STATE = {
    "delay": {"ch": 1, "off": 0, "on": 0},
    "loraInfo": {
        "devNetType": "A",
        "gatewayId": "",
        "gateways": 1,
        "location": {"altitude": 0, "latitude": 0, "longitude": 0},
        "signal": 0,
    },
    "power": 754,
    "state": "open",
    "time": {},
    "tz": -8,
    "version": "1404",
    "watt": 14441,
}


def test_outlet_report_battery_frames_never_grant_capability() -> None:
    """The hub's own Outlet.Report battery field cannot create the sensor.

    Replays the observed mix for the mains powered plug: nineteen reports carrying
    0xFF and one carrying an in-range 3, interleaved with an authoritative read
    that has never once included the key in 8,494 polls.
    """
    coordinator = make_coordinator()
    device = make_device(device_id="Outlet-1", device_type="Outlet", model="YS6614-UC")
    coordinator._devices[device.device_id] = device

    for index in range(19):
        mqtt_report(
            coordinator,
            device,
            "Outlet.Report",
            {**OUTLET_REPORT_FRAME, "battery": 255},
            f"outlet-255-{index}",
        )
    mqtt_report(
        coordinator,
        device,
        "Outlet.Report",
        {**OUTLET_REPORT_FRAME, "battery": 3},
        "outlet-stray-level",
    )

    assert device.device_id not in coordinator._battery_device_ids
    built = build_sensor_entities(coordinator, device)
    assert not any(isinstance(entity, YoLocalBatterySensor) for entity in built)

    poll_authoritative_state(coordinator, device, OUTLET_GET_STATE)
    assert device.device_id not in coordinator._battery_device_ids
    built = build_sensor_entities(coordinator, device)
    assert not any(isinstance(entity, YoLocalBatterySensor) for entity in built)


def test_mqtt_cannot_revoke_battery_capability() -> None:
    """Reports without a level must not strip a device the poll says has one."""
    coordinator = make_coordinator()
    device = make_device(device_type="DoorSensor", model="YS7704-UC")
    coordinator._devices[device.device_id] = device
    poll_authoritative_state(
        coordinator,
        device,
        {"online": True, "reportAt": "2026-11-08T12:11:53.897Z",
         "state": {"battery": 2, "state": "closed"}},
    )
    assert device.device_id in coordinator._battery_device_ids

    mqtt_report(coordinator, device, "DoorSensor.Report", {"state": "open"}, "drop-1")
    mqtt_report(
        coordinator, device, "DoorSensor.Report", {"battery": 255, "state": "open"}, "drop-2"
    )

    assert device.device_id in coordinator._battery_device_ids


def test_real_battery_levels_still_create_capability() -> None:
    """Guard the other direction: documented 0-4 levels stay supported."""
    coordinator = make_coordinator()
    device = make_device(device_type="DoorSensor", model="YS7704-UC")
    coordinator._devices[device.device_id] = device

    poll_authoritative_state(
        coordinator,
        device,
        {"online": True, "reportAt": "2026-11-08T12:11:53.897Z",
         "state": {"battery": 3, "state": "closed"}},
    )

    assert device.device_id in coordinator._battery_device_ids
    built = build_sensor_entities(coordinator, device)
    assert any(isinstance(entity, YoLocalBatterySensor) for entity in built)

def test_empty_getState_payload_does_not_strip_battery_capability() -> None:
    """A successful read with no data is not evidence a device lacks a battery."""
    coordinator = make_coordinator()
    device = make_device(device_type="Outlet", model="YS6614-UC")
    coordinator._devices[device.device_id] = device
    coordinator._battery_device_ids.add(device.device_id)

    async def empty_state(_device: Device) -> dict[str, object]:
        return {}

    coordinator._client = SimpleNamespace(get_state=empty_state)
    asyncio.run(refresh_states(coordinator))

    assert device.device_id in coordinator._battery_device_ids
    built = build_sensor_entities(coordinator, device)
    assert any(isinstance(entity, YoLocalBatterySensor) for entity in built)


def test_battery_entity_disappears_after_authoritative_read(monkeypatch) -> None:
    """End to end: a battery-less getState retires the entity with no manual step."""
    coordinator = make_coordinator()
    device = make_device(device_type="Outlet", model="YS6614-UC")
    coordinator._devices[device.device_id] = device

    async def battery_state(_device: Device) -> dict[str, object]:
        return {"online": True, "battery": 3, "state": "open"}

    coordinator._client = SimpleNamespace(get_state=battery_state, host="127.0.0.1")
    asyncio.run(refresh_states(coordinator))
    assert device.device_id in coordinator._battery_device_ids

    removed: list[str] = []

    async def fake_remove(self) -> None:
        removed.append(str(self._attr_unique_id))

    monkeypatch.setattr(YoLocalEntity, "async_remove_from_hass", fake_remove)

    pending: list[object] = []
    listeners: list[object] = []
    coordinator.async_add_listener = lambda cb: listeners.append(cb) or (lambda: None)
    hass = SimpleNamespace(
        data={DOMAIN: {"entry": coordinator}},
        async_create_task=lambda coro, *_a, **_k: pending.append(coro),
    )
    entry = SimpleNamespace(entry_id="entry", async_on_unload=lambda _cb: None)
    added: list[object] = []
    asyncio.run(async_setup_sensor_entry(hass, entry, lambda e, *_a, **_k: added.extend(e)))
    assert any(isinstance(entity, YoLocalBatterySensor) for entity in added)

    # The hub's authoritative read says this device has no battery at all.
    async def bare_state(_device: Device) -> dict[str, object]:
        return {"online": True, "state": "open"}

    coordinator._client = SimpleNamespace(get_state=bare_state, host="127.0.0.1")
    asyncio.run(refresh_states(coordinator))
    assert device.device_id not in coordinator._battery_device_ids

    for listener in listeners:
        listener()  # type: ignore[operator]
    for coro in pending:
        asyncio.run(coro)
    assert removed == [f"{device.device_id}_battery"]


def test_stale_battery_registry_row_is_deleted_at_setup(monkeypatch) -> None:
    """A leftover battery row from an older release is deleted, not restored.

    That needs a read first: until one shows the outlet reports no battery, the
    row may belong to a device that has one.
    """
    coordinator = make_coordinator()
    device = make_device(device_type="Outlet", model="YS5704-UC")
    coordinator._devices[device.device_id] = device
    poll_authoritative_state(coordinator, device, {"online": True, "state": "open"})
    coordinator.async_add_listener = lambda _cb: (lambda: None)
    monkeypatch.setattr(
        coordinator, "register_device_registry_listener", lambda _cb: (lambda: None)
    )

    hass = SimpleNamespace(
        data={DOMAIN: {"entry": coordinator}},
        async_create_task=lambda coro, *_a, **_k: asyncio.iscoroutine(coro)
        and asyncio.run(coro),
    )
    entry = SimpleNamespace(entry_id="entry", async_on_unload=lambda _cb: None)
    registry = er.async_get(hass)
    stale_id = "sensor.theater_pdu_battery"
    keeper_id = "sensor.theater_pdu_low_battery"
    for entity_id, suffix in (
        (stale_id, "_battery"),
        (keeper_id, "_low_battery"),
    ):
        registry.entities[entity_id] = SimpleNamespace(
            entity_id=entity_id,
            unique_id=f"{device.device_id}{suffix}",
            platform=DOMAIN,
            config_entry_id="entry",
        )

    asyncio.run(async_setup_sensor_entry(hass, entry, lambda _e, *_a, **_k: None))

    assert stale_id not in registry.entities
    # A neighbouring platform owns that row; the sensor platform must leave it.
    assert keeper_id in registry.entities


def test_entity_builder_retires_a_stale_battery_entity(monkeypatch) -> None:
    """A battery entity the payload no longer supports is removed, not cached."""
    coordinator = make_coordinator()
    device = make_device(device_type="Outlet", model="YS5704-UC")
    coordinator._devices[device.device_id] = device
    coordinator._states[device.device_id] = {"online": True, "state": "open"}

    removed: list[str] = []

    async def fake_remove(self) -> None:
        removed.append(str(self._attr_unique_id))

    monkeypatch.setattr(YoLocalEntity, "async_remove_from_hass", fake_remove)

    pending: list[object] = []
    listeners: list[object] = []
    coordinator.async_add_listener = lambda cb: listeners.append(cb) or (lambda: None)
    hass = SimpleNamespace(
        data={DOMAIN: {"entry": coordinator}},
        async_create_task=lambda coro, *_a, **_k: pending.append(coro),
    )
    entry = SimpleNamespace(entry_id="entry", async_on_unload=lambda _cb: None)
    added: list[object] = []

    # First pass sees a device that did report a level, so the entity exists.
    coordinator._battery_device_ids.add(device.device_id)
    asyncio.run(
        async_setup_device_entities(
            hass,
            entry,
            lambda entities, *_a, **_k: added.extend(entities),
            build_sensor_entities,
            refresh_needed=_sensor_discovery_needed,
        )
    )
    assert any(isinstance(entity, YoLocalBatterySensor) for entity in added)

    # Payload evidence says this hub never reports a level; a refresh must prune.
    coordinator._battery_device_ids.clear()
    assert listeners
    listeners[0]()  # type: ignore[operator]

    assert pending, "stale entity was never scheduled for removal"
    for coro in pending:
        asyncio.run(coro)
    assert removed == [f"{device.device_id}_battery"]

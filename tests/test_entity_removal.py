"""Entity removal and recorder statistics cleanup."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from homeassistant.helpers import entity_registry as er
from yolink_test_helpers import (
    make_coordinator,
    make_device,
    make_device_id,
    refresh_states,
)

from custom_components.yolocal.api.device import Device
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


def test_registry_removal_tears_down_that_devices_entities(monkeypatch) -> None:
    """A device leaving the hub removes its entities, not only its cached state."""
    coordinator = make_coordinator()
    device = make_device(device_type="THSensor", model="YS8015-UC")
    coordinator._devices[device.device_id] = device
    coordinator._battery_device_ids.add(device.device_id)

    removed: list[str] = []

    async def fake_remove(self) -> None:
        removed.append(str(self._attr_unique_id))

    monkeypatch.setattr(YoLocalEntity, "async_remove_from_hass", fake_remove)

    pending: list[object] = []
    registry_listeners: list[object] = []
    coordinator.async_add_listener = lambda _cb: lambda: None
    coordinator.register_device_registry_listener = lambda cb: (
        registry_listeners.append(cb) or (lambda: None)
    )
    hass = SimpleNamespace(
        data={DOMAIN: {"entry": coordinator}},
        async_create_task=lambda coro, *_a, **_k: pending.append(coro),
    )
    entry = SimpleNamespace(entry_id="entry", async_on_unload=lambda _cb: None)
    added: list[object] = []

    asyncio.run(
        async_setup_device_entities(
            hass,
            entry,
            lambda entities, *_a, **_k: added.extend(entities),
            build_sensor_entities,
            refresh_needed=_sensor_discovery_needed,
        )
    )
    created = {
        str(entity._attr_unique_id)
        for entity in added
        if isinstance(entity, YoLocalEntity)
    }
    assert created, "initial setup produced no entities"

    registry_listeners[0]([], [device])
    assert pending, "entity removal was never scheduled"
    for coro in pending:
        asyncio.run(coro)

    assert set(removed) == created

    # The tracker must forget the device, or it could never be re-added.
    added.clear()
    registry_listeners[0]([device], [])
    assert added, "a returning device could not be re-registered"


class _RecordingFakeRecorder:
    """Stand-in for the recorder instance, capturing statistics clears."""

    def __init__(self) -> None:
        self.cleared: list[list[str]] = []

    def async_clear_statistics(self, statistic_ids) -> None:
        self.cleared.append(list(statistic_ids))


def test_sensor_setup_with_empty_inventory_does_not_clear_statistics() -> None:
    """An empty inventory still lets the sensor platform set up."""
    coordinator = make_coordinator()
    recorder = _RecordingFakeRecorder()
    hass = coordinator.hass
    hass.data = {DOMAIN: {"entry": coordinator}, "recorder_instance": recorder}
    entry = SimpleNamespace(entry_id="entry", async_on_unload=lambda _cb: None)
    added: list[YoLocalEntity] = []

    asyncio.run(async_setup_sensor_entry(hass, entry, added.extend))

    assert added
    assert all(not isinstance(entity, YoLocalEntity) for entity in added)
    assert not recorder.cleared


def test_sensor_setup_clears_statistics_for_all_retired_battery_rows() -> None:
    """All retired battery rows are cleaned up without deleting a supported row."""
    coordinator = make_coordinator()
    recorder = _RecordingFakeRecorder()
    hass = coordinator.hass
    hass.data = {DOMAIN: {"entry": coordinator}, "recorder_instance": recorder}
    entry = SimpleNamespace(entry_id="entry", async_on_unload=lambda _cb: None)
    registry = er.async_get(hass)

    for label in ("outlet_1", "outlet_2", "battery_device"):
        is_battery_device = label == "battery_device"
        device = make_device(
            device_id=make_device_id(label),
            device_type="THSensor" if is_battery_device else "Outlet",
            model="YS8015-UC" if is_battery_device else "YS6614-UC",
        )
        coordinator._devices[device.device_id] = device
        if is_battery_device:
            coordinator._battery_device_ids.add(device.device_id)
        entity_id = f"sensor.{label}_battery"
        registry.entities[entity_id] = SimpleNamespace(
            entity_id=entity_id,
            unique_id=f"{device.device_id}_battery",
            platform=DOMAIN,
            config_entry_id="entry",
        )

    async def get_state(device: Device) -> dict[str, object]:
        # Reads that show the outlets report no battery and the sensor one.
        if device.device_type == "Outlet":
            return {"online": True, "state": "open"}
        return {"online": True, "state": {"battery": 4, "temperature": 20.5}}

    coordinator._client = SimpleNamespace(get_state=get_state, host="127.0.0.1")
    asyncio.run(refresh_states(coordinator))
    asyncio.run(async_setup_sensor_entry(hass, entry, lambda _entities: None))

    retired = ["sensor.outlet_1_battery", "sensor.outlet_2_battery"]
    assert all(entity_id not in registry.entities for entity_id in retired)
    assert "sensor.battery_device_battery" in registry.entities
    assert recorder.cleared == [retired]


def test_sensor_setup_removes_redundant_hub_gateway_id() -> None:
    coordinator = make_coordinator()
    hass = coordinator.hass
    hass.data = {DOMAIN: {"entry": coordinator}}
    entry = SimpleNamespace(entry_id="entry", async_on_unload=lambda _cb: None)
    registry = er.async_get(hass)
    entity_id = "sensor.renamed_gateway_id"
    unique_id = f"{coordinator.hub_device_id}_gateway_id"
    registry.entities[entity_id] = SimpleNamespace(
        entity_id=entity_id,
        unique_id=unique_id,
        platform=DOMAIN,
        config_entry_id="entry",
    )
    added = []

    asyncio.run(async_setup_sensor_entry(hass, entry, added.extend))

    assert entity_id not in registry.entities
    assert all(entity.unique_id != unique_id for entity in added)


def test_retired_battery_row_also_clears_statistics() -> None:
    """A deleted battery row must not leave long-term statistics behind."""
    coordinator = make_coordinator()
    device = make_device(device_type="Outlet", model="YS6614-UC")
    coordinator._devices[device.device_id] = device
    coordinator._battery_device_ids.add(device.device_id)

    recorder = _RecordingFakeRecorder()
    coordinator.hass.data = {"recorder_instance": recorder}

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

    assert recorder.cleared == [["sensor.theater_pdu_battery"]]


def test_removed_device_clears_statistics_for_its_entities() -> None:
    """Removing a device drops statistics for its rows and only its rows."""
    coordinator = make_coordinator()
    device = make_device(
        device_id=make_device_id("gone"), device_type="MotionSensor", model="YS7804-UC"
    )
    other = make_device(
        device_id=make_device_id("staying"),
        device_type="MotionSensor",
        model="YS7804-UC",
    )
    coordinator._devices[device.device_id] = device
    coordinator._devices[other.device_id] = other

    recorder = _RecordingFakeRecorder()
    coordinator.hass.data = {"recorder_instance": recorder}

    registry = er.async_get(coordinator.hass)
    rows = (
        ("sensor.gone_battery", f"{device.device_id}_battery"),
        ("sensor.gone_device_temperature", f"{device.device_id}_device_temperature"),
        ("sensor.staying_battery", f"{other.device_id}_battery"),
    )
    for entity_id, unique_id in rows:
        registry.entities[entity_id] = SimpleNamespace(
            entity_id=entity_id,
            unique_id=unique_id,
            config_entry_id="entry",
        )

    coordinator._remove_entity_registry_entries(device.device_id)

    assert recorder.cleared == [
        ["sensor.gone_battery", "sensor.gone_device_temperature"]
    ]
    assert registry.async_get("sensor.staying_battery") is not None


def test_in_session_pruning_clears_statistics(monkeypatch) -> None:
    """The prune path clears statistics too, not just the device-removal path."""
    coordinator = make_coordinator()
    device = make_device(device_type="Outlet", model="YS5704-UC")
    coordinator._devices[device.device_id] = device
    coordinator._states[device.device_id] = {"online": True, "state": "open"}

    recorder = _RecordingFakeRecorder()
    coordinator.hass.data = {"recorder_instance": recorder}

    async def fake_remove(self) -> None:
        return None

    monkeypatch.setattr(YoLocalEntity, "async_remove_from_hass", fake_remove)

    pending: list[object] = []
    listeners: list[object] = []
    coordinator.async_add_listener = lambda cb: listeners.append(cb) or (lambda: None)
    hass = SimpleNamespace(
        data={DOMAIN: {"entry": coordinator}, "recorder_instance": recorder},
        async_create_task=lambda coro, *_a, **_k: pending.append(coro),
    )
    entry = SimpleNamespace(entry_id="entry", async_on_unload=lambda _cb: None)
    added: list[object] = []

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
    for entity in added:
        if isinstance(entity, YoLocalBatterySensor):
            entity.entity_id = "sensor.plug_battery"
            er.async_get(None).entities["sensor.plug_battery"] = SimpleNamespace(
                entity_id="sensor.plug_battery",
                platform=DOMAIN,
                unique_id=entity.unique_id,
                config_entry_id="entry",
            )

    coordinator._battery_device_ids.clear()
    assert listeners
    listeners[0]()  # type: ignore[operator]
    for coro in pending:
        asyncio.run(coro)
    er.async_get(None).entities.pop("sensor.plug_battery")

    assert recorder.cleared == [["sensor.plug_battery"]]


def test_clearing_statistics_without_a_recorder_is_harmless() -> None:
    """A host without the recorder must not break entity removal."""
    coordinator = make_coordinator()
    coordinator.async_clear_entity_statistics(["sensor.anything"])
    coordinator.async_clear_entity_statistics([])

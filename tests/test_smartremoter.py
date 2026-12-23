"""SmartRemoter (FlexFob) button events, replayed from YS3614-UC captures.

``captures/devices/SmartRemoter-1`` holds one press of each kind from a Mini
FlexFob: top button (keyMask 1) and bottom button (keyMask 2), each as a short
``Press`` and a ``LongPress``. Every press arrives as a single
``SmartRemoter.StatusChange``; a long press is not preceded by a short one.
``getState`` keeps returning the last press, so only MQTT may fire events.

``mqtt_0005.json`` is the fob's four-hourly check-in, captured with nobody
touching it: a ``SmartRemoter.Report`` that repeats the last press (keyMask 2,
Press). It must never be taken for a press.
"""

from __future__ import annotations

import asyncio
import copy
import dataclasses
import json
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from homeassistant.components.homeassistant.triggers import event as event_trigger
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from custom_components.yolocal import device_trigger
from custom_components.yolocal import event as event_platform
from custom_components.yolocal.api import Device, DeviceEvent
from custom_components.yolocal.const import (
    DOMAIN,
    EVENT_BUTTON,
    smart_remoter_button_unique_id,
)
from custom_components.yolocal.coordinator import (
    YoLocalCoordinator,
    smart_remoter_trigger_types,
)
from custom_components.yolocal.entity import YoLocalEntity

REPO = Path(__file__).resolve().parents[1]
CAPTURES = REPO / "captures/devices/SmartRemoter-1"
DEVICE = Device(
    "SmartRemoter-1", "Shop Fob", "token", "SmartRemoter", "SmartRemoter", "YS3614-UC"
)
HA_DEVICE_ID = "ha-device-shop-fob"
# A SmartRemoter model this integration does not list.
UNSUPPORTED_MODEL = "YS3699-UC"
PRESS_CAPTURES = {
    "mqtt_0001.json": "button_1_short_press",
    "mqtt_0002.json": "button_2_short_press",
    "mqtt_0003.json": "button_1_long_press",
    "mqtt_0004.json": "button_2_long_press",
}


def load(name: str) -> dict:
    return json.loads((CAPTURES / name).read_text())


@pytest.fixture(autouse=True)
def registered_fob():
    """Register the fob the way its entities' DeviceInfo would."""
    registry = dr.async_get(None)
    identifiers = frozenset({(DOMAIN, DEVICE.device_id)})
    registry.devices[identifiers] = SimpleNamespace(
        id=HA_DEVICE_ID, identifiers=set(identifiers), config_entry_id="entry"
    )
    yield registry
    registry.devices.pop(identifiers, None)


def make_coordinator(
    stored: dict | None = None, listening: bool = True
) -> YoLocalCoordinator:
    coordinator = YoLocalCoordinator(
        hass=SimpleNamespace(bus=SimpleNamespace(async_fire=Mock()), data={}),
        client=SimpleNamespace(host="127.0.0.1"),
        token_manager=SimpleNamespace(client_id="test"),
        session=SimpleNamespace(),
        config_entry_id="entry",
        net_id="test",
    )
    coordinator._contact_store.data = stored
    asyncio.run(coordinator._async_load_contact_state())
    coordinator._devices[DEVICE.device_id] = DEVICE
    if listening:
        # As if the event platform had set up the remotes' button entities.
        for device_id in (DEVICE.device_id, "SmartRemoter-2"):
            for button in range(1, 5):
                coordinator.async_set_button_listening(
                    smart_remoter_button_unique_id(device_id, button), True
                )
    return coordinator


def set_now(monkeypatch, now: datetime) -> None:
    monkeypatch.setattr(
        "custom_components.yolocal.coordinator.dt_util.utcnow", lambda: now
    )
    monkeypatch.setattr(
        "custom_components.yolocal.coordinator.monotonic", lambda: now.timestamp()
    )


def hub_time(payload: dict) -> datetime:
    return datetime.fromtimestamp(payload["time"] / 1000, UTC)


def deliver(coordinator, monkeypatch, payload: dict, delay: timedelta) -> None:
    """Receive an MQTT payload ``delay`` after the hub stamped it."""
    set_now(monkeypatch, hub_time(payload) + delay)
    coordinator._on_device_event(DeviceEvent.from_payload(payload))


def replay(coordinator, monkeypatch, name: str) -> None:
    capture = load(name)
    set_now(monkeypatch, datetime.fromisoformat(capture["captured_at"]))
    coordinator._on_device_event(DeviceEvent.from_payload(capture["mqtt_payload"]))


def fired(coordinator) -> list[tuple[str, dict]]:
    return [call.args for call in coordinator.hass.bus.async_fire.call_args_list]


def fired_types(coordinator) -> list[str]:
    return [data["type"] for event_type, data in fired(coordinator) if event_type == EVENT_BUTTON]


def test_captured_presses_fire_cloud_compatible_events(monkeypatch) -> None:
    coordinator = make_coordinator()
    for name in PRESS_CAPTURES:
        replay(coordinator, monkeypatch, name)

    assert fired(coordinator) == [
        (
            EVENT_BUTTON,
            {
                "device_id": HA_DEVICE_ID,
                "type": trigger_type,
                "yolink_device_id": DEVICE.device_id,
            },
        )
        for trigger_type in PRESS_CAPTURES.values()
    ]


def test_press_still_updates_device_state(monkeypatch) -> None:
    coordinator = make_coordinator()
    replay(coordinator, monkeypatch, "mqtt_0001.json")

    state = coordinator.get_state(DEVICE.device_id)
    assert state["online"] is True
    assert state["state"]["battery"] == 4
    assert state["state"]["version"] == "1404"


def test_same_packet_from_both_hub_interfaces_fires_once(monkeypatch) -> None:
    coordinator = make_coordinator()
    payload = load("mqtt_0001.json")["mqtt_payload"]
    deliver(coordinator, monkeypatch, copy.deepcopy(payload), timedelta(seconds=0.1))
    deliver(coordinator, monkeypatch, copy.deepcopy(payload), timedelta(seconds=0.2))

    assert fired_types(coordinator) == ["button_1_short_press"]


def test_repeated_presses_of_one_button_each_fire(monkeypatch) -> None:
    coordinator = make_coordinator()
    first = load("mqtt_0001.json")["mqtt_payload"]
    second = copy.deepcopy(first)
    second["msgid"] = str(int(first["msgid"]) + 3000)
    second["time"] = first["time"] + 3000
    deliver(coordinator, monkeypatch, first, timedelta(seconds=0.1))
    deliver(coordinator, monkeypatch, second, timedelta(seconds=0.1))

    assert fired_types(coordinator) == ["button_1_short_press"] * 2


def test_press_replayed_after_restart_does_not_fire(monkeypatch) -> None:
    first = make_coordinator()
    replay(first, monkeypatch, "mqtt_0001.json")
    assert fired_types(first) == ["button_1_short_press"]

    restarted = make_coordinator(first._contact_store.data)
    payload = load("mqtt_0001.json")["mqtt_payload"]
    deliver(restarted, monkeypatch, payload, timedelta(seconds=30))

    assert fired_types(restarted) == []


@pytest.mark.parametrize(
    ("delay", "expected"),
    [
        (timedelta(seconds=0.1), ["button_2_long_press"]),
        (timedelta(minutes=20), ["button_2_long_press"]),
        # A hub clock ahead of Home Assistant's is not lateness.
        (timedelta(seconds=-30), ["button_2_long_press"]),
        # Like any other report, a packet over 30 minutes old is dropped.
        (timedelta(minutes=31), []),
    ],
)
def test_presses_use_the_usual_delivery_delay_check(monkeypatch, delay, expected) -> None:
    coordinator = make_coordinator()
    payload = load("mqtt_0004.json")["mqtt_payload"]
    deliver(coordinator, monkeypatch, payload, delay)

    assert fired_types(coordinator) == expected


@pytest.mark.parametrize(
    ("delay", "expected"),
    [
        (timedelta(seconds=0.1), ["button_1_short_press"]),
        (timedelta(minutes=31), []),
        (timedelta(hours=2), []),
    ],
)
def test_press_with_report_at_still_uses_the_delay_check(
    monkeypatch, delay, expected
) -> None:
    """Other reports carrying a reportAt skip the delay check; presses don't.

    Regression: a press carrying a reportAt fired however late it arrived, and
    a copy could fire again once the record of fired presses had expired.
    """
    coordinator = make_coordinator()
    payload = load("mqtt_0001.json")["mqtt_payload"]
    payload["data"]["reportAt"] = "2026-12-20T00:00:00.000Z"
    deliver(coordinator, monkeypatch, payload, delay)

    assert fired_types(coordinator) == expected


def test_polled_state_never_fires_a_press(monkeypatch) -> None:
    coordinator = make_coordinator()
    get_state = load("http_initial.json")["response"]["data"]
    assert get_state["state"]["event"] == {"keyMask": 1, "type": "Press"}

    async def get_state_with_retry(_device):
        return copy.deepcopy(get_state)

    coordinator._async_get_state_with_retry = get_state_with_retry
    set_now(monkeypatch, datetime(2026, 11, 22, 22, 51, 28, tzinfo=UTC))
    asyncio.run(coordinator._async_update_data())

    assert fired_types(coordinator) == []


def test_captured_check_in_is_not_a_press(monkeypatch) -> None:
    coordinator = make_coordinator()
    entities = button_entities(coordinator)
    check_in = load("mqtt_0005.json")
    assert check_in["mqtt_payload"]["event"] == "SmartRemoter.Report"
    assert check_in["mqtt_payload"]["data"]["event"] == {"keyMask": 2, "type": "Press"}

    replay(coordinator, monkeypatch, "mqtt_0005.json")
    deliver_fired_events(coordinator, entities)

    assert fired_types(coordinator) == []
    assert [e.last_event_type for e in entities] == [None, None]
    # The check-in is still contact from the device.
    state = coordinator.get_state(DEVICE.device_id)
    assert state["online"] is True
    assert state["state"]["devTemperature"] == 13


def test_check_in_between_presses_fires_nothing_extra(monkeypatch) -> None:
    coordinator = make_coordinator()
    replay(coordinator, monkeypatch, "mqtt_0002.json")
    replay(coordinator, monkeypatch, "mqtt_0005.json")

    assert fired_types(coordinator) == ["button_2_short_press"]


def test_only_status_change_reports_are_presses(monkeypatch) -> None:
    coordinator = make_coordinator()
    payload = load("mqtt_0001.json")["mqtt_payload"]
    payload["event"] = "SmartRemoter.Report"
    deliver(coordinator, monkeypatch, payload, timedelta(seconds=0.1))

    assert fired_types(coordinator) == []


def test_unregistered_device_does_not_fire(monkeypatch, registered_fob) -> None:
    registered_fob.devices.clear()
    coordinator = make_coordinator()
    replay(coordinator, monkeypatch, "mqtt_0001.json")

    assert fired_types(coordinator) == []


def test_press_before_registration_is_not_claimed(monkeypatch, registered_fob) -> None:
    """A press heard during discovery must not block its copy after registration."""
    entries = dict(registered_fob.devices)
    registered_fob.devices.clear()
    coordinator = make_coordinator()
    payload = load("mqtt_0001.json")["mqtt_payload"]
    deliver(coordinator, monkeypatch, payload, timedelta(seconds=0.1))
    assert fired_types(coordinator) == []

    registered_fob.devices.update(entries)
    deliver(coordinator, monkeypatch, payload, timedelta(seconds=2))
    assert fired_types(coordinator) == ["button_1_short_press"]

    # Once delivered, the press is claimed as usual.
    deliver(coordinator, monkeypatch, payload, timedelta(seconds=3))
    assert fired_types(coordinator) == ["button_1_short_press"]


@pytest.mark.parametrize(
    "bad_time",
    [10**30, -(10**30), 10**400, float("inf"), float("nan"), "soon", [1]],
)
def test_malformed_press_time_never_raises(monkeypatch, bad_time) -> None:
    coordinator = make_coordinator()
    payload = load("mqtt_0001.json")["mqtt_payload"]
    set_now(monkeypatch, hub_time(payload))
    payload["time"] = bad_time
    coordinator._on_device_event(DeviceEvent.from_payload(payload))

    assert fired_types(coordinator) == []
    assert coordinator.get_state(DEVICE.device_id)["state"]["battery"] == 4


def test_press_before_buttons_listen_is_not_claimed(monkeypatch) -> None:
    """After a restart the device is registered before its buttons subscribe.

    Regression: a press in that window was claimed and fired to nobody, and
    its copy, arriving once the buttons were listening, was then discarded.
    """
    coordinator = make_coordinator(listening=False)
    coordinator.hass.bus.async_listen = Mock(return_value=Mock())
    button_1, button_2 = entities = button_entities(coordinator)
    for entity in entities:
        entity.hass = coordinator.hass
    payload = load("mqtt_0001.json")["mqtt_payload"]

    deliver(coordinator, monkeypatch, payload, timedelta(seconds=0.1))
    asyncio.run(button_2.async_added_to_hass())
    deliver(coordinator, monkeypatch, payload, timedelta(seconds=0.2))
    # The pressed button's entity must be listening, not just another one.
    assert fired_types(coordinator) == []

    asyncio.run(button_1.async_added_to_hass())
    deliver(coordinator, monkeypatch, payload, timedelta(seconds=0.3))
    deliver(coordinator, monkeypatch, payload, timedelta(seconds=0.4))
    deliver_fired_events(coordinator, entities)

    # Fired once, never replayed, and received by the entity.
    assert fired_types(coordinator) == ["button_1_short_press"]
    assert [e.last_event_type for e in entities] == ["short_press", None]

    # Unloading the entities (reload, shutdown) makes the remote not ready.
    for callback in button_1._on_remove:
        callback()
    later = copy.deepcopy(payload)
    later["msgid"] = f"{payload['msgid']}1"
    deliver(coordinator, monkeypatch, later, timedelta(seconds=0.1))
    assert fired_types(coordinator) == ["button_1_short_press"]


def test_disabled_button_entity_does_not_block_presses(monkeypatch) -> None:
    """A user may disable button entities and use device triggers only."""
    registry = er.async_get(None)
    unique_id = smart_remoter_button_unique_id(DEVICE.device_id, 2)
    monkeypatch.setitem(
        registry.entities,
        "event.shop_fob_button_2",
        SimpleNamespace(platform=DOMAIN, unique_id=unique_id, disabled=True),
    )
    coordinator = make_coordinator(listening=False)
    coordinator.async_set_button_listening(
        smart_remoter_button_unique_id(DEVICE.device_id, 1), True
    )
    replay(coordinator, monkeypatch, "mqtt_0004.json")

    assert fired_types(coordinator) == ["button_2_long_press"]


def test_enabled_but_unloaded_button_entity_blocks_presses(monkeypatch) -> None:
    registry = er.async_get(None)
    unique_id = smart_remoter_button_unique_id(DEVICE.device_id, 2)
    monkeypatch.setitem(
        registry.entities,
        "event.shop_fob_button_2",
        SimpleNamespace(platform=DOMAIN, unique_id=unique_id, disabled=False),
    )
    coordinator = make_coordinator(listening=False)
    coordinator.async_set_button_listening(
        smart_remoter_button_unique_id(DEVICE.device_id, 1), True
    )
    replay(coordinator, monkeypatch, "mqtt_0004.json")

    assert fired_types(coordinator) == []


def test_reenabled_button_does_not_block_the_other_buttons(monkeypatch) -> None:
    """Re-enabling an entity reloads the integration only after 30 seconds.

    Meanwhile that button's entity is enabled but not loaded. Presses of the
    remote's other, working buttons must still fire.
    """
    registry = er.async_get(None)
    unique_id = smart_remoter_button_unique_id(DEVICE.device_id, 2)
    monkeypatch.setitem(
        registry.entities,
        "event.shop_fob_button_2",
        SimpleNamespace(platform=DOMAIN, unique_id=unique_id, disabled=False),
    )
    coordinator = make_coordinator(listening=False)
    coordinator.async_set_button_listening(
        smart_remoter_button_unique_id(DEVICE.device_id, 1), True
    )
    replay(coordinator, monkeypatch, "mqtt_0003.json")  # button 1, long press
    replay(coordinator, monkeypatch, "mqtt_0004.json")  # button 2, long press

    assert fired_types(coordinator) == ["button_1_long_press"]


def test_press_resent_after_busy_traffic_fires_once(monkeypatch) -> None:
    """The shared replay cache holds only the newest reports of all devices.

    Regression: after more than its limit of other reports, it had forgotten
    the press, and a copy still inside the 30-minute delivery window fired it
    again.
    """
    coordinator = make_coordinator()
    sensor = Device("Leak-1", "Leak", "token", "LeakSensor", "LeakSensor", "YS7903-UC")
    coordinator._devices[sensor.device_id] = sensor
    payload = load("mqtt_0001.json")["mqtt_payload"]
    deliver(coordinator, monkeypatch, copy.deepcopy(payload), timedelta(seconds=0.1))
    # 1030 reports from another device over the next 17 minutes, each going
    # through the message handler like the press.
    for n in range(1, 1031):
        report = {
            "deviceId": sensor.device_id,
            "event": "LeakSensor.Report",
            "msgid": str(int(payload["msgid"]) + 1000 * n),
            "time": payload["time"] + 1000 * n,
            "data": {"state": "normal", "battery": 4},
        }
        deliver(coordinator, monkeypatch, report, timedelta(seconds=0.1))
    press_id = coordinator._mqtt_contact_identity(DeviceEvent.from_payload(payload))
    assert press_id not in coordinator._contact_events  # forgotten by the cache

    deliver(coordinator, monkeypatch, copy.deepcopy(payload), timedelta(minutes=18))
    assert fired_types(coordinator) == ["button_1_short_press"]

    # Also after a restart: the record of fired presses is saved.
    restarted = make_coordinator(coordinator._contact_store.data)
    deliver(restarted, monkeypatch, copy.deepcopy(payload), timedelta(minutes=19))
    assert fired_types(restarted) == []


def test_fired_press_record_lasts_as_long_as_the_delay_check(monkeypatch) -> None:
    coordinator = make_coordinator()
    first = load("mqtt_0001.json")["mqtt_payload"]
    deliver(coordinator, monkeypatch, first, timedelta(seconds=0.1))
    later = copy.deepcopy(first)
    later["msgid"] = str(int(first["msgid"]) + 31 * 60 * 1000)
    later["time"] = first["time"] + 31 * 60 * 1000
    deliver(coordinator, monkeypatch, later, timedelta(seconds=0.1))

    # By then a copy of the first press would fail the delay check anyway.
    assert list(coordinator._press_events) == [
        coordinator._mqtt_contact_identity(DeviceEvent.from_payload(later))
    ]


def test_fired_press_record_is_pruned_on_load(monkeypatch) -> None:
    payload = load("mqtt_0001.json")["mqtt_payload"]
    sent_at = hub_time(payload)
    stored = {
        "press_events": {
            "SmartRemoter-1|SmartRemoter.StatusChange|old": (
                sent_at - timedelta(minutes=31)
            ).isoformat(),
            "SmartRemoter-1|SmartRemoter.StatusChange|recent": sent_at.isoformat(),
        }
    }
    set_now(monkeypatch, sent_at)
    coordinator = make_coordinator(stored)

    assert list(coordinator._press_events) == [
        "SmartRemoter-1|SmartRemoter.StatusChange|recent"
    ]


def test_fired_press_record_drops_removed_remotes(monkeypatch) -> None:
    coordinator = make_coordinator()
    replay(coordinator, monkeypatch, "mqtt_0001.json")
    assert coordinator._press_events

    coordinator._prune_contact_state({"Leak-1"})

    assert coordinator._press_events == {}


def test_fired_press_record_is_bounded(monkeypatch) -> None:
    """Presses the hub stamped in the future are kept until that time + 30 min."""
    coordinator = make_coordinator()
    payload = load("mqtt_0001.json")["mqtt_payload"]
    for n in range(300):
        press = copy.deepcopy(payload)
        press["msgid"] = str(int(payload["msgid"]) + n)
        press["time"] = payload["time"] + 86_400_000 + 1000 * n  # a day ahead
        deliver(coordinator, monkeypatch, press, timedelta(days=-1))

    assert len(fired_types(coordinator)) == 300
    assert len(coordinator._press_events) <= 257
    newest = coordinator._mqtt_contact_identity(DeviceEvent.from_payload(press))
    assert newest in coordinator._press_events


@pytest.mark.parametrize("missing", [("time", "msgid"), ("time",), ("msgid",)])
def test_press_without_time_and_msgid_never_fires(monkeypatch, missing) -> None:
    """Freshness needs the hub's time and replay detection needs the msgid."""
    coordinator = make_coordinator()
    payload = load("mqtt_0001.json")["mqtt_payload"]
    set_now(monkeypatch, hub_time(payload) + timedelta(seconds=0.1))
    for key in missing:
        payload.pop(key)
    coordinator._on_device_event(DeviceEvent.from_payload(payload))
    coordinator._on_device_event(DeviceEvent.from_payload(payload))

    assert fired_types(coordinator) == []
    # The packet still updates the device's state.
    assert coordinator.get_state(DEVICE.device_id)["state"]["battery"] == 4


def test_crash_before_claim_is_saved_can_replay_a_recent_press(monkeypatch) -> None:
    """Home Assistant writes the replay claim about a second after a press.

    If it crashes before that write, a resend of the press after restart is not
    recognised. The README qualifies its once-only guarantee for this window;
    the 30-minute delivery check still stops any resend later than that.
    """
    first = make_coordinator()
    first._contact_store.async_delay_save = lambda *_args: None  # never written
    payload = load("mqtt_0001.json")["mqtt_payload"]
    deliver(first, monkeypatch, payload, timedelta(seconds=0.1))
    assert fired_types(first) == ["button_1_short_press"]

    for delay, expected in (
        (timedelta(seconds=30), ["button_1_short_press"]),
        (timedelta(minutes=31), []),
    ):
        restarted = make_coordinator(first._contact_store.data)
        deliver(restarted, monkeypatch, payload, delay)
        assert fired_types(restarted) == expected


@pytest.mark.parametrize(
    "press",
    [
        {"keyMask": 1, "type": ["Press"]},
        {"keyMask": 1, "type": {"name": "Press"}},
        {"keyMask": 1, "type": 1},
        {"keyMask": 1, "type": None},
        {"keyMask": [1], "type": "Press"},
        {"keyMask": -1, "type": "Press"},
        {"keyMask": 1.0, "type": "Press"},
        {"keyMask": 256, "type": "Press"},
        "Press",
        ["Press"],
        None,
    ],
)
def test_malformed_press_is_ignored(monkeypatch, press) -> None:
    coordinator = make_coordinator()
    payload = load("mqtt_0001.json")["mqtt_payload"]
    payload["data"]["event"] = press
    deliver(coordinator, monkeypatch, payload, timedelta(seconds=0.1))

    assert fired_types(coordinator) == []
    assert coordinator.get_state(DEVICE.device_id)["state"]["battery"] == 4


@pytest.mark.parametrize("data", [["Press"], "Press", 1, None])
def test_malformed_press_payload_is_ignored(monkeypatch, data) -> None:
    coordinator = make_coordinator()
    payload = load("mqtt_0001.json")["mqtt_payload"]
    payload["data"] = data
    deliver(coordinator, monkeypatch, payload, timedelta(seconds=0.1))

    assert fired_types(coordinator) == []


@pytest.mark.parametrize(
    ("press", "expected"),
    [
        ({"keyMask": 1, "type": "Press"}, ["button_1_short_press"]),
        ({"keyMask": 2, "type": "LongPress"}, ["button_2_long_press"]),
        ({"keyMask": 4, "type": "Press"}, ["button_3_short_press"]),
        ({"keyMask": 8, "type": "Press"}, ["button_4_short_press"]),
        (
            {"keyMask": 3, "type": "Press"},
            ["button_1_short_press", "button_2_short_press"],
        ),
        ({"keyMask": 0, "type": "Press"}, []),
        ({"keyMask": True, "type": "Press"}, []),
        ({"keyMask": "1", "type": "Press"}, []),
        ({"type": "Press"}, []),
        ({"keyMask": 1, "type": "DoublePress"}, []),
        ({"keyMask": 1}, []),
        ({"keyMask": 1, "type": ["Press"]}, []),
    ],
)
def test_key_mask_decoding(press, expected) -> None:
    assert smart_remoter_trigger_types({"event": press}, 4) == expected


def test_key_mask_decoding_ignores_missing_event() -> None:
    assert smart_remoter_trigger_types({"battery": 4}, 4) == []
    assert smart_remoter_trigger_types({"event": "Press"}, 4) == []


@pytest.mark.parametrize(
    ("key_mask", "expected"),
    [
        (1, ["button_1_short_press"]),
        (3, ["button_1_short_press", "button_2_short_press"]),
        # A two-button remote has no button 3, so the whole report is dropped.
        (4, []),
        (5, []),
        (1 << 7, []),
    ],
)
def test_key_mask_decoding_respects_button_count(key_mask, expected) -> None:
    press = {"event": {"keyMask": key_mask, "type": "Press"}}
    assert smart_remoter_trigger_types(press, 2) == expected


def press_with_mask(key_mask: int, bit: int = 0) -> dict:
    """A captured short press with its keyMask (and msgid) replaced."""
    payload = load("mqtt_0001.json")["mqtt_payload"]
    payload["msgid"] = f"{payload['msgid']}{bit}"
    payload["data"]["event"]["keyMask"] = key_mask
    return payload


@pytest.mark.parametrize(
    ("model", "key_mask", "expected"),
    [
        # Button 3 exists on the FlexFob but not on the Mini FlexFob.
        ("YS3604-UC", 4, ["button_3_short_press"]),
        ("YS3614-UC", 4, []),
        # Buttons 1 and 3 together: the Mini FlexFob's report is rejected
        # whole, rather than firing button 1 alone.
        ("YS3604-UC", 5, ["button_1_short_press", "button_3_short_press"]),
        ("YS3614-UC", 5, []),
        ("YS3614-UC", 3, ["button_1_short_press", "button_2_short_press"]),
        # No SmartRemoter has a fifth button.
        ("YS3604-UC", 16, []),
    ],
)
def test_mask_is_checked_against_the_model(monkeypatch, model, key_mask, expected) -> None:
    coordinator = make_coordinator()
    coordinator._devices[DEVICE.device_id] = dataclasses.replace(DEVICE, model=model)
    deliver(coordinator, monkeypatch, press_with_mask(key_mask), timedelta(seconds=0.1))

    assert fired_types(coordinator) == expected
    # A rejected press is still a valid report for battery and firmware.
    assert coordinator.get_state(DEVICE.device_id)["state"]["battery"] == 4


def test_unsupported_model_ignores_presses_and_warns_once(monkeypatch, caplog) -> None:
    remote = dataclasses.replace(DEVICE, model=UNSUPPORTED_MODEL)
    coordinator = make_coordinator()
    coordinator._devices[remote.device_id] = remote

    assert event_platform.build_event_entities(coordinator, remote) == []
    with caplog.at_level(logging.WARNING):
        for bit in range(2):
            press = press_with_mask(1 << bit, bit)
            deliver(coordinator, monkeypatch, press, timedelta(seconds=bit + 0.1))

    assert fired_types(coordinator) == []
    assert coordinator.get_state(remote.device_id)["state"]["battery"] == 4
    warnings = [r for r in caplog.records if UNSUPPORTED_MODEL in r.getMessage()]
    assert len(warnings) == 1


def trigger_hass(*devices: Device) -> SimpleNamespace:
    coordinator = SimpleNamespace(devices={d.device_id: d for d in devices})
    return SimpleNamespace(data={DOMAIN: {"entry": coordinator}})


def get_triggers(hass, device_id: str = HA_DEVICE_ID) -> list[dict]:
    return asyncio.run(device_trigger.async_get_triggers(hass, device_id))


def test_mini_flexfob_offers_two_buttons() -> None:
    triggers = get_triggers(trigger_hass(DEVICE))

    assert triggers == [
        {"device_id": HA_DEVICE_ID, "domain": DOMAIN, "platform": "device", "type": t}
        for t in (
            "button_1_short_press",
            "button_1_long_press",
            "button_2_short_press",
            "button_2_long_press",
        )
    ]


def test_flexfob_offers_four_buttons() -> None:
    remote = dataclasses.replace(DEVICE, model="YS3604-UC")

    types = [t["type"] for t in get_triggers(trigger_hass(remote))]

    assert types == device_trigger.TRIGGER_TYPES
    assert len(types) == 8


@pytest.mark.parametrize("model", [UNSUPPORTED_MODEL, None])
def test_unsupported_remote_model_offers_no_triggers(model) -> None:
    remote = dataclasses.replace(DEVICE, model=model)

    assert get_triggers(trigger_hass(remote)) == []


def test_other_devices_offer_no_triggers() -> None:
    sensor = Device(DEVICE.device_id, "Leak", "token", "LeakSensor", "LeakSensor", "YS7903-UC")

    assert get_triggers(trigger_hass(sensor)) == []
    assert get_triggers(trigger_hass(DEVICE), "not-a-device") == []
    assert get_triggers(SimpleNamespace(data={})) == []


def test_first_press_after_outage_reaches_both_paths(monkeypatch) -> None:
    """The entity is available again before the press reaches either path.

    HA's Event received trigger ignores a change straight from unavailable, so
    the press must come after the entity has recovered.
    """
    coordinator = make_coordinator()
    button_1, _ = button_entities(coordinator)
    log: list[tuple] = []
    button_1.async_write_ha_state = lambda: log.append(
        ("entity", button_1.available, button_1.last_event_type)
    )
    coordinator.async_add_listener(button_1._handle_coordinator_update)

    event_trigger.attached.clear()
    config = {
        "platform": "device",
        "domain": DOMAIN,
        "device_id": HA_DEVICE_ID,
        "type": "button_1_short_press",
    }
    asyncio.run(device_trigger.async_attach_trigger(SimpleNamespace(), config, object(), {}))
    trigger_data = event_trigger.attached[0]["config"]["event_data"]

    def bus_fire(event_type, data) -> None:
        if event_type != EVENT_BUTTON:
            return
        if all(data.get(key) == value for key, value in trigger_data.items()):
            log.append(("trigger", data["type"]))
        button_1._handle_press(SimpleNamespace(data=data))

    coordinator.hass.bus.async_fire = bus_fire
    coordinator.last_update_success = False  # the hub was unreachable
    replay(coordinator, monkeypatch, "mqtt_0001.json")

    assert log == [
        ("entity", True, None),  # available again, no press yet
        ("trigger", "button_1_short_press"),
        ("entity", True, "short_press"),
    ]


@pytest.mark.parametrize("model", ["YS3614-UC", "YS3604-UC", UNSUPPORTED_MODEL, None])
def test_dispatch_triggers_and_entities_agree_on_buttons(monkeypatch, model) -> None:
    """Every path uses the model's button count, including for a bit beyond it."""
    device = dataclasses.replace(DEVICE, model=model)
    coordinator = make_coordinator()
    coordinator._devices[device.device_id] = device

    entity_buttons = {
        entity._button for entity in event_platform.build_event_entities(coordinator, device)
    }
    trigger_buttons = {
        int(trigger["type"].split("_")[1])
        for trigger in get_triggers(trigger_hass(device))
    }
    payload = load("mqtt_0001.json")["mqtt_payload"]
    for bit in range(8):
        press = copy.deepcopy(payload)
        press["msgid"] = f"{payload['msgid']}{bit}"
        press["data"]["event"]["keyMask"] = 1 << bit
        deliver(coordinator, monkeypatch, press, timedelta(seconds=0.1))
    fired_buttons = {int(kind.split("_")[1]) for kind in fired_types(coordinator)}

    assert fired_buttons == trigger_buttons == entity_buttons
    assert entity_buttons == set(range(1, len(entity_buttons) + 1))


def test_attach_trigger_listens_for_matching_button_event() -> None:
    event_trigger.attached.clear()
    config = {
        "platform": "device",
        "domain": DOMAIN,
        "device_id": HA_DEVICE_ID,
        "type": "button_2_long_press",
    }
    action = object()

    asyncio.run(device_trigger.async_attach_trigger(SimpleNamespace(), config, action, {}))

    assert event_trigger.attached == [
        {
            "config": {
                "platform": "event",
                "event_type": EVENT_BUTTON,
                "event_data": {"device_id": HA_DEVICE_ID, "type": "button_2_long_press"},
            },
            "action": action,
            "platform_type": "device",
        }
    ]


def test_fired_types_are_offered_triggers_with_labels(monkeypatch) -> None:
    coordinator = make_coordinator()
    for name in PRESS_CAPTURES:
        replay(coordinator, monkeypatch, name)
    offered = {t["type"] for t in get_triggers(trigger_hass(DEVICE))}
    assert set(fired_types(coordinator)) == offered

    integration = REPO / "custom_components/yolocal"
    for name in ("strings.json", "translations/en.json"):
        labels = json.loads((integration / name).read_text())["device_automation"][
            "trigger_type"
        ]
        assert sorted(labels) == sorted(device_trigger.TRIGGER_TYPES)


def button_entities(coordinator, device: Device = DEVICE) -> list:
    entities = event_platform.build_event_entities(coordinator, device)
    for entity in entities:
        entity.async_write_ha_state = Mock()
    return entities


def deliver_fired_events(coordinator, entities) -> None:
    """Hand each fired bus event to every listening button entity."""
    for event_type, data in fired(coordinator):
        if event_type == EVENT_BUTTON:
            for entity in entities:
                entity._handle_press(SimpleNamespace(data=data))


def test_mini_flexfob_gets_two_button_event_entities() -> None:
    entities = button_entities(make_coordinator())

    assert [(e.unique_id, e._attr_name) for e in entities] == [
        (f"{DEVICE.device_id}_button_1", "Button 1"),
        (f"{DEVICE.device_id}_button_2", "Button 2"),
    ]
    assert all(e._attr_event_types == ["short_press", "long_press"] for e in entities)
    assert all(e._attr_device_class == "button" for e in entities)


def test_event_entities_follow_model_and_type() -> None:
    coordinator = make_coordinator()
    unknown = Device(DEVICE.device_id, "Fob", "token", "SmartRemoter", "SmartRemoter", None)
    sensor = Device("Leak-1", "Leak", "token", "LeakSensor", "LeakSensor", "YS7903-UC")

    assert event_platform.build_event_entities(coordinator, unknown) == []
    assert event_platform.build_event_entities(coordinator, sensor) == []


def test_captured_presses_reach_the_matching_button_entity(monkeypatch) -> None:
    coordinator = make_coordinator()
    button_1, button_2 = button_entities(coordinator)

    replay(coordinator, monkeypatch, "mqtt_0004.json")
    deliver_fired_events(coordinator, [button_1, button_2])

    assert button_1.last_event_type is None
    button_1.async_write_ha_state.assert_not_called()
    assert button_2.last_event_type == "long_press"
    button_2.async_write_ha_state.assert_called_once()


def test_every_captured_press_reaches_an_entity_once(monkeypatch) -> None:
    coordinator = make_coordinator()
    entities = button_entities(coordinator)
    for name in PRESS_CAPTURES:
        replay(coordinator, monkeypatch, name)
    deliver_fired_events(coordinator, entities)

    assert [e.async_write_ha_state.call_count for e in entities] == [2, 2]
    assert [e.last_event_type for e in entities] == ["long_press", "long_press"]


FLEXFOB = Device(
    "SmartRemoter-2", "FlexFob", "token", "SmartRemoter", "SmartRemoter", "YS3604-UC"
)
FLEXFOB_CAPTURES = REPO / "captures/devices/SmartRemoter-2"
FLEXFOB_PRESSES = {
    "mqtt_0001.json": "button_1_short_press",
    "mqtt_0002.json": "button_2_short_press",
    "mqtt_0003.json": "button_3_short_press",
    "mqtt_0004.json": "button_4_short_press",
    "mqtt_0005.json": "button_1_long_press",
    "mqtt_0006.json": "button_2_long_press",
    "mqtt_0007.json": "button_3_long_press",
    "mqtt_0008.json": "button_4_long_press",
}


def test_flexfob_captures_fire_all_four_buttons(monkeypatch, registered_fob) -> None:
    """YS3604-UC captures: buttons 3 and 4 report keyMask 4 and 8."""
    identifiers = frozenset({(DOMAIN, FLEXFOB.device_id)})
    monkeypatch.setitem(
        registered_fob.devices,
        identifiers,
        SimpleNamespace(id="ha-device-flexfob", identifiers=set(identifiers)),
    )
    coordinator = make_coordinator()
    coordinator._devices[FLEXFOB.device_id] = FLEXFOB
    entities = button_entities(coordinator, FLEXFOB)

    for name in FLEXFOB_PRESSES:
        capture = json.loads((FLEXFOB_CAPTURES / name).read_text())
        set_now(monkeypatch, datetime.fromisoformat(capture["captured_at"]))
        coordinator._on_device_event(DeviceEvent.from_payload(capture["mqtt_payload"]))
    deliver_fired_events(coordinator, entities)

    assert fired_types(coordinator) == list(FLEXFOB_PRESSES.values())
    assert [e.async_write_ha_state.call_count for e in entities] == [2, 2, 2, 2]
    assert [e.last_event_type for e in entities] == ["long_press"] * 4


@pytest.mark.parametrize(
    "data",
    [
        {"yolink_device_id": "other-fob", "type": "button_1_short_press"},
        {"yolink_device_id": DEVICE.device_id, "type": "button_2_short_press"},
        {"yolink_device_id": DEVICE.device_id, "type": "button_1_double_press"},
        {"yolink_device_id": DEVICE.device_id},
        {"type": "button_1_short_press"},
    ],
)
def test_button_entity_ignores_other_presses(data) -> None:
    button_1, _ = button_entities(make_coordinator())

    button_1._handle_press(SimpleNamespace(data=data))

    assert button_1.last_event_type is None
    button_1.async_write_ha_state.assert_not_called()


def test_button_entity_ignores_the_contact_timeout(monkeypatch) -> None:
    coordinator = make_coordinator()
    button_1, _ = button_entities(coordinator)
    coordinator._states[DEVICE.device_id] = {
        "online": True,
        "reportAt": "2026-11-22T22:51:44.581Z",
        "state": {"battery": 4},
    }
    monkeypatch.setattr(
        "custom_components.yolocal.entity.dt_util.utcnow",
        lambda: datetime(2026, 11, 24, tzinfo=UTC),
    )

    # Silent for over a day: other entities of the fob go unavailable.
    assert YoLocalEntity.available.fget(button_1) is False
    assert button_1.available is True

    coordinator.last_update_success = False
    assert button_1.available is False

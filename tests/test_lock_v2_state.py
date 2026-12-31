"""LockV2 state, events, Activity and settings."""
from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from homeassistant.exceptions import (
    HomeAssistantError,
    ServiceValidationError,
)
from lock_v2_helpers import (
    LOCK_V2_GET_STATE,
    lock_v2_capture,
    make_lock_v2,
)
from yolink_test_helpers import make_coordinator, make_device, make_device_id

import custom_components.yolocal.coordinator as coordinator_module
from custom_components.yolocal.api.client import ApiError, MqttConnection
from custom_components.yolocal.api.mqtt import (
    DeviceEvent,
)
from custom_components.yolocal.entity import (
    YoLocalAttributeEntity,
    device_attributes,
    refresh_when_missing,
)
from custom_components.yolocal.event import (
    YoLocalLockDoorbellEvent,
    build_event_entities,
    event_changed_by,
    initial_changed_by,
    parse_lock_event,
)
from custom_components.yolocal.lock import YoLocalLock


def test_lock_v2_doorbell_replays_capture_only_on_supported_model(monkeypatch) -> None:
    coordinator = make_coordinator()
    payload = lock_v2_capture("LockV2-1", "at_lock/listen_0008.json")
    now = datetime.fromtimestamp(payload["time"] / 1000, UTC)
    monkeypatch.setattr(coordinator_module.dt_util, "utcnow", lambda: now)
    device = make_device(device_id=payload["deviceId"], device_type="LockV2", model="YS7616-UC")
    coordinator._devices[device.device_id] = device
    doorbell = next(
        entity for entity in build_event_entities(coordinator, device)
        if isinstance(entity, YoLocalLockDoorbellEvent)
    )
    rings: list[tuple[str, dict | None]] = []
    doorbell._trigger_event = lambda event_type, attrs: rings.append((event_type, attrs))
    doorbell.async_write_ha_state = lambda: None
    coordinator.register_device_event_listener(device.device_id, doorbell._handle_device_event)

    event = DeviceEvent.from_payload(payload)
    coordinator._on_device_event(event)
    coordinator._on_device_event(event)
    assert rings == [("ring", None)]

    other_model_entities = build_event_entities(coordinator, make_lock_v2())
    assert len(other_model_entities) == 1
    assert not isinstance(other_model_entities[0], YoLocalLockDoorbellEvent)


def test_lock_v2_get_state_keeps_nested_lock_and_attributes() -> None:
    """LockV2 getState goes through the MQTT path so settings land under `state`."""
    coordinator = make_coordinator()
    device = make_lock_v2()
    coordinator._devices[device.device_id] = device

    state = coordinator._normalize_http_state(LOCK_V2_GET_STATE, device)
    coordinator._states[device.device_id] = state

    assert state["state"]["lock"] == "locked"
    assert state["state"]["door"] == "closed"
    assert state["state"]["battery"] == 4
    assert device_attributes(coordinator, device) == {
        "autoLock": 30,
        "soundLevel": 2,
        "rlSet": "left",
    }



def test_lock_user_management_reply_never_reaches_state_cache() -> None:
    """Credential replies may carry secrets and must not be merged or dispatched."""
    coordinator = make_coordinator()
    device = make_lock_v2("lockv2-users")
    coordinator._devices[device.device_id] = device
    coordinator._states[device.device_id] = {"state": {"lock": "locked"}}
    received: list[str] = []
    coordinator.register_device_event_listener(
        device.device_id, lambda name, _data: received.append(name)
    )
    event = DeviceEvent(
        device_id=device.device_id,
        event="LockV2.userManagement",
        data={"credentials": [{"cipher": {"secret": "MTIzNA=="}}]},
        raw={"deviceId": device.device_id, "event": "LockV2.userManagement"},
    )

    coordinator._on_device_event(event)

    assert coordinator._states[device.device_id] == {"state": {"lock": "locked"}}
    assert received == []



def test_lock_v2_report_is_dispatched_to_device_listeners() -> None:
    """Entities that follow raw events see each report after the state update."""
    coordinator = make_coordinator()
    device = make_lock_v2("lockv2-report")
    coordinator._devices[device.device_id] = device
    seen: list[tuple[str, object]] = []

    def listener(name: str, data: dict[str, object]) -> None:
        seen.append((name, coordinator._states[device.device_id]["state"]["lock"]))

    unsubscribe = coordinator.register_device_event_listener(device.device_id, listener)
    event = DeviceEvent(
        device_id=device.device_id,
        event="LockV2.Report",
        data={"state": {"lock": "unlocked"}, "source": "keypad"},
        raw={"deviceId": device.device_id, "event": "LockV2.Report", "msgid": "1"},
    )

    coordinator._on_device_event(event)
    unsubscribe()
    coordinator._on_device_event(
        DeviceEvent(
            device_id=device.device_id,
            event="LockV2.Report",
            data={"state": {"lock": "locked"}},
            raw={"deviceId": device.device_id, "event": "LockV2.Report", "msgid": "2"},
        )
    )

    assert seen == [("LockV2.Report", "unlocked")]



def test_parse_lock_event_reads_alerts_only_from_alert_events() -> None:
    """A report echoing the last alert must not look like a new one."""
    alert, lock_state, attributes = parse_lock_event(
        "LockV2.Alert",
        {"alert": {"type": "UnLock", "source": "fingerprint"}, "user": 3},
    )
    assert (alert, lock_state, attributes) == (
        "UnLock",
        None,
        {"source": "fingerprint", "user": 3},
    )

    alert, lock_state, _ = parse_lock_event(
        "LockV2.Report", {"alert": {"type": "UnLock"}, "state": {"lock": "unlocked"}}
    )
    assert (alert, lock_state) == (None, "unlocked")

    _, lock_state, _ = parse_lock_event("Lock.Report", {"state": "jammed"})
    assert lock_state is None



def test_parse_lock_event_reads_user_slot_from_captured_alerts() -> None:
    """Real alerts carry the slot in alert.userId, and slot 0 is kept."""
    keypad = lock_v2_capture("LockV2-1", "mqtt_0064.json")
    assert parse_lock_event(keypad["event"], keypad["data"]) == (
        "Unlock",
        "unlocked",
        {"source": "Password", "user": 3, "credential": 11},
    )

    local = lock_v2_capture("LockV2-2", "mqtt_0075.json")
    assert parse_lock_event(local["event"], local["data"]) == (
        "Unlock",
        "unlocked",
        {"source": "LocalPassword", "user": 0, "credential": 0},
    )

    echo = lock_v2_capture("LockV2-2", "mqtt_0003.json")
    assert parse_lock_event(echo["event"], echo["data"]) == (None, "unlocked", {})



def test_lock_v2_changed_by_ignores_echoed_alert_in_captures() -> None:
    """An app unlock followed by getState must not report an old failed fingerprint."""
    events = [
        lock_v2_capture("LockV2-2", filename)
        for filename in ("mqtt_0002.json", "mqtt_0003.json", "mqtt_0075.json", "mqtt_0003.json")
    ]
    seen = [event_changed_by(event["event"], event["data"]) for event in events]

    # setState echo and the getState repeating an earlier failed fingerprint
    # name nobody; the real local keypad unlock keeps its slot 0.
    assert seen == [None, None, "LocalPassword (0)", None]



def test_initial_changed_by_skips_echoed_failures() -> None:
    """Startup attribution comes only from a successful lock or unlock."""
    failed = lock_v2_capture("LockV2-2", "mqtt_0003.json")["data"]
    assert initial_changed_by(failed) is None
    assert (
        initial_changed_by(
            {"alert": {"type": "Unlock", "source": "Mechanism", "userId": 0}}
        )
        == "Mechanism (0)"
    )
    assert initial_changed_by({"alert": {"type": "Lock", "source": "Manual"}}) == "Manual"



def test_lock_setting_entities_appear_once_attributes_arrive() -> None:
    """A lock asleep at startup still gets its setting entities later."""
    coordinator = make_coordinator()
    device = make_lock_v2("lockv2-late")
    outlet = make_device(device_id=make_device_id("outlet"), device_type="Outlet")
    coordinator._devices[device.device_id] = device

    def build(coord, dev):
        attributes = device_attributes(coord, dev)
        return [
            YoLocalAttributeEntity(coord, dev, key, key.lower(), key)
            for key in ("autoLock", "soundLevel")
            if key in attributes
        ]

    refresh_needed = refresh_when_missing(build, frozenset({"LockV2"}))
    existing = build(coordinator, device)
    assert existing == []
    assert refresh_needed(coordinator, device, existing) is False

    coordinator._states[device.device_id] = coordinator._normalize_http_state(
        LOCK_V2_GET_STATE, device
    )
    assert refresh_needed(coordinator, device, existing) is True
    assert refresh_needed(coordinator, device, build(coordinator, device)) is False
    assert refresh_needed(coordinator, outlet, []) is False



def test_lock_attribute_entities_use_snake_case_unique_ids() -> None:
    """Setting entity ids follow the integration's snake_case convention."""
    coordinator = make_coordinator()
    device = make_lock_v2("lockv2-ids")
    coordinator._devices[device.device_id] = device
    coordinator._states[device.device_id] = coordinator._normalize_http_state(
        LOCK_V2_GET_STATE, device
    )

    entity = YoLocalAttributeEntity(
        coordinator, device, "autoLock", "auto_lock", "Auto-lock delay"
    )

    assert entity.unique_id == f"{device.device_id}_auto_lock"
    assert entity.attribute_value == 30



def test_lock_entity_publishes_state_and_operator_together() -> None:
    """Each state Home Assistant receives carries the operator for that state."""
    manual_lock = lock_v2_capture("LockV2-2", "mqtt_0071.json")
    app_unlock = lock_v2_capture("LockV2-2", "mqtt_0002.json")
    app_lock = lock_v2_capture("LockV2-2", "mqtt_0001.json")
    keypad_unlock = lock_v2_capture("LockV2-2", "mqtt_0075.json")
    echo = lock_v2_capture("LockV2-2", "mqtt_0003.json")
    failed = {
        "alert": {"type": "UnLockFailed", "source": "Fingerprint"},
        "state": {"lock": "unlocked"},
    }

    coordinator = make_coordinator()
    device = make_device(
        device_id=manual_lock["deviceId"], device_type="LockV2", model="YS7618-UC"
    )
    coordinator._devices[device.device_id] = device
    coordinator._states[device.device_id] = {"online": True, "state": {"lock": "unlocked"}}
    lock = YoLocalLock(coordinator, device)
    published: list[tuple[bool | None, str | None]] = []
    lock.async_write_ha_state = lambda: published.append((lock.is_locked, lock.changed_by))
    coordinator.async_add_listener(lock._handle_coordinator_update)

    def mqtt(payload: dict, msgid: str) -> tuple[bool | None, str | None]:
        coordinator._on_device_event(
            DeviceEvent(
                device_id=device.device_id,
                event=payload["event"],
                data=payload["data"],
                # Without the capture's own envelope time, which would make
                # the replay look delayed.
                raw={"deviceId": device.device_id, "event": payload["event"], "msgid": msgid},
            )
        )
        return published[-1]

    def http(lock_state: str) -> tuple[bool | None, str | None]:
        # A poll or command readback: new state, nobody named.
        coordinator._update_device_state(
            device.device_id, {**coordinator._states[device.device_id], "state": {"lock": lock_state}}
        )
        return published[-1]

    assert mqtt(manual_lock, "1") == (True, "Manual")
    # The app unlock only echoes setState. The first state Home Assistant
    # receives for it must not still say "Manual".
    count = len(published)
    assert mqtt(app_unlock, "2") == (False, None)
    assert len(published) == count + 1
    assert mqtt(keypad_unlock, "3") == (False, "LocalPassword (0)")
    # A live failed attempt carries the current state but operated nothing.
    assert mqtt({"event": "LockV2.Alert", "data": failed}, "4") == (False, "LocalPassword (0)")
    # A report repeating the state keeps the operator.
    assert mqtt(echo, "5") == (False, "LocalPassword (0)")
    # An HTTP-only change clears it; an HTTP read of the same state keeps it.
    assert mqtt(manual_lock, "6") == (True, "Manual")
    assert http("locked") == (True, "Manual")
    assert http("unlocked") == (False, None)
    assert mqtt(app_lock, "7") == (True, None)



def test_lock_settings_refuse_fractional_values() -> None:
    """2.5 seconds of auto-lock must not be sent as 2."""
    from custom_components.yolocal.number import (
        YoLocalLockAutoLockNumber,
        YoLocalLockSoundLevelNumber,
    )

    coordinator = make_coordinator()
    device = make_lock_v2("lockv2-settings")
    coordinator._devices[device.device_id] = device
    for cls, good in ((YoLocalLockAutoLockNumber, 30.0), (YoLocalLockSoundLevelNumber, 2.0)):
        entity = cls(coordinator, device)
        sent: list[int] = []

        async def record(value, sent=sent):
            sent.append(value)

        entity.async_set_attribute = record
        with pytest.raises(ServiceValidationError):
            asyncio.run(entity.async_set_native_value(2.5))
        asyncio.run(entity.async_set_native_value(good))
        assert sent == [int(good)]



def settings_harness(monkeypatch, readbacks):
    """A LockV2 whose getState answers come from `readbacks` (dicts or error codes)."""
    monkeypatch.setattr(coordinator_module, "SETTINGS_READBACK_DELAY", 0)
    coordinator = make_coordinator()
    device = make_lock_v2("settings")
    coordinator._devices[device.device_id] = device
    coordinator._states[device.device_id] = coordinator._normalize_http_state(
        {**LOCK_V2_GET_STATE, "attributes": {"autoLock": 10, "soundLevel": 2, "rlSet": "left"}}, device
    )
    answers = list(readbacks)
    calls = []

    async def call_method(_device, method, params=None):
        calls.append((method, params))
        return {}

    async def get_state(_device):
        calls.append(("getState", None))
        answer = answers.pop(0)
        if isinstance(answer, str):
            raise ApiError(code=answer, desc="Device is busy, try again later.", method="LockV2.getState")
        return answer

    coordinator._client = SimpleNamespace(call_method=call_method, get_state=get_state)
    return coordinator, device, calls



def reported(auto_lock):
    return {**LOCK_V2_GET_STATE, "attributes": {"autoLock": auto_lock, "soundLevel": 2, "rlSet": "left"}}



def test_setting_shown_only_after_the_lock_confirms_it(monkeypatch) -> None:
    """Busy (020104) readbacks are retried; the value appears once the lock reports it."""
    coordinator, device, calls = settings_harness(monkeypatch, ["020104", "020104", reported(30)])
    asyncio.run(coordinator.async_set_attributes(device.device_id, {"autoLock": 30}))
    assert device_attributes(coordinator, device)["autoLock"] == 30
    assert [method for method, _ in calls] == ["setAttributes", "getState", "getState", "getState"]



@pytest.mark.parametrize(
    "readbacks",
    [
        ["020104"] * 10,  # busy until the bound
        [reported(10)] * 10,  # the lock keeps reporting the old value
        ["000201", reported(10), "020104", reported(10), reported(10)],
    ],
)
def test_unconfirmed_setting_is_reported_not_shown(monkeypatch, readbacks) -> None:
    coordinator, device, calls = settings_harness(monkeypatch, readbacks)
    with pytest.raises(HomeAssistantError, match="didn't confirm"):
        asyncio.run(coordinator.async_set_attributes(device.device_id, {"autoLock": 30}))
    assert device_attributes(coordinator, device)["autoLock"] == 10
    assert sum(1 for method, _ in calls if method == "getState") == coordinator_module.SETTINGS_READBACK_ATTEMPTS



def test_setting_readback_error_is_raised(monkeypatch) -> None:
    coordinator, device, _calls = settings_harness(monkeypatch, ["010203"])
    with pytest.raises(ApiError):
        asyncio.run(coordinator.async_set_attributes(device.device_id, {"autoLock": 30}))
    assert device_attributes(coordinator, device)["autoLock"] == 10



def test_activity_keeps_a_genuine_unlock_after_an_http_poll() -> None:
    """Unlocked -> missed MQTT lock -> HTTP poll says locked -> real unlock alert fires."""
    from custom_components.yolocal.event import YoLocalLockActivityEvent

    app_unlock = lock_v2_capture("LockV2-2", "mqtt_0002.json")
    keypad_unlock = lock_v2_capture("LockV2-2", "mqtt_0075.json")
    echo = lock_v2_capture("LockV2-2", "mqtt_0003.json")

    coordinator = make_coordinator()
    device = make_device(device_id=app_unlock["deviceId"], device_type="LockV2", model="YS7618-UC")
    coordinator._devices[device.device_id] = device
    coordinator._states[device.device_id] = {"online": True, "state": {"lock": "locked"}}
    activity = YoLocalLockActivityEvent(coordinator, device)
    fired: list[tuple[str, str | None]] = []
    activity._fire = lambda event_type, attributes=None: fired.append(
        (event_type, (attributes or {}).get("source"))
    )
    activity.async_write_ha_state = lambda: None
    coordinator.async_add_listener(activity._handle_coordinator_update)
    coordinator.register_device_event_listener(device.device_id, activity._handle_device_event)

    def mqtt(payload, msgid):
        coordinator._on_device_event(
            DeviceEvent(
                device_id=device.device_id, event=payload["event"], data=payload["data"],
                raw={"deviceId": device.device_id, "event": payload["event"], "msgid": msgid},
            )
        )

    mqtt(app_unlock, "1")
    assert fired == [("unlocked", None)]
    # The MQTT lock event is missed; a poll finds the lock locked.
    coordinator._update_device_state(device.device_id, {"online": True, "state": {"lock": "locked"}})
    assert fired == [("unlocked", None)]
    mqtt(keypad_unlock, "2")
    assert fired == [("unlocked", None), ("unlocked", "LocalPassword")]
    # Its getState echo is still suppressed.
    mqtt(echo, "3")
    assert fired == [("unlocked", None), ("unlocked", "LocalPassword")]



def test_failed_setting_confirmation_does_not_republish_an_old_snapshot(monkeypatch) -> None:
    """Early read locked; then an MQTT update says unlocked; the rest is busy."""
    holder = {}

    def mqtt_unlock():
        coordinator = holder["coordinator"]
        coordinator._update_device_state(
            holder["device"].device_id,
            {**coordinator.get_state(holder["device"].device_id), "state": {
                **coordinator.get_state(holder["device"].device_id)["state"], "lock": "unlocked"}},
        )
        return "020104"

    class Busy:
        """getState answer that runs the MQTT update, then answers busy."""

    readbacks = [reported(10), Busy(), *["020104"] * 10]
    coordinator, device, _calls = settings_harness(monkeypatch, [])
    holder.update(coordinator=coordinator, device=device)
    answers = list(readbacks)

    async def get_state(_device):
        answer = answers.pop(0)
        if isinstance(answer, Busy):
            answer = mqtt_unlock()
        if isinstance(answer, str):
            raise ApiError(code=answer, desc="busy", method="LockV2.getState")
        return answer

    coordinator._client.get_state = get_state
    with pytest.raises(HomeAssistantError, match="didn't confirm"):
        asyncio.run(coordinator.async_set_attributes(device.device_id, {"autoLock": 30}))
    assert coordinator.get_state(device.device_id)["state"]["lock"] == "unlocked"
    assert device_attributes(coordinator, device)["autoLock"] == 10



def test_reply_without_settings_does_not_confirm_a_cached_value(monkeypatch) -> None:
    no_attributes = {key: value for key, value in LOCK_V2_GET_STATE.items() if key != "attributes"}
    coordinator, device, _calls = settings_harness(monkeypatch, [no_attributes] * 10)
    # The cache already holds the requested value.
    coordinator._states[device.device_id]["state"]["attributes"]["autoLock"] = 30
    with pytest.raises(HomeAssistantError, match="didn't confirm"):
        asyncio.run(coordinator.async_set_attributes(device.device_id, {"autoLock": 30}))



def activity_harness():
    from custom_components.yolocal.event import YoLocalLockActivityEvent

    coordinator = make_coordinator()
    device = make_device(device_id="LockV2-2", device_type="LockV2", model="YS7618-UC")
    coordinator._devices[device.device_id] = device
    coordinator._states[device.device_id] = {"online": True, "state": {"lock": "locked"}}
    activity = YoLocalLockActivityEvent(coordinator, device)
    fired: list[tuple[str, str | None]] = []
    activity._fire = lambda event_type, attributes=None: fired.append(
        (event_type, (attributes or {}).get("source"))
    )
    activity.async_write_ha_state = lambda: None
    coordinator.async_add_listener(activity._handle_coordinator_update)
    coordinator.register_device_event_listener(device.device_id, activity._handle_device_event)
    counter = iter(range(1000))

    def mqtt(filename=None, payload=None):
        payload = payload or lock_v2_capture("LockV2-2", filename)
        coordinator._on_device_event(
            DeviceEvent(
                device_id=device.device_id, event=payload["event"], data=payload["data"],
                raw={"deviceId": device.device_id, "event": payload["event"], "msgid": f"m{next(counter)}"},
            )
        )

    def poll(lock_state):
        coordinator._update_device_state(device.device_id, {"online": True, "state": {"lock": lock_state}})

    return fired, mqtt, poll



def test_activity_alert_fires_when_the_poll_saw_the_change_first() -> None:
    fired, mqtt, poll = activity_harness()
    poll("unlocked")
    assert fired == []
    mqtt("mqtt_0075.json")  # genuine keypad unlock
    assert fired == [("unlocked", "LocalPassword")]
    mqtt("mqtt_0003.json")  # getState echo
    mqtt("mqtt_0002.json")  # setState echo
    poll("unlocked")
    assert fired == [("unlocked", "LocalPassword")]



def test_activity_poll_first_then_setstate_fires_once() -> None:
    fired, mqtt, poll = activity_harness()
    poll("unlocked")
    mqtt("mqtt_0002.json")
    mqtt("mqtt_0075.json")
    assert fired == [("unlocked", None)]



def test_activity_getstate_echo_after_poll_does_not_fire() -> None:
    fired, mqtt, poll = activity_harness()
    poll("unlocked")
    mqtt("mqtt_0003.json")
    assert fired == []



def test_activity_mqtt_read_reply_before_the_keypad_alert() -> None:
    """A getState reply reporting the change first must not fire or eat the alert."""
    fired, mqtt, _poll = activity_harness()
    mqtt("mqtt_0003.json")  # MQTT getState reply: unlocked, no operator
    assert fired == []
    mqtt("mqtt_0075.json")  # the genuine keypad unlock alert
    assert fired == [("unlocked", "LocalPassword")]
    mqtt("mqtt_0003.json")  # another read reply
    mqtt("mqtt_0002.json")  # and a setState echo of the same state
    assert fired == [("unlocked", "LocalPassword")]



def test_activity_mqtt_read_reply_then_setstate_fires_once() -> None:
    fired, mqtt, _poll = activity_harness()
    mqtt("mqtt_0003.json")
    mqtt("mqtt_0002.json")
    mqtt("mqtt_0075.json")
    assert fired == [("unlocked", None)]



def test_confirming_readback_does_not_overwrite_newer_lock_state(monkeypatch) -> None:
    """The reply confirms autoLock=30 but says locked; an MQTT unlock arrived meanwhile."""
    coordinator, device, _calls = settings_harness(monkeypatch, [])

    async def get_state(_device):
        # The unlock lands while the read is pending.
        coordinator._update_device_state(
            device.device_id,
            {**coordinator.get_state(device.device_id),
             "state": {**coordinator.get_state(device.device_id)["state"], "lock": "unlocked"}},
        )
        return {**reported(30), "state": {"lock": "locked"}}

    coordinator._client.get_state = get_state
    asyncio.run(coordinator.async_set_attributes(device.device_id, {"autoLock": 30}))
    assert device_attributes(coordinator, device)["autoLock"] == 30
    assert coordinator.get_state(device.device_id)["state"]["lock"] == "unlocked"
    # Settings that weren't requested keep their current values.
    assert device_attributes(coordinator, device)["soundLevel"] == 2



UNLOCK_ALERT = "mqtt_0075.json"



def lock_harness():
    """A LockV2 coordinator fed captured MQTT events with hub send times.

    One with an earlier time than the one before it comes in late, over a
    connection of its own to the hub's other address: a single connection
    delivers a device's events in the order the hub sent them.
    """
    coordinator = make_coordinator()
    device = make_device(device_id="LockV2-2", device_type="LockV2", model="YS7618-UC")
    coordinator._devices[device.device_id] = device
    coordinator._states[device.device_id] = {"online": True, "state": {"lock": "locked", "door": "closed"}}
    counter = iter(range(10_000))
    last_ms = 0

    def mqtt(filename=None, *, payload=None, hub_ms=None):
        nonlocal last_ms
        payload = payload or lock_v2_capture("LockV2-2", filename)
        raw = {"deviceId": device.device_id, "event": payload["event"], "msgid": f"n{next(counter)}"}
        connection = None
        if hub_ms is not None:
            raw["time"] = hub_ms
            connection = MqttConnection() if hub_ms < last_ms else None
            last_ms = hub_ms
        coordinator._on_device_event(
            DeviceEvent(device_id=device.device_id, event=payload["event"], data=payload["data"], raw=raw),
            connection,
        )

    return coordinator, device, mqtt



def lock_of(coordinator, device):
    return coordinator.get_state(device.device_id)["state"]["lock"]



LOCKED_READ = {"event": "LockV2.getState", "data": {"state": {"lock": "locked", "door": "closed"}}}



def test_older_mqtt_read_keeps_newer_unlock() -> None:
    coordinator, device, mqtt = lock_harness()
    now = int(datetime.now(UTC).timestamp() * 1000)
    mqtt(UNLOCK_ALERT, hub_ms=now)
    mqtt(payload=LOCKED_READ, hub_ms=now - 3000)
    assert lock_of(coordinator, device) == "unlocked"
    mqtt(payload=LOCKED_READ, hub_ms=now + 3000)  # a read sent after the unlock applies
    assert lock_of(coordinator, device) == "locked"



def test_http_read_started_before_an_mqtt_unlock_keeps_it() -> None:
    coordinator, device, mqtt = lock_harness()
    started = coordinator_module.monotonic()
    mqtt(UNLOCK_ALERT)
    stale = {"online": True, "state": {"lock": "locked", "door": "closed"}, "battery": 3}
    kept = coordinator._drop_superseded_lock_fields(device, stale, started)
    assert "lock" not in kept["state"] and kept["battery"] == 3
    # A read started after the event keeps its lock state.
    later = coordinator._drop_superseded_lock_fields(device, stale, coordinator_module.monotonic())
    assert later["state"]["lock"] == "locked"



def test_lock_command_check_read_confirms_after_its_mqtt_echo(monkeypatch) -> None:
    """The check read confirms a timed-out lock command even after its echo.

    The hub publishes its answer to the check read on MQTT, and here that echo
    arrives first. The echo is no proof on its own, and it makes the lock field
    of the HTTP reply look superseded in the cache; the reply still shows the
    lock locked after the command was sent, so the command is not sent again.
    """

    async def no_sleep(_delay: float) -> None:
        return None

    monkeypatch.setattr("custom_components.yolocal.coordinator.asyncio.sleep", no_sleep)
    coordinator, device, mqtt = lock_harness()
    coordinator._states[device.device_id] = {
        "online": True,
        "state": {"lock": "unlocked", "door": "closed"},
    }
    writes: list[dict] = []

    async def set_state(_device, params):
        writes.append(params)
        if len(writes) == 1:
            raise TimeoutError
        return {}

    async def get_state(_device):
        mqtt(payload=LOCKED_READ)
        return {"online": True, "state": {"lock": "locked", "door": "closed"}}

    coordinator._client = SimpleNamespace(
        get_state=get_state, set_state=set_state, switch_host=lambda: None
    )

    asyncio.run(
        coordinator._async_send_command_with_transport_recovery(
            device, {"state": {"lock": "locked"}}
        )
    )

    assert lock_of(coordinator, device) == "locked"
    assert writes == [{"state": {"lock": "locked"}}]


@pytest.mark.parametrize("newer", ["read echo", "read sent later"])
def test_lock_command_is_resent_when_a_newer_read_contradicts_the_check_read(
    monkeypatch, newer: str
) -> None:
    """A reply whose lock value is rejected as older confirms nothing.

    The lock command times out. While its check read is in flight, a newer read
    shows the lock unlocked, on MQTT or as the reply to a poll, and the cache
    keeps that over the check reply, which says locked. What the cache rejected
    can't confirm the command either.
    """

    async def no_sleep(_delay: float) -> None:
        return None

    monkeypatch.setattr("custom_components.yolocal.coordinator.asyncio.sleep", no_sleep)
    coordinator, device, mqtt = lock_harness()
    coordinator._states[device.device_id] = {
        "online": True,
        "state": {"lock": "unlocked", "door": "closed"},
    }
    writes: list[dict] = []

    async def set_state(_device, params):
        writes.append(params)
        if len(writes) == 1:
            raise TimeoutError
        return {}

    unlocked = {"state": {"lock": "unlocked", "door": "closed"}}
    reads = 0

    async def get_state(_device):
        nonlocal reads
        reads += 1
        if reads == 2:
            return {"online": True, **unlocked}
        if newer == "read echo":
            mqtt(payload={"event": "LockV2.getState", "data": unlocked})
        else:
            await coordinator._async_update_data()
        return {"online": True, "state": {"lock": "locked", "door": "closed"}}

    coordinator._client = SimpleNamespace(
        get_state=get_state, set_state=set_state, switch_host=lambda: None
    )

    asyncio.run(
        coordinator._async_send_command_with_transport_recovery(
            device, {"state": {"lock": "locked"}}
        )
    )

    assert lock_of(coordinator, device) == "unlocked"
    assert writes == [{"state": {"lock": "locked"}}] * 2


def test_lock_command_is_resent_when_a_newer_unlock_contradicts_the_check_read(
    monkeypatch,
) -> None:
    """A check reply does not confirm a lock command over a newer unlock.

    The lock command times out. While its check read is in flight the lock
    reports an unlock; the reply still says locked. The unlock is newer, so the
    command is sent again, as on main.
    """

    async def no_sleep(_delay: float) -> None:
        return None

    monkeypatch.setattr("custom_components.yolocal.coordinator.asyncio.sleep", no_sleep)
    coordinator, device, mqtt = lock_harness()
    coordinator._states[device.device_id] = {
        "online": True,
        "state": {"lock": "unlocked", "door": "closed"},
    }
    writes: list[dict] = []

    async def set_state(_device, params):
        writes.append(params)
        if len(writes) == 1:
            raise TimeoutError
        return {}

    async def get_state(_device):
        mqtt(UNLOCK_ALERT)
        return {"online": True, "state": {"lock": "locked", "door": "closed"}}

    coordinator._client = SimpleNamespace(
        get_state=get_state, set_state=set_state, switch_host=lambda: None
    )

    asyncio.run(
        coordinator._async_send_command_with_transport_recovery(
            device, {"state": {"lock": "locked"}}
        )
    )

    assert lock_of(coordinator, device) == "unlocked"
    assert writes == [{"state": {"lock": "locked"}}] * 2


def test_lock_command_confirmed_by_mqtt_stays_confirmed_after_an_older_read(
    monkeypatch,
) -> None:
    """A later reply with an older view does not undo a confirmation.

    The lock command times out. While its check read is in flight, the lock's
    setState report says locked; the read, answered while the bolt was still
    moving, then says unlocked. The lock was seen locked after the command was
    sent, so it is not sent again.
    """

    async def no_sleep(_delay: float) -> None:
        return None

    monkeypatch.setattr("custom_components.yolocal.coordinator.asyncio.sleep", no_sleep)
    coordinator, device, mqtt = lock_harness()
    coordinator._states[device.device_id] = {
        "online": True,
        "state": {"lock": "unlocked", "door": "closed"},
    }
    writes: list[dict] = []

    async def set_state(_device, params):
        writes.append(params)
        if len(writes) == 1:
            raise TimeoutError
        return {}

    async def get_state(_device):
        mqtt("mqtt_0006.json")  # LockV2.setState: locked
        return {"online": True, "state": {"lock": "unlocked", "door": "closed"}}

    coordinator._client = SimpleNamespace(
        get_state=get_state, set_state=set_state, switch_host=lambda: None
    )

    asyncio.run(
        coordinator._async_send_command_with_transport_recovery(
            device, {"state": {"lock": "locked"}}
        )
    )

    assert lock_of(coordinator, device) == "locked"
    assert writes == [{"state": {"lock": "locked"}}]


def test_settings_writes_to_one_lock_are_serialized(monkeypatch) -> None:
    """Write 30 with a slow confirmation, then 60: the second waits; the result is 60."""
    monkeypatch.setattr(coordinator_module, "SETTINGS_READBACK_DELAY", 0)
    coordinator, device, _calls = settings_harness(monkeypatch, [])
    lock_value = {"autoLock": 10}
    order: list[str] = []
    first_read = asyncio.Event()
    release = asyncio.Event()

    async def call_method(_device, method, params=None):
        order.append(f"write {params['autoLock']}")
        lock_value.update(params)
        return {}

    async def get_state(_device):
        snapshot = dict(lock_value)
        order.append(f"read {snapshot['autoLock']}")
        if not first_read.is_set():
            first_read.set()
            await release.wait()
        return reported(snapshot["autoLock"])

    coordinator._client = SimpleNamespace(call_method=call_method, get_state=get_state)

    async def scenario():
        first = asyncio.create_task(coordinator.async_set_attributes(device.device_id, {"autoLock": 30}))
        await first_read.wait()
        second = asyncio.create_task(coordinator.async_set_attributes(device.device_id, {"autoLock": 60}))
        await asyncio.sleep(0)
        release.set()
        await asyncio.gather(first, second)

    asyncio.run(scenario())
    assert order == ["write 30", "read 30", "write 60", "read 60"]
    assert device_attributes(coordinator, device)["autoLock"] == 60



def test_activity_baseline_follows_a_failure_alert() -> None:
    """Unlocked; the lock event is missed; UnLockFailed reports locked; a keypad unlock fires."""
    fired, mqtt, _poll = activity_harness()
    mqtt("mqtt_0002.json")  # unlocked (setState echo)
    failed = {"alert": {"type": "UnLockFailed", "source": "Fingerprint"}, "state": {"lock": "locked"}}
    mqtt(payload={"event": "LockV2.Alert", "data": failed})
    mqtt(UNLOCK_ALERT)
    assert [event for event, _source in fired] == ["unlocked", "unlock_failed", "unlocked"]
    assert fired[-1] == ("unlocked", "LocalPassword")



def test_credential_progress_report_never_reaches_state_cache() -> None:
    """Captured after addTemporaryCredential: LockV2.userManagementEvent credentialProgressing."""
    coordinator = make_coordinator()
    device = make_lock_v2("lockv2-progress")
    coordinator._devices[device.device_id] = device
    coordinator._states[device.device_id] = {"state": {"lock": "locked"}}
    received: list[str] = []
    coordinator.register_device_event_listener(
        device.device_id, lambda name, _data: received.append(name)
    )
    coordinator._on_device_event(
        DeviceEvent(
            device_id=device.device_id,
            event="LockV2.userManagementEvent",
            data={"command": "credentialProgressing", "credentialId": 65, "state": "done", "step": 0},
            raw={"deviceId": device.device_id, "event": "LockV2.userManagementEvent"},
        )
    )
    assert coordinator._states[device.device_id] == {"state": {"lock": "locked"}}
    assert received == []



def now_ms() -> int:
    return int(datetime.now(UTC).timestamp() * 1000)


def door_of(coordinator, device):
    return coordinator.get_state(device.device_id)["state"]["door"]


DOOR_OPEN = {"event": "LockV2.Report", "data": {"state": {"door": "open"}}}


def test_http_read_keeps_newer_lock_but_applies_door() -> None:
    """mqtt_0075 reports lock only; a read sent before it still sets the door."""
    coordinator, device, mqtt = lock_harness()
    mqtt(payload=DOOR_OPEN, hub_ms=now_ms() - 10_000)
    started = coordinator_module.monotonic()
    mqtt(UNLOCK_ALERT, hub_ms=now_ms())
    read = {"online": True, "state": {"lock": "locked", "door": "closed"}}
    kept = coordinator._drop_superseded_lock_fields(device, read, started)
    assert kept["state"] == {"door": "closed"}


def test_mqtt_read_keeps_newer_lock_but_applies_door() -> None:
    coordinator, device, mqtt = lock_harness()
    t = now_ms()
    mqtt(payload=DOOR_OPEN, hub_ms=t - 10_000)
    mqtt(UNLOCK_ALERT, hub_ms=t)
    mqtt(payload=LOCKED_READ, hub_ms=t - 3_000)
    assert lock_of(coordinator, device) == "unlocked"
    assert door_of(coordinator, device) == "closed"


def discovering(coordinator, device, mqtt, *, fail=False, during=None):
    async def get_devices():
        return [device]

    async def get_state(_device):
        if during:
            during()
        if fail:
            raise ApiError("000201", "Cannot connect to the device")
        return {"online": True, "state": {"lock": "locked", "door": "closed"}}

    coordinator._devices = {}
    coordinator._states = {}
    coordinator._client = SimpleNamespace(get_devices=get_devices, get_state=get_state, host="127.0.0.1")
    coordinator.async_set_updated_data = lambda _data: None
    return asyncio.run(coordinator._async_refresh_devices())


def test_discovery_read_keeps_an_mqtt_update_received_while_pending() -> None:
    coordinator, device, mqtt = lock_harness()
    assert discovering(coordinator, device, mqtt, during=lambda: mqtt(UNLOCK_ALERT, hub_ms=now_ms()))
    assert lock_of(coordinator, device) == "unlocked"
    assert door_of(coordinator, device) == "closed"


def test_failed_discovery_read_keeps_an_mqtt_update() -> None:
    coordinator, device, mqtt = lock_harness()
    assert discovering(coordinator, device, mqtt, fail=True, during=lambda: mqtt(UNLOCK_ALERT, hub_ms=now_ms()))
    assert lock_of(coordinator, device) == "unlocked"


def test_discovery_read_without_mqtt_is_used() -> None:
    coordinator, device, mqtt = lock_harness()
    assert discovering(coordinator, device, mqtt)
    assert lock_of(coordinator, device) == "locked"


def test_confirmed_setting_survives_older_poll_and_mqtt_read() -> None:
    coordinator, device, mqtt = lock_harness()
    started = coordinator_module.monotonic()
    before = now_ms()
    coordinator._mark_fields(device.device_id, {"attributes.autoLock"}, datetime.now(UTC))
    coordinator._states[device.device_id]["state"]["attributes"] = {"autoLock": 60, "soundLevel": 1}
    read = {"state": {"lock": "locked", "attributes": {"autoLock": 30, "soundLevel": 2}}}
    kept = coordinator._drop_superseded_lock_fields(device, read, started)
    assert kept["state"]["attributes"] == {"autoLock": 60, "soundLevel": 2}
    old = {"event": "LockV2.getState", "data": {"state": {"attributes": {"autoLock": 30, "soundLevel": 1}}}}
    mqtt(payload=old, hub_ms=before - 1_000)
    assert coordinator.get_state(device.device_id)["state"]["attributes"]["autoLock"] == 60
    # A read sent after the confirmation applies.
    later = coordinator._drop_superseded_lock_fields(device, read, coordinator_module.monotonic())
    assert later["state"]["attributes"]["autoLock"] == 30


def test_older_operation_alert_neither_rolls_back_nor_reaches_listeners() -> None:
    coordinator, device, mqtt = lock_harness()
    seen: list[str] = []
    coordinator.register_device_event_listener(device.device_id, lambda name, _data: seen.append(name))
    t = now_ms()
    mqtt(UNLOCK_ALERT, hub_ms=t)
    mqtt("mqtt_0071.json", hub_ms=t + 5_000)  # locked
    mqtt(UNLOCK_ALERT, hub_ms=t + 2_000)  # delivered late
    assert lock_of(coordinator, device) == "locked"
    assert len(seen) == 2


def test_cached_get_state_is_not_contact_and_keeps_a_lock_offline() -> None:
    coordinator, device, mqtt = lock_harness()
    coordinator._states[device.device_id]["online"] = False
    contact = coordinator._states[device.device_id].get("lastContactAt")
    read = {
        "event": "LockV2.getState",
        "data": {
            "online": True,
            "state": {"lock": "locked"},
            "reportAt": datetime.now(UTC).isoformat(),
        },
    }
    mqtt(payload=read, hub_ms=now_ms())
    state = coordinator.get_state(device.device_id)
    assert state["online"] is False
    assert "reportAt" not in state
    assert state.get("lastContactAt") == contact
    mqtt(UNLOCK_ALERT, hub_ms=now_ms())  # a live report is contact
    assert coordinator.get_state(device.device_id)["online"] is True


def test_settings_report_repeating_the_last_alert_fires_nothing() -> None:
    """Captured: LockV2.Report after setAttributes repeats an old UnLockFailed alert."""
    fired, mqtt, _poll = activity_harness()
    report = lock_v2_capture("LockV2-2", "set_attributes/08_mqtt_Report.json")
    assert report["data"]["alert"]["type"] == "UnLockFailed"
    mqtt(payload={"event": report["event"], "data": report["data"]})
    assert fired == []


def test_lock_marked_offline_by_000201_comes_back_on_a_successful_poll() -> None:
    """Seen on a live install: after one 000201 a lock stayed unavailable.

    A LockV2 getState reply has no reportAt or online flag, so nothing but a
    lock event counted as contact. A successful HTTP read now does; an MQTT
    copy of a getState reply still does not.
    """
    coordinator, device, mqtt = lock_harness()
    coordinator._contacts[device.device_id] = {
        "at": (datetime.now(UTC) - timedelta(hours=1)).isoformat(), "source": "mqtt_event"
    }
    replies: list = [None]  # None: the hub answered 000201

    async def get_state(_device, **_kwargs):
        return replies.pop(0)

    coordinator._async_get_state_with_retry = get_state
    asyncio.run(coordinator._async_update_data())
    assert coordinator.get_state(device.device_id)["online"] is False

    read = {"event": "LockV2.getState", "data": {"state": {"lock": "locked"}, "battery": 4}}
    mqtt(payload=read, hub_ms=now_ms())
    assert coordinator.get_state(device.device_id)["online"] is False

    replies.append({"state": {"lock": "locked", "door": "closed"}, "battery": 4})
    asyncio.run(coordinator._async_update_data())
    state = coordinator.get_state(device.device_id)
    assert state["online"] is True
    assert state["lastContactSource"] == "getState"


def test_recently_heard_lock_stays_available_through_a_000201_poll() -> None:
    """Live install: locks miss about one 5-minute poll in several with 000201."""
    coordinator, device, _mqtt = lock_harness()
    coordinator._states[device.device_id]["online"] = True

    async def unreachable(_device, **_kwargs):
        return None

    coordinator._async_get_state_with_retry = unreachable
    coordinator._contacts[device.device_id] = {
        "at": (datetime.now(UTC) - timedelta(minutes=10)).isoformat(), "source": "getState"
    }
    asyncio.run(coordinator._async_update_data())
    assert coordinator.get_state(device.device_id)["online"] is True

    coordinator._contacts[device.device_id] = {
        "at": (datetime.now(UTC) - timedelta(minutes=31)).isoformat(), "source": "getState"
    }
    asyncio.run(coordinator._async_update_data())
    assert coordinator.get_state(device.device_id)["online"] is False


@pytest.mark.parametrize(("model", "expected"), [("YS7618-UC", True), ("YS7616-UC", False)])
def test_door_entity_only_for_locks_with_a_door_sensor(model, expected) -> None:
    """YS7616-UC has no door sensor; a stray MQTT door=open must not create one."""
    from homeassistant.config_entries import ConfigEntry

    from custom_components.yolocal.binary_sensor import async_setup_entry
    from custom_components.yolocal.const import DOMAIN

    coordinator = make_coordinator()
    device = make_device(device_id="LockV2-x", device_type="LockV2", model=model)
    coordinator._devices[device.device_id] = device
    coordinator._states[device.device_id] = {"online": True, "state": {"lock": "locked", "door": "open"}}
    coordinator.hass.data = {DOMAIN: {"entry": coordinator}}
    added: list = []
    asyncio.run(async_setup_entry(coordinator.hass, ConfigEntry(), added.extend))
    assert any(entity.unique_id == "LockV2-x_door" for entity in added) is expected


def test_lock_read_cannot_be_rolled_back_by_an_older_alert() -> None:
    coordinator, device, mqtt = lock_harness()
    seen = []
    coordinator.register_device_event_listener(device.device_id, lambda name, _data: seen.append(name))
    now = now_ms()
    mqtt("mqtt_0003.json", hub_ms=now)
    assert lock_of(coordinator, device) == "unlocked"
    mqtt("mqtt_0071.json", hub_ms=now - 1000)
    assert lock_of(coordinator, device) == "unlocked"
    assert "LockV2.Alert" not in seen


def test_discovery_preserves_an_accepted_mqtt_read() -> None:
    coordinator, device, mqtt = lock_harness()
    assert discovering(coordinator, device, mqtt, during=lambda: mqtt("mqtt_0003.json", hub_ms=now_ms()))
    assert lock_of(coordinator, device) == "unlocked"


def test_older_poll_keeps_newer_command_readback_and_omitted_setting() -> None:
    coordinator, device, _mqtt = lock_harness()
    coordinator._states[device.device_id]["state"]["attributes"] = {"autoLock": 60}

    async def scenario():
        poll_started = asyncio.Event()
        release_poll = asyncio.Event()

        async def get_state(_device, **_kwargs):
            if not poll_started.is_set():
                poll_started.set()
                await release_poll.wait()
                return {"state": {"lock": "locked", "door": "closed"}, "attributes": {"soundLevel": 1}}
            return {"state": {"lock": "unlocked", "door": "open"}}

        async def command(_device, _params):
            return {}

        coordinator._client = SimpleNamespace(get_state=get_state, host="127.0.0.1")
        coordinator._async_send_command_with_transport_recovery = command
        poll = asyncio.create_task(coordinator._async_update_data())
        await poll_started.wait()
        await coordinator.async_send_command(device.device_id, {"state": {"lock": "unlocked"}})
        release_poll.set()
        await poll

    asyncio.run(scenario())
    assert lock_of(coordinator, device) == "unlocked"
    assert door_of(coordinator, device) == "open"
    assert device_attributes(coordinator, device) == {"autoLock": 60, "soundLevel": 1}


def test_stale_alert_does_not_replace_operator_or_extend_contact() -> None:
    coordinator, device, mqtt = lock_harness()
    lock = YoLocalLock(coordinator, device)
    lock.async_write_ha_state = lambda: None
    coordinator.async_add_listener(lock._handle_coordinator_update)
    now = now_ms()
    mqtt("mqtt_0071.json", hub_ms=now)
    contact = coordinator._contacts[device.device_id]
    assert lock.changed_by == "Manual"
    mqtt(UNLOCK_ALERT, hub_ms=now - 1000)
    assert lock.is_locked
    assert lock.changed_by == "Manual"
    assert coordinator._contacts[device.device_id] == contact


def test_partial_mqtt_read_updates_activity_without_replaying_stale_door() -> None:
    from custom_components.yolocal.event import YoLocalLockActivityEvent

    coordinator, device, mqtt = lock_harness()
    activity = YoLocalLockActivityEvent(coordinator, device)
    fired = []
    activity._fire = lambda name, _attrs=None: fired.append(name)
    activity.async_write_ha_state = lambda: None
    coordinator.async_add_listener(activity._handle_coordinator_update)
    coordinator.register_device_event_listener(device.device_id, activity._handle_device_event)
    now = now_ms()
    mqtt(payload=DOOR_OPEN, hub_ms=now)
    mqtt(payload={
        "event": "LockV2.getState",
        "data": {"state": {"lock": "unlocked", "door": "closed"}},
    }, hub_ms=now - 1000)
    assert not fired
    assert lock_of(coordinator, device) == "unlocked"
    assert door_of(coordinator, device) == "open"
    mqtt("mqtt_0071.json", hub_ms=now + 1000)
    assert fired == ["locked"]


def test_lock_http_contact_survives_restart(monkeypatch) -> None:
    coordinator, device, _mqtt = lock_harness()

    async def healthy(_device, **_kwargs):
        return {"state": {"lock": "locked"}, "battery": 4}

    coordinator._async_get_state_with_retry = healthy
    asyncio.run(coordinator._async_update_data())
    saved = coordinator._contact_store_data()
    restarted, _device, _mqtt = lock_harness()

    async def load():
        return saved

    async def unreachable(_device, **_kwargs):
        return None

    monkeypatch.setattr(restarted._contact_store, "async_load", load)
    restarted._async_get_state_with_retry = unreachable
    asyncio.run(restarted._async_load_contact_state())
    asyncio.run(restarted._async_update_data())
    assert restarted.last_contact_at(device.device_id) == coordinator.last_contact_at(device.device_id)
    assert restarted.get_state(device.device_id)["online"]


@pytest.mark.parametrize("reply", [{}, {"battery": 4}, {"online": False, "state": {"lock": "locked"}}])
def test_incomplete_lock_read_does_not_restore_availability(reply) -> None:
    coordinator, device, _mqtt = lock_harness()
    coordinator._states[device.device_id]["online"] = False

    async def read(_device, **_kwargs):
        return reply

    coordinator._async_get_state_with_retry = read
    asyncio.run(coordinator._async_update_data())
    assert coordinator.last_contact_at(device.device_id) is None
    assert coordinator.get_state(device.device_id)["online"] is False

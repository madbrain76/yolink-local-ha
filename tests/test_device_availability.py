"""Device availability, last reported timestamps, and contact persistence."""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import aiohttp
from yolink_test_helpers import (
    deliver_mqtt_report,
    make_coordinator,
    make_device,
    make_device_id,
    refresh_states,
    run_background_tasks,
)

from custom_components.yolocal.api.client import ApiError
from custom_components.yolocal.api.device import Device
from custom_components.yolocal.api.mqtt import DeviceEvent
from custom_components.yolocal.coordinator import (
    CONTACT_STORE_VERSION,
    LIVE_READ_BACKOFF_MAX,
    device_contact_timestamp,
)
from custom_components.yolocal.entity import YoLocalEntity
from custom_components.yolocal.sensor import (
    YoLocalBatterySensor,
    YoLocalLastReportedSensor,
)


def test_entity_availability_handles_offline_and_stale_devices() -> None:
    """Availability logic should be conservative for offline or stale devices."""
    coordinator = make_coordinator()
    device = make_device(device_type="DoorSensor", display_type="DoorSensor")
    entity = YoLocalEntity(coordinator, device)

    coordinator._states[device.device_id] = {"online": False}
    assert entity.available is False

    stale = datetime.now(UTC) - timedelta(hours=13)
    coordinator._states[device.device_id] = {
        "online": True,
        "lastReportedAt": stale.isoformat(),
    }
    assert entity.available is False

    fresh = datetime.now(UTC) - timedelta(hours=1)
    coordinator._states[device.device_id] = {
        "online": True,
        "lastReportedAt": fresh.isoformat(),
    }
    assert entity.available is True


def test_entity_availability_ignores_transient_coordinator_health() -> None:
    """A hub-health blip should not make cached device entities unavailable."""
    coordinator = make_coordinator()
    device = make_device(device_type="Outlet", display_type="Outlet")
    entity = YoLocalEntity(coordinator, device)
    fresh = datetime.now(UTC) - timedelta(minutes=1)
    coordinator._states[device.device_id] = {
        "online": True,
        "lastReportedAt": fresh.isoformat(),
    }
    coordinator.async_set_update_error(aiohttp.ClientConnectionError("hub busy"))

    assert coordinator.last_update_success is False
    assert entity.available is True


def test_last_reported_sensor_keeps_value_during_partial_updates() -> None:
    """Partial payloads should not make the diagnostic timestamp flicker unavailable."""
    coordinator = make_coordinator()
    device = make_device(device_type="Outlet", display_type="Outlet")
    sensor = YoLocalLastReportedSensor(coordinator, device)

    coordinator._states[device.device_id] = {
        "lastReportedAt": "2026-05-27T05:55:21.874000+00:00"
    }
    initial_value = sensor.native_value

    assert initial_value is not None
    assert sensor.available is True

    coordinator._states[device.device_id] = {"state": {"state": "open"}}

    assert sensor.available is True
    assert sensor.native_value == initial_value

    coordinator._states[device.device_id] = {
        "reportAt": "2026-05-27T05:56:00.000000+00:00"
    }

    assert sensor.native_value == datetime(2026, 5, 27, 5, 56, tzinfo=UTC)


def test_last_reported_advances_on_motion_reports_without_report_at(monkeypatch) -> None:
    """Motion reports carry no reportAt, so the last poll must not pin the sensor.

    Only ``getState`` supplies a device ``reportAt``; MQTT reports never do. The
    diagnostic has to follow live contact evidence rather than freeze between
    polls, which is what regressed in 0.5.8.
    """
    capture_dir = Path(__file__).resolve().parents[1] / "captures/devices/MotionSensor-1"
    payloads = [
        json.loads((capture_dir / filename).read_text())["mqtt_payload"]
        for filename in ("mqtt_0002.json", "mqtt_0009.json", "mqtt_0015.json")
    ]
    coordinator = make_coordinator()
    device = make_device(
        device_id=payloads[0]["deviceId"], device_type="MotionSensor"
    )
    coordinator._devices[device.device_id] = device
    sensor = YoLocalLastReportedSensor(coordinator, device)

    first_event = datetime.fromtimestamp(payloads[0]["time"] / 1000, UTC)
    poll_at = first_event - timedelta(minutes=10)
    coordinator._states[device.device_id] = {
        "online": True,
        "reportAt": poll_at.isoformat(),
        "state": {"state": "normal"},
    }
    assert sensor.native_value == poll_at

    for payload in payloads:
        now = datetime.fromtimestamp(payload["time"] / 1000, UTC)
        monkeypatch.setattr(
            "custom_components.yolocal.coordinator.dt_util.utcnow",
            lambda now=now: now,
        )
        monkeypatch.setattr(
            "custom_components.yolocal.coordinator.monotonic",
            lambda now=now: now.timestamp(),
        )
        coordinator._on_device_event(DeviceEvent.from_payload(payload))

    last_event = datetime.fromtimestamp(payloads[-1]["time"] / 1000, UTC)
    assert sensor.native_value == last_event


def test_last_reported_follows_contact_for_devices_without_report_at(monkeypatch) -> None:
    """Outlet getState carries no reportAt, so contact receipt is the only clock."""
    capture_dir = Path(__file__).resolve().parents[1] / "captures/devices/Outlet-1"
    payloads = [
        json.loads((capture_dir / filename).read_text())["mqtt_payload"]
        for filename in ("mqtt_0030.json", "mqtt_0031.json")
    ]
    coordinator = make_coordinator()
    device = make_device(device_id=payloads[0]["deviceId"], device_type="Outlet")
    coordinator._devices[device.device_id] = device
    sensor = YoLocalLastReportedSensor(coordinator, device)

    coordinator._states[device.device_id] = {
        "online": True,
        "state": {"state": "closed"},
        "watt": 5.5,
    }
    assert sensor.native_value is None

    received = None
    for payload in payloads:
        received = datetime.fromtimestamp(payload["time"] / 1000, UTC)
        monkeypatch.setattr(
            "custom_components.yolocal.coordinator.dt_util.utcnow",
            lambda now=received: now,
        )
        monkeypatch.setattr(
            "custom_components.yolocal.coordinator.monotonic",
            lambda now=received: now.timestamp(),
        )
        coordinator._on_device_event(DeviceEvent.from_payload(payload))

    assert sensor.native_value == received
    assert sensor.available is True


def test_last_reported_sensor_never_shows_a_replayed_heartbeat(monkeypatch) -> None:
    """A hub re-delivering one packet must not make Last reported look renewed.

    The hub republishes on its own schedule, so transport time is never treated
    as contact. The diagnostic has to stay pinned until genuinely new evidence
    arrives, which is what makes the twelve-hour offline rule trustworthy.
    """
    capture_dir = Path(__file__).resolve().parents[1] / "captures/devices/MotionSensor-1"
    payload = json.loads((capture_dir / "mqtt_0002.json").read_text())["mqtt_payload"]
    coordinator = make_coordinator()
    device = make_device(device_id=payload["deviceId"], device_type="MotionSensor")
    coordinator._devices[device.device_id] = device
    sensor = YoLocalLastReportedSensor(coordinator, device)

    received = datetime.fromtimestamp(payload["time"] / 1000, UTC)
    monkeypatch.setattr(
        "custom_components.yolocal.coordinator.dt_util.utcnow",
        lambda: received,
    )
    monkeypatch.setattr(
        "custom_components.yolocal.coordinator.monotonic",
        lambda: received.timestamp(),
    )

    coordinator._on_device_event(DeviceEvent.from_payload(payload))
    first = sensor.native_value
    assert first == received

    for _ in range(3):
        coordinator._on_device_event(DeviceEvent.from_payload(payload))
    assert sensor.native_value == first

    # A genuinely later report does move it.
    later = payload | {"msgid": "renewed-motion-event", "time": payload["time"] + 60_000}
    renewed = received + timedelta(minutes=1)
    monkeypatch.setattr(
        "custom_components.yolocal.coordinator.dt_util.utcnow",
        lambda: renewed,
    )
    monkeypatch.setattr(
        "custom_components.yolocal.coordinator.monotonic",
        lambda: renewed.timestamp(),
    )
    coordinator._on_device_event(DeviceEvent.from_payload(later))
    assert sensor.native_value == renewed


def test_last_reported_survives_restart_from_the_contact_ledger(monkeypatch) -> None:
    """A restart has no poll and no event yet, but the ledger still proves contact."""
    capture_dir = Path(__file__).resolve().parents[1] / "captures/devices/MotionSensor-1"
    payload = json.loads((capture_dir / "mqtt_0002.json").read_text())["mqtt_payload"]
    received = datetime.fromtimestamp(payload["time"] / 1000, UTC)
    coordinator = make_coordinator()
    device = make_device(device_id=payload["deviceId"], device_type="MotionSensor")
    coordinator._devices[device.device_id] = device
    monkeypatch.setattr(
        "custom_components.yolocal.coordinator.dt_util.utcnow", lambda: received
    )
    monkeypatch.setattr(
        "custom_components.yolocal.coordinator.monotonic",
        lambda: received.timestamp(),
    )
    coordinator._on_device_event(DeviceEvent.from_payload(payload))
    assert YoLocalLastReportedSensor(coordinator, device).native_value == received

    restored = make_coordinator()
    restored._devices[device.device_id] = device
    restored._contact_store.data = coordinator._contact_store_data()
    asyncio.run(restored._async_load_contact_state())

    sensor = YoLocalLastReportedSensor(restored, device)
    assert sensor.native_value == received
    assert sensor.available is True


def test_last_reported_sensor_keeps_device_report_authority() -> None:
    """A device report newer than the contact record is the best evidence."""
    coordinator = make_coordinator()
    device = make_device(device_type="THSensor")
    coordinator._states[device.device_id] = {
        "reportAt": "2026-10-19T00:30:59Z",
        "lastContactAt": "2026-10-18T21:30:58Z",
    }

    assert YoLocalLastReportedSensor(coordinator, device).native_value == datetime(
        2026, 10, 19, 0, 30, 59, tzinfo=UTC
    )


def test_async_update_data_marks_silent_device_offline_after_transient_device_unreachable(
    caplog,
) -> None:
    """A device we have not heard from recently goes offline on read failures."""
    coordinator = make_coordinator()
    device = make_device(device_id=make_device_id("outlet"), device_type="Outlet")
    coordinator._devices[device.device_id] = device
    stale = datetime.now(UTC) - timedelta(minutes=45)
    coordinator._states[device.device_id] = {
        "lastReportedAt": stale.isoformat(),
        "online": True,
        "state": {"power": 57, "state": "open", "watt": 0}
    }
    calls = 0

    async def get_state(_device: Device) -> dict[str, object]:
        nonlocal calls
        calls += 1
        raise ApiError("000201", "Cannot connect to the device", "Outlet.getState")

    coordinator._client = SimpleNamespace(get_state=get_state, host="127.0.0.1")
    caplog.set_level(logging.WARNING, logger="custom_components.yolocal.coordinator")

    refreshed = asyncio.run(refresh_states(coordinator))

    assert calls == 3
    assert refreshed[device.device_id]["online"] is False
    assert refreshed[device.device_id]["state"]["state"] == "open"
    assert YoLocalEntity(coordinator, device).available is False
    assert "Failed to refresh state" not in caplog.text


def test_getstate_unreachable_logs_unavailability_once_without_secrets(caplog) -> None:
    """A 000201 outage identifies the cached report without exposing payloads."""
    coordinator = make_coordinator()
    device = make_device(device_type="THSensor", model="YS8015-UC")
    device.token = "private-device-token"
    coordinator._devices[device.device_id] = device
    coordinator._states[device.device_id] = {
        "online": True,
        "lastReportedAt": "2026-10-12T01:31:02Z",
        "state": {"client_secret": "private-payload-secret"},
    }

    async def get_state(_device: Device) -> dict[str, object]:
        raise ApiError("000201", "private-error-detail", "THSensor.getState")

    coordinator._client = SimpleNamespace(get_state=get_state, host="127.0.0.1")
    caplog.set_level(logging.WARNING, logger="custom_components.yolocal.coordinator")

    asyncio.run(coordinator._async_update_data())
    asyncio.run(coordinator._async_update_data())

    assert caplog.text.count("YoLink device unavailable:") == 1
    assert "source=getState" in caplog.text
    assert "result=000201" in caplog.text
    assert "online=<missing>" in caplog.text
    assert "cached_lastReportedAt=2026-10-12T01:31:02+00:00" in caplog.text
    assert "private-" not in caplog.text


def test_getstate_online_false_logs_response_fields_without_payload(caplog) -> None:
    """A successful offline response is distinguishable from a read failure."""
    coordinator = make_coordinator()
    device = make_device(device_type="Outlet")
    coordinator._devices[device.device_id] = device
    coordinator._states[device.device_id] = {"online": True}

    async def get_state(_device: Device) -> dict[str, object]:
        return {
            "online": False,
            "reportAt": "2026-10-23T12:34:56Z",
            "state": {"access_token": "private-payload-secret"},
        }

    coordinator._client = SimpleNamespace(get_state=get_state, host="127.0.0.1")
    caplog.set_level(logging.WARNING, logger="custom_components.yolocal.coordinator")

    asyncio.run(refresh_states(coordinator))

    assert "source=getState result=success" in caplog.text
    assert "online=False" in caplog.text
    assert "reportAt=2026-10-23T12:34:56+00:00" in caplog.text
    assert "private-payload-secret" not in caplog.text


def test_getstate_diagnostic_rejects_malformed_report_time(caplog) -> None:
    """Only parsed timestamps, not arbitrary response text, reach the log."""
    coordinator = make_coordinator()
    device = make_device(device_type="Outlet")
    coordinator._devices[device.device_id] = device
    coordinator._states[device.device_id] = {"online": True}

    async def get_state(_device: Device) -> dict[str, object]:
        return {"online": False, "reportAt": "private-timestamp-secret"}

    coordinator._client = SimpleNamespace(get_state=get_state, host="127.0.0.1")
    caplog.set_level(logging.WARNING, logger="custom_components.yolocal.coordinator")

    asyncio.run(refresh_states(coordinator))

    assert "reportAt=<invalid>" in caplog.text
    assert "private-timestamp-secret" not in caplog.text


def test_mqtt_online_false_logs_event_fields_without_payload(caplog) -> None:
    """An explicit MQTT offline event has a distinct diagnostic source."""
    coordinator = make_coordinator()
    device = make_device(device_type="Outlet")
    coordinator._devices[device.device_id] = device
    coordinator._states[device.device_id] = {"online": True}
    caplog.set_level(logging.WARNING, logger="custom_components.yolocal.coordinator")
    payload = {
        "deviceId": device.device_id,
        "event": "report",
        "time": int(datetime.now(UTC).timestamp() * 1000),
        "online": False,
        "data": {"state": {"client_secret": "private-payload-secret"}},
    }

    coordinator._on_device_event(DeviceEvent.from_payload(payload))

    assert "source=mqtt result=event" in caplog.text
    assert "online=False" in caplog.text
    assert "reportAt=<missing>" in caplog.text
    assert "private-payload-secret" not in caplog.text


def test_getstate_transport_failure_logs_safe_error_and_cached_state(caplog) -> None:
    """Transport failures log the category and cached context, not exception text."""
    coordinator = make_coordinator()
    device = make_device(device_type="Outlet")
    coordinator._devices[device.device_id] = device
    coordinator._states[device.device_id] = {
        "online": True,
        "lastReportedAt": "2026-10-23T12:34:56Z",
    }

    async def get_state(_device: Device) -> dict[str, object]:
        raise RuntimeError("private-transport-secret")

    coordinator._client = SimpleNamespace(get_state=get_state, host="127.0.0.1")
    caplog.set_level(logging.WARNING, logger="custom_components.yolocal.coordinator")

    asyncio.run(refresh_states(coordinator))

    assert "getState request failed" in caplog.text
    assert "error_type=RuntimeError" in caplog.text
    assert "cached_online=True" in caplog.text
    assert "cached_lastReportedAt=2026-10-23T12:34:56+00:00" in caplog.text
    assert "private-transport-secret" not in caplog.text


def test_async_update_data_000201_keeps_recently_heard_outlet_online(caplog) -> None:
    """A live-read device that reported recently stays online when reads time out."""
    coordinator = make_coordinator()
    device = make_device(device_id=make_device_id("outlet"), device_type="Outlet")
    coordinator._devices[device.device_id] = device
    deliver_mqtt_report(coordinator, device)
    assert YoLocalEntity(coordinator, device).available is True
    assert coordinator.get_state(device.device_id)["lastContactAt"]
    calls = 0

    async def get_state(_device: Device) -> dict[str, object]:
        nonlocal calls
        calls += 1
        raise ApiError("000201", "Cannot connect to the device", "Outlet.getState")

    coordinator._client = SimpleNamespace(get_state=get_state, host="127.0.0.1")
    caplog.set_level(logging.WARNING, logger="custom_components.yolocal.coordinator")

    refreshed = asyncio.run(refresh_states(coordinator))

    assert calls == 3
    assert refreshed[device.device_id].get("online", True) is True
    assert refreshed[device.device_id]["state"]["state"] == "open"
    assert YoLocalEntity(coordinator, device).available is True
    assert "YoLink device unavailable:" not in caplog.text


def test_live_reads_take_turns_while_cached_reads_stay_concurrent() -> None:
    """Outlet and valve reads run one at a time; sensor reads do not wait for them."""
    coordinator = make_coordinator()
    outlet = make_device(device_id=make_device_id("outlet"), device_type="Outlet")
    valve = make_device(
        device_id=make_device_id("valve"), device_type="WaterMeterController", model="YS5009-UC"
    )
    door = make_device(device_id=make_device_id("door"), device_type="DoorSensor")
    coordinator._devices = {d.device_id: d for d in (outlet, valve, door)}
    live_in_flight = 0
    max_live_in_flight = 0
    door_read_during_live_read = False

    async def get_state(device: Device) -> dict[str, object]:
        nonlocal live_in_flight, max_live_in_flight, door_read_during_live_read
        if device.device_type == "DoorSensor":
            door_read_during_live_read = live_in_flight > 0
            return {"state": {"battery": 4, "state": "closed"}}
        live_in_flight += 1
        max_live_in_flight = max(max_live_in_flight, live_in_flight)
        await asyncio.sleep(0.01)
        live_in_flight -= 1
        return {"state": {"state": "open", "valve": "open"}}

    coordinator._client = SimpleNamespace(get_state=get_state, host="127.0.0.1")
    run_background_tasks(coordinator)

    refreshed = asyncio.run(refresh_states(coordinator))

    assert max_live_in_flight == 1
    assert door_read_during_live_read is True
    assert set(refreshed) == {outlet.device_id, valve.device_id, door.device_id}


def test_water_meter_000201_waits_for_report_age() -> None:
    """A controller that reports every few hours is not marked offline by a failed read."""
    coordinator = make_coordinator()
    device = make_device(device_type="WaterMeterController", model="YS5009-UC")
    coordinator._devices[device.device_id] = device

    async def get_state(_device: Device) -> dict[str, object]:
        raise ApiError("000201", "Cannot connect to the device", "WaterMeterController.getState")

    coordinator._client = SimpleNamespace(get_state=get_state, host="127.0.0.1")
    for hours, expected_online in ((5, True), (13, False)):
        coordinator._poll_backoff.clear()
        coordinator._states[device.device_id] = {
            "online": True,
            "lastContactAt": (datetime.now(UTC) - timedelta(hours=hours)).isoformat(),
            "state": {"valve": "open", "meter": 2886895},
        }

        refreshed = asyncio.run(refresh_states(coordinator))

        assert refreshed[device.device_id].get("online", True) is expected_online
        assert YoLocalEntity(coordinator, device).available is expected_online


def test_startup_read_failure_uses_durable_contact() -> None:
    """After a restart the cache is empty, but the saved contact keeps a valve online."""
    coordinator = make_coordinator()
    device = make_device(device_type="WaterMeterController", model="YS5009-UC")
    coordinator._devices[device.device_id] = device
    coordinator._record_contact(
        device.device_id, datetime.now(UTC) - timedelta(hours=2), "reportAt"
    )
    assert device.device_id not in coordinator._states

    async def get_state(_device: Device) -> dict[str, object]:
        raise ApiError("000201", "Cannot connect to the device", "WaterMeterController.getState")

    coordinator._client = SimpleNamespace(get_state=get_state, host="127.0.0.1")

    refreshed = asyncio.run(refresh_states(coordinator))

    assert refreshed.get(device.device_id, {}).get("online", True) is True
    assert YoLocalEntity(coordinator, device).available is True


def test_live_read_backoff_past_forty_failures_keeps_other_devices_updating(monkeypatch) -> None:
    """A device failing every read never stops the refresh for healthy devices.

    The backoff used to multiply the interval by 2 ** (failures - 1) before
    applying the cap, which overflows timedelta at the 40th failure and aborted
    every refresh from then on.
    """
    coordinator = make_coordinator()
    valve = make_device(
        device_id=make_device_id("valve"), device_type="WaterMeterController", model="YS5009-UC"
    )
    outlet = make_device(device_id=make_device_id("outlet"), device_type="Outlet", model="YS6614-UC")
    for device in (valve, outlet):
        coordinator._devices[device.device_id] = device
        coordinator._states[device.device_id] = {
            "online": True,
            "lastContactAt": datetime.now(UTC).isoformat(),
            "state": {},
        }
    now = datetime.now(UTC)
    monkeypatch.setattr("custom_components.yolocal.coordinator.dt_util.utcnow", lambda: now)

    async def no_sleep(_delay: float) -> None:
        return None

    monkeypatch.setattr("custom_components.yolocal.coordinator.asyncio.sleep", no_sleep)
    outlet_reads = 0

    async def get_state(device: Device) -> dict[str, object]:
        nonlocal outlet_reads
        if device.device_id == valve.device_id:
            raise ApiError("000201", "Cannot connect to the device", "WaterMeterController.getState")
        outlet_reads += 1
        return {"state": {"state": "open", "power": outlet_reads}}

    coordinator._client = SimpleNamespace(get_state=get_state, host="127.0.0.1")

    for _round in range(45):
        refreshed = asyncio.run(refresh_states(coordinator))
        assert refreshed[outlet.device_id]["state"]["power"] == outlet_reads
        now += timedelta(minutes=61)

    failures, until = coordinator._poll_backoff[valve.device_id]
    assert failures == 45
    assert until - now <= LIVE_READ_BACKOFF_MAX
    assert outlet_reads == 45


def test_live_read_backoff_skips_failing_device_and_resets_on_success(monkeypatch) -> None:
    """Repeated failed reads back off polling until a read succeeds again."""
    coordinator = make_coordinator()
    device = make_device(device_type="WaterMeterController", model="YS5009-UC")
    coordinator._devices[device.device_id] = device
    coordinator._states[device.device_id] = {
        "online": True,
        "lastContactAt": datetime.now(UTC).isoformat(),
        "state": {"valve": "open"},
    }
    now = datetime.now(UTC)
    monkeypatch.setattr(
        "custom_components.yolocal.coordinator.dt_util.utcnow", lambda: now
    )

    async def no_sleep(_delay: float) -> None:
        return None

    monkeypatch.setattr("custom_components.yolocal.coordinator.asyncio.sleep", no_sleep)
    calls = 0
    succeed = False

    async def get_state(_device: Device) -> dict[str, object]:
        nonlocal calls
        calls += 1
        if succeed:
            return {"state": {"valve": "open"}}
        raise ApiError("000201", "Cannot connect to the device", "WaterMeterController.getState")

    coordinator._client = SimpleNamespace(get_state=get_state, host="127.0.0.1")

    def poll_round() -> int:
        before = calls
        asyncio.run(refresh_states(coordinator))
        return calls - before

    assert poll_round() == 3  # first failure: polled again next round
    assert poll_round() == 3  # second failure: back off 10 minutes
    now += timedelta(minutes=5)
    assert poll_round() == 0
    now += timedelta(minutes=6)
    assert poll_round() == 3  # third failure: back off 20 minutes
    now += timedelta(minutes=21)
    succeed = True
    assert poll_round() == 1
    assert device.device_id not in coordinator._poll_backoff
    assert poll_round() == 1


def test_delayed_mqtt_report_does_not_make_stale_outlet_available() -> None:
    """A buffered report cannot count as fresh contact after reconnecting."""
    coordinator = make_coordinator()
    device = make_device(device_id=make_device_id("outlet"), device_type="Outlet")
    coordinator._devices[device.device_id] = device
    coordinator._states[device.device_id] = {
        "online": True,
        "lastReportedAt": (datetime.now(UTC) - timedelta(hours=13)).isoformat(),
        "state": {"power": 57, "state": "open", "watt": 0},
    }
    entity = YoLocalEntity(coordinator, device)
    assert entity.available is False

    deliver_mqtt_report(
        coordinator,
        device,
        reported_at=datetime.now(UTC) - timedelta(hours=14),
    )

    assert "lastSeenAt" not in coordinator.get_state(device.device_id)
    assert entity.available is False


def test_delayed_mqtt_report_does_not_prevent_explicit_unreachable() -> None:
    """A buffered report cannot overrule a later explicit 000201."""
    coordinator = make_coordinator()
    device = make_device(device_id=make_device_id("outlet"), device_type="Outlet")
    coordinator._devices[device.device_id] = device
    deliver_mqtt_report(
        coordinator,
        device,
        reported_at=datetime.now(UTC) - timedelta(minutes=45),
    )

    state = coordinator.get_state(device.device_id)
    assert "lastSeenAt" not in state
    assert coordinator._mark_unreachable(device.device_id, state)["online"] is False


def test_device_contact_timestamp_normalizes_naive_and_aware_values() -> None:
    """A mixed timestamp pair must be comparable in either order."""
    now = datetime.now(UTC)
    older = now - timedelta(minutes=20)
    newer = now - timedelta(minutes=1)

    assert device_contact_timestamp(
        {
            "lastSeenAt": older.replace(tzinfo=None).isoformat(),
            "lastReportedAt": newer.isoformat(),
        }
    ) == newer
    assert device_contact_timestamp(
        {
            "lastSeenAt": older.isoformat(),
            "lastReportedAt": newer.replace(tzinfo=None).isoformat(),
        }
    ) == newer


def test_entity_availability_accepts_naive_report_time() -> None:
    """An offset-free report time must not crash availability checks."""
    coordinator = make_coordinator()
    device = make_device(device_type="Outlet")
    coordinator._states[device.device_id] = {
        "online": True,
        "lastReportedAt": (
            datetime.now(UTC) - timedelta(minutes=5)
        ).replace(tzinfo=None).isoformat(),
    }
    entity = YoLocalEntity(coordinator, device)

    assert entity.available is True

    coordinator._states[device.device_id]["lastReportedAt"] = (
        datetime.now(UTC) - timedelta(hours=13)
    ).replace(tzinfo=None).isoformat()
    assert entity.available is False


def test_naive_report_time_does_not_abort_multi_device_refresh() -> None:
    """One unreachable device with a naive timestamp must not lose other polls."""
    coordinator = make_coordinator()
    unreachable = make_device(device_id=make_device_id("unreachable"), device_type="Outlet")
    reachable = make_device(device_id=make_device_id("reachable"), device_type="Outlet")
    coordinator._devices = {
        unreachable.device_id: unreachable,
        reachable.device_id: reachable,
    }
    coordinator._states[unreachable.device_id] = {
        "online": True,
        "lastReportedAt": (
            datetime.now(UTC) - timedelta(minutes=45)
        ).replace(tzinfo=None).isoformat(),
    }

    async def get_state(device: Device) -> dict[str, object]:
        if device.device_id == unreachable.device_id:
            raise ApiError("000201", "Cannot connect to the device", "Outlet.getState")
        return {"reportAt": datetime.now(UTC).isoformat(), "state": {"power": 57}}

    coordinator._client = SimpleNamespace(get_state=get_state, host="127.0.0.1")

    refreshed = asyncio.run(refresh_states(coordinator))

    assert refreshed[unreachable.device_id]["online"] is False
    assert refreshed[reachable.device_id]["state"]["power"] == 57


def test_thsensor_cached_offline_snapshot_waits_for_twelve_hour_report_age() -> None:
    """A successful cached read must not declare a sleeping sensor dead."""
    coordinator = make_coordinator()
    device = make_device(device_type="THSensor", model="YS8015-UC")
    coordinator._devices[device.device_id] = device
    report_at = (datetime.now(UTC) - timedelta(hours=3)).isoformat()
    coordinator._states[device.device_id] = {
        "online": True,
        "reportAt": report_at,
        "lastReportedAt": report_at,
        "state": {"battery": 3, "temperature": 21},
    }

    async def get_state(_device: Device) -> dict[str, object]:
        return {
            "online": False,
            "reportAt": report_at,
            "state": {"battery": 3, "temperature": 21},
        }

    coordinator._client = SimpleNamespace(get_state=get_state, host="127.0.0.1")

    asyncio.run(coordinator._async_update_data())

    assert coordinator.get_state(device.device_id)["online"] is True
    assert YoLocalEntity(coordinator, device).available is True
    assert YoLocalBatterySensor(coordinator, device).native_value == 75


def test_thsensor_startup_uses_recent_cached_report_despite_offline_flag() -> None:
    """A cold start may use a recent device report from a cached HTTP payload."""
    coordinator = make_coordinator()
    device = make_device(device_type="THSensor", model="YS8015-UC")
    coordinator._devices[device.device_id] = device
    report_at = (datetime.now(UTC) - timedelta(hours=3)).isoformat()

    async def get_state(_device: Device) -> dict[str, object]:
        return {
            "online": False,
            "reportAt": report_at,
            "state": {"battery": 3, "temperature": 21},
        }

    coordinator._client = SimpleNamespace(get_state=get_state, host="127.0.0.1")

    asyncio.run(coordinator._async_update_data())

    assert coordinator.get_state(device.device_id)["online"] is True
    assert YoLocalEntity(coordinator, device).available is True
    assert YoLocalBatterySensor(coordinator, device).native_value == 75


def test_thsensor_000201_forces_offline_even_with_recent_report() -> None:
    """An explicit 000201 remains an offline signal for a battery device."""
    coordinator = make_coordinator()
    device = make_device(device_type="THSensor", model="YS8015-UC")
    coordinator._devices[device.device_id] = device
    report_at = (datetime.now(UTC) - timedelta(hours=3)).isoformat()
    state = {
        "online": True,
        "reportAt": report_at,
        "lastReportedAt": report_at,
        "state": {"battery": 3, "temperature": 21},
    }

    assert coordinator._mark_unreachable(device.device_id, state)["online"] is False


def test_thsensor_000201_stays_offline_until_new_radio_report() -> None:
    """A later hub heartbeat cannot undo an explicit unreachable result."""
    coordinator = make_coordinator()
    device = make_device(device_type="THSensor", model="YS8015-UC")
    coordinator._devices[device.device_id] = device
    report_at = (datetime.now(UTC) - timedelta(hours=3)).isoformat()
    coordinator._states[device.device_id] = coordinator._mark_unreachable(
        device.device_id,
        {
            "online": True,
            "reportAt": report_at,
            "lastReportedAt": report_at,
            "state": {"battery": 3, "temperature": 21},
        },
    )
    coordinator._battery_device_ids.add(device.device_id)
    coordinator._on_device_event(
        DeviceEvent.from_payload(
            {
                "deviceId": device.device_id,
                "event": "THSensor.Report",
                "time": int(datetime.now(UTC).timestamp() * 1000),
                "data": {"reportAt": report_at},
            }
        )
    )
    assert coordinator.get_state(device.device_id)["online"] is False
    assert YoLocalBatterySensor(coordinator, device).native_value == 0

    coordinator._on_device_event(
        DeviceEvent.from_payload(
            {
                "deviceId": device.device_id,
                "event": "THSensor.Report",
                "time": int(datetime.now(UTC).timestamp() * 1000),
                "data": {"reportAt": datetime.now(UTC).isoformat()},
            }
        )
    )
    assert coordinator.get_state(device.device_id)["online"] is True
    assert YoLocalBatterySensor(coordinator, device).native_value == 75


def test_thsensor_mqtt_envelope_does_not_extend_radio_contact() -> None:
    """A half-hourly hub packet cannot hide a thirteen-hour-old report."""
    coordinator = make_coordinator()
    device = make_device(device_type="THSensor", model="YS8015-UC")
    coordinator._devices[device.device_id] = device
    report_at = (datetime.now(UTC) - timedelta(hours=13)).isoformat()
    coordinator._states[device.device_id] = {
        "online": True,
        "reportAt": report_at,
        "lastReportedAt": report_at,
        "state": {"battery": 3, "temperature": 21},
    }
    coordinator._on_device_event(
        DeviceEvent.from_payload(
            {
                "deviceId": device.device_id,
                "event": "THSensor.Report",
                "time": int(datetime.now(UTC).timestamp() * 1000),
                "data": {"reportAt": report_at},
            }
        )
    )

    assert YoLocalEntity(coordinator, device).available is False
    assert YoLocalBatterySensor(coordinator, device).native_value == 0


def test_older_mqtt_report_cannot_roll_back_radio_contact() -> None:
    """A buffered packet with an older reportAt cannot replace live state."""
    coordinator = make_coordinator()
    device = make_device(device_type="THSensor", model="YS8015-UC")
    coordinator._devices[device.device_id] = device
    current = (datetime.now(UTC) - timedelta(minutes=1)).isoformat()
    old = (datetime.now(UTC) - timedelta(hours=13)).isoformat()
    coordinator._states[device.device_id] = {
        "online": True,
        "reportAt": current,
        "lastReportedAt": current,
        "state": {"battery": 3, "temperature": 22},
    }
    coordinator._on_device_event(
        DeviceEvent.from_payload(
            {
                "deviceId": device.device_id,
                "event": "THSensor.Report",
                "time": int(datetime.now(UTC).timestamp() * 1000),
                "data": {"reportAt": old, "temperature": 21},
            }
        )
    )

    assert coordinator.get_state(device.device_id)["reportAt"] == current
    assert coordinator.get_state(device.device_id)["state"]["temperature"] == 22
    assert YoLocalEntity(coordinator, device).available is True


def test_thsensor_newer_http_report_recovers_from_missed_mqtt_report() -> None:
    """Compare the device report clock, not the newer MQTT envelope clock."""
    coordinator = make_coordinator()
    device = make_device(device_type="THSensor", model="YS8015-UC")
    coordinator._devices[device.device_id] = device
    old_report = datetime.now(UTC) - timedelta(hours=4)
    new_report = datetime.now(UTC) - timedelta(hours=1)
    coordinator._states[device.device_id] = {
        "online": True,
        "reportAt": old_report.isoformat(),
        "lastReportedAt": datetime.now(UTC).isoformat(),
        "state": {"battery": 3, "temperature": 21},
    }

    async def get_state(_device: Device) -> dict[str, object]:
        return {
            "online": True,
            "reportAt": new_report.isoformat(),
            "state": {"battery": 3, "temperature": 22},
        }

    coordinator._client = SimpleNamespace(get_state=get_state, host="127.0.0.1")

    asyncio.run(coordinator._async_update_data())

    assert coordinator.get_state(device.device_id)["state"]["temperature"] == 22


def test_thsensor_newer_http_report_clears_000201_despite_later_mqtt_envelope() -> None:
    """The device report clock wins over an unrelated MQTT receipt clock."""
    coordinator = make_coordinator()
    device = make_device(device_type="THSensor", model="YS8015-UC")
    coordinator._devices[device.device_id] = device
    old_report = datetime.now(UTC) - timedelta(hours=4)
    new_report = datetime.now(UTC) - timedelta(hours=1)
    receipt = datetime.now(UTC) - timedelta(minutes=1)
    coordinator._states[device.device_id] = {
        "online": False,
        "reportAt": old_report.isoformat(),
        "lastReportedAt": receipt.isoformat(),
        "lastSeenAt": receipt.isoformat(),
        "state": {"battery": 3, "temperature": 21},
    }

    async def get_state(_device: Device) -> dict[str, object]:
        return {
            "online": True,
            "reportAt": new_report.isoformat(),
            "state": {"battery": 3, "temperature": 22},
        }

    coordinator._client = SimpleNamespace(get_state=get_state, host="127.0.0.1")

    asyncio.run(coordinator._async_update_data())

    assert coordinator.get_state(device.device_id)["online"] is True
    assert coordinator.get_state(device.device_id)["state"]["temperature"] == 22


def test_replayed_mqtt_event_cannot_revive_battery_device() -> None:
    """A replay with the same msgid stays ignored beyond fast de-duplication."""
    coordinator = make_coordinator()
    device = make_device(device_type="WaterMeterController", model="YS5009-UC")
    coordinator._devices[device.device_id] = device
    payload = {
        "deviceId": device.device_id,
        "event": "WaterMeterController.StatusChange",
        "msgid": "replayed-water-meter-event",
        "time": int(datetime.now(UTC).timestamp() * 1000),
        "data": {"state": {"valve": "open"}, "battery": 4},
    }
    coordinator._on_device_event(DeviceEvent.from_payload(payload))
    first_contact = coordinator.get_state(device.device_id)["lastContactAt"]
    coordinator._states[device.device_id]["online"] = False
    coordinator._recent_mqtt_events.clear()
    payload["time"] = int(datetime.now(UTC).timestamp() * 1000) + 1

    coordinator._on_device_event(DeviceEvent.from_payload(payload))

    state = coordinator.get_state(device.device_id)
    assert state["online"] is False
    assert state["lastContactAt"] == first_contact


def test_contact_ledger_survives_restart_and_rejects_replayed_event() -> None:
    """The durable ledger prevents a replay from reviving a reloaded entry."""
    coordinator = make_coordinator()
    coordinator._contact_store_enabled = True
    device = make_device(device_type="WaterMeterController", model="YS5009-UC")
    coordinator._devices[device.device_id] = device
    payload = {
        "deviceId": device.device_id,
        "event": "WaterMeterController.StatusChange",
        "msgid": "restart-water-meter-event",
        "time": int(datetime.now(UTC).timestamp() * 1000),
        "data": {"state": {"valve": "open"}, "battery": 4},
    }
    coordinator._on_device_event(DeviceEvent.from_payload(payload))
    saved = coordinator._contact_store_data()

    restored = make_coordinator()
    restored._devices[device.device_id] = device
    restored._contact_store.data = saved
    asyncio.run(restored._async_load_contact_state())
    restored._states[device.device_id] = restored._apply_contact_record(
        device.device_id,
        {"online": False, "state": {"battery": 4, "valve": "close"}},
    )
    restored._on_device_event(DeviceEvent.from_payload(payload))

    assert restored.get_state(device.device_id)["online"] is False


def test_unsupported_contact_store_version_disables_persistence() -> None:
    """A version mismatch warns and stops saving instead of blocking startup."""
    coordinator = make_coordinator()
    device = make_device(device_type="WaterMeterController", model="YS5009-UC")
    coordinator._devices[device.device_id] = device
    coordinator._on_device_event(
        DeviceEvent.from_payload(
            {
                "deviceId": device.device_id,
                "event": "WaterMeterController.StatusChange",
                "msgid": "old-version-water-meter-event",
                "time": int(datetime.now(UTC).timestamp() * 1000),
                "data": {"state": {"valve": "open"}, "battery": 4},
            }
        )
    )
    saved = coordinator._contact_store_data()

    restored = make_coordinator()
    restored._devices[device.device_id] = device
    restored._contact_store.data = saved
    restored._contact_store.stored_version = CONTACT_STORE_VERSION - 1
    asyncio.run(restored._async_load_contact_state())

    assert restored._contact_store_enabled is False

    restored._on_device_event(
        DeviceEvent.from_payload(
            {
                "deviceId": device.device_id,
                "event": "WaterMeterController.StatusChange",
                "msgid": "old-version-second-event",
                "time": int(datetime.now(UTC).timestamp() * 1000) + 1000,
                "data": {"state": {"valve": "close"}, "battery": 4},
            }
        )
    )

    # The unreadable ledger is left alone rather than overwritten with a partial one.
    assert restored._contact_store.data == saved

"""State normalization, merging, and coordinator polling."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from yolink_test_helpers import (
    make_coordinator,
    make_device,
    make_device_id,
    refresh_states,
)

from custom_components.yolocal.api.client import ApiError
from custom_components.yolocal.api.device import Device
from custom_components.yolocal.api.mqtt import DeviceEvent
from custom_components.yolocal.entity import YoLocalEntity


def test_merge_nested_state_covers_all_shapes() -> None:
    """Nested state merge should preserve prior detail across payload shapes."""
    coordinator = make_coordinator()

    assert coordinator._merge_nested_state({"battery": 4}, {"state": "alert"}) == {
        "battery": 4,
        "state": "alert",
    }
    assert coordinator._merge_nested_state("open", {"state": "closed"}) == {
        "state": "closed"
    }
    assert coordinator._merge_nested_state({"battery": 4}, {"humidity": 61}) == {
        "battery": 4,
        "humidity": 61,
    }
    assert coordinator._merge_nested_state({"battery": 4}, None) is None


def test_merge_device_state_preserves_existing_nested_fields() -> None:
    """Non-TH devices should deep-merge nested `state` payloads."""
    coordinator = make_coordinator()
    device_id = make_device_id("door")
    coordinator._devices[device_id] = make_device(
        device_id=device_id,
        device_type="DoorSensor",
    )
    coordinator._states[device_id] = {
        "online": True,
        "state": {"battery": 4, "state": "open"},
    }

    merged = coordinator._merge_device_state(
        device_id,
        {"state": {"state": "closed"}, "lastReportedAt": "2026-03-09T12:00:00+00:00"},
    )

    assert merged["online"] is True
    assert merged["lastReportedAt"] == "2026-03-09T12:00:00+00:00"
    assert merged["state"] == {"battery": 4, "state": "closed"}


def test_merge_device_state_folds_flat_battery_into_nested_state() -> None:
    """Non-TH MQTT diagnostics should be folded into canonical nested state."""
    coordinator = make_coordinator()
    device_id = make_device_id("motion-flat")
    coordinator._devices[device_id] = make_device(
        device_id=device_id,
        device_type="MotionSensor",
    )
    coordinator._states[device_id] = {
        "online": True,
        "state": {"battery": 2, "state": "normal"},
    }

    merged = coordinator._merge_device_state(
        device_id,
        {
            "state": "alert",
            "battery": 4,
            "lastReportedAt": "2026-03-09T12:00:00+00:00",
        },
    )

    assert merged["state"]["state"] == "alert"
    assert merged["state"]["battery"] == 4
    assert "battery" not in merged


def test_merge_device_state_revives_offline_device_on_fresh_report() -> None:
    """A new report should bring a device back online even without an `online` field."""
    coordinator = make_coordinator()
    device_id = make_device_id("motion")
    coordinator._devices[device_id] = make_device(
        device_id=device_id,
        device_type="MotionSensor",
    )
    coordinator._states[device_id] = {
        "online": False,
        "lastReportedAt": "2026-03-08T12:00:00+00:00",
        "state": {"battery": 1, "state": "normal"},
    }

    merged = coordinator._merge_device_state(
        device_id,
        {
            "lastReportedAt": "2026-03-09T12:00:00+00:00",
            "state": {"battery": 4},
        },
    )

    assert merged["online"] is True
    assert merged["state"] == {"battery": 4, "state": "normal"}


def test_merge_thsensor_state_preserves_diagnostics_and_ignores_empty_updates() -> None:
    """TH events should retain cached diagnostics and skip empty sentinel updates."""
    coordinator = make_coordinator()
    device_id = make_device_id("th")
    coordinator._devices[device_id] = make_device(
        device_id=device_id,
        device_type="THSensor",
    )
    coordinator._states[device_id] = {
        "version": "old-top-level",
        "state": {
            "battery": 4,
            "version": "1.0.0",
            "temperature": 21.5,
            "humidity": 48,
        },
    }

    merged = coordinator._merge_thsensor_state(
        device_id,
        {
            "temperature": None,
            "humidity": 52,
            "mode": None,
            "lastReportedAt": "2026-03-09T12:00:00+00:00",
            "state": {"battery": 3},
        },
    )

    assert merged["lastReportedAt"] == "2026-03-09T12:00:00+00:00"
    assert merged["state"]["battery"] == 3
    assert merged["state"]["humidity"] == 52
    assert merged["state"]["temperature"] == 21.5
    assert merged["state"]["version"] == "1.0.0"
    assert "lastReportedAt" not in merged["state"]


def test_merge_thsensor_state_revives_offline_device_on_fresh_report() -> None:
    """TH reports should also restore availability when the hub omits `online`."""
    coordinator = make_coordinator()
    device_id = make_device_id("th-revive")
    coordinator._devices[device_id] = make_device(
        device_id=device_id,
        device_type="THSensor",
    )
    coordinator._states[device_id] = {
        "online": False,
        "lastReportedAt": "2026-03-08T12:00:00+00:00",
        "state": {"temperature": 21.5, "humidity": 48},
    }

    merged = coordinator._merge_thsensor_state(
        device_id,
        {
            "lastReportedAt": "2026-03-09T12:00:00+00:00",
            "humidity": 52,
        },
    )

    assert merged["online"] is True
    assert merged["state"]["temperature"] == 21.5
    assert merged["state"]["humidity"] == 52


def test_merge_device_state_strips_inaccurate_battery_type() -> None:
    """Battery type should not be retained in cached state."""
    coordinator = make_coordinator()
    device_id = make_device_id("motion")
    coordinator._devices[device_id] = make_device(
        device_id=device_id,
        device_type="MotionSensor",
    )
    coordinator._states[device_id] = {
        "state": {
            "battery": 4,
            "batteryType": "Li",
            "state": "normal",
        }
    }

    merged = coordinator._merge_device_state(
        device_id,
        {
            "online": True,
            "state": {
                "battery": 4,
                "batteryType": "Li",
                "state": "alert",
            },
        },
    )

    assert "batteryType" not in merged
    assert "batteryType" not in merged["state"]
    assert merged["state"]["state"] == "alert"


def test_normalize_mqtt_event_wraps_flat_state_in_http_shape() -> None:
    """Flat MQTT payloads should be normalized to nested HTTP-like state."""
    coordinator = make_coordinator()
    device = make_device(device_id=make_device_id("door"), device_type="DoorSensor")

    normalized = coordinator._normalize_mqtt_event(
        device,
        {
            "state": "open",
            "battery": 3,
            "version": "0420",
            "lastReportedAt": "2026-03-09T12:00:00+00:00",
        },
    )

    assert normalized["lastReportedAt"] == "2026-03-09T12:00:00+00:00"
    assert normalized["state"] == {
        "battery": 3,
        "state": "open",
        "version": "0420",
    }


def test_normalize_mqtt_event_skips_empty_th_overwrites() -> None:
    """TH MQTT normalization should avoid overwriting real values with sentinels."""
    coordinator = make_coordinator()
    device = make_device(device_id=make_device_id("th-normalize"), device_type="THSensor")

    normalized = coordinator._normalize_mqtt_event(
        device,
        {
            "state": "normal",
            "temperature": None,
            "humidity": 52,
            "mode": None,
            "version": "1.0.0",
        },
    )

    assert normalized["state"] == {
        "humidity": 52,
        "state": "normal",
        "version": "1.0.0",
    }


def test_state_value_prefers_nested_with_top_level_fallback() -> None:
    """Entity helper should prefer nested state and only fall back when requested."""
    coordinator = make_coordinator()
    device = make_device()
    coordinator._states[device.device_id] = {
        "version": "top",
        "state": {"version": "nested"},
    }
    entity = YoLocalEntity(coordinator, device)

    assert entity.state_value("version") == "nested"
    assert entity.state_value("missing") is None
    assert entity.state_value("version", fallback=True) == "nested"
    assert entity.state_value("other", fallback=True) is None

    coordinator._states[device.device_id] = {"version": "top"}
    assert entity.state_value("version", fallback=True) == "top"


def test_async_update_data_refreshes_battery_from_hub_state() -> None:
    """Scheduled refresh should update diagnostic fields like battery."""
    coordinator = make_coordinator()
    device = make_device(device_id=make_device_id("refresh"), device_type="DoorSensor")
    coordinator._devices[device.device_id] = device
    coordinator._states[device.device_id] = {
        "online": True,
        "state": {"battery": 1, "state": "closed"},
    }

    async def get_state(_device: Device) -> dict[str, object]:
        return {
            "reportAt": "2026-03-09T12:00:00+00:00",
            "state": {"battery": 4},
        }

    coordinator._client = SimpleNamespace(get_state=get_state, host="127.0.0.1")

    refreshed = asyncio.run(coordinator._async_update_data())

    assert refreshed[device.device_id]["lastReportedAt"] == "2026-03-09T12:00:00+00:00"
    assert refreshed[device.device_id]["state"] == {"battery": 4, "state": "closed"}
    assert coordinator._states[device.device_id]["state"]["battery"] == 4


def test_async_update_data_keeps_old_state_when_refresh_fails() -> None:
    """A failed per-device refresh should not drop the cached state."""
    coordinator = make_coordinator()
    device = make_device(device_id=make_device_id("refresh-fail"), device_type="DoorSensor")
    coordinator._devices[device.device_id] = device
    coordinator._states[device.device_id] = {
        "online": True,
        "state": {"battery": 2, "state": "open"},
    }

    async def get_state(_device: Device) -> dict[str, object]:
        raise RuntimeError("boom")

    coordinator._client = SimpleNamespace(get_state=get_state, host="127.0.0.1")

    refreshed = asyncio.run(coordinator._async_update_data())

    assert refreshed[device.device_id] == coordinator._states[device.device_id]
    assert refreshed[device.device_id]["state"]["battery"] == 2


def test_async_update_data_stale_getstate_cannot_revive_offline_device() -> None:
    """An older getState snapshot never restores availability, contact or not.

    The hub serves cached getState results, so an ``online`` flag in a snapshot
    that predates the cached report is as stale as the rest of the payload.
    """
    coordinator = make_coordinator()
    device = make_device(device_id=make_device_id("outlet"), device_type="Outlet")
    coordinator._devices[device.device_id] = device
    coordinator._states[device.device_id] = {
        "online": False,
        "lastSeenAt": datetime.now(UTC).isoformat(),
        "lastReportedAt": "2026-10-13T13:58:46+00:00",
        "state": {"power": 57, "state": "open", "watt": 0},
    }

    async def get_state(_device: Device) -> dict[str, object]:
        return {
            "online": True,
            "reportAt": "2026-10-13T12:41:32Z",
            "state": {"power": 99, "state": "closed", "watt": 0},
        }

    coordinator._client = SimpleNamespace(get_state=get_state, host="127.0.0.1")

    refreshed = asyncio.run(refresh_states(coordinator))

    assert refreshed[device.device_id]["online"] is False
    assert refreshed[device.device_id]["state"]["power"] == 57
    assert YoLocalEntity(coordinator, device).available is False


def test_async_update_data_old_snapshot_is_not_device_contact() -> None:
    """A hub-cached getState reply must not pass itself off as a live report.

    Polling stamps nothing: only a device-originated MQTT delivery counts as
    ``lastSeenAt``. Otherwise a device that died days ago would look recently
    seen and dodge both the contact grace and the 12-hour stale-report rule.
    """
    coordinator = make_coordinator()
    device = make_device(device_id=make_device_id("outlet"), device_type="Outlet")
    coordinator._devices[device.device_id] = device
    old = (datetime.now(UTC) - timedelta(hours=13)).isoformat()

    async def get_state(_device: Device) -> dict[str, object]:
        return {
            "online": True,
            "reportAt": old,
            "state": {"power": 57, "state": "open", "watt": 0},
        }

    coordinator._client = SimpleNamespace(get_state=get_state, host="127.0.0.1")

    asyncio.run(refresh_states(coordinator))

    state = coordinator.get_state(device.device_id)
    assert "lastSeenAt" not in state
    assert state["lastReportedAt"] == old
    assert state["online"] is True
    assert YoLocalEntity(coordinator, device).available is False


def test_async_update_data_keeps_online_when_retry_succeeds() -> None:
    """A transient getState failure should not mark offline if a retry succeeds."""
    coordinator = make_coordinator()
    device = make_device(device_id=make_device_id("outlet-retry"), device_type="Outlet")
    coordinator._devices[device.device_id] = device
    coordinator._states[device.device_id] = {
        "online": True,
        "state": {"power": 57, "state": "open", "watt": 0},
    }
    calls = 0

    async def get_state(_device: Device) -> dict[str, object]:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise ApiError("000201", "Cannot connect to the device", "Outlet.getState")
        return {"state": {"power": 58, "state": "open", "watt": 0}}

    coordinator._client = SimpleNamespace(get_state=get_state, host="127.0.0.1")

    refreshed = asyncio.run(refresh_states(coordinator))

    assert calls == 2
    assert refreshed[device.device_id].get("online", True) is True
    assert refreshed[device.device_id]["state"]["power"] == 58


def test_async_update_data_keeps_already_offline_device_offline() -> None:
    """Repeated getState failures should not republish a changed state when already offline."""
    coordinator = make_coordinator()
    device = make_device(device_id=make_device_id("outlet-offline"), device_type="Outlet")
    coordinator._devices[device.device_id] = device
    cached_state = {
        "online": False,
        "state": {"power": 57, "state": "open", "watt": 0},
    }
    coordinator._states[device.device_id] = cached_state

    async def get_state(_device: Device) -> dict[str, object]:
        raise ApiError("000201", "Cannot connect to the device", "Outlet.getState")

    coordinator._client = SimpleNamespace(get_state=get_state, host="127.0.0.1")

    refreshed = asyncio.run(refresh_states(coordinator))

    assert refreshed[device.device_id] is cached_state


def test_http_success_marks_unreachable_device_online() -> None:
    """Successful getState should restore availability even without lastReportedAt."""
    coordinator = make_coordinator()
    device = make_device(device_id=make_device_id("outlet-back"), device_type="Outlet")
    coordinator._devices[device.device_id] = device
    coordinator._states[device.device_id] = {
        "online": False,
        "state": {"power": 0, "state": "open", "watt": 0},
    }

    async def get_state(_device: Device) -> dict[str, object]:
        return {"state": {"power": 58, "state": "closed", "watt": 0}}

    coordinator._client = SimpleNamespace(get_state=get_state, host="127.0.0.1")

    refreshed = asyncio.run(refresh_states(coordinator))

    assert refreshed[device.device_id]["online"] is True
    assert refreshed[device.device_id]["state"]["power"] == 58


def test_async_update_data_polls_even_for_recent_report() -> None:
    """Periodic refresh should poll even when MQTT reported recently."""
    coordinator = make_coordinator()
    device = make_device(device_id=make_device_id("recent"), device_type="DoorSensor")
    coordinator._devices[device.device_id] = device
    fresh = datetime.now(UTC) - timedelta(minutes=5)
    coordinator._states[device.device_id] = {
        "online": True,
        "lastReportedAt": fresh.isoformat(),
        "state": {"battery": 3, "state": "closed"},
    }

    calls: list[str] = []

    async def get_state(_device: Device) -> dict[str, object]:
        calls.append("called")
        return {"state": {"battery": 4}}

    coordinator._client = SimpleNamespace(get_state=get_state, host="127.0.0.1")

    refreshed = asyncio.run(coordinator._async_update_data())

    assert calls == ["called"]
    assert refreshed[device.device_id]["state"]["battery"] == 4


def test_async_update_data_polls_when_report_is_old() -> None:
    """Old reports should still trigger repair polling."""
    coordinator = make_coordinator()
    device = make_device(device_id=make_device_id("old"), device_type="DoorSensor")
    coordinator._devices[device.device_id] = device
    stale = datetime.now(UTC) - timedelta(minutes=11)
    coordinator._states[device.device_id] = {
        "online": True,
        "lastReportedAt": stale.isoformat(),
        "state": {"battery": 1, "state": "closed"},
    }

    calls: list[str] = []

    async def get_state(_device: Device) -> dict[str, object]:
        calls.append("called")
        return {
            "reportAt": datetime.now(UTC).isoformat(),
            "state": {"battery": 4},
        }

    coordinator._client = SimpleNamespace(get_state=get_state, host="127.0.0.1")

    refreshed = asyncio.run(coordinator._async_update_data())

    assert calls == ["called"]
    assert refreshed[device.device_id]["state"]["battery"] == 4


def test_async_update_data_refreshes_devices_concurrently() -> None:
    """State polling should not serialize startup across every device."""
    coordinator = make_coordinator()
    first = make_device(device_id=make_device_id("first"), device_type="DoorSensor")
    second = make_device(device_id=make_device_id("second"), device_type="DoorSensor")
    coordinator._devices = {
        first.device_id: first,
        second.device_id: second,
    }

    async def run_refresh() -> dict[str, dict[str, object]]:
        started: list[str] = []
        both_started = asyncio.Event()

        async def get_state(device: Device) -> dict[str, object]:
            started.append(device.device_id)
            if len(started) == 2:
                both_started.set()
            await both_started.wait()
            return {"state": {"battery": 4}}

        coordinator._client = SimpleNamespace(get_state=get_state, host="127.0.0.1")
        return await asyncio.wait_for(coordinator._async_update_data(), timeout=1)

    refreshed = asyncio.run(run_refresh())

    assert refreshed[first.device_id]["state"]["battery"] == 4
    assert refreshed[second.device_id]["state"]["battery"] == 4


def test_async_update_data_merges_http_results_with_current_state() -> None:
    """HTTP refresh completion should not discard MQTT updates from the same window."""
    coordinator = make_coordinator()
    device = make_device(device_id=make_device_id("race"), device_type="DoorSensor")
    coordinator._devices[device.device_id] = device
    coordinator._states[device.device_id] = {
        "state": {"battery": 2, "state": "closed"},
    }

    async def get_state(_device: Device) -> dict[str, object]:
        coordinator._states[device.device_id] = {
            "state": {"battery": 2, "state": "open"},
            "lastReportedAt": "2026-03-09T12:00:00+00:00",
        }
        return {"state": {"battery": 4}}

    coordinator._client = SimpleNamespace(get_state=get_state, host="127.0.0.1")

    refreshed = asyncio.run(coordinator._async_update_data())

    assert refreshed[device.device_id]["state"] == {"battery": 4, "state": "open"}
    assert (
        refreshed[device.device_id]["lastReportedAt"]
        == "2026-03-09T12:00:00+00:00"
    )


def test_async_update_data_ignores_getstate_older_than_mqtt_report() -> None:
    """A lagging getState must not revert a newer MQTT report (2026-10-13 gate)."""
    coordinator = make_coordinator()
    device = make_device(device_id=make_device_id("gate"), device_type="DoorSensor")
    coordinator._devices[device.device_id] = device
    coordinator._states[device.device_id] = {
        "online": True,
        "reportAt": "2026-10-13T12:41:32.994Z",
        "lastReportedAt": "2026-10-13T13:58:46.425000+00:00",
        "state": {"battery": 4, "state": "open"},
    }

    async def get_state(_device: Device) -> dict[str, object]:
        return {
            "online": True,
            "reportAt": "2026-10-13T12:41:32.994Z",
            "state": {"battery": 4, "state": "closed"},
        }

    coordinator._client = SimpleNamespace(get_state=get_state, host="127.0.0.1")

    refreshed = asyncio.run(coordinator._async_update_data())

    assert refreshed[device.device_id]["state"]["state"] == "open"
    assert (
        refreshed[device.device_id]["lastReportedAt"]
        == "2026-10-13T13:58:46.425000+00:00"
    )


def _run_stale_availability_case(
    cached_online: bool, polled_online: bool
) -> tuple[dict[str, object], dict[str, object]]:
    """Poll a stale getState with the given online flags and return the result."""
    coordinator = make_coordinator()
    device = make_device(device_id=make_device_id("gate"), device_type="DoorSensor")
    coordinator._devices[device.device_id] = device
    cached = {
        "online": cached_online,
        "lastReportedAt": "2026-10-13T13:58:46+00:00",
        "state": {"state": "open"},
    }
    coordinator._states[device.device_id] = dict(cached)

    async def get_state(_device: Device) -> dict[str, object]:
        return {
            "online": polled_online,
            "reportAt": "2026-10-13T12:41:32Z",
            "state": {"state": "closed"},
        }

    coordinator._client = SimpleNamespace(get_state=get_state, host="127.0.0.1")

    refreshed = asyncio.run(coordinator._async_update_data())

    return cached, refreshed[device.device_id]


def test_async_update_data_stale_getstate_online_true_leaves_cache() -> None:
    """A stale online=True snapshot must not restore an offline device."""
    cached, refreshed = _run_stale_availability_case(False, True)

    assert refreshed == cached


def test_async_update_data_stale_getstate_online_false_leaves_cache() -> None:
    """A stale online=False snapshot must not mark a fresher device unavailable."""
    cached, refreshed = _run_stale_availability_case(True, False)

    assert refreshed == cached


def test_ignored_offline_getstate_logs_clocks_once_without_payload(caplog) -> None:
    """Passive diagnostics distinguish device reportAt from MQTT envelope time."""
    coordinator = make_coordinator()
    device = make_device(device_type="THSensor", model="YS8015-UC")
    coordinator._devices[device.device_id] = device
    report_at = (datetime.now(UTC) - timedelta(hours=3)).isoformat()
    coordinator._on_device_event(
        DeviceEvent.from_payload(
            {
                "deviceId": device.device_id,
                "event": "report",
                "time": int(datetime.now(UTC).timestamp() * 1000),
                "data": {"reportAt": report_at, "state": {"battery": 3}},
            }
        )
    )

    async def get_state(_device: Device) -> dict[str, object]:
        return {
            "online": False,
            "reportAt": report_at,
                "state": {"battery": 3, "client_secret": "private-payload-secret"},
        }

    coordinator._client = SimpleNamespace(get_state=get_state, host="127.0.0.1")
    caplog.set_level(logging.WARNING, logger="custom_components.yolocal.coordinator")

    asyncio.run(coordinator._async_update_data())
    asyncio.run(coordinator._async_update_data())

    assert coordinator.get_state(device.device_id)["online"] is True
    assert caplog.text.count("YoLink ignored getState online=False") == 1
    assert f"reportAt={datetime.fromisoformat(report_at).isoformat()}" in caplog.text
    assert f"cached_reportAt={datetime.fromisoformat(report_at).isoformat()}" in caplog.text
    assert "cached_lastReportedAt=<missing>" in caplog.text
    assert "private-payload-secret" not in caplog.text


def test_async_update_data_equal_report_getstate_restores_online() -> None:
    """A getState with the same reportAt as the cache is current and merges."""
    coordinator = make_coordinator()
    device = make_device(device_id=make_device_id("gate"), device_type="DoorSensor")
    coordinator._devices[device.device_id] = device
    coordinator._states[device.device_id] = {
        "online": False,
        "lastReportedAt": "2026-10-13T13:58:46+00:00",
        "state": {"state": "open"},
    }

    async def get_state(_device: Device) -> dict[str, object]:
        return {
            "online": True,
            "reportAt": "2026-10-13T13:58:46Z",
            "state": {"state": "open"},
        }

    coordinator._client = SimpleNamespace(get_state=get_state, host="127.0.0.1")

    refreshed = asyncio.run(coordinator._async_update_data())

    assert refreshed[device.device_id]["online"] is True


def test_async_update_data_applies_newer_getstate() -> None:
    """A getState reported after the cached state should still be merged."""
    coordinator = make_coordinator()
    device = make_device(device_id=make_device_id("gate"), device_type="DoorSensor")
    coordinator._devices[device.device_id] = device
    coordinator._states[device.device_id] = {
        "lastReportedAt": "2026-10-13T13:58:46+00:00",
        "state": {"state": "open"},
    }

    async def get_state(_device: Device) -> dict[str, object]:
        return {"reportAt": "2026-10-13T14:10:00Z", "state": {"state": "closed"}}

    coordinator._client = SimpleNamespace(get_state=get_state, host="127.0.0.1")

    refreshed = asyncio.run(coordinator._async_update_data())

    assert refreshed[device.device_id]["state"]["state"] == "closed"
    assert refreshed[device.device_id]["lastReportedAt"] == "2026-10-13T14:10:00Z"


def test_async_setup_defers_initial_data_publication() -> None:
    """Initial setup should leave state polling to the first coordinator refresh."""
    coordinator = make_coordinator()
    device = make_device(device_id=make_device_id("setup"), device_type="DoorSensor")
    get_state_calls: list[str] = []

    async def get_devices() -> list[Device]:
        return [device]

    async def get_state(_device: Device) -> dict[str, object]:
        get_state_calls.append("called")
        return {
            "reportAt": "2026-03-09T12:00:00+00:00",
            "state": {"battery": 4, "state": "closed"},
        }

    coordinator._client = SimpleNamespace(
        get_devices=get_devices,
        get_state=get_state,
        host="127.0.0.1",
    )

    asyncio.run(coordinator._async_setup())

    assert coordinator.data is None
    assert coordinator._state_refresh_task is not None
    assert coordinator._reconnect_task is not None
    assert coordinator.get_state(device.device_id) == {}
    assert get_state_calls == []
    for coro in coordinator.hass._scheduled_coroutines:
        coro.close()

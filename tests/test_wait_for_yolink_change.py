"""The button watcher judges presses with the integration's own decoder."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from wait_for_yolink_change import classify_button_event

PRESS = "SmartRemoter.StatusChange"
SENT_AT = datetime(2026, 12, 19, 22, 33, 18, tzinfo=UTC)
SENT_MS = int(SENT_AT.timestamp() * 1000)


def press(key_mask, press_type="Press") -> dict:
    return {"event": {"keyMask": key_mask, "type": press_type}, "battery": 4}


def packet(event_name=PRESS, data=None, **changes) -> dict:
    payload = {
        "event": event_name,
        "data": press(1) if data is None else data,
        "msgid": str(SENT_MS),
        "time": SENT_MS,
    }
    payload.update(changes)
    return {key: value for key, value in payload.items() if value is not ...}


@pytest.mark.parametrize(
    ("event_name", "data", "button_count", "expected"),
    [
        (PRESS, press(2), 2, "PRESS DETECTED: button_2_short_press"),
        (PRESS, press(8, "LongPress"), 4, "PRESS DETECTED: button_4_long_press"),
        # Out of range for the Mini FlexFob: rejected whole, as at runtime.
        (PRESS, press(4), 2, "REJECTED"),
        (PRESS, press(5), 2, "REJECTED"),
        # Malformed press types, including one that used to raise TypeError.
        (PRESS, press(1, ["Press"]), 2, "REJECTED"),
        (PRESS, press(1, {"name": "Press"}), 2, "REJECTED"),
        (PRESS, {"event": ["Press"]}, 2, "REJECTED"),
        (PRESS, "Press", 2, "REJECTED"),
        # An unsupported model has no buttons, so nothing is a press.
        (PRESS, press(1), 0, "REJECTED"),
        # Check-ins repeat the last press; they are never presses.
        ("SmartRemoter.Report", press(1), 2, "NOT A PRESS"),
        (["SmartRemoter.StatusChange"], press(1), 2, "NOT A PRESS"),
        (None, press(1), 2, "NOT A PRESS"),
    ],
)
def test_classify_button_event(event_name, data, button_count, expected) -> None:
    is_press, description = classify_button_event(
        packet(event_name, data), button_count, SENT_AT + timedelta(seconds=0.1)
    )

    assert description.startswith(expected)
    assert is_press is expected.startswith("PRESS DETECTED")


@pytest.mark.parametrize(
    ("changes", "delay", "expected"),
    [
        ({}, timedelta(minutes=30), "PRESS DETECTED"),
        # A hub clock ahead of this machine's is not lateness.
        ({}, timedelta(seconds=-30), "PRESS DETECTED"),
        ({}, timedelta(minutes=31), "REJECTED (delayed"),
        ({"time": ...}, timedelta(0), "REJECTED (no usable hub time"),
        ({"msgid": ...}, timedelta(0), "REJECTED (no usable msgid"),
        ({"msgid": ""}, timedelta(0), "REJECTED (no usable msgid"),
        ({"msgid": True}, timedelta(0), "REJECTED (no usable msgid"),
        # Malformed times, including ones that used to raise OverflowError.
        ({"time": 10**400}, timedelta(0), "REJECTED (no usable hub time"),
        ({"time": float("inf")}, timedelta(0), "REJECTED (no usable hub time"),
        ({"time": float("nan")}, timedelta(0), "REJECTED (no usable hub time"),
        ({"time": "soon"}, timedelta(0), "REJECTED (no usable hub time"),
        ({"time": [1]}, timedelta(0), "REJECTED (no usable hub time"),
    ],
)
def test_classify_applies_the_integration_delivery_rules(
    changes, delay, expected
) -> None:
    is_press, description = classify_button_event(
        packet(**changes), 2, SENT_AT + delay
    )

    assert description.startswith(expected)
    assert is_press is expected.startswith("PRESS DETECTED")


def test_classify_rejects_a_non_object_payload() -> None:
    assert classify_button_event(["x"], 2, SENT_AT) == (False, "NOT A PRESS: ['x']")

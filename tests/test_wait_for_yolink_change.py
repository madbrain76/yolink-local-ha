"""The button watcher judges presses with the integration's own decoder."""

from __future__ import annotations

import pytest
from wait_for_yolink_change import classify_button_event

PRESS = "SmartRemoter.StatusChange"


def press(key_mask, press_type="Press") -> dict:
    return {"event": {"keyMask": key_mask, "type": press_type}, "battery": 4}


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
    is_press, description = classify_button_event(event_name, data, button_count)

    assert description.startswith(expected)
    assert is_press is expected.startswith("PRESS DETECTED")

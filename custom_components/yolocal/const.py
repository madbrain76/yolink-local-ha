"""Constants for the YoLink Local integration.

Kept free of Home Assistant imports: tests/wait_for_yolink_change.py loads this
file directly so that it decodes SmartRemoter presses with the same code.
"""

from datetime import UTC, datetime, timedelta
from typing import Any

DOMAIN = "yolocal"
EVENT_DATA_RECORD = f"{DOMAIN}_data_record"
# Fired for SmartRemoter (FlexFob) button presses. The payload mirrors the
# cloud YoLink integration's ``yolink_event`` so device triggers and event
# automations carry over: ``device_id`` is the Home Assistant device registry id
# and ``type`` is e.g. ``button_1_short_press``.
EVENT_BUTTON = f"{DOMAIN}_event"

# SmartRemoter press types, as named by the cloud integration's triggers.
BUTTON_PRESS_TYPES = ("short_press", "long_press")
# Only a status change is a press. getState and other report types replay the
# last press, which must never be mistaken for a new one.
SMART_REMOTER_PRESS_EVENTS = frozenset({"SmartRemoter.StatusChange"})
SMART_REMOTER_PRESS_TYPES = {"Press": "short_press", "LongPress": "long_press"}
# Supported SmartRemoter models and their button counts, both tested
# (captures/devices/SmartRemoter-1 and -2). The local hub reports no model, so
# Device.from_api builds one from the appEui, always ending in -UC. Any other
# model gets no buttons: its presses are ignored, as in the cloud integration.
SMART_REMOTER_BUTTONS_BY_MODEL = {
    "YS3604-UC": 4,  # FlexFob
    "YS3614-UC": 2,  # Mini FlexFob
}


def smart_remoter_button_count(model: str | None) -> int:
    """Return how many buttons a SmartRemoter model has, 0 if unsupported.

    Press dispatch, device triggers and event entities all use this, so they
    always agree on which buttons exist.
    """
    return SMART_REMOTER_BUTTONS_BY_MODEL.get(model or "", 0)


def smart_remoter_button_unique_id(device_id: str, button: int) -> str:
    """Return the unique id of a SmartRemoter button's event entity."""
    return f"{device_id}_button_{button}"


def _smart_remoter_press(
    event_data: Any, button_count: int
) -> tuple[str, list[int]] | None:
    """Decode a SmartRemoter event into its press type and pressed buttons.

    keyMask bit 0 is button 1. Unknown press types, malformed payloads and a
    mask naming a button beyond ``button_count`` yield None: a report naming a
    button the remote doesn't have can't be trusted for its other bits either.
    """
    press = event_data.get("event") if isinstance(event_data, dict) else None
    if not isinstance(press, dict):
        return None
    raw_type = press.get("type")
    press_type = (
        SMART_REMOTER_PRESS_TYPES.get(raw_type) if isinstance(raw_type, str) else None
    )
    key_mask = press.get("keyMask")
    if (
        press_type is None
        or not isinstance(key_mask, int)
        or isinstance(key_mask, bool)
        or key_mask <= 0
        or key_mask >= 1 << button_count
    ):
        return None
    buttons = [bit + 1 for bit in range(button_count) if key_mask & (1 << bit)]
    return press_type, buttons


def smart_remoter_pressed_buttons(event_data: Any, button_count: int) -> list[int]:
    """Return the buttons a SmartRemoter event presses, none if invalid."""
    press = _smart_remoter_press(event_data, button_count)
    return press[1] if press else []


def smart_remoter_trigger_types(
    event_data: Any, button_count: int
) -> list[str]:
    """Translate a SmartRemoter event into cloud-integration trigger types.

    ``{"keyMask": 2, "type": "Press"}`` becomes ``["button_2_short_press"]``. A
    mask with several bits set yields one trigger type per button.
    """
    press = _smart_remoter_press(event_data, button_count)
    if press is None:
        return []
    press_type, buttons = press
    return [f"button_{button}_{press_type}" for button in buttons]


# An MQTT report the hub sent longer ago than this is dropped as delayed.
MQTT_EVENT_MAX_DELAY = timedelta(minutes=30)


def mqtt_packet_time(raw: dict[str, Any]) -> datetime | None:
    """Return the hub's transport time of an MQTT packet, if usable."""
    try:
        return datetime.fromtimestamp(float(raw.get("time")) / 1000, UTC)
    except (TypeError, ValueError, OSError, OverflowError):
        return None


def mqtt_packet_msgid(raw: dict[str, Any]) -> str | int | None:
    """Return the hub's msgid of an MQTT packet, if usable."""
    msgid = raw.get("msgid")
    if isinstance(msgid, (str, int)) and not isinstance(msgid, bool) and msgid != "":
        return msgid
    return None


# Configuration keys
CONF_HUB_IP = "hub_ip"
CONF_SECONDARY_HUB_IP = "secondary_hub_ip"
CONF_CLIENT_ID = "client_id"
CONF_CLIENT_SECRET = "client_secret"
CONF_NET_ID = "net_id"

# Default ports
DEFAULT_HTTP_PORT = 1080
DEFAULT_MQTT_PORT = 18080
UPDATE_INTERVAL = timedelta(minutes=5)
DEVICE_DISCOVERY_INTERVAL = timedelta(minutes=1)

# API endpoints
TOKEN_ENDPOINT = "/open/yolink/token"
API_ENDPOINT = "/open/yolink/v2/api"

# Platforms we support
PLATFORMS: list[str] = [
    "sensor",
    "binary_sensor",
    "lock",
    "switch",
    "siren",
    "valve",
    "button",
    "event",
    "number",
    "select",
]

# Garage door controllers only pulse their relay. They get a toggle button;
# open/closed comes from whichever sensor the user pairs with it in Home
# Assistant (for example a template cover). Finger (YS4908) is not enabled:
# no captures confirm its behavior yet.
GARAGE_DOOR_DEVICE_TYPES = frozenset({"GarageDoor"})

# Smart locks whose getState nests lock/door under `state` and keeps battery,
# attributes and alerts beside it (same shape as their MQTT reports).
LOCK_V2_DEVICE_TYPE = "LockV2"

# Liters per WaterMeterController meterUnit code (the codes yolink-api uses).
METER_UNIT_LITERS: dict[int, float] = {
    0: 3.785411784,  # US gallon
    1: 2831.6846592,  # hundred cubic feet
    2: 1000.0,  # cubic meter
    3: 1.0,  # liter
}

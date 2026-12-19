"""Constants for the YoLink Local integration."""

from datetime import timedelta

DOMAIN = "yolocal"
EVENT_DATA_RECORD = f"{DOMAIN}_data_record"
# Fired for SmartRemoter (FlexFob) button presses. The payload mirrors the
# cloud YoLink integration's ``yolink_event`` so device triggers and event
# automations carry over: ``device_id`` is the Home Assistant device registry id
# and ``type`` is e.g. ``button_1_short_press``.
EVENT_BUTTON = f"{DOMAIN}_event"

# SmartRemoter press types, as named by the cloud integration's triggers.
BUTTON_PRESS_TYPES = ("short_press", "long_press")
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

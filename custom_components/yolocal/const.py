"""Constants for the YoLink Local integration."""

from datetime import timedelta

DOMAIN = "yolocal"
EVENT_DATA_RECORD = f"{DOMAIN}_data_record"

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

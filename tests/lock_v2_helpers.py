"""Shared LockV2 test helpers."""
from __future__ import annotations

import json
from pathlib import Path

from yolink_test_helpers import make_device, make_device_id

from custom_components.yolocal.api.device import Device


def make_lock_v2(label: str = "lockv2") -> Device:
    """Create a LockV2 smart lock device."""
    return make_device(
        device_id=make_device_id(label), device_type="LockV2", model="YS7618-UC"
    )


# getState shape with lock/door under `state` and settings beside it, the same
# layout LockV2 uses in its MQTT reports.
LOCK_V2_GET_STATE = {
    "online": True,
    "state": {"lock": "locked", "door": "closed"},
    "battery": 4,
    "alert": {"type": "unlock", "source": "app"},
    "attributes": {"autoLock": 30, "soundLevel": 2, "rlSet": "left"},
}


LOCK_V2_CAPTURES = Path(__file__).resolve().parents[1] / "captures/devices"


def lock_v2_capture(label: str, filename: str) -> dict:
    """Return the MQTT payload of a saved LockV2 capture."""
    return json.loads((LOCK_V2_CAPTURES / label / filename).read_text())["mqtt_payload"]


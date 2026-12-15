"""Offline tests for sanitizing YoLink capture files."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from sanitize_yolink_captures import sanitize_captures, sanitize_value


def test_sanitize_batch_keeps_links_and_redacts_private_fields(tmp_path: Path) -> None:
    source = tmp_path / "raw"
    source.mkdir()
    original = {
        "deviceId": "raw-controller-id",
        "name": "GarageDoor",
        "type": "GarageDoor",
        "headers": {"Authorization": "Bearer real-token", "Set-Cookie": "raw-cookie"},
        "request": {
            "method": "GarageDoor.toggle",
            "targetDevice": "raw-controller-id",
            "params": {"code": "24681357", "cipher": {"secret": "encoded-value"}},
        },
        "response": {"code": "000000", "data": {"location": {"latitude": 2.0}}},
        "loraInfo": {"gatewayId": "raw-hub-id", "loraP2PHash": "private-hash"},
    }
    baseline = source / "initial.json"
    baseline.write_text(json.dumps(original), encoding="utf-8")
    nested = source / "devices"
    nested.mkdir()
    event = {
        "topic": "ylsubnet/raw-net-id/raw-tilt-id/report",
        "mqtt_payload": {"deviceId": "raw-tilt-id", "parentDeviceId": "raw-controller-id"},
    }
    (nested / "events.jsonl").write_text(f"{json.dumps(event)}\n\n", encoding="utf-8")
    (source / "notes.txt").write_text("raw token", encoding="utf-8")

    output = tmp_path / "sanitized"
    assert sanitize_captures(source, output) == 2
    sanitized = json.loads((output / baseline.name).read_text(encoding="utf-8"))
    sanitized_event = json.loads((output / "devices/events.jsonl").read_text(encoding="utf-8"))

    controller = sanitized["deviceId"]
    assert controller != "raw-controller-id"
    assert sanitized["name"] != "GarageDoor"
    assert sanitized["type"] == "GarageDoor"
    assert sanitized["request"] == {
        "method": "GarageDoor.toggle",
        "targetDevice": controller,
        "params": {"code": "REDACTED", "cipher": {"secret": "REDACTED"}},
    }
    assert sanitized["headers"] == {"Authorization": "REDACTED", "Set-Cookie": "REDACTED"}
    assert sanitized["response"] == {"code": "000000", "data": {"location": "REDACTED"}}
    assert sanitized["loraInfo"]["gatewayId"] != "raw-hub-id"
    assert sanitized["loraInfo"]["loraP2PHash"] == "REDACTED"
    mqtt = sanitized_event["mqtt_payload"]
    assert mqtt["parentDeviceId"] == controller
    assert mqtt["deviceId"] not in (controller, "raw-tilt-id")
    assert sanitized_event["topic"] == f"ylsubnet/REDACTED_NET_ID/{mqtt['deviceId']}/report"
    assert json.loads(baseline.read_text(encoding="utf-8")) == original
    assert not (output / "notes.txt").exists()


def test_sanitize_single_file_refuses_to_overwrite(tmp_path: Path) -> None:
    source = tmp_path / "raw.json"
    source.write_text('{"clientId": "raw-client-id"}', encoding="utf-8")
    output = tmp_path / "sanitized.json"

    assert sanitize_captures(source, output) == 1
    assert json.loads(output.read_text(encoding="utf-8")) == {"clientId": "REDACTED"}
    for target in (source, output):
        with pytest.raises(ValueError, match="output must not exist"):
            sanitize_captures(source, target)


def test_sanitize_invalid_batch_does_not_create_output(tmp_path: Path) -> None:
    source = tmp_path / "raw"
    source.mkdir()
    (source / "a.json").write_text("{}", encoding="utf-8")
    (source / "z.jsonl").write_text("not JSON\n", encoding="utf-8")
    output = tmp_path / "sanitized"

    with pytest.raises(json.JSONDecodeError):
        sanitize_captures(source, output)
    assert not output.exists()


def test_capture_sanitizer_redacts_tokens_and_aliases_identifiers() -> None:
    """Capture artifacts should not persist hub secrets or device identifiers."""
    sanitized = sanitize_value(
        {
            "host": "hub.local",
            "net_id": "net-123",
            "request": {
                "targetDevice": "real-device-id",
                "token": "device-token",
            },
            "response": {
                "data": {
                    "devices": [
                        {
                            "deviceId": "real-device-id",
                            "name": "Kitchen Sensor",
                            "appEui": "0000008003000000",
                            "token": "device-list-token",
                        }
                    ]
                }
            },
            "topic": "ylsubnet/net-123/real-device-id/report",
        },
        device_aliases={
            "real-device-id": "THSensor-1",
            "Kitchen Sensor": "THSensor-1",
        },
        host="hub.local",
        net_id="net-123",
    )

    assert sanitized["host"] == "REDACTED_HOST"
    assert sanitized["net_id"] == "REDACTED_NET_ID"
    assert sanitized["request"] == {
        "targetDevice": "THSensor-1",
        "token": "REDACTED",
    }
    device = sanitized["response"]["data"]["devices"][0]
    assert device["deviceId"] == "THSensor-1"
    assert device["name"] == "THSensor-1"
    assert device["appEui"] == "REDACTED"
    assert device["token"] == "REDACTED"
    assert sanitized["topic"] == "ylsubnet/REDACTED_NET_ID/THSensor-1/report"

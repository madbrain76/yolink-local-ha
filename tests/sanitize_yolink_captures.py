"""Redact YoLink JSON and JSONL captures without contacting a hub."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
from typing import Any

from yolink_tooling_common import normalize_host

REDACTED = "REDACTED"
REDACTED_HOST = "REDACTED_HOST"
REDACTED_NET_ID = "REDACTED_NET_ID"
PRIVATE_KEYS = {
    "accesstoken", "appeui", "apikey", "authorization", "bssid", "clientid",
    "clientsecret", "codevalue", "cookie", "devicetoken", "error", "gps",
    "latitude", "location", "longitude", "lorap2phash", "mac", "macaddress",
    "outputdir", "password", "pin", "pincode", "refreshtoken", "secret",
    "serial", "serialnumber", "setcookie", "temporarycode", "token", "traceback",
}
DEVICE_KEYS = {"deviceid", "gatewayid", "hubid", "parentdeviceid", "targetdevice"}
NAME_KEYS = {"devicename", "name"}
ALIAS_KEYS = DEVICE_KEYS | NAME_KEYS
CODE_CONTAINERS = {"cipher", "params", "servicedata"}
PROTOCOL_KEYS = {"code", "command", "devicetype", "displaytype", "event", "method", "model", "rawtype", "state", "type"}
HOST_KEYS = {"host", "hostname", "hub", "hubhost", "ip", "ipaddress"}
NET_KEYS = {"net", "netid", "subnetid"}
CAPTURE_SUFFIXES = {".json", ".jsonl"}


def _normalize_key(key: str) -> str:
    return key.replace("_", "").replace("-", "").lower()


def _yolink_topic(value: str) -> list[str] | None:
    parts = value.split("/")
    return parts if len(parts) >= 4 and parts[0] == "ylsubnet" else None


def sanitize_value(
    value: Any,
    *,
    device_aliases: dict[str, str],
    host: str,
    net_id: str,
) -> Any:
    """Redact known private fields and identifiers in YoLink capture data."""
    if isinstance(value, dict):
        sanitized: dict[str, Any] = {}
        for key, item in value.items():
            normalized = _normalize_key(key)
            if normalized in PRIVATE_KEYS:
                sanitized[key] = REDACTED
            elif normalized in HOST_KEYS:
                sanitized[key] = REDACTED_HOST
            elif normalized in NET_KEYS:
                sanitized[key] = REDACTED_NET_ID
            elif normalized in ALIAS_KEYS or (normalized.startswith("yolink") and normalized.endswith("serial")):
                if item in (None, "", "null"):
                    sanitized[key] = item
                else:
                    sanitized[key] = device_aliases.get(item, REDACTED) if isinstance(item, str) else REDACTED
            elif normalized in PROTOCOL_KEYS and isinstance(item, str):
                sanitized[key] = item
            else:
                if normalized in CODE_CONTAINERS and isinstance(item, dict):
                    item = {k: REDACTED if _normalize_key(k) == "code" else v for k, v in item.items()}
                sanitized[key] = sanitize_value(
                    item, device_aliases=device_aliases, host=host, net_id=net_id
                )
        return sanitized
    if isinstance(value, list):
        return [
            sanitize_value(item, device_aliases=device_aliases, host=host, net_id=net_id)
            for item in value
        ]
    if isinstance(value, str):
        if parts := _yolink_topic(value):
            parts[1] = REDACTED_NET_ID
            if parts[2] not in ("+", "#"):
                parts[2] = device_aliases.get(parts[2], REDACTED)
            return "/".join(parts)
        for raw, alias in device_aliases.items():
            if raw:
                value = value.replace(raw, alias)
        if host:
            value = value.replace(host, REDACTED_HOST)
        if net_id:
            value = value.replace(net_id, REDACTED_NET_ID)
    return value


def _collect_aliases(value: Any, devices: set[str], names: set[str]) -> None:
    """Collect identifiers across the batch so references use the same alias."""
    if isinstance(value, dict):
        for key, item in value.items():
            normalized = _normalize_key(key)
            if isinstance(item, str) and item not in ("", "null"):
                if normalized in DEVICE_KEYS:
                    devices.add(item)
                elif normalized in NAME_KEYS:
                    names.add(item)
            _collect_aliases(item, devices, names)
    elif isinstance(value, list):
        for item in value:
            _collect_aliases(item, devices, names)
    elif isinstance(value, str) and (parts := _yolink_topic(value)):
        if parts[2] not in ("", "+", "#"):
            devices.add(parts[2])


def sanitize_captures(source: Path, output: Path, *, host: str = "", net_id: str = "") -> int:
    """Write sanitized JSON/JSONL copies; never overwrite existing paths."""
    source = source.resolve(strict=True)
    if output.exists() or output.is_symlink():
        raise ValueError("output must not exist")
    output = output.resolve()
    is_directory = source.is_dir()
    if is_directory and output.is_relative_to(source):
        raise ValueError("output must be outside the input directory")
    candidates = sorted(source.rglob("*")) if is_directory else [source]
    files = [
        path for path in candidates
        if path.suffix.lower() in CAPTURE_SUFFIXES and path.is_file() and not path.is_symlink()
    ]
    if not files:
        raise ValueError("no JSON or JSONL capture files found")

    # Parse the entire batch before creating output or assigning aliases.
    records: list[tuple[Path, bool, list[Any]]] = []
    devices: set[str] = set()
    names: set[str] = set()
    for path in files:
        jsonl = path.suffix.lower() == ".jsonl"
        contents = path.read_text(encoding="utf-8")
        values = (
            [json.loads(line) for line in contents.splitlines() if line.strip()]
            if jsonl else [json.loads(contents)]
        )
        for value in values:
            _collect_aliases(value, devices, names)
        records.append((path, jsonl, values))

    aliases = {raw: f"Device-{i}" for i, raw in enumerate(sorted(devices), 1)}
    aliases.update({raw: f"Name-{i}" for i, raw in enumerate(sorted(names - devices), 1)})
    if is_directory:
        output.mkdir(parents=True)
    for path, jsonl, values in records:
        target = output / path.relative_to(source) if is_directory else output
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("x", encoding="utf-8") as stream:
            for value in values:
                sanitized = sanitize_value(value, device_aliases=aliases, host=host, net_id=net_id)
                stream.write(json.dumps(sanitized, indent=None if jsonl else 2) + "\n")
    return len(records)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, help="JSON/JSONL file or capture directory")
    parser.add_argument("output", type=Path, help="new file or directory for sanitized copies")
    args = parser.parse_args()
    try:
        count = sanitize_captures(
            args.source,
            args.output,
            host=normalize_host(os.getenv("YOLINK_HOST", "")),
            net_id=os.getenv("YOLINK_NET_ID") or os.getenv("YOLINK_NET", ""),
        )
    except (OSError, ValueError) as err:
        parser.error(str(err))
    print(f"Sanitized {count} file(s). Review the output before sharing.")


if __name__ == "__main__":
    main()

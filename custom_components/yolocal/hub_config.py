"""Shared handling of configured YoLink hub addresses."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from .const import CONF_HUB_IP, CONF_SECONDARY_HUB_IP


def configured_hosts(data: Mapping[str, Any]) -> list[str]:
    """Return the primary host followed by the secondary host, if set."""
    hosts = [data[CONF_HUB_IP]]
    secondary_host = data.get(CONF_SECONDARY_HUB_IP)
    if secondary_host:
        hosts.append(secondary_host)
    return hosts


def hub_entry_title(data: Mapping[str, Any]) -> str:
    """Return a config entry title showing the configured hosts."""
    return f"Yolink local ({', '.join(configured_hosts(data))})"

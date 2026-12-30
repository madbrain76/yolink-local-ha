"""Diagnostic entities for the Local Hub and its configured endpoints."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .coordinator import YoLocalCoordinator


class YoLocalHubEntity(CoordinatorEntity[YoLocalCoordinator]):
    """Base entity for hub diagnostics, which remain readable when the hub is offline."""

    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: YoLocalCoordinator, key: str, name: str) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.hub_device_id}_{key}"
        self._attr_name = name

    @property
    def device_info(self) -> DeviceInfo:
        """Associate this entity with the hub's registry device."""
        return self.coordinator.hub_device_info

    @property
    def available(self) -> bool:
        """Display disconnected endpoints rather than an unavailable diagnostic."""
        return True

    async def async_added_to_hass(self) -> None:
        """Also receive hub connectivity updates independent of device reports."""
        await super().async_added_to_hass()
        self.async_on_remove(
            self.coordinator.async_add_hub_listener(self._handle_coordinator_update)
        )


class YoLocalHubSensor(YoLocalHubEntity, SensorEntity):
    """Expose a read-only hub property."""

    def __init__(
        self,
        coordinator: YoLocalCoordinator,
        key: str,
        name: str,
        value: Callable[[], Any],
        *,
        device_class: SensorDeviceClass | None = None,
        unit: str | None = None,
    ) -> None:
        super().__init__(coordinator, key, name)
        self._value = value
        self._attr_device_class = device_class
        self._attr_native_unit_of_measurement = unit
        if unit is not None:
            self._attr_state_class = SensorStateClass.MEASUREMENT

    @property
    def native_value(self) -> Any:
        """Return the latest observed value."""
        return self._value()


class YoLocalHubConnectivitySensor(YoLocalHubEntity, BinarySensorEntity):
    """Whether a configured HTTP or MQTT endpoint is connected."""

    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY

    def __init__(
        self,
        coordinator: YoLocalCoordinator,
        key: str,
        name: str,
        connected: Callable[[], bool | None],
    ) -> None:
        super().__init__(coordinator, key, name)
        self._connected = connected

    @property
    def is_on(self) -> bool | None:
        """Unknown until an HTTP endpoint has been checked."""
        return self._connected()


def build_hub_sensors(coordinator: YoLocalCoordinator) -> list[YoLocalHubSensor]:
    """Create identity, network and activity diagnostics for the hub."""

    sensors = [
        YoLocalHubSensor(
            coordinator, "network_id", "Network ID", lambda: coordinator.hub_net_id
        ),
        YoLocalHubSensor(
            coordinator,
            "active_host",
            "Active API endpoint",
            lambda: coordinator.hub_active_host,
        ),
        YoLocalHubSensor(
            coordinator,
            "device_count",
            "Registered devices",
            lambda: len(coordinator.devices),
        ),
        YoLocalHubSensor(
            coordinator,
            "available_devices",
            "Available devices",
            lambda: coordinator.hub_available_devices,
        ),
        YoLocalHubSensor(
            coordinator,
            "unavailable_devices",
            "Unavailable devices",
            lambda: len(coordinator.devices) - coordinator.hub_available_devices,
        ),
        YoLocalHubSensor(
            coordinator,
            "last_http_response",
            "Last HTTP response",
            lambda: coordinator.hub_last_http_response,
            device_class=SensorDeviceClass.TIMESTAMP,
        ),
        YoLocalHubSensor(
            coordinator,
            "last_mqtt_message",
            "Last MQTT message",
            lambda: coordinator.hub_last_mqtt_message,
            device_class=SensorDeviceClass.TIMESTAMP,
        ),
        YoLocalHubSensor(
            coordinator,
            "last_communication",
            "Last communication",
            lambda: coordinator.hub_last_communication,
            device_class=SensorDeviceClass.TIMESTAMP,
        ),
    ]

    for key, label, host in _hub_endpoints(coordinator):
        sensors.extend(
            [
                YoLocalHubSensor(
                    coordinator, f"{key}_host", f"{label} host", lambda host=host: host
                ),
                YoLocalHubSensor(
                    coordinator,
                    f"{key}_ip",
                    f"{label} IP address",
                    lambda host=host: (
                        ", ".join(coordinator.hub_ip_addresses(host)) or None
                    ),
                ),
                YoLocalHubSensor(
                    coordinator,
                    f"{key}_latency",
                    f"{label} API response time",
                    lambda host=host: coordinator.hub_http_status(host).list_latency_ms,
                    unit="ms",
                ),
            ]
        )
    return sensors


def _hub_endpoints(coordinator: YoLocalCoordinator) -> list[tuple[str, str, str]]:
    """Keep endpoint IDs stable when their configured addresses change."""
    labels = ("primary", "secondary")
    return [
        (key, key.capitalize(), host)
        for key, host in zip(labels, coordinator.hub_hosts, strict=False)
    ]


def build_hub_binary_sensors(
    coordinator: YoLocalCoordinator,
) -> list[YoLocalHubConnectivitySensor]:
    """Create independent HTTP and MQTT connectivity sensors for each endpoint."""
    sensors = []
    for key, label, host in _hub_endpoints(coordinator):
        sensors.extend(
            [
                YoLocalHubConnectivitySensor(
                    coordinator,
                    f"{key}_http",
                    f"{label} HTTP connectivity",
                    lambda host=host: coordinator.hub_http_status(host).reachable,
                ),
                YoLocalHubConnectivitySensor(
                    coordinator,
                    f"{key}_mqtt",
                    f"{label} MQTT connectivity",
                    lambda host=host: coordinator.hub_mqtt_connected(host),
                ),
            ]
        )
    return sensors

"""Local Hub registration, identity, connectivity and diagnostics."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import aiohttp
from homeassistant.helpers import device_registry as dr
from test_api_client import FakeApiResponse, FakeSession
from yolink_test_helpers import make_coordinator, make_device

from custom_components.yolocal.api.client import YoLinkClient
from custom_components.yolocal.const import DOMAIN
from custom_components.yolocal.entity import YoLocalEntity
from custom_components.yolocal.hub import build_hub_binary_sensors, build_hub_sensors

CAPTURE = (
    Path(__file__).parents[1] / "captures/devices/LocalHub-1/outlet_get_state.json"
)
GATEWAY_ID = "0000001606000001"


def test_hub_is_registered_before_identity_is_known_and_late_identity_is_applied():
    coordinator = make_coordinator()
    coordinator._config_entry_id = "hub-identity-test"
    registry = dr.async_get(coordinator.hass)
    identifiers = {(DOMAIN, coordinator.hub_device_id)}
    coordinator.async_register_hub_device()
    registered = registry.async_get_device(identifiers=identifiers)
    assert registered.name == "YoLink Local Hub"
    assert registered.serial_number is None

    capture = json.loads(CAPTURE.read_text())
    device = make_device(
        device_id=capture["device_id"], device_type="Outlet", model="YS6614-UC"
    )
    coordinator._devices[device.device_id] = device
    coordinator.async_add_listener(coordinator.async_register_hub_device)
    coordinator._update_device_state(
        device.device_id,
        coordinator._normalize_http_state(capture["response"]["data"], device),
    )
    assert registered.serial_number == GATEWAY_ID
    assert registered.model == "YS1606-UC"
    entity = YoLocalEntity(coordinator, device)
    assert entity.device_info.via_device is None
    assert entity.device_info.identifiers == {(DOMAIN, device.device_id)}
    assert entity.unique_id == device.device_id

    # Existing hub device and its metadata survive discovery and reload.
    coordinator._remove_stale_registry_devices(set(coordinator.devices))
    assert registry.async_get_device(identifiers=identifiers) is registered
    linked = registry.async_get_or_create(
        config_entry_id=coordinator.config_entry_id,
        identifiers={(DOMAIN, device.device_id)},
        via_device_id=registered.id,
    )
    independent = registry.async_get_or_create(
        config_entry_id=coordinator.config_entry_id,
        identifiers={(DOMAIN, "other-device")},
        via_device_id="another-hub",
    )
    restarted = make_coordinator()
    restarted._config_entry_id = coordinator.config_entry_id
    restarted.async_register_hub_device()
    assert restarted.hub_gateway_id == GATEWAY_ID
    assert linked.via_device_id is None
    assert independent.via_device_id == "another-hub"
    registry.async_remove_device(independent.id)
    registry.async_remove_device(linked.id)
    registry.async_remove_device(registered.id)


def test_hub_id_is_unknown_when_multiple_local_gateways_are_reported():
    coordinator = make_coordinator()
    coordinator._config_entry_id = "hub-ambiguity-test"
    coordinator._states["one"] = {"loraInfo": {"gatewayId": GATEWAY_ID}}
    coordinator._states["two"] = {"loraInfo": {"gatewayId": "0000001606000002"}}
    coordinator.async_register_hub_device()
    assert coordinator.hub_gateway_id is None
    registry = dr.async_get(coordinator.hass)
    registered = registry.async_get_device(
        identifiers={(DOMAIN, coordinator.hub_device_id)}
    )
    assert registered.serial_number is None
    registry.async_remove_device(registered.id)


class EndpointTokens:
    """Tokens for fixed endpoints; no endpoint selection as a probe side effect."""

    host = "primary.local"

    async def get_token(self):
        return "primary-token"

    async def get_token_for_host(self, host):
        return f"{host}-token"


def test_http_probes_use_fixed_host_and_measure_reachability():
    session = FakeSession(
        [
            FakeApiResponse({"code": "000000", "data": {"devices": []}}),
            aiohttp.ClientConnectionError(),
            FakeApiResponse({"code": "000000", "data": {"devices": []}}),
        ]
    )
    client = YoLinkClient(
        "primary.local",
        EndpointTokens(),
        session,
        hosts=["primary.local", "secondary.local"],
    )

    async def scenario():
        await client.get_devices()
        await client.probe_host("secondary.local")
        assert client.http_status("primary.local").reachable is True
        assert client.http_status("secondary.local").reachable is False
        assert client.host == "primary.local"
        await client.probe_host("secondary.local")

    asyncio.run(scenario())
    status = client.http_status("secondary.local")
    assert status.reachable is True
    assert status.last_response is not None
    assert status.list_latency_ms is not None
    assert session.posts[-1]["url"] == "http://secondary.local:1080/open/yolink/v2/api"
    assert (
        session.posts[-1]["headers"]["Authorization"] == "Bearer secondary.local-token"
    )
    assert client.host == "primary.local"


def test_hub_entities_expose_both_endpoints_and_device_availability():
    coordinator = make_coordinator()
    coordinator._client = YoLinkClient(
        "primary.local",
        EndpointTokens(),
        FakeSession([]),
        hosts=["primary.local", "secondary.local"],
    )
    coordinator._hub_addresses = {
        "primary.local": ("192.0.2.1",),
        "secondary.local": ("192.0.2.2",),
    }
    coordinator._client.http_status("primary.local").reachable = True
    coordinator._client.http_status("primary.local").list_latency_ms = 12.3
    coordinator._client.http_status("secondary.local").reachable = False
    coordinator._mqtt_clients["secondary.local"] = SimpleNamespace()
    now = datetime.now(UTC)
    coordinator._client.http_status("primary.local").last_response = now
    coordinator._last_mqtt_message = now + timedelta(seconds=1)

    online = make_device(device_id="online")
    offline = make_device(device_id="offline")
    stale = make_device(device_id="stale")
    coordinator._devices = {d.device_id: d for d in (online, offline, stale)}
    coordinator._states = {
        online.device_id: {"online": True},
        offline.device_id: {"online": False},
        stale.device_id: {
            "online": True,
            "reportAt": (now - timedelta(hours=13)).isoformat(),
        },
    }
    sensors = {s._attr_name: s for s in build_hub_sensors(coordinator)}
    assert sensors["Primary IP address"].native_value == "192.0.2.1"
    assert sensors["Secondary host"].native_value == "secondary.local"
    assert sensors["Active API endpoint"].native_value == "primary.local"
    assert sensors["Registered devices"].native_value == 3
    assert sensors["Available devices"].native_value == 1
    assert sensors["Unavailable devices"].native_value == 2
    assert sensors["Primary API response time"].native_value == 12.3
    assert sensors["Last communication"].native_value == now + timedelta(seconds=1)
    assert "Gateway ID" not in sensors

    binary = {s._attr_name: s for s in build_hub_binary_sensors(coordinator)}
    assert binary["Primary HTTP connectivity"].is_on is True
    assert binary["Secondary HTTP connectivity"].is_on is False
    assert binary["Primary MQTT connectivity"].is_on is False
    assert binary["Secondary MQTT connectivity"].is_on is True
    assert all(entity.available for entity in binary.values())


def test_available_devices_follow_the_saved_contact_until_a_payload_arrives():
    """After a restart the count and the entities agree about a device not read yet."""
    coordinator = make_coordinator()
    now = datetime.now(UTC)
    for device_id, hours in (("recent", 1), ("silent", 13)):
        coordinator._devices[device_id] = make_device(device_id=device_id)
        coordinator._contacts[device_id] = {
            "at": (now - timedelta(hours=hours)).isoformat(),
            "source": "reportAt",
        }
    entities = [YoLocalEntity(coordinator, d) for d in coordinator.devices.values()]
    assert [entity.available for entity in entities] == [True, False]
    assert coordinator.hub_available_devices == 1

"""Base entity for YoLink Local integration."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from .api import ApiError, Device
from .const import DOMAIN
from .coordinator import (
    STALE_REPORT_AGE,
    YoLocalCoordinator,
    depends_on_model,
    device_contact_timestamp,
)

EntityBuilder = Callable[[YoLocalCoordinator, Device], Iterable[Entity]]
EntityRefreshNeeded = Callable[[YoLocalCoordinator, Device, list[Entity]], bool]
# Whether what a device supports is settled enough to retire its leftover rows.
EntityRetireReady = Callable[[YoLocalCoordinator, Device], bool]
# Unique ID suffixes to retire, for every device or chosen per device.
RetirableSuffixes = tuple[str, ...] | Callable[[Device], tuple[str, ...]]


async def async_setup_device_entities(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
    build_entities: EntityBuilder,
    refresh_needed: EntityRefreshNeeded | None = None,
    retirable_suffixes: RetirableSuffixes = (),
    retire_domain: str | None = None,
    retire_ready: EntityRetireReady | None = None,
) -> None:
    """Set up entities that follow the YoLink dynamic device registry.

    ``retire_domain`` limits retirement to registry rows of that entity domain,
    so one platform never removes another platform's row with the same unique ID.
    Leftover rows of a device that ``retire_ready`` rejects at setup are
    retired on a later update, once it accepts the device.
    """
    coordinator: YoLocalCoordinator = hass.data[DOMAIN][entry.entry_id]
    entities_by_device_id: dict[str, list[Entity]] = {}
    # The model each device's entities were built for. For a device whose
    # entities depend on the model (depends_on_model), a later scan can name a
    # model the first device list left out, which changes the entities it
    # should have. Other devices keep the entities they were built with.
    built_models: dict[str, str | None] = {}

    async def _remove_entities(entities: list[Entity]) -> None:
        removed: list[str] = []
        for entity in entities:
            if isinstance(entity, YoLocalEntity):
                entity_id = entity.registry_entity_id()
                await entity.async_remove_from_hass()
                if entity_id:
                    removed.append(entity_id)
        coordinator.async_clear_entity_statistics(removed)

    def add_devices(devices: Iterable[Device]) -> None:
        new_entities: list[Entity] = []
        for device in devices:
            existing = entities_by_device_id.get(device.device_id)
            if (
                existing is not None
                and not (
                    depends_on_model(device)
                    and built_models.get(device.device_id) != device.model
                )
                and (
                    refresh_needed is None
                    or not refresh_needed(coordinator, device, existing)
                )
            ):
                continue
            built_models[device.device_id] = device.model
            built = list(build_entities(coordinator, device))
            if existing is None:
                entities_by_device_id[device.device_id] = built
                new_entities.extend(built)
                continue
            known_ids = {entity.unique_id for entity in existing}
            wanted_ids = {entity.unique_id for entity in built}
            stale = [
                entity for entity in existing if entity.unique_id not in wanted_ids
            ]
            additions = [
                entity for entity in built if entity.unique_id not in known_ids
            ]
            if stale:
                entities_by_device_id[device.device_id] = [
                    entity for entity in existing if entity.unique_id in wanted_ids
                ]
                hass.async_create_task(_remove_entities(stale))
            if additions:
                entities_by_device_id[device.device_id].extend(additions)
                new_entities.extend(additions)
        if new_entities:
            async_add_entities(new_entities)

    async def remove_devices(device_ids: list[str]) -> None:
        removed: list[str] = []
        for device_id in device_ids:
            built_models.pop(device_id, None)
            for entity in entities_by_device_id.pop(device_id, []):
                if isinstance(entity, YoLocalEntity):
                    entity_id = entity.registry_entity_id()
                    await entity.async_remove_from_hass()
                    if entity_id:
                        removed.append(entity_id)
        coordinator.async_clear_entity_statistics(removed)

    def handle_registry_change(
        added_devices: list[Device],
        removed_devices: list[Device],
    ) -> None:
        add_devices(added_devices)
        removed_ids = [device.device_id for device in removed_devices]
        if removed_ids:
            hass.async_create_task(remove_devices(removed_ids))

    entry.async_on_unload(
        coordinator.register_device_registry_listener(handle_registry_change)
    )
    add_devices(coordinator.devices.values())
    waiting = _retire_orphan_entities(
        hass,
        entry,
        coordinator,
        build_entities,
        retirable_suffixes,
        retire_domain,
        coordinator.devices.values(),
        retire_ready,
    )
    if waiting and retire_ready is not None:

        def retire_settled_devices() -> None:
            settled: list[Device] = []
            for device_id in tuple(waiting):
                device = coordinator.devices.get(device_id)
                if device is None:
                    # Removed: the registry cleanup for removals takes its rows.
                    waiting.discard(device_id)
                elif retire_ready(coordinator, device):
                    waiting.discard(device_id)
                    settled.append(device)
            if settled:
                _retire_orphan_entities(
                    hass, entry, coordinator, build_entities,
                    retirable_suffixes, retire_domain, settled
                )

        entry.async_on_unload(coordinator.async_add_listener(retire_settled_devices))
    if refresh_needed is not None:
        entry.async_on_unload(
            coordinator.async_add_listener(
                lambda: add_devices(coordinator.devices.values())
            )
        )


def _retire_orphan_entities(
    hass: HomeAssistant,
    entry: ConfigEntry,
    coordinator: YoLocalCoordinator,
    build_entities: EntityBuilder,
    retirable_suffixes: RetirableSuffixes,
    retire_domain: str | None,
    devices: Iterable[Device],
    retire_ready: EntityRetireReady | None = None,
) -> set[str]:
    """Delete registry rows for diagnostics the hub does not support.

    In-session pruning cannot reach an entity that was left over from an earlier
    release, because Home Assistant restores it without the platform ever
    creating it again. Only suffixes with durable payload backing belong here,
    so a value that is merely not cached yet is not mistaken for unsupported.
    Devices ``retire_ready`` rejects keep their rows; their IDs are returned.
    """
    if not retirable_suffixes:
        return set()
    waiting: set[str] = set()
    ready: list[Device] = []
    for device in devices:
        if retire_ready is not None and not retire_ready(coordinator, device):
            waiting.add(device.device_id)
        else:
            ready.append(device)
    if not ready:
        return waiting
    registry = er.async_get(hass)
    if hasattr(er, "async_entries_for_config_entry"):
        rows = list(er.async_entries_for_config_entry(registry, entry.entry_id))
    else:
        rows = list(getattr(registry, "entities", {}).values())
    removed: list[str] = []
    for device in ready:
        suffixes = (
            retirable_suffixes(device)
            if callable(retirable_suffixes)
            else retirable_suffixes
        )
        if not suffixes:
            continue
        retirable = {f"{device.device_id}{suffix}" for suffix in suffixes}
        wanted = {entity.unique_id for entity in build_entities(coordinator, device)}
        for row in rows:
            unique_id = getattr(row, "unique_id", None)
            if not unique_id or unique_id in wanted or unique_id not in retirable:
                continue
            if retire_domain is not None and (
                str(getattr(row, "entity_id", "")).partition(".")[0] != retire_domain
            ):
                continue
            registry.async_remove(row.entity_id)
            removed.append(row.entity_id)
    coordinator.async_clear_entity_statistics(removed)
    return waiting


class YoLocalEntity(CoordinatorEntity[YoLocalCoordinator]):
    """Base entity for YoLink Local devices."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: YoLocalCoordinator,
        device: Device,
    ) -> None:
        """Initialize the entity."""
        super().__init__(coordinator)
        self._device = device
        self._attr_unique_id = device.device_id

    @property
    def device_info(self) -> DeviceInfo:
        """Return device info for this entity."""
        if self._device.model:
            model = f"{self._device.model} ({self._device.display_type})"
        else:
            model = self._device.display_type

        return DeviceInfo(
            identifiers={(DOMAIN, self._device.device_id)},
            name=self._device.name,
            manufacturer="YoLink",
            model=model,
            serial_number=self._device.device_id,
        )

    @property
    def device_state(self) -> dict[str, Any]:
        """Return the current device state."""
        return self.coordinator.get_state(self._device.device_id)

    @property
    def nested_device_state(self) -> dict[str, Any]:
        """Return the nested `state` object when available."""
        state = self.device_state.get("state")
        if isinstance(state, dict):
            return state
        return {}

    def state_value(self, key: str, fallback: bool = False) -> Any:
        """Return a nested state value, optionally falling back to top-level state."""
        value = self.nested_device_state.get(key)
        if value is not None or not fallback:
            return value
        return self.device_state.get(key)

    def registry_entity_id(self) -> str | None:
        """Return the entity ID of this entity's own registry entry, if it has one.

        The entry is found by unique ID and must belong to this config entry.
        The entity's own ``entity_id`` can be out of date: after a rename its
        former ID may belong to an unrelated entity, which must not be removed.
        """
        domain = str(getattr(self, "entity_id", None) or "").partition(".")[0]
        if not domain or self.unique_id is None:
            return None
        registry = er.async_get(self.coordinator.hass)
        entity_id = registry.async_get_entity_id(domain, DOMAIN, self.unique_id)
        entry = registry.async_get(entity_id) if entity_id else None
        if entry is None or entry.config_entry_id != self.coordinator.config_entry_id:
            return None
        return entity_id

    async def async_remove_from_hass(self) -> None:
        """Remove this entity from HA, including its registry entry when present."""
        if (entity_id := self.registry_entity_id()) is not None:
            er.async_get(self.coordinator.hass).async_remove(entity_id)
            return
        if hasattr(self, "async_remove"):
            await self.async_remove()

    @property
    def available(self) -> bool:
        """Return True if entity is available."""
        state = self.device_state
        if not state.get("online", True):
            return False

        # Contact is a device report timestamp or a newly received MQTT device
        # event. A cached getState reply and its envelope timestamp cannot
        # extend battery-device liveness. The state carries it only once a
        # payload has arrived. Until then (a live read can wait behind others
        # after a restart) the coordinator's saved contact decides.
        last_contact = device_contact_timestamp(state)
        if last_contact is None:
            last_contact = self.coordinator.last_contact_at(self._device.device_id)
        if last_contact is not None:
            if dt_util.utcnow() - last_contact > STALE_REPORT_AGE:
                return False

        return True


def refresh_when_missing(
    build_entities: EntityBuilder, device_types: frozenset[str]
) -> EntityRefreshNeeded:
    """Rebuild a device's entities once its payload supports one not yet created.

    Optional setting entities depend on keys the hub only returns once the
    device has answered a poll, which can be after setup (a sleeping lock at
    startup, or a lock paired while Home Assistant is running). Only the given
    device types are rechecked, so other devices keep their one-time build.
    """

    def refresh_needed(
        coordinator: YoLocalCoordinator, device: Device, existing: list[Entity]
    ) -> bool:
        if device.device_type not in device_types:
            return False
        known = {entity.unique_id for entity in existing}
        return any(
            entity.unique_id not in known
            for entity in build_entities(coordinator, device)
        )

    return refresh_needed


def device_attributes(coordinator: YoLocalCoordinator, device: Device) -> dict[str, Any]:
    """Return a device's `attributes` settings block from cached state."""
    state = coordinator.get_state(device.device_id)
    nested = state.get("state")
    attributes = nested.get("attributes") if isinstance(nested, dict) else None
    if not isinstance(attributes, dict):
        attributes = state.get("attributes")
    return attributes if isinstance(attributes, dict) else {}


class YoLocalAttributeEntity(YoLocalEntity):
    """Base for config entities backed by one key of a device's `attributes`."""

    def __init__(
        self,
        coordinator: YoLocalCoordinator,
        device: Device,
        attribute: str,
        key: str,
        name: str,
    ) -> None:
        super().__init__(coordinator, device)
        self._attribute = attribute
        self._attr_name = name
        self._attr_unique_id = f"{device.device_id}_{key}"

    @property
    def attribute_value(self) -> Any:
        return device_attributes(self.coordinator, self._device).get(self._attribute)

    async def async_set_attribute(self, value: Any) -> None:
        try:
            await self.coordinator.async_set_attributes(
                self._device.device_id, {self._attribute: value}
            )
        except ApiError as err:
            raise HomeAssistantError(
                f"YoLink hub rejected {self._attribute} change for {self._device.name}: {err}"
            ) from err

"""Minimal Home Assistant test stubs for local unit tests."""

from __future__ import annotations

import sys
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType, SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def _install_homeassistant_stubs() -> None:
    homeassistant = ModuleType("homeassistant")

    core = ModuleType("homeassistant.core")

    class HomeAssistant:
        """Minimal HomeAssistant stub."""

        def __init__(self) -> None:
            self.data: dict[str, dict[str, object]] = {}

        def async_create_task(self, coro):
            return SimpleNamespace(coro=coro, done=lambda: False, cancel=lambda: None)

        def async_create_background_task(self, coro, _name):
            return SimpleNamespace(coro=coro, done=lambda: False, cancel=lambda: None)

    def callback(func):
        return func

    core.HomeAssistant = HomeAssistant

    class SupportsResponse:
        NONE = "none"
        OPTIONAL = "optional"
        ONLY = "only"

    core.SupportsResponse = SupportsResponse

    class Context:
        def __init__(self, user_id=None) -> None:
            self.user_id = user_id

    class ServiceCall:
        def __init__(
            self, domain="", service="", data=None, *, context=None, return_response=False
        ) -> None:
            self.domain = domain
            self.service = service
            self.data = data or {}
            self.context = context or Context()
            self.return_response = return_response

    core.Context = Context
    core.ServiceCall = ServiceCall
    core.callback = callback
    core.CALLBACK_TYPE = object
    core.Event = object

    config_entries = ModuleType("homeassistant.config_entries")
    config_entries.ConfigFlowResult = dict

    class ConfigEntry:
        """Minimal ConfigEntry stub."""

        def __init__(self) -> None:
            self.entry_id = "entry"
            self.data = {}
            self._unload_callbacks = []

        def async_on_unload(self, callback):
            self._unload_callbacks.append(callback)
            return callback

    config_entries.ConfigEntry = ConfigEntry

    class ConfigFlow:
        """Minimal ConfigFlow stub."""

        def __init_subclass__(cls, **_kwargs):
            return super().__init_subclass__()

        def async_create_entry(self, title="", data=None):
            return {"type": "create_entry", "title": title, "data": data or {}}

        def async_show_form(
            self,
            step_id=None,
            data_schema=None,
            errors=None,
            description_placeholders=None,
        ):
            return {
                "type": "form",
                "step_id": step_id,
                "data_schema": data_schema,
                "errors": errors or {},
                "description_placeholders": description_placeholders or {},
            }

        def _get_reconfigure_entry(self):
            return self._reconfigure_entry

        def add_suggested_values_to_schema(self, data_schema, _suggested_values):
            return data_schema

        def async_update_reload_and_abort(
            self,
            entry,
            title=None,
            data=None,
            data_updates=None,
            options=None,
        ):
            new_data = dict(entry.data)
            if data is not None:
                new_data = data
            if data_updates is not None:
                new_data.update(data_updates)
            return {
                "type": "abort",
                "reason": "reconfigure_successful",
                "title": title,
                "data": new_data,
                "options": options,
            }

    config_entries.ConfigFlow = ConfigFlow

    exceptions = ModuleType("homeassistant.exceptions")

    class ConfigEntryAuthFailed(Exception):
        """Minimal auth failure stub."""

    class ConfigEntryNotReady(Exception):
        """Minimal not-ready stub."""

    class HomeAssistantError(Exception):
        """Minimal generic Home Assistant error stub."""

    exceptions.ConfigEntryAuthFailed = ConfigEntryAuthFailed
    exceptions.HomeAssistantError = HomeAssistantError

    class ServiceValidationError(HomeAssistantError):
        """Minimal service validation error stub."""

    exceptions.ServiceValidationError = ServiceValidationError

    class Unauthorized(HomeAssistantError):
        def __init__(self, context=None, **_kwargs) -> None:
            super().__init__("Unauthorized")
            self.context = context

    class UnknownUser(Unauthorized):
        pass

    exceptions.Unauthorized = Unauthorized
    exceptions.UnknownUser = UnknownUser
    exceptions.ConfigEntryNotReady = ConfigEntryNotReady

    helpers = ModuleType("homeassistant.helpers")

    update_coordinator = ModuleType("homeassistant.helpers.update_coordinator")

    class DataUpdateCoordinator:
        """Minimal DataUpdateCoordinator stub."""

        def __class_getitem__(cls, _item):
            return cls

        def __init__(self, hass, logger, name=None, update_interval=None):
            self.hass = hass
            self.logger = logger
            self.name = name
            self.update_interval = update_interval
            self.data = None
            self.last_update_success = True
            self.last_exception = None
            self._listeners = []

        def async_add_listener(self, listener):
            self._listeners.append(listener)

            def remove_listener():
                self._listeners.remove(listener)

            return remove_listener

        def async_set_updated_data(self, data):
            self.data = data
            self.last_update_success = True
            self.last_exception = None
            self.async_update_listeners()

        def async_update_listeners(self):
            for listener in list(self._listeners):
                listener()

        def async_set_update_error(self, err):
            self.last_exception = err
            self.last_update_success = False

    class CoordinatorEntity:
        """Minimal CoordinatorEntity stub."""

        def __class_getitem__(cls, _item):
            return cls

        def __init__(self, coordinator) -> None:
            self.coordinator = coordinator

        @property
        def unique_id(self):
            return getattr(self, "_attr_unique_id", None)

        @property
        def available(self) -> bool:
            return True

        def _handle_coordinator_update(self) -> None:
            # Like Home Assistant: a coordinator update writes the entity state.
            self.async_write_ha_state()

        async def async_added_to_hass(self) -> None:
            return None

        def async_on_remove(self, func) -> None:
            # Like Home Assistant: called back, in order, when removed.
            self.__dict__.setdefault("_on_remove", []).append(func)

    update_coordinator.DataUpdateCoordinator = DataUpdateCoordinator
    update_coordinator.CoordinatorEntity = CoordinatorEntity

    entity_platform = ModuleType("homeassistant.helpers.entity_platform")
    entity_platform.AddEntitiesCallback = object
    # hass.entity_platforms_stub: list of objects with .domain and .entities
    entity_platform.async_get_platforms = lambda hass, _integration: list(
        getattr(hass, "entity_platforms_stub", [])
    )

    config_validation = ModuleType("homeassistant.helpers.config_validation")

    def cv_string(value):
        if value is None or isinstance(value, (dict, list)):
            raise ValueError("expected a string")
        return str(value)

    def cv_boolean(value):
        if isinstance(value, bool):
            return value
        if str(value).lower() in ("true", "on", "yes", "1"):
            return True
        if str(value).lower() in ("false", "off", "no", "0"):
            return False
        raise ValueError("expected a boolean")

    def cv_time(value):
        # Mimics Home Assistant's lenient parsing, which the lock actions avoid.
        from datetime import time

        parts = str(value).split(":")
        return time(int(parts[0]), int(parts[1]))

    config_validation.string = cv_string
    config_validation.boolean = cv_boolean
    config_validation.datetime = lambda value: value
    config_validation.ensure_list = lambda value: value if isinstance(value, list) else [value]
    config_validation.time = cv_time

    def make_entity_service_schema(schema):
        # Entity target keys pass through the stub Schema unchanged.
        return sys.modules["voluptuous"].Schema(schema)

    config_validation.make_entity_service_schema = make_entity_service_schema
    config_validation.config_entry_only_config_schema = lambda domain: None
    helpers.config_validation = config_validation

    entity = ModuleType("homeassistant.helpers.entity")

    class Entity:
        """Minimal entity stub."""

    class EntityCategory:
        CONFIG = "config"
        DIAGNOSTIC = "diagnostic"

    entity.Entity = Entity
    entity.EntityCategory = EntityCategory

    device_registry = ModuleType("homeassistant.helpers.device_registry")

    @dataclass
    class DeviceInfo:
        identifiers: set[tuple[str, str]]
        name: str
        manufacturer: str
        model: str
        serial_number: str | None = None
        via_device: tuple[str, str] | None = None

    class DeviceRegistry:
        def __init__(self) -> None:
            self.devices: dict[frozenset[tuple[str, str]], SimpleNamespace] = {}

        def async_get_device(self, identifiers=None, **_kwargs):
            return self.devices.get(frozenset(identifiers or set()))

        def async_get_or_create(self, *, config_entry_id, identifiers, **kwargs):
            key = frozenset(identifiers)
            entry = self.devices.get(key)
            if entry is None:
                entry = SimpleNamespace(
                    id=str(len(self.devices) + 1), identifiers=set(identifiers),
                    config_entry_id=config_entry_id, via_device_id=None,
                )
                self.devices[key] = entry
            for name, value in kwargs.items():
                setattr(entry, name, value)
            return entry

        def async_get(self, device_id):
            for entry in self.devices.values():
                if entry.id == device_id:
                    return entry
            return None

        def async_update_device(self, device_id, **kwargs):
            entry = self.async_get(device_id)
            for name, value in kwargs.items():
                setattr(entry, name, value)
            return entry

        def async_remove_device(self, device_id):
            for identifiers, entry in list(self.devices.items()):
                if entry.id == device_id:
                    self.devices.pop(identifiers, None)

    _device_registry = DeviceRegistry()

    def async_get(_hass):
        return _device_registry

    def async_entries_for_config_entry(_registry, config_entry_id):
        return [
            entry
            for entry in _device_registry.devices.values()
            if getattr(entry, "config_entry_id", None) == config_entry_id
        ]

    device_registry.DeviceInfo = DeviceInfo
    device_registry.async_get = async_get
    device_registry.async_entries_for_config_entry = async_entries_for_config_entry

    entity_registry = ModuleType("homeassistant.helpers.entity_registry")

    class RegistryEntryDisabler:
        INTEGRATION = "integration"
        USER = "user"
        DEVICE = "device"

    class EntityRegistry:
        def __init__(self) -> None:
            self.entities: dict[str, SimpleNamespace] = {}

        def async_get(self, entity_id):
            return self.entities.get(entity_id)

        def async_get_entity_id(self, domain, platform, unique_id):
            for entity_id, entry in self.entities.items():
                if (
                    entity_id.startswith(f"{domain}.")
                    and getattr(entry, "platform", None) == platform
                    and getattr(entry, "unique_id", None) == unique_id
                ):
                    return entity_id
            return None

        def async_remove(self, entity_id):
            self.entities.pop(entity_id, None)

        def async_update_entity(self, entity_id, **kwargs):
            entry = self.entities[entity_id]
            for name, value in kwargs.items():
                setattr(entry, name, value)
            return entry

    _entity_registry = EntityRegistry()

    def async_get_entity_registry(_hass):
        return _entity_registry

    def async_entries_for_config_entry(_registry, config_entry_id):
        return [
            entry
            for entry in _entity_registry.entities.values()
            if getattr(entry, "config_entry_id", None) == config_entry_id
        ]

    entity_registry.async_get = async_get_entity_registry
    entity_registry.async_entries_for_config_entry = async_entries_for_config_entry
    entity_registry.RegistryEntryDisabler = RegistryEntryDisabler

    trigger_helper = ModuleType("homeassistant.helpers.trigger")
    trigger_helper.TriggerActionType = object
    trigger_helper.TriggerInfo = dict

    recorder_helper = ModuleType("homeassistant.helpers.recorder")
    recorder_helper.DATA_INSTANCE = "recorder_instance"

    storage = ModuleType("homeassistant.helpers.storage")

    class Store:
        """In-memory subset of Home Assistant's persistent Store helper.

        Mirrors the version gate in homeassistant.helpers.storage: loading data
        written by another version raises unless the integration supplies a
        migrate function, which this integration does not.
        """

        def __init__(self, _hass, version, _key) -> None:
            self.version = version
            self.data = None
            self.stored_version = version

        def __class_getitem__(cls, _item):
            return cls

        async def async_load(self):
            if self.data is None:
                return None
            if self.stored_version != self.version:
                raise NotImplementedError
            return self.data

        async def async_save(self, data) -> None:
            self.data = data
            self.stored_version = self.version

        def async_delay_save(self, data_func, _delay) -> None:
            self.data = data_func()
            self.stored_version = self.version

    storage.Store = Store

    util = ModuleType("homeassistant.util")
    dt = ModuleType("homeassistant.util.dt")

    def parse_datetime(value: str):
        return datetime.fromisoformat(value)

    def utcnow():
        return datetime.now(UTC)

    dt.parse_datetime = parse_datetime
    dt.utcnow = utcnow
    util.dt = dt

    components = ModuleType("homeassistant.components")

    sensor = ModuleType("homeassistant.components.sensor")

    class SensorEntity:
        async def async_remove(self) -> None:
            return None

    class SensorDeviceClass:
        BATTERY = "battery"
        ENERGY = "energy"
        POWER = "power"
        VOLUME_FLOW_RATE = "volume_flow_rate"
        TIMESTAMP = "timestamp"
        TEMPERATURE = "temperature"
        HUMIDITY = "humidity"
        WATER = "water"
        SIGNAL_STRENGTH = "signal_strength"

    class SensorStateClass:
        MEASUREMENT = "measurement"
        TOTAL_INCREASING = "total_increasing"

    sensor.SensorEntity = SensorEntity
    sensor.SensorDeviceClass = SensorDeviceClass
    sensor.SensorStateClass = SensorStateClass

    binary_sensor = ModuleType("homeassistant.components.binary_sensor")

    class BinarySensorEntity:
        async def async_remove(self) -> None:
            return None

    class BinarySensorDeviceClass:
        CONNECTIVITY = "connectivity"
        DOOR = "door"
        MOISTURE = "moisture"
        MOTION = "motion"
        VIBRATION = "vibration"
        PROBLEM = "problem"

    binary_sensor.BinarySensorEntity = BinarySensorEntity
    binary_sensor.BinarySensorDeviceClass = BinarySensorDeviceClass

    number = ModuleType("homeassistant.components.number")

    class NumberEntity:
        @property
        def name(self):
            return getattr(self, "_attr_name", None)

    class NumberMode:
        AUTO = "auto"
        BOX = "box"
        SLIDER = "slider"

    number.NumberEntity = NumberEntity
    number.NumberMode = NumberMode

    lock = ModuleType("homeassistant.components.lock")

    class LockEntity:
        async def async_remove(self) -> None:
            return None

    lock.LockEntity = LockEntity
    lock.DOMAIN = "lock"

    switch = ModuleType("homeassistant.components.switch")

    class SwitchEntity:
        async def async_remove(self) -> None:
            return None

    class SwitchDeviceClass:
        OUTLET = "outlet"

    switch.SwitchEntity = SwitchEntity
    switch.SwitchDeviceClass = SwitchDeviceClass


    button = ModuleType("homeassistant.components.button")

    class ButtonEntity:
        async def async_remove(self) -> None:
            return None

    button.ButtonEntity = ButtonEntity

    valve = ModuleType("homeassistant.components.valve")

    class ValveEntity:
        async def async_remove(self) -> None:
            return None

    class ValveDeviceClass:
        WATER = "water"
        GAS = "gas"

    class ValveEntityFeature:
        OPEN = 1
        CLOSE = 2
        SET_POSITION = 4

    def __or__(self, other: int) -> int:
        return int(self) | int(other)

    valve.ValveEntity = ValveEntity
    valve.ValveDeviceClass = ValveDeviceClass
    valve.ValveEntityFeature = ValveEntityFeature

    event_component = ModuleType("homeassistant.components.event")

    class EventEntity:
        _attr_event_types: tuple[str, ...] = ()
        last_event_type = None

        def _trigger_event(self, event_type, event_attributes=None) -> None:
            if event_type not in self._attr_event_types:
                raise ValueError(event_type)
            self.last_event_type = event_type

        async def async_remove(self) -> None:
            return None

    class EventDeviceClass:
        BUTTON = "button"
        DOORBELL = "doorbell"

    event_component.EventEntity = EventEntity
    event_component.EventDeviceClass = EventDeviceClass

    device_automation = ModuleType("homeassistant.components.device_automation")

    class _TriggerSchema:
        def __init__(self, schema=None) -> None:
            self.schema = dict(schema or {})

        def extend(self, schema):
            return _TriggerSchema({**self.schema, **schema})

    device_automation.DEVICE_TRIGGER_BASE_SCHEMA = _TriggerSchema()

    ha_component = ModuleType("homeassistant.components.homeassistant")
    ha_triggers = ModuleType("homeassistant.components.homeassistant.triggers")
    event_trigger = ModuleType("homeassistant.components.homeassistant.triggers.event")
    event_trigger.CONF_PLATFORM = "platform"
    event_trigger.CONF_EVENT_TYPE = "event_type"
    event_trigger.CONF_EVENT_DATA = "event_data"
    event_trigger.attached = []

    def event_trigger_schema(config):
        return dict(config)

    async def event_async_attach_trigger(
        hass, config, action, trigger_info, *, platform_type="event"
    ):
        event_trigger.attached.append(
            {"config": config, "action": action, "platform_type": platform_type}
        )
        return lambda: None

    event_trigger.TRIGGER_SCHEMA = event_trigger_schema
    event_trigger.async_attach_trigger = event_async_attach_trigger
    ha_triggers.event = event_trigger
    ha_component.triggers = ha_triggers

    const = ModuleType("homeassistant.const")
    const.PERCENTAGE = "%"
    const.SIGNAL_STRENGTH_DECIBELS_MILLIWATT = "dBm"
    const.CONF_DEVICE_ID = "device_id"
    const.CONF_DOMAIN = "domain"
    const.CONF_PLATFORM = "platform"
    const.CONF_TYPE = "type"
    const.ATTR_ENTITY_ID = "entity_id"
    const.ENTITY_MATCH_ALL = "all"
    const.ENTITY_MATCH_NONE = "none"

    class UnitOfTemperature:
        CELSIUS = "C"

    class UnitOfEnergy:
        KILO_WATT_HOUR = "kWh"

    class UnitOfPower:
        WATT = "W"

    class UnitOfVolumeFlowRate:
        LITERS_PER_MINUTE = "L/min"

    class UnitOfVolume:
        LITERS = "L"

    const.UnitOfTemperature = UnitOfTemperature
    const.UnitOfEnergy = UnitOfEnergy
    const.UnitOfPower = UnitOfPower
    const.UnitOfVolume = UnitOfVolume
    const.UnitOfVolumeFlowRate = UnitOfVolumeFlowRate

    homeassistant.core = core
    homeassistant.config_entries = config_entries
    homeassistant.exceptions = exceptions
    homeassistant.helpers = helpers
    homeassistant.util = util
    homeassistant.components = components
    homeassistant.const = const

    sys.modules["homeassistant"] = homeassistant
    sys.modules["homeassistant.core"] = core
    sys.modules["homeassistant.config_entries"] = config_entries
    sys.modules["homeassistant.exceptions"] = exceptions
    sys.modules["homeassistant.helpers"] = helpers
    sys.modules["homeassistant.helpers.update_coordinator"] = update_coordinator
    sys.modules["homeassistant.helpers.entity_platform"] = entity_platform
    sys.modules["homeassistant.helpers.entity"] = entity
    sys.modules["homeassistant.helpers.device_registry"] = device_registry
    sys.modules["homeassistant.helpers.entity_registry"] = entity_registry
    sys.modules["homeassistant.helpers.recorder"] = recorder_helper
    sys.modules["homeassistant.helpers.trigger"] = trigger_helper
    sys.modules["homeassistant.helpers.storage"] = storage
    sys.modules["homeassistant.util"] = util
    sys.modules["homeassistant.util.dt"] = dt
    sys.modules["homeassistant.components"] = components
    sys.modules["homeassistant.components.sensor"] = sensor
    sys.modules["homeassistant.components.binary_sensor"] = binary_sensor
    sys.modules["homeassistant.components.switch"] = switch
    sys.modules["homeassistant.components.lock"] = lock
    sys.modules["homeassistant.components.number"] = number
    sys.modules["homeassistant.helpers.config_validation"] = config_validation
    sys.modules["homeassistant.components.valve"] = valve
    sys.modules["homeassistant.components.button"] = button
    sys.modules["homeassistant.components.event"] = event_component
    sys.modules["homeassistant.components.device_automation"] = device_automation
    sys.modules["homeassistant.components.homeassistant"] = ha_component
    sys.modules["homeassistant.components.homeassistant.triggers"] = ha_triggers
    sys.modules["homeassistant.components.homeassistant.triggers.event"] = (
        event_trigger
    )
    helpers_typing = ModuleType("homeassistant.helpers.typing")
    helpers_typing.ConfigType = dict

    # Target resolution: entity_ids are taken as given; tests can set
    # target_stub.indirect to map area/device/label ids to entity ids.
    target = ModuleType("homeassistant.helpers.target")

    class TargetSelection:
        def __init__(self, config) -> None:
            def as_list(value):
                if value is None:
                    return []
                return [value] if isinstance(value, str) else list(value)

            self.entity_ids = set(as_list(config.get("entity_id")))
            self.indirect_ids = {
                key: set(as_list(config.get(key)))
                for key in ("area_id", "device_id", "floor_id", "label_id")
            }

    class SelectedEntities:
        def __init__(self, referenced, indirectly_referenced) -> None:
            self.referenced = referenced
            self.indirectly_referenced = indirectly_referenced

    target.indirect = {}

    def async_extract_referenced_entity_ids(hass, selection, expand_group=True, **_kwargs):
        indirect = set()
        for ids in selection.indirect_ids.values():
            for target_id in ids:
                indirect |= set(target.indirect.get(target_id, ()))
        return SelectedEntities(set(selection.entity_ids), indirect)

    target.TargetSelection = TargetSelection
    target.SelectedEntities = SelectedEntities
    target.async_extract_referenced_entity_ids = async_extract_referenced_entity_ids

    service = ModuleType("homeassistant.helpers.service")

    def async_register_platform_entity_service(hass, service_domain, service_name, **kwargs):
        hass.registered_entity_services[service_name] = kwargs

    service.async_register_platform_entity_service = async_register_platform_entity_service

    sys.modules["homeassistant.helpers.typing"] = helpers_typing
    sys.modules["homeassistant.helpers.target"] = target
    sys.modules["homeassistant.helpers.service"] = service
    helpers.typing = helpers_typing
    helpers.target = target
    helpers.service = service
    sys.modules["homeassistant.const"] = const


def _install_runtime_dependency_stubs() -> None:
    voluptuous = ModuleType("voluptuous")

    class _SchemaKey:
        def __init__(self, key, default=None) -> None:
            self.key = key
            self.default = default

        def __hash__(self) -> int:
            return hash((self.key, self.default))

        def __eq__(self, other) -> bool:
            return (
                isinstance(other, _SchemaKey)
                and self.key == other.key
                and self.default == other.default
            )

    class Invalid(Exception):
        """Validation failure."""

    def _validate(validator, value):
        if isinstance(validator, list):
            if not isinstance(value, list):
                raise Invalid("expected a list")
            return [_validate(validator[0], item) for item in value]
        if isinstance(validator, Schema):
            return validator(value)
        try:
            return validator(value)
        except Invalid:
            raise
        except (ValueError, TypeError) as err:
            raise Invalid(str(err)) from err

    class Schema:
        """Small working subset of voluptuous: dict schemas of validators."""

        def __init__(self, schema, extra=None) -> None:
            self.schema = schema

        def __call__(self, data):
            if not isinstance(self.schema, dict):
                return _validate(self.schema, data)
            if not isinstance(data, dict):
                raise Invalid("expected a dict")
            result = dict(data)  # keys outside the schema (targets) pass through
            for key, validator in self.schema.items():
                name = key.key if isinstance(key, _SchemaKey) else key
                if name in data:
                    result[name] = _validate(validator, data[name])
                elif isinstance(key, Required):
                    raise Invalid(f"required key not provided: {name}")
                elif key.default is not None:
                    result[name] = key.default() if callable(key.default) else key.default
            return result

    class Required(_SchemaKey):
        pass

    def All(*validators):
        def validate(value):
            for validator in validators:
                value = _validate(validator, value)
            return value

        return validate

    def Coerce(kind):
        return lambda value: kind(value)

    def In(container):
        def validate(value):
            if value not in container:
                raise Invalid(f"{value!r} is not one of {container}")
            return value

        return validate

    def Match(pattern):
        import re

        def validate(value):
            if not isinstance(value, str) or re.match(pattern, value) is None:
                raise Invalid(f"{value!r} does not match {pattern}")
            return value

        return validate

    def Range(min=None, max=None):
        def validate(value):
            if (min is not None and value < min) or (max is not None and value > max):
                raise Invalid(f"{value!r} is out of range")
            return value

        return validate

    voluptuous.Invalid = Invalid
    voluptuous.Schema = Schema
    voluptuous.All = All
    voluptuous.Coerce = Coerce
    voluptuous.In = In
    voluptuous.Match = Match
    voluptuous.Range = Range
    voluptuous.Required = Required
    voluptuous.Optional = _SchemaKey
    sys.modules["voluptuous"] = voluptuous

    aiohttp = ModuleType("aiohttp")

    class ClientSession:
        def __init__(self, *, trace_configs: Iterable[object] = ()) -> None:
            self.trace_configs = list(trace_configs)

        async def close(self) -> None:
            return None

    class TraceConfig:
        def __init__(self) -> None:
            self.on_request_headers_sent: list[object] = []

    class ClientError(Exception):
        """Minimal aiohttp error stub."""

    class ClientConnectionError(ClientError):
        """Minimal aiohttp connection error stub."""

    class ClientConnectorError(ClientConnectionError):
        """No connection could be made."""

    aiohttp.ClientSession = ClientSession
    aiohttp.TraceConfig = TraceConfig
    aiohttp.ClientError = ClientError
    aiohttp.ClientConnectionError = ClientConnectionError
    aiohttp.ClientConnectorError = ClientConnectorError
    sys.modules["aiohttp"] = aiohttp

    paho = ModuleType("paho")
    mqtt_pkg = ModuleType("paho.mqtt")
    mqtt_client = ModuleType("paho.mqtt.client")

    class MQTTMessage:
        payload = b""

    class CallbackAPIVersion:
        VERSION2 = object()

    class Client:
        def __init__(self, *_args, **_kwargs) -> None:
            pass

        def username_pw_set(self, *_args, **_kwargs) -> None:
            pass

        def connect_async(self, *_args, **_kwargs) -> None:
            pass

        def loop_start(self) -> None:
            pass

        def loop_stop(self) -> None:
            pass

        def disconnect(self) -> None:
            pass

        def subscribe(self, *_args, **_kwargs) -> None:
            pass

    mqtt_client.MQTTMessage = MQTTMessage
    mqtt_client.CallbackAPIVersion = CallbackAPIVersion
    mqtt_client.Client = Client

    paho.mqtt = mqtt_pkg
    mqtt_pkg.client = mqtt_client

    sys.modules["paho"] = paho
    sys.modules["paho.mqtt"] = mqtt_pkg
    sys.modules["paho.mqtt.client"] = mqtt_client


_install_homeassistant_stubs()
_install_runtime_dependency_stubs()

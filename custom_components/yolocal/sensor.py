"""Sensor platform for YoLink Local integration."""

from __future__ import annotations

from datetime import datetime

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    PERCENTAGE,
    SIGNAL_STRENGTH_DECIBELS_MILLIWATT,
    UnitOfEnergy,
    UnitOfPower,
    UnitOfTemperature,
    UnitOfVolume,
    UnitOfVolumeFlowRate,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN, LOCK_V2_DEVICE_TYPE
from .coordinator import (
    NO_BATTERY_SENTINEL,
    YoLocalCoordinator,
    device_contact_timestamp,
    device_signal_strength,
)
from .entity import YoLocalEntity, async_setup_device_entities, device_attributes
from .hub import build_hub_sensors

METER_STEP_FACTOR_SCALE = 100_000
# WaterMeterController models whose meterStepFactor is steps per meterUnit, so a
# raw count converts as raw / factor in that unit. Confirmed for the YS5018-UC by
# captures/devices/WaterMeterController-2; every other model keeps the scaled
# step size (raw x factor / METER_STEP_FACTOR_SCALE) until captures show otherwise.
STEPS_PER_UNIT_MODELS = ("YS5018",)
# Liters per WaterMeterController meterUnit code (the codes yolink-api uses).
METER_UNIT_LITERS: dict[int, float] = {
    0: 3.785411784,  # US gallon
    1: 2831.6846592,  # hundred cubic feet
    2: 1000.0,  # cubic meter
    3: 1.0,  # liter
}
# WaterMeterController models that send dailyUsage as a bare count, so they have
# no Daily usage count.
BARE_DAILY_USAGE_MODELS = ("YS5018",)
# WaterMeterController models that report a temperature.
WATER_METER_TEMPERATURE_MODELS = ("YS5018",)

# The (meterUnit, meterStepFactor) for which the YS5018-UC flowRate is confirmed
# to count 0.1 L/min (captures/devices/WaterMeterController-2). Whether it scales
# with the meter unit is not known, so any other setup shows no value.
FLOW_RATE_CONFIRMED_SETUP = (3, 10)


def is_steps_per_unit_model(model: str | None) -> bool:
    """Return whether the hub identifies a steps-per-unit model (YS5018-UC)."""
    return model is not None and model.startswith(STEPS_PER_UNIT_MODELS)


def sends_bare_daily_usage(model: str | None) -> bool:
    """Return whether the hub identifies a model that has no Daily usage count."""
    return model is not None and model.startswith(BARE_DAILY_USAGE_MODELS)


def reports_temperature(model: str | None) -> bool:
    """Return whether the hub identifies a water meter with a temperature (YS5018-UC)."""
    return model is not None and model.startswith(WATER_METER_TEMPERATURE_MODELS)


def water_meter_volume(
    raw: int | float,
    factor: int | float,
    model: str | None,
    meter_unit: object = None,
) -> float | None:
    """Convert a raw WaterMeterController count into liters.

    There is no reading until the hub names the model: the YS5018-UC and the
    other models convert the same count about 1000x apart, and a guess that is
    corrected later would show as usage in Home Assistant's statistics.
    """
    if model is None:
        return None
    if is_steps_per_unit_model(model):
        liters = (
            METER_UNIT_LITERS.get(meter_unit)
            if isinstance(meter_unit, int) and not isinstance(meter_unit, bool)
            else None
        )
        if factor <= 0 or liters is None:
            # Without a positive factor and a known unit there is no safe reading.
            return None
        return raw / factor * liters
    # Every other named model keeps the conversion this integration has always
    # used for this device type, including models without a capture. That is a
    # deliberate exception to showing unknown for unconfirmed data: it is the
    # existing behaviour, no report says it is wrong for those models, and
    # dropping it would take working readings away from their users. A new
    # conversion is added only with captures that confirm it.
    if factor <= 0:
        return None
    return raw * factor / METER_STEP_FACTOR_SCALE


def _device_has_battery(coordinator: YoLocalCoordinator, device) -> bool:
    """Recognize battery support from the payload or a prior HA entity."""
    return coordinator.device_has_battery(
        device.device_id, coordinator.get_state(device.device_id)
    )


def _battery_support_settled(coordinator: YoLocalCoordinator, device) -> bool:
    """Retire a leftover battery row only once a read this session showed no battery."""
    return coordinator.battery_support_settled(device.device_id)


def _device_has_record_interval(coordinator: YoLocalCoordinator, device) -> bool:
    """Discover sampling support from the THSensor payload."""
    if device.device_type != "THSensor":
        return False
    state = coordinator.get_state(device.device_id)
    nested = state.get("state")
    return state.get("recordInterval") is not None or (
        isinstance(nested, dict) and nested.get("recordInterval") is not None
    )


def _lock_has_open_remind(coordinator: YoLocalCoordinator, device) -> bool:
    """Discover the LockV2 door-left-open reminder once its settings arrive."""
    return (
        device.device_type == LOCK_V2_DEVICE_TYPE
        and "openRemind" in device_attributes(coordinator, device)
    )


def _sensor_discovery_needed(coordinator, device, existing) -> bool:
    """Rebuild entities when an optional diagnostic should appear or retire.

    Comparing both directions is what lets a battery sensor for a device the hub
    never reports a level for be removed instead of lingering forever.
    """
    battery_wanted = _device_has_battery(coordinator, device)
    battery_present = any(
        isinstance(entity, YoLocalBatterySensor) for entity in existing
    )
    record_wanted = _device_has_record_interval(coordinator, device)
    record_present = any(
        isinstance(entity, YoLocalTHRecordIntervalSensor) for entity in existing
    )
    open_remind_missing = _lock_has_open_remind(coordinator, device) and not any(
        isinstance(entity, YoLocalLockOpenRemindSensor) for entity in existing
    )
    return (
        battery_wanted != battery_present
        or record_wanted != record_present
        or open_remind_missing
    )


def build_sensor_entities(
    coordinator: YoLocalCoordinator,
    device,
) -> list[SensorEntity]:
    """Build all sensor entities for a device."""
    entities: list[SensorEntity] = [
        YoLocalFirmwareSensor(coordinator, device),
        YoLocalLastReportedSensor(coordinator, device),
        YoLocalSignalStrengthSensor(coordinator, device),
    ]
    if _device_has_battery(coordinator, device):
        entities.insert(0, YoLocalBatterySensor(coordinator, device))

    if device.device_type == "THSensor":
        has_threshold_sensors = device.model not in {"YS8003-UC", "YS8004-UC"}
        entities.append(YoLocalTemperatureSensor(coordinator, device))
        if device.display_type == "THSensor":
            entities.append(YoLocalTHModeSensor(coordinator, device))
        entities.append(YoLocalTHIntervalSensor(coordinator, device))
        if _device_has_record_interval(coordinator, device):
            entities.append(YoLocalTHRecordIntervalSensor(coordinator, device))
        entities.append(
            YoLocalTHCorrectionSensor(coordinator, device, "temperature")
        )
        if has_threshold_sensors:
            entities.append(
                YoLocalTHLimitSensor(coordinator, device, "temperature", "max")
            )
            entities.append(
                YoLocalTHLimitSensor(coordinator, device, "temperature", "min")
            )
        if device.display_type != "TempSensor":
            entities.append(YoLocalHumiditySensor(coordinator, device))
            entities.append(
                YoLocalTHCorrectionSensor(coordinator, device, "humidity")
            )
            if has_threshold_sensors:
                entities.append(
                    YoLocalTHLimitSensor(coordinator, device, "humidity", "max")
                )
                entities.append(
                    YoLocalTHLimitSensor(coordinator, device, "humidity", "min")
                )
    elif device.device_type == "MotionSensor":
        entities.extend(
            [
                YoLocalDeviceTemperatureSensor(coordinator, device),
                YoLocalMotionSensitivitySensor(coordinator, device),
                YoLocalMotionNoMotionDelaySensor(coordinator, device),
                YoLocalMotionAlertIntervalSensor(coordinator, device),
            ]
        )
    elif device.device_type == "LeakSensor":
        entities.extend(
            [
                YoLocalDeviceTemperatureSensor(coordinator, device),
                YoLocalLeakSensorModeSensor(coordinator, device),
                YoLocalLeakIntervalSensor(coordinator, device),
            ]
        )
    elif device.device_type == "DoorSensor":
        entities.extend(
            [
                YoLocalDoorDelaySensor(coordinator, device),
                YoLocalDoorOpenRemindDelaySensor(coordinator, device),
                YoLocalDoorAlertIntervalSensor(coordinator, device),
            ]
        )
    elif device.device_type == "Outlet":
        entities.extend(
            [
                YoLocalOutletPowerSensor(coordinator, device),
                YoLocalOutletEnergySensor(coordinator, device),
            ]
        )
    elif device.device_type == LOCK_V2_DEVICE_TYPE:
        if _lock_has_open_remind(coordinator, device):
            entities.append(YoLocalLockOpenRemindSensor(coordinator, device))
    elif device.device_type == "WaterMeterController":
        if is_steps_per_unit_model(device.model):
            entities.append(YoLocalWaterFlowRateSensor(coordinator, device))
        bare_daily_usage = sends_bare_daily_usage(device.model)
        entities.extend(
            YoLocalWaterMeterReadingSensor(coordinator, device, key, name, parent)
            for key, name, parent in (
                ("meter", "Meter reading", None),
                ("amount", "Daily usage", "dailyUsage"),
                ("times", "Daily usage count", "dailyUsage"),
                ("amount", "Recent usage", "recentUsage"),
                ("duration", "Recent usage duration", "recentUsage"),
            )
            if not (bare_daily_usage and key == "times")
        )
        if reports_temperature(device.model):
            entities.append(YoLocalTemperatureSensor(coordinator, device))

    return entities


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up YoLink sensors from a config entry."""
    coordinator = hass.data[DOMAIN][entry.entry_id]
    registry = er.async_get(hass)
    signal_sensors_enabled = False

    @callback
    def enable_supported_signal_sensors() -> None:
        """Apply the new hub-wide default to previously disabled signal sensors."""
        nonlocal signal_sensors_enabled
        if signal_sensors_enabled or not coordinator.hub_reports_signal_strength:
            return
        for row in er.async_entries_for_config_entry(registry, entry.entry_id):
            if (
                row.entity_id.startswith("sensor.")
                and row.unique_id.endswith("_signal_strength")
                and row.platform == DOMAIN
                and row.disabled_by == er.RegistryEntryDisabler.INTEGRATION
            ):
                registry.async_update_entity(row.entity_id, disabled_by=None)
        signal_sensors_enabled = True

    if not getattr(entry, "pref_disable_new_entities", False):
        enable_supported_signal_sensors()
        if not signal_sensors_enabled:
            entry.async_on_unload(
                coordinator.async_add_listener(enable_supported_signal_sensors)
            )

    await async_setup_device_entities(
        hass,
        entry,
        async_add_entities,
        build_sensor_entities,
        refresh_needed=_sensor_discovery_needed,
        retirable_suffixes=_retirable_sensor_suffixes,
        retire_domain="sensor",
        retire_ready=_battery_support_settled,
    )
    # The gateway ID is already displayed as the hub device's serial number.
    gateway_entity_id = registry.async_get_entity_id(
        "sensor", DOMAIN, f"{coordinator.hub_device_id}_gateway_id"
    )
    if gateway_entity_id is not None:
        registry.async_remove(gateway_entity_id)
    async_add_entities(build_hub_sensors(coordinator))


def _retirable_sensor_suffixes(device) -> tuple[str, ...]:
    """Return the sensor rows to retire for a device.

    The Daily usage count row is retired only once the hub identifies the device
    as a model that sends dailyUsage as a bare count (the YS5018-UC), the same
    test that decides the row is not built.
    """
    if device.device_type == "WaterMeterController" and sends_bare_daily_usage(device.model):
        return ("_battery", "_dailyUsage_times")
    return ("_battery",)


class YoLocalWaterMeterReadingSensor(YoLocalEntity, SensorEntity):
    """Expose a meter or usage reading, converting volume counts to liters."""

    def __init__(
        self,
        coordinator: YoLocalCoordinator,
        device,
        key: str,
        name: str,
        parent: str | None,
    ) -> None:
        super().__init__(coordinator, device)
        self._key = key
        self._parent = parent
        self._attr_name = name
        if key == "meter" or key == "amount":
            self._attr_device_class = SensorDeviceClass.WATER
            self._attr_native_unit_of_measurement = UnitOfVolume.LITERS
            self._attr_suggested_display_precision = 2
            if key == "meter" or parent == "dailyUsage":
                self._attr_state_class = SensorStateClass.TOTAL_INCREASING
        if parent == "recentUsage" and key == "duration":
            self._attr_native_unit_of_measurement = "min"
        suffix = f"{parent}_{key}" if parent else key
        self._attr_unique_id = f"{device.device_id}_{suffix}"

    @property
    def _model(self) -> str | None:
        """Return the model the hub identifies now.

        A later scan can name a model the first device list left out. The
        entity is kept then (same unique ID), so its conversion follows the
        coordinator's device rather than the one it was created with.
        """
        return self.coordinator.devices.get(self._device.device_id, self._device).model

    @property
    def native_value(self) -> int | float | None:
        value = (
            self.state_value(self._parent, fallback=True)
            if self._parent
            else self.state_value(self._key)
        )
        if self._parent:
            if isinstance(value, dict):
                value = value.get(self._key)
            elif not (
                self._parent == "dailyUsage"
                and self._key == "amount"
                and sends_bare_daily_usage(self._model)
            ):
                # Only a model that sends dailyUsage as a bare count (the
                # YS5018-UC) has it read as the amount; others keep no value.
                value = None
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            return None
        if self._key not in {"meter", "amount"}:
            return value

        attributes = self.state_value("attributes", fallback=True)
        factor = attributes.get("meterStepFactor") if isinstance(attributes, dict) else None
        if not isinstance(factor, (int, float)) or isinstance(factor, bool):
            volume = None
        else:
            volume = water_meter_volume(
                value, factor, self._model, attributes.get("meterUnit")
            )
        if not is_steps_per_unit_model(self._model):
            return volume
        return self.coordinator.settled_meter_volume(
            self._device.device_id, self._parent or self._key, value, volume
        )


class YoLocalWaterFlowRateSensor(YoLocalEntity, SensorEntity):
    """Current flow rate of a YS5018-UC."""

    _attr_device_class = SensorDeviceClass.VOLUME_FLOW_RATE
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = UnitOfVolumeFlowRate.LITERS_PER_MINUTE
    _attr_suggested_display_precision = 2
    _attr_name = "Flow rate"

    def __init__(self, coordinator: YoLocalCoordinator, device) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator, device)
        self._attr_unique_id = f"{device.device_id}_flowRate"

    @property
    def native_value(self) -> float | None:
        """Return the flow rate, only for the meter setup its unit is known for."""
        rate = self.state_value("flowRate")
        attributes = self.state_value("attributes", fallback=True)
        if (
            not isinstance(rate, (int, float))
            or isinstance(rate, bool)
            or not isinstance(attributes, dict)
            or (attributes.get("meterUnit"), attributes.get("meterStepFactor"))
            != FLOW_RATE_CONFIRMED_SETUP
        ):
            return None
        return rate / 10


class YoLocalLockOpenRemindSensor(YoLocalEntity, SensorEntity):
    """Door-left-open reminder setting reported by a LockV2 (0 = off)."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_name = "Open remind delay"

    def __init__(self, coordinator: YoLocalCoordinator, device) -> None:
        super().__init__(coordinator, device)
        self._attr_unique_id = f"{device.device_id}_open_remind_delay"

    @property
    def native_value(self) -> int | None:
        value = device_attributes(self.coordinator, self._device).get("openRemind")
        return value if isinstance(value, int) and not isinstance(value, bool) else None


class YoLocalBatterySensor(YoLocalEntity, SensorEntity):
    """Battery sensor for YoLink devices."""

    _attr_device_class = SensorDeviceClass.BATTERY
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_name = "Battery"

    def __init__(self, coordinator: YoLocalCoordinator, device) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator, device)
        self._attr_unique_id = f"{device.device_id}_battery"

    @property
    def available(self) -> bool:
        """Keep the inferred empty battery visible when the device is offline."""
        return True

    @property
    def native_value(self) -> int | None:
        """Return the battery level as percentage."""
        if not super().available:
            return 0

        level = self.state_value("battery", fallback=True)

        if level is None or level == NO_BATTERY_SENTINEL:
            return None
        return min(level * 25, 100)


class YoLocalFirmwareSensor(YoLocalEntity, SensorEntity):
    """Firmware version sensor for YoLink devices."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_name = "Firmware"

    def __init__(self, coordinator: YoLocalCoordinator, device) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator, device)
        self._attr_unique_id = f"{device.device_id}_firmware"

    @property
    def native_value(self) -> str | None:
        """Return the firmware version."""
        return self.state_value("version", fallback=True)


class YoLocalLastReportedSensor(YoLocalEntity, SensorEntity):
    """Last reported timestamp sensor for YoLink devices."""

    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_name = "Last reported"

    def __init__(self, coordinator: YoLocalCoordinator, device) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator, device)
        self._attr_unique_id = f"{device.device_id}_last_reported"
        self._last_native_value: datetime | None = None

    @property
    def available(self) -> bool:
        """Keep the diagnostic timestamp available when a value exists."""
        return self.native_value is not None

    @property
    def native_value(self) -> datetime | None:
        """Return the most recent evidence of device contact.

        ``reportAt`` arrives only from ``getState``, while MQTT reports carry no
        device timestamp at all, so a fixed field precedence would freeze this
        diagnostic between polls. Reading the same contact value the availability
        rule uses keeps the displayed age and the offline decision from ever
        disagreeing.
        """
        reported = device_contact_timestamp(self.device_state)
        if reported is None:
            reported = self.coordinator.last_contact_at(self._device.device_id)
        if reported is not None:
            self._last_native_value = reported
            return reported
        return self._last_native_value


class YoLocalSignalStrengthSensor(YoLocalEntity, SensorEntity):
    """LoRa signal strength between a YoLink device and the hub."""

    _attr_device_class = SensorDeviceClass.SIGNAL_STRENGTH
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = SIGNAL_STRENGTH_DECIBELS_MILLIWATT
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_name = "Signal strength"

    def __init__(self, coordinator: YoLocalCoordinator, device) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator, device)
        self._attr_unique_id = f"{device.device_id}_signal_strength"

    @property
    def entity_registry_enabled_default(self) -> bool:
        """Enable all signal sensors once the hub supplies a valid reading."""
        return self.coordinator.hub_reports_signal_strength

    @property
    def native_value(self) -> int | float | None:
        """Return the signal in dBm. Some hubs send 0, which means not measured."""
        return device_signal_strength(self.device_state)


class YoLocalTemperatureSensor(YoLocalEntity, SensorEntity):
    """Temperature sensor for YoLink THSensor and the YS5018-UC water meter."""

    _attr_device_class = SensorDeviceClass.TEMPERATURE
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
    _attr_name = "Temperature"

    def __init__(self, coordinator: YoLocalCoordinator, device) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator, device)
        self._attr_unique_id = f"{device.device_id}_temperature"

    @property
    def native_value(self) -> float | None:
        """Return the temperature."""
        return self.state_value("temperature", fallback=True)


class YoLocalHumiditySensor(YoLocalEntity, SensorEntity):
    """Humidity sensor for YoLink THSensor."""

    _attr_device_class = SensorDeviceClass.HUMIDITY
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_name = "Humidity"

    def __init__(self, coordinator: YoLocalCoordinator, device) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator, device)
        self._attr_unique_id = f"{device.device_id}_humidity"

    @property
    def native_value(self) -> float | None:
        """Return the humidity."""
        return self.state_value("humidity", fallback=True)


class YoLocalTHModeSensor(YoLocalEntity, SensorEntity):
    """Temperature unit mode sensor for YoLink THSensor."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_name = "LCD temperature unit"

    def __init__(self, coordinator: YoLocalCoordinator, device) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator, device)
        self._attr_unique_id = f"{device.device_id}_temp_unit"

    @property
    def native_value(self) -> str | None:
        """Return the LCD display temperature unit (C/F)."""
        mode = (
            self.state_value("mode", fallback=True)
            or self.state_value("tempUnit", fallback=True)
            or self.state_value("temperatureUnit", fallback=True)
            or self.state_value("unit", fallback=True)
        )
        if mode is None:
            return None

        normalized = str(mode).strip().lower()
        if normalized in {"c", "0", "celsius", "centigrade", "cel"}:
            return "C"
        if normalized in {"f", "1", "fahrenheit", "fahr"}:
            return "F"
        return str(mode).upper()


class YoLocalTHIntervalSensor(YoLocalEntity, SensorEntity):
    """Continuous alert interval sensor for YoLink THSensor."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_native_unit_of_measurement = "min"
    _attr_name = "Continuous alert interval"

    def __init__(self, coordinator: YoLocalCoordinator, device) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator, device)
        self._attr_unique_id = f"{device.device_id}_interval"

    @property
    def native_value(self) -> int | None:
        """Return the interval between repeated alerts."""
        return self.state_value("interval", fallback=True)


class YoLocalTHRecordIntervalSensor(YoLocalEntity, SensorEntity):
    """Recording interval sensor for THSensor models that report it."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_native_unit_of_measurement = "min"
    _attr_name = "Record interval"

    def __init__(self, coordinator: YoLocalCoordinator, device) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator, device)
        self._attr_unique_id = f"{device.device_id}_record_interval"

    @property
    def native_value(self) -> int | None:
        """Return the configured sample interval."""
        return self.state_value("recordInterval", fallback=True)


class YoLocalTHCorrectionSensor(YoLocalEntity, SensorEntity):
    """Calibration correction sensor for YoLink THSensor."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(
        self,
        coordinator: YoLocalCoordinator,
        device,
        measurement_type: str,
    ) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator, device)
        self._measurement_type = measurement_type
        if measurement_type == "temperature":
            self._attr_name = "Temperature correction"
            self._attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
            self._attr_unique_id = f"{device.device_id}_temp_correction"
        else:
            self._attr_name = "Humidity correction"
            self._attr_native_unit_of_measurement = PERCENTAGE
            self._attr_device_class = SensorDeviceClass.HUMIDITY
            self._attr_unique_id = f"{device.device_id}_humidity_correction"

    @property
    def native_value(self) -> int | None:
        """Return the calibration correction value."""
        if self._measurement_type == "temperature":
            return self.state_value("tempCorrection", fallback=True)
        return self.state_value("humidityCorrection", fallback=True)


class YoLocalTHLimitSensor(YoLocalEntity, SensorEntity):
    """Alarm threshold limit sensor for YoLink THSensor."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(
        self,
        coordinator: YoLocalCoordinator,
        device,
        measurement_type: str,
        limit_type: str,
    ) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator, device)
        self._measurement_type = measurement_type
        self._limit_type = limit_type
        limit_name = "max" if limit_type == "max" else "min"
        if measurement_type == "temperature":
            self._attr_name = f"Temperature {limit_name} threshold"
            self._attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
            self._attr_device_class = SensorDeviceClass.TEMPERATURE
            self._attr_unique_id = f"{device.device_id}_temp_{limit_type}"
        else:
            self._attr_name = f"Humidity {limit_name} threshold"
            self._attr_native_unit_of_measurement = PERCENTAGE
            self._attr_device_class = SensorDeviceClass.HUMIDITY
            self._attr_unique_id = f"{device.device_id}_humidity_{limit_type}"

    @property
    def native_value(self) -> int | float | None:
        """Return the alarm threshold."""
        state = self.nested_device_state
        if self._measurement_type == "temperature":
            limits = state.get("tempLimit", {})
            if not isinstance(limits, dict):
                limits = self.device_state.get("tempLimit", {})
        else:
            limits = state.get("humidityLimit", {})
            if not isinstance(limits, dict):
                limits = self.device_state.get("humidityLimit", {})

        if isinstance(limits, dict):
            value = limits.get(self._limit_type)
            if value is not None:
                if self._measurement_type == "temperature":
                    if value < -100 or value > 100:
                        return None
                else:
                    if value < 0 or value > 100:
                        return None
            return value
        return None


class YoLocalDeviceTemperatureSensor(YoLocalEntity, SensorEntity):
    """Device internal temperature sensor for YoLink sensors."""

    _attr_device_class = SensorDeviceClass.TEMPERATURE
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_name = "Device temperature"

    def __init__(self, coordinator: YoLocalCoordinator, device) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator, device)
        self._attr_unique_id = f"{device.device_id}_dev_temperature"

    @property
    def native_value(self) -> int | None:
        """Return the device temperature."""
        return self.state_value("devTemperature")


class YoLocalOutletPowerSensor(YoLocalEntity, SensorEntity):
    """Active power sensor for YoLink outlets."""

    _attr_device_class = SensorDeviceClass.POWER
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = UnitOfPower.WATT
    _attr_suggested_display_precision = 1
    _attr_name = "Power"

    def __init__(self, coordinator: YoLocalCoordinator, device) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator, device)
        self._attr_unique_id = f"{device.device_id}_power"

    @property
    def native_value(self) -> float | None:
        """Return active power in watts from the Outlet deciwatt field."""
        power = self.state_value("power", fallback=True)
        if power is None:
            return None
        return float(power) / 10


class YoLocalOutletEnergySensor(YoLocalEntity, SensorEntity):
    """Accumulated energy sensor for YoLink outlets."""

    _attr_device_class = SensorDeviceClass.ENERGY
    # The outlet's counter has been seen to restart at zero.
    _attr_state_class = SensorStateClass.TOTAL_INCREASING
    _attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
    _attr_suggested_display_precision = 2
    _attr_name = "Energy"

    def __init__(self, coordinator: YoLocalCoordinator, device) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator, device)
        self._attr_unique_id = f"{device.device_id}_energy"

    @property
    def native_value(self) -> float | None:
        """Return energy in kWh; the Outlet ``watt`` field counts 0.01 kWh."""
        energy = self.state_value("watt", fallback=True)
        if not isinstance(energy, (int, float)) or isinstance(energy, bool):
            return None
        return float(energy) / 100


class YoLocalMotionSensitivitySensor(YoLocalEntity, SensorEntity):
    """Sensitivity sensor for YoLink MotionSensor."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_name = "Sensitivity"

    def __init__(self, coordinator: YoLocalCoordinator, device) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator, device)
        self._attr_unique_id = f"{device.device_id}_sensitivity"

    @property
    def native_value(self) -> int | None:
        """Return the sensitivity level (1-5)."""
        return self.state_value("sensitivity")


class YoLocalMotionNoMotionDelaySensor(YoLocalEntity, SensorEntity):
    """No-motion delay sensor for YoLink MotionSensor."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_native_unit_of_measurement = "min"
    _attr_name = "No-motion delay"

    def __init__(self, coordinator: YoLocalCoordinator, device) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator, device)
        self._attr_unique_id = f"{device.device_id}_nomotion_delay"

    @property
    def native_value(self) -> int | None:
        """Return the no-motion delay in minutes."""
        return self.state_value("nomotionDelay")


class YoLocalMotionAlertIntervalSensor(YoLocalEntity, SensorEntity):
    """Alert interval sensor for YoLink MotionSensor."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_native_unit_of_measurement = "min"
    _attr_name = "Alert interval"

    def __init__(self, coordinator: YoLocalCoordinator, device) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator, device)
        self._attr_unique_id = f"{device.device_id}_alert_interval"

    @property
    def native_value(self) -> int | None:
        """Return the alert interval."""
        return self.state_value("alertInterval")


class YoLocalLeakSensorModeSensor(YoLocalEntity, SensorEntity):
    """Sensor mode sensor for YoLink LeakSensor."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_name = "Sensor mode"

    def __init__(self, coordinator: YoLocalCoordinator, device) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator, device)
        self._attr_unique_id = f"{device.device_id}_sensor_mode"

    @property
    def native_value(self) -> str | None:
        """Return the sensor mode."""
        return self.state_value("sensorMode")


class YoLocalLeakIntervalSensor(YoLocalEntity, SensorEntity):
    """Reporting interval sensor for YoLink LeakSensor."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_native_unit_of_measurement = "min"
    _attr_name = "Reporting interval"

    def __init__(self, coordinator: YoLocalCoordinator, device) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator, device)
        self._attr_unique_id = f"{device.device_id}_interval"

    @property
    def native_value(self) -> int | None:
        """Return the reporting interval."""
        return self.state_value("interval")


class YoLocalDoorDelaySensor(YoLocalEntity, SensorEntity):
    """Delay sensor for YoLink DoorSensor."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_native_unit_of_measurement = "s"
    _attr_name = "Delay"

    def __init__(self, coordinator: YoLocalCoordinator, device) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator, device)
        self._attr_unique_id = f"{device.device_id}_delay"

    @property
    def native_value(self) -> int | None:
        """Return the delay in seconds."""
        return self.state_value("delay")


class YoLocalDoorOpenRemindDelaySensor(YoLocalEntity, SensorEntity):
    """Open remind delay sensor for YoLink DoorSensor."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_native_unit_of_measurement = "min"
    _attr_name = "Open remind delay"

    def __init__(self, coordinator: YoLocalCoordinator, device) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator, device)
        self._attr_unique_id = f"{device.device_id}_open_remind_delay"

    @property
    def native_value(self) -> int | None:
        """Return the open remind delay in minutes."""
        return self.state_value("openRemindDelay")


class YoLocalDoorAlertIntervalSensor(YoLocalEntity, SensorEntity):
    """Alert interval sensor for YoLink DoorSensor."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_native_unit_of_measurement = "min"
    _attr_name = "Alert interval"

    def __init__(self, coordinator: YoLocalCoordinator, device) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator, device)
        self._attr_unique_id = f"{device.device_id}_alert_interval"

    @property
    def native_value(self) -> int | None:
        """Return the alert interval."""
        return self.state_value("alertInterval")

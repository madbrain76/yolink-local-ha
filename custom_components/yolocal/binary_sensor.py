"""Binary sensor platform for YoLink Local integration."""

from __future__ import annotations

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .api import Device
from .const import DOMAIN, LOCK_V2_DEVICE_TYPE
from .coordinator import NO_BATTERY_SENTINEL, YoLocalCoordinator
from .entity import YoLocalEntity, async_setup_device_entities, refresh_when_missing
from .hub import build_hub_binary_sensors

DEVICE_TYPE_TO_CLASS = {
    "DoorSensor": BinarySensorDeviceClass.DOOR,
    "LeakSensor": BinarySensorDeviceClass.MOISTURE,
    "MotionSensor": BinarySensorDeviceClass.MOTION,
    "VibrationSensor": BinarySensorDeviceClass.VIBRATION,
}

DEVICE_TYPE_TO_ON_STATE = {
    "DoorSensor": "open",
    "LeakSensor": "alert",
    "MotionSensor": "alert",
    "VibrationSensor": "alert",
}

# Device types with a known "off" state. Any state other than these two shows as
# unknown, so a leak sensor never reads as dry from a state nobody has captured.
DEVICE_TYPE_TO_OFF_STATE = {
    "LeakSensor": "normal",
}

# In Water Exhausted Monitor mode (sensorMode "WaterPeak") a YS7904-UC reports
# "full" with water present and "dry" without, instead of "alert" and "normal"
# (captures/devices/LeakSensor-2).
LEAK_STATE_ALIASES = {"full": "alert", "dry": "normal"}

# WaterMeterController alarm flags differ by model. The YS5018-UC set comes from
# captures/devices/WaterMeterController-2; other models keep the YS5009-UC set.
WATER_METER_ALARMS: tuple[tuple[str, str], ...] = (
    ("leak", "Leak alarm"),
    ("overrunAmount24H", "Daily amount alarm"),
    ("overrunDurationOnce", "Duration alarm"),
    ("overrunTimes24H", "Daily usage count alarm"),
    ("reminder", "Reminder alarm"),
    ("valveError", "Valve error"),
)
YS5018_WATER_METER_ALARMS: tuple[tuple[str, str], ...] = (
    ("leak", "Leak alarm"),
    ("amountOverrun", "Amount overrun alarm"),
    ("durationOverrun", "Duration overrun alarm"),
    ("openReminder", "Open reminder alarm"),
    ("reminder", "Reminder alarm"),
    ("highTemp", "High temperature alarm"),
    ("lowTemp", "Low temperature alarm"),
    ("highFlowRate", "High flow rate alarm"),
    ("lowFlowRate", "Low flow rate alarm"),
)
# YS5009-UC alarm rows an earlier release created on a YS5018-UC, which never
# reports them. Retired only once the hub identifies the device as a YS5018-UC.
YS5018_RETIRABLE_ALARM_SUFFIXES = tuple(
    f"_alarm_{alarm_type}"
    for alarm_type, _name in WATER_METER_ALARMS
    if alarm_type not in {alarm for alarm, _name in YS5018_WATER_METER_ALARMS}
)


def reports_ys5018_alarms(model: str | None) -> bool:
    """Return whether the hub identifies a model with the YS5018-UC alarm set."""
    return model is not None and model.startswith("YS5018")


def retirable_alarm_suffixes(device: Device) -> tuple[str, ...]:
    """Return the alarm rows to retire for a device: only on an identified YS5018-UC."""
    if device.device_type == "WaterMeterController" and reports_ys5018_alarms(device.model):
        return YS5018_RETIRABLE_ALARM_SUFFIXES
    return ()


def water_meter_alarms(model: str | None) -> tuple[tuple[str, str], ...]:
    """Return the alarm flags a WaterMeterController model reports."""
    if reports_ys5018_alarms(model):
        return YS5018_WATER_METER_ALARMS
    return WATER_METER_ALARMS


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up YoLink binary sensors from a config entry."""
    def build_entities(
        coordinator: YoLocalCoordinator,
        device,
    ) -> list[BinarySensorEntity]:
        entities: list[BinarySensorEntity] = []
        if device.device_type in DEVICE_TYPE_TO_CLASS:
            entities.append(YoLocalBinarySensor(coordinator, device))
        if device.device_type == "THSensor":
            entities.extend(
                [
                    YoLocalTHAlarmSensor(
                        coordinator, device, "lowTemp", "Low temperature"
                    ),
                    YoLocalTHAlarmSensor(
                        coordinator, device, "highTemp", "High temperature"
                    ),
                    YoLocalTHAlarmSensor(
                        coordinator, device, "lowHumidity", "Low humidity"
                    ),
                    YoLocalTHAlarmSensor(
                        coordinator, device, "highHumidity", "High humidity"
                    ),
                    YoLocalTHAlarmSensor(
                        coordinator, device, "lowBattery", "Low battery"
                    ),
                ]
            )
        elif device.device_type == "LeakSensor":
            entities.extend(
                [
                    YoLocalLeakAlarmSensor(
                        coordinator, device, "detectorError", "Detector error"
                    ),
                    YoLocalLeakAlarmSensor(
                        coordinator, device, "freezeError", "Freeze error"
                    ),
                    YoLocalLeakAlarmSensor(
                        coordinator, device, "stayError", "Stay error"
                    ),
                    YoLocalLeakAlarmSensor(
                        coordinator, device, "reminder", "Reminder"
                    ),
                ]
            )
        elif device.device_type == "MotionSensor":
            entities.append(YoLocalMotionLEDSensor(coordinator, device))
        elif device.device_type == LOCK_V2_DEVICE_TYPE:
            # Only locks with a built-in door sensor report `door`. The
            # YS7616-UC has none: its getState carries no `door`, yet an
            # occasional MQTT getState reply says "open" (captured LockV2-1
            # mqtt_0013), which would leave a door entity stuck at open.
            nested = coordinator.get_state(device.device_id).get("state")
            if (
                device.model not in LOCKS_WITHOUT_DOOR_SENSOR
                and isinstance(nested, dict)
                and "door" in nested
            ):
                entities.append(YoLocalLockDoorSensor(coordinator, device))
        elif device.device_type == "WaterMeterController":
            entities.append(YoLocalWaterFlowSensor(coordinator, device))
            for alarm_type, alarm_name in water_meter_alarms(device.model):
                entities.append(
                    YoLocalWaterMeterAlarmSensor(
                        coordinator, device, alarm_type, alarm_name
                    )
                )
        return entities

    await async_setup_device_entities(
        hass,
        entry,
        async_add_entities,
        build_entities,
        refresh_needed=refresh_when_missing(
            build_entities, frozenset({LOCK_V2_DEVICE_TYPE})
        ),
        retirable_suffixes=retirable_alarm_suffixes,
        retire_domain="binary_sensor",
    )
    coordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_entities(build_hub_binary_sensors(coordinator))


class YoLocalBinarySensor(YoLocalEntity, BinarySensorEntity):
    """Binary sensor for YoLink door/leak/motion sensors."""

    _attr_name = None  # Use device name

    def __init__(self, coordinator: YoLocalCoordinator, device) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator, device)
        self._attr_device_class = DEVICE_TYPE_TO_CLASS.get(device.device_type)
        self._on_state = DEVICE_TYPE_TO_ON_STATE.get(device.device_type, "open")
        self._off_state = DEVICE_TYPE_TO_OFF_STATE.get(device.device_type)

    @property
    def is_on(self) -> bool | None:
        """Return True if the sensor is triggered."""
        sensor_state = self.state_value("state")
        if sensor_state is None:
            sensor_state = self.device_state.get("state")

        if not isinstance(sensor_state, str):
            # Nothing reported yet. The fallback then finds the nested block
            # itself, which must not read as closed or dry.
            return None
        if self._device.device_type == "LeakSensor":
            sensor_state = LEAK_STATE_ALIASES.get(sensor_state, sensor_state)
        if sensor_state == self._on_state:
            return True
        if self._off_state is not None and sensor_state != self._off_state:
            return None
        return False

    @property
    def extra_state_attributes(self) -> dict[str, any]:
        """Return additional state attributes."""
        attrs = {
            "device_id": self._device.device_id,
            "device_model": self._device.device_type,
        }
        state = self.nested_device_state
        battery_level = state.get("battery")
        if battery_level is not None and battery_level != NO_BATTERY_SENTINEL:
            attrs["battery_level"] = min(battery_level * 25, 100)
            attrs["battery_raw"] = battery_level
        if "devTemperature" in state:
            attrs["device_temperature"] = state.get("devTemperature")
        if "version" in state:
            attrs["firmware_version"] = state.get("version")
        return attrs


class YoLocalWaterFlowSensor(YoLocalEntity, BinarySensorEntity):
    """Report whether water is currently flowing through a controller."""

    _attr_name = "Water flowing"

    def __init__(self, coordinator: YoLocalCoordinator, device) -> None:
        super().__init__(coordinator, device)
        self._attr_unique_id = f"{device.device_id}_water_flowing"

    @property
    def is_on(self) -> bool | None:
        value = self.state_value("waterFlowing")
        return value if isinstance(value, bool) else None


class YoLocalWaterMeterAlarmSensor(YoLocalEntity, BinarySensorEntity):
    """Report one alarm flag from a WaterMeterController."""

    _attr_device_class = BinarySensorDeviceClass.PROBLEM
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(
        self,
        coordinator: YoLocalCoordinator,
        device,
        alarm_type: str,
        alarm_name: str,
    ) -> None:
        super().__init__(coordinator, device)
        self._alarm_type = alarm_type
        self._attr_name = alarm_name
        self._attr_unique_id = f"{device.device_id}_alarm_{alarm_type}"
        if alarm_type == "leak":
            # Water where it shouldn't be, like a LeakSensor, not a fault of the
            # valve: Home Assistant shows and groups it with the leak sensors.
            self._attr_device_class = BinarySensorDeviceClass.MOISTURE
            self._attr_entity_category = None

    @property
    def is_on(self) -> bool | None:
        alarm = self.state_value("alarm", fallback=True)
        if not isinstance(alarm, dict):
            return None
        value = alarm.get(self._alarm_type)
        return value if isinstance(value, bool) else None


class YoLocalTHAlarmSensor(YoLocalEntity, BinarySensorEntity):
    """Alarm state binary sensor for YoLink THSensor."""

    _attr_device_class = BinarySensorDeviceClass.PROBLEM
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(
        self,
        coordinator: YoLocalCoordinator,
        device,
        alarm_type: str,
        alarm_name: str,
    ) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator, device)
        self._alarm_type = alarm_type
        self._attr_name = alarm_name
        self._attr_unique_id = f"{device.device_id}_alarm_{alarm_type}"

    @property
    def is_on(self) -> bool | None:
        """Return True if the alarm is triggered."""
        alarm = self.state_value("alarm")
        if isinstance(alarm, dict):
            return alarm.get(self._alarm_type, False)
        return None


class YoLocalLeakAlarmSensor(YoLocalEntity, BinarySensorEntity):
    """Alarm state binary sensor for YoLink LeakSensor."""

    _attr_device_class = BinarySensorDeviceClass.PROBLEM
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(
        self,
        coordinator: YoLocalCoordinator,
        device,
        alarm_type: str,
        alarm_name: str,
    ) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator, device)
        self._alarm_type = alarm_type
        self._attr_name = alarm_name
        self._attr_unique_id = f"{device.device_id}_alarm_{alarm_type}"

    @property
    def is_on(self) -> bool | None:
        """Return True if the alarm is triggered."""
        alarm_state = self.state_value("alarmState")
        if isinstance(alarm_state, dict):
            return alarm_state.get(self._alarm_type, False)
        return None


class YoLocalMotionLEDSensor(YoLocalEntity, BinarySensorEntity):
    """LED alarm status sensor for YoLink MotionSensor."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_name = "LED alarm"

    def __init__(self, coordinator: YoLocalCoordinator, device) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator, device)
        self._attr_unique_id = f"{device.device_id}_led_alarm"

    @property
    def is_on(self) -> bool | None:
        """Return True if LED alarm is enabled."""
        return self.state_value("ledAlarm")


LOCKS_WITHOUT_DOOR_SENSOR = frozenset({"YS7616-UC"})


class YoLocalLockDoorSensor(YoLocalEntity, BinarySensorEntity):
    """Door open/closed state from a smart lock's built-in door sensor."""

    _attr_name = "Door"
    _attr_device_class = BinarySensorDeviceClass.DOOR

    def __init__(self, coordinator: YoLocalCoordinator, device) -> None:
        super().__init__(coordinator, device)
        self._attr_unique_id = f"{device.device_id}_door"

    @property
    def is_on(self) -> bool | None:
        door = self.state_value("door")
        if door == "open":
            return True
        if door == "closed":
            return False
        return None

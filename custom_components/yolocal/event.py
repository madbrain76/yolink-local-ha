"""Event platform for YoLink Local integration (lock events, remote buttons)."""

from __future__ import annotations

from functools import partial
from typing import Any

from homeassistant.components.event import EventDeviceClass, EventEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .api import Device
from .const import (
    BUTTON_PRESS_TYPES,
    EVENT_BUTTON,
    LOCK_V2_DEVICE_TYPE,
    smart_remoter_button_count,
    smart_remoter_button_unique_id,
)
from .coordinator import YoLocalCoordinator
from .entity import YoLocalEntity, async_setup_device_entities

LOCK_EVENT_DEVICE_TYPES = frozenset({LOCK_V2_DEVICE_TYPE})
LOCKS_WITHOUT_DOORBELL = frozenset({"YS7618-UC"})
DOORBELL_ALERTS = frozenset({"bell", "doorbell"})
ALERT_TO_ACTIVITY = {
    "lock": "locked",
    "locked": "locked",
    "unlock": "unlocked",
    "unlocked": "unlocked",
    "lockfailed": "lock_failed",
    "unlockfailed": "unlock_failed",
}
ACTIVITY_EVENT_TYPES = ["locked", "unlocked", "lock_failed", "unlock_failed", "alert"]


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up YoLink event entities from a config entry."""
    await async_setup_device_entities(
        hass, entry, async_add_entities, build_event_entities
    )


def build_event_entities(
    coordinator: YoLocalCoordinator, device
) -> list[EventEntity]:
    """Build doorbell and activity events for locks, and remote buttons."""
    if device.device_type == "SmartRemoter":
        button_count = smart_remoter_button_count(device.model)
        return [
            YoLocalButtonEvent(coordinator, device, button)
            for button in range(1, button_count + 1)
        ]
    if device.device_type not in LOCK_EVENT_DEVICE_TYPES:
        return []
    entities: list[EventEntity] = []
    if device.model not in LOCKS_WITHOUT_DOORBELL:
        entities.append(YoLocalLockDoorbellEvent(coordinator, device))
    entities.append(YoLocalLockActivityEvent(coordinator, device))
    return entities


def parse_lock_event(
    event_name: str, data: dict[str, Any]
) -> tuple[str | None, str | None, dict[str, Any]]:
    """Return (alert type, reported lock state, extra attributes) for an MQTT event.

    LockV2 echoes its last alert in getState and other reports. Only `.Alert`
    events describe a new operation, so the alert's type, source and user slot
    are read from those alone; otherwise a report after an app unlock would be
    attributed to an earlier failed fingerprint attempt.
    """
    alert_type = None
    source = None
    user = None
    credential = None
    if event_name.endswith(".Alert"):
        alert = data.get("alert")
        if isinstance(alert, dict):
            alert_type = alert.get("type")
            source = alert.get("source")
            user = alert.get("userId")
            credential = alert.get("credentialId")
        else:
            alert_type = data.get("alertType")
        source = source or data.get("source")
        if user is None:
            user = data.get("user")

    state = data.get("state")
    lock_state = state.get("lock") if isinstance(state, dict) else state
    if lock_state not in ("locked", "unlocked"):
        lock_state = None

    attributes: dict[str, Any] = {}
    if source:
        attributes["source"] = source
    # Slot 0 is a real value (the hub reports it for mechanical and local
    # keypad operations), so test for None rather than truthiness.
    if user is not None:
        attributes["user"] = user
    if credential is not None:
        attributes["credential"] = credential
    return alert_type, lock_state, attributes


def _operator(source: Any, user: Any) -> str:
    return f"{source} ({user})" if user is not None else str(source)


def _is_success(alert_type: Any) -> bool:
    return ALERT_TO_ACTIVITY.get(str(alert_type or "").lower()) in ("locked", "unlocked")


def event_changed_by(event_name: str, data: dict[str, Any]) -> str | None:
    """Return who operated the lock in this event, or None if it doesn't say.

    Only a successful lock or unlock alert names an operator. A failed
    attempt (for example a rejected fingerprint) also carries the current
    lock state, but it didn't operate the lock.
    """
    alert_type, lock_state, attributes = parse_lock_event(event_name, data)
    source = attributes.get("source")
    if lock_state is None or not source or not _is_success(alert_type):
        return None
    return _operator(source, attributes.get("user"))


def initial_changed_by(nested_state: dict[str, Any]) -> str | None:
    """Return who last operated a LockV2, from the alert its getState echoes.

    Only a successful lock or unlock names the last operator; an echoed
    failure (for example a rejected fingerprint) does not.
    """
    alert = nested_state.get("alert")
    if not isinstance(alert, dict) or not alert.get("source"):
        return None
    if not _is_success(alert.get("type")):
        return None
    return _operator(alert["source"], alert.get("userId"))


class _YoLocalLockEvent(YoLocalEntity, EventEntity):
    """Base event entity fed by the coordinator's raw MQTT events."""

    _key: str

    def __init__(self, coordinator: YoLocalCoordinator, device) -> None:
        super().__init__(coordinator, device)
        self._attr_unique_id = f"{device.device_id}_{self._key}"

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(
            self.coordinator.register_device_event_listener(
                self._device.device_id, self._handle_device_event
            )
        )

    def _handle_device_event(self, event_name: str, data: dict[str, Any]) -> None:
        raise NotImplementedError

    def _fire(self, event_type: str, attributes: dict[str, Any] | None = None) -> None:
        self._trigger_event(event_type, attributes or None)
        self.async_write_ha_state()


class YoLocalLockDoorbellEvent(_YoLocalLockEvent):
    """Doorbell button on the lock's keypad."""

    _key = "doorbell"
    _attr_name = "Doorbell"
    _attr_device_class = EventDeviceClass.DOORBELL

    def __init__(self, coordinator: YoLocalCoordinator, device) -> None:
        super().__init__(coordinator, device)
        self._attr_event_types = ["ring"]

    def _handle_device_event(self, event_name: str, data: dict[str, Any]) -> None:
        alert_type, _lock_state, _attrs = parse_lock_event(event_name, data)
        if alert_type and str(alert_type).lower() in DOORBELL_ALERTS:
            self._fire("ring")


class YoLocalLockActivityEvent(_YoLocalLockEvent):
    """Lock/unlock activity with source (app, keypad, fingerprint...) and failures."""

    _key = "activity"
    _attr_name = "Activity"
    _attr_icon = "mdi:lock-clock"
    _attr_event_types = ACTIVITY_EVENT_TYPES

    def __init__(self, coordinator: YoLocalCoordinator, device) -> None:
        super().__init__(coordinator, device)
        self._last_lock_state = self._current_lock_state()
        # True when a poll saw the lock change before any event announced it.
        self._change_unannounced = False

    def _note_reported_state(self, lock_state: str | None) -> None:
        """Track a lock state reported by a non-operation alert (e.g. UnLockFailed).

        The alert didn't change the lock, so it isn't announced as locked or
        unlocked; but the state it reports is current, so it becomes the
        baseline. Otherwise, after a missed lock event, the next genuine
        unlock would look like a repeat and be dropped.
        """
        if lock_state is not None and lock_state != self._last_lock_state:
            self._last_lock_state = lock_state
            self._change_unannounced = True

    @callback
    def _handle_coordinator_update(self) -> None:
        # A poll or command readback (no MQTT event behind the update) can
        # change the lock state before, or instead of, the event for it.
        # Track the state either way, so a later alert back to the previous
        # state isn't taken for an echo; and remember the change hasn't been
        # announced, so the event for it still fires once if it arrives
        # after the poll. Event-driven updates are left to
        # _handle_device_event, which runs right after them.
        if self.coordinator.applying_device_event(self._device.device_id) is None:
            current = self._current_lock_state()
            if current is not None and current != self._last_lock_state:
                self._last_lock_state = current
                self._change_unannounced = True
        super()._handle_coordinator_update()

    def _current_lock_state(self) -> str | None:
        value = self.state_value("lock")
        if value is None:
            value = self.state_value("state")
        return value if value in ("locked", "unlocked") else None

    def _handle_device_event(self, event_name: str, data: dict[str, Any]) -> None:
        alert_type, lock_state, attributes = parse_lock_event(event_name, data)

        if alert_type is not None:
            normalized = str(alert_type).lower()
            if normalized in DOORBELL_ALERTS:
                return  # handled by the doorbell entity
            activity = ALERT_TO_ACTIVITY.get(normalized)
            if activity in ("locked", "unlocked"):
                if lock_state is None:
                    lock_state = activity
            elif activity is not None:
                self._note_reported_state(lock_state)
                self._fire(activity, attributes)
                return
            else:
                self._note_reported_state(lock_state)
                self._fire("alert", {**attributes, "type": alert_type})
                return

        if lock_state is None:
            return
        # A getState reply is a read, not an operation: it can reach MQTT
        # between a keypad unlock and the keypad's own alert (any client's
        # read is echoed). Treat it like a poll: note the state and leave the
        # change for the operation event, which carries the source and slot.
        if event_name.endswith(".getState"):
            if lock_state != self._last_lock_state:
                self._last_lock_state = lock_state
                self._change_unannounced = True
            return

        # Fire locked/unlocked once per actual change, however many events
        # (setState echo, StatusChange, Alert) the lock sends for it. A change
        # a poll or read reply saw first is announced by the first operation
        # event for it.
        if lock_state != self._last_lock_state:
            self._last_lock_state = lock_state
            self._change_unannounced = False
            self._fire(lock_state, attributes)
        elif self._change_unannounced:
            self._change_unannounced = False
            self._fire(lock_state, attributes)


class YoLocalButtonEvent(YoLocalEntity, EventEntity):
    """One button of a SmartRemoter, firing short_press and long_press.

    Presses arrive through the same ``yolocal_event`` that drives the device
    triggers, so both paths see exactly the same filtered presses.
    """

    _attr_device_class = EventDeviceClass.BUTTON

    def __init__(
        self,
        coordinator: YoLocalCoordinator,
        device: Device,
        button: int,
    ) -> None:
        """Initialize the button entity."""
        super().__init__(coordinator, device)
        self._button = button
        self._trigger_prefix = f"button_{button}_"
        self._attr_event_types = list(BUTTON_PRESS_TYPES)
        self._attr_unique_id = smart_remoter_button_unique_id(device.device_id, button)
        self._attr_name = f"Button {button}"

    async def async_added_to_hass(self) -> None:
        """Listen for this button's presses, then tell the coordinator."""
        await super().async_added_to_hass()
        self.async_on_remove(
            self.hass.bus.async_listen(EVENT_BUTTON, self._handle_press)
        )
        # Until every enabled button is listening, the coordinator leaves
        # presses unclaimed so that a later copy can still be delivered.
        self.coordinator.async_set_button_listening(self.unique_id, True)
        self.async_on_remove(
            partial(self.coordinator.async_set_button_listening, self.unique_id, False)
        )

    @callback
    def _handle_press(self, event: Event) -> None:
        """Record a press of this button."""
        if event.data.get("yolink_device_id") != self._device.device_id:
            return
        trigger_type = event.data.get("type")
        if not isinstance(trigger_type, str) or not trigger_type.startswith(
            self._trigger_prefix
        ):
            return
        press_type = trigger_type.removeprefix(self._trigger_prefix)
        if press_type not in BUTTON_PRESS_TYPES:
            return
        self._trigger_event(press_type)
        self.async_write_ha_state()

    @property
    def available(self) -> bool:
        """Stay available while the hub is reachable.

        A remote may stay silent for days between presses, so the twelve-hour
        contact timeout used by other entities does not apply. Were the button
        to go unavailable, triggers would ignore the press that brings it back.
        """
        return self.coordinator.last_update_success

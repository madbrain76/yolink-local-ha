"""Switch platform for YoLink Local integration."""

from __future__ import annotations

import asyncio
from typing import Any

from homeassistant.components.switch import SwitchDeviceClass, SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import LOCK_V2_DEVICE_TYPE
from .coordinator import YoLocalCoordinator
from .entity import (
    YoLocalAttributeEntity,
    YoLocalEntity,
    async_setup_device_entities,
    device_attributes,
    refresh_when_missing,
)

# When to read a switched outlet: late enough for its report, which a busy outlet
# sends about 5 s after the command, and for a next command to go out first.
READ_DELAY = 8.0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up YoLink switches from a config entry."""
    def build_entities(
        coordinator: YoLocalCoordinator,
        device,
    ) -> list[SwitchEntity]:
        if device.device_type == "Outlet":
            return [YoLocalSwitch(coordinator, device)]
        if (
            device.device_type == LOCK_V2_DEVICE_TYPE
            and "enableSetButton" in device_attributes(coordinator, device)
        ):
            return [YoLocalLockSetButtonSwitch(coordinator, device)]
        return []

    await async_setup_device_entities(
        hass,
        entry,
        async_add_entities,
        build_entities,
        refresh_needed=refresh_when_missing(
            build_entities, frozenset({LOCK_V2_DEVICE_TYPE})
        ),
    )


class YoLocalSwitch(YoLocalEntity, SwitchEntity):
    """Switch entity for YoLink outlet."""

    _attr_device_class = SwitchDeviceClass.OUTLET
    _attr_name = None  # Use device name

    # State requested by a command the outlet has not reported yet.
    _requested: bool | None = None
    _confirm_task: asyncio.Task[None] | None = None
    _command: object | None = None

    @property
    def is_on(self) -> bool | None:
        """Return the requested state while a command is pending, else the real one."""
        if self._requested is not None:
            return self._requested
        return self._reported_is_on

    @property
    def _reported_is_on(self) -> bool | None:
        """Return the state the outlet last reported."""
        state = self.device_state.get("state")
        if isinstance(state, dict):
            state = state.get("state")
        if state is None:
            return None
        # YoLink uses "open" for on, "closed" for off (relay terminology)
        return state == "open"

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Turn on the switch."""
        await self._async_switch(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Turn off the switch."""
        await self._async_switch(False)

    async def _async_switch(self, turn_on: bool) -> None:
        """Show the requested state at once, send it, and confirm it afterwards.

        Reading the state back straight after the command would keep the outlet
        busy for about 5 s and delay the next command, so its own MQTT report
        confirms the switch. One read follows later: it brings the power reading,
        which that report leaves out, and the state if no report arrived.
        """
        self._cancel_confirm()
        unconfirmed = self._requested is not None
        self._requested = turn_on
        # A new object per command: a newer command owns the pending state.
        command = self._command = object()
        self.async_write_ha_state()
        try:
            await self.coordinator.async_send_command(
                self._device.device_id,
                {"state": "open" if turn_on else "closed"},
                read_back=False,
            )
        except BaseException:
            if self._command is command:
                self._requested = None
                self.async_write_ha_state()
                if unconfirmed:
                    # The last reported state predates an earlier command that
                    # the outlet has not reported either.
                    self._start_confirm()
            raise
        if self._command is command:
            self._start_confirm()

    def _start_confirm(self) -> None:
        """Read the outlet later, unless a newer command comes first."""
        self._confirm_task = self.coordinator.hass.async_create_background_task(
            self._async_confirm(), f"yolocal confirm {self._device.device_id}"
        )

    async def _async_confirm(self) -> None:
        """Read the outlet's state and power once it has settled."""
        await asyncio.sleep(READ_DELAY)
        await self.coordinator.async_read_back(self._device.device_id)
        self._requested = None
        self._confirm_task = None
        self.async_write_ha_state()

    def _cancel_confirm(self) -> None:
        """Drop the read that was to follow an earlier command."""
        if self._confirm_task is not None:
            self._confirm_task.cancel()
            self._confirm_task = None

    async def async_added_to_hass(self) -> None:
        """Listen for the outlet's own reports."""
        await super().async_added_to_hass()
        self.async_on_remove(
            self.coordinator.register_device_event_listener(
                self._device.device_id, self._handle_device_event
            )
        )

    @callback
    def _handle_device_event(self, _event_name: str, data: dict[str, Any]) -> None:
        """Drop the requested state once the outlet itself reports it.

        Only its own report counts. The cached state can match a request that
        is still on its way, after two quick presses.
        """
        state = data.get("state")
        if isinstance(state, dict):
            state = state.get("state")
        if self._requested is None or state is None:
            return
        if (state == "open") == self._requested:
            self._requested = None
            self.async_write_ha_state()

    async def async_will_remove_from_hass(self) -> None:
        """Stop the pending confirmation when the entity is removed."""
        self._cancel_confirm()
        await super().async_will_remove_from_hass()


class YoLocalLockSetButtonSwitch(YoLocalAttributeEntity, SwitchEntity):
    """Whether the lock's physical SET button is enabled."""

    _attr_entity_category = EntityCategory.CONFIG
    _attr_icon = "mdi:gesture-tap-button"

    def __init__(self, coordinator: YoLocalCoordinator, device) -> None:
        super().__init__(coordinator, device, "enableSetButton", "set_button", "Set button")

    @property
    def is_on(self) -> bool | None:
        value = self.attribute_value
        return value if isinstance(value, bool) else None

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self.async_set_attribute(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.async_set_attribute(False)

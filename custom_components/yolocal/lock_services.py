"""Register YoLink lock user/PIN/temporary-code actions on lock entities."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from functools import partial
from typing import Any

import voluptuous as vol
from homeassistant.components.lock import DOMAIN as LOCK_DOMAIN
from homeassistant.const import ATTR_ENTITY_ID, ENTITY_MATCH_ALL, ENTITY_MATCH_NONE
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse, callback
from homeassistant.exceptions import ServiceValidationError, Unauthorized, UnknownUser
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import entity_platform
from homeassistant.helpers.service import async_register_platform_entity_service

from .const import DOMAIN
from .lock_users import (
    CREDENTIAL_TYPES,
    ENROLLABLE_TYPES,
    MAX_USER_ID,
    REPEAT_TYPES,
    TEMP_CODE_TYPES,
    strict_int,
    time_of_day,
)

# strict_int, not vol.Coerce(int): coercion would turn 2.7 or True into a
# different slot.
USER_ID = vol.All(strict_int, vol.Range(min=0, max=MAX_USER_ID))
SLOT_ID = vol.All(strict_int, vol.Range(min=0))
# [0-9], not \d: \d also matches non-ASCII digits that cannot be encoded.
CODE = vol.All(cv.string, vol.Match(r"^[0-9]{4,8}\Z"))
# time_of_day, not cv.time: cv.time can drop extra fields (or seconds) before
# a stricter check sees the value, turning a malformed window into 0:0-0:0.
DAILY_TIME = time_of_day


async def require_admin(hass: HomeAssistant, call: ServiceCall) -> None:
    """Refuse non-admin users, as Home Assistant's admin_only services do.

    Calls without a user (automations, scripts) are allowed, like there.
    """
    if not call.context.user_id:
        return
    user = await hass.auth.async_get_user(call.context.user_id)
    if user is None:
        raise UnknownUser(context=call.context)
    if not user.is_admin:
        raise Unauthorized(context=call.context)


def resolve_lock_target(hass: HomeAssistant, call: ServiceCall, fields: tuple[str, ...]) -> Any:
    """Return the one lock a credential write names, or refuse the call.

    Every credential write takes exactly one lock, named by entity_id, and
    nothing else. Home Assistant's other target forms (area, device, floor,
    label, "all", exclusions, and any added later) expand or narrow the set
    of locks in ways that can silently skip one, for example a registered
    but unloaded lock, so they are refused rather than resolved. Nothing is
    sent unless the named lock is a loaded, available LockV2.
    """
    service = call.service
    if extra := sorted(
        key for key, value in call.data.items()
        if key not in fields and key != ATTR_ENTITY_ID and value not in (None, [], "", {})
    ):
        raise ServiceValidationError(
            f"{service} takes one lock named by entity_id; {', '.join(extra)} "
            "is not supported here, so nothing was sent"
        )
    raw = call.data.get(ATTR_ENTITY_ID)
    named = [raw] if isinstance(raw, str) else list(raw or [])
    if len(named) != 1 or named[0] in (ENTITY_MATCH_ALL, ENTITY_MATCH_NONE):
        raise ServiceValidationError(
            f"{service} takes exactly one lock named by entity_id (not all, none or "
            "several locks); nothing was sent"
        )
    entity_id = named[0]
    lock = next(
        (
            platform.entities[entity_id]
            for platform in entity_platform.async_get_platforms(hass, DOMAIN)
            if platform.domain == LOCK_DOMAIN and entity_id in platform.entities
        ),
        None,
    )
    if lock is None:
        raise ServiceValidationError(
            f"{service}: {entity_id} is not a loaded YoLink lock; nothing was sent"
        )
    if not lock.available:
        raise ServiceValidationError(f"{service}: {entity_id} is unavailable; nothing was sent")
    if not getattr(lock, "_is_v2", False):
        raise ServiceValidationError(
            f"{service} is only supported on YoLink LockV2 locks, not {entity_id}"
        )
    return lock


def _write_action(
    hass: HomeAssistant, method: str, fields: tuple[str, ...]
) -> Callable[[ServiceCall], Awaitable[Any]]:
    async def handle(call: ServiceCall) -> Any:
        await require_admin(hass, call)
        lock = resolve_lock_target(hass, call, fields)
        lock.async_set_context(call.context)
        # Only the action's own fields reach the lock method.
        response = await getattr(lock, method)(
            **{field: call.data[field] for field in fields if field in call.data}
        )
        return {lock.entity_id: response} if call.return_response else None

    return handle


def _field_names(schema: dict) -> tuple[str, ...]:
    """Return the field names a voluptuous dict schema declares."""
    return tuple(str(getattr(key, "schema", getattr(key, "key", key))) for key in schema)


def _read_action(
    hass: HomeAssistant, method: str, schema: dict
) -> Callable[[Any, ServiceCall], Awaitable[Any]]:
    fields = _field_names(schema)

    async def handle(entity: Any, call: ServiceCall) -> Any:
        # Masked metadata keeps normal entity permissions; full codes need admin.
        if call.data.get("include_codes"):
            await require_admin(hass, call)
        # Only the action's own fields: target fields (including exclusions
        # newer Home Assistant versions add) never reach the lock method.
        return await getattr(entity, method)(
            **{field: call.data[field] for field in fields if field in call.data}
        )

    return handle


@callback
def async_register_lock_services(hass: HomeAssistant) -> None:
    """Register the lock actions once, for every yolocal lock entity."""
    read = partial(
        async_register_platform_entity_service, hass, DOMAIN, entity_domain=LOCK_DOMAIN
    )

    def write(service: str, schema: dict, method: str, *, response: bool) -> None:
        fields = _field_names(schema)
        hass.services.async_register(
            DOMAIN,
            service,
            _write_action(hass, method, fields),
            schema=cv.make_entity_service_schema(schema),
            supports_response=SupportsResponse.OPTIONAL if response else SupportsResponse.NONE,
        )

    read("get_lock_users", schema={}, func="async_get_users", supports_response=SupportsResponse.ONLY)
    credentials_schema = {
        vol.Required("user_id"): USER_ID,
        vol.Optional("include_codes", default=False): cv.boolean,
    }
    read(
        "get_lock_user_credentials",
        schema=credentials_schema,
        func=_read_action(hass, "async_get_user_credentials", credentials_schema),
        supports_response=SupportsResponse.ONLY,
    )
    codes_schema = {
        vol.Optional("code_type"): vol.In(sorted(TEMP_CODE_TYPES)),
        vol.Optional("include_codes", default=False): cv.boolean,
    }
    read(
        "get_lock_temporary_codes",
        schema=codes_schema,
        func=_read_action(hass, "async_get_temporary_codes", codes_schema),
        supports_response=SupportsResponse.ONLY,
    )
    write(
        "add_lock_pin",
        {
            vol.Required("user_id"): USER_ID,
            vol.Required("pin"): CODE,
            vol.Optional("uses", default=0): vol.All(strict_int, vol.Range(min=0, max=255)),
            vol.Optional("daily_start"): DAILY_TIME,
            vol.Optional("daily_end"): DAILY_TIME,
        },
        "async_add_pin",
        response=True,
    )
    write(
        "enroll_lock_credential",
        {
            vol.Required("user_id"): USER_ID,
            vol.Required("credential_type"): vol.In(sorted(ENROLLABLE_TYPES)),
        },
        "async_enroll_credential",
        response=True,
    )
    write(
        "delete_lock_credential",
        {
            vol.Required("user_id"): USER_ID,
            vol.Required("credential_id"): SLOT_ID,
            vol.Required("credential_type"): vol.In(sorted(CREDENTIAL_TYPES)),
        },
        "async_delete_credential",
        response=False,
    )
    write(
        "delete_lock_user",
        {vol.Required("user_id"): USER_ID},
        "async_delete_user",
        response=False,
    )
    write(
        "add_lock_temporary_code",
        {
            vol.Required("code"): CODE,
            vol.Required("code_type"): vol.In(sorted(TEMP_CODE_TYPES)),
            vol.Optional("start"): cv.datetime,
            vol.Optional("end"): cv.datetime,
            vol.Optional("repeat"): vol.In(sorted(REPEAT_TYPES)),
            vol.Optional("days"): vol.All(cv.ensure_list, [cv.string]),
            vol.Optional("daily_start"): DAILY_TIME,
            vol.Optional("daily_end"): DAILY_TIME,
        },
        "async_add_temporary_code",
        response=False,
    )
    write(
        "delete_lock_temporary_code",
        {vol.Required("code_id"): SLOT_ID},
        "async_delete_temporary_code",
        response=False,
    )

"""Data coordinator for YoLink Local integration."""

from __future__ import annotations

import asyncio
import hashlib
import itertools
import json
import logging
import re
import socket
from collections.abc import Callable, Coroutine, Iterable
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from functools import partial
from math import isfinite
from time import monotonic
from typing import Any, NamedTuple

import aiohttp
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.recorder import DATA_INSTANCE
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util

from .api import (
    ApiError,
    Device,
    DeviceEvent,
    HubClock,
    MQTTAuthError,
    TokenManager,
    YoLinkClient,
    YoLinkMQTTClient,
    create_session,
    notify_requests,
)
from .api.client import HubHttpStatus, MessageTime, MqttConnection
from .const import (
    DEVICE_DISCOVERY_INTERVAL,
    DOMAIN,
    EVENT_BUTTON,
    EVENT_DATA_RECORD,
    LOCK_V2_DEVICE_TYPE,
    MQTT_EVENT_MAX_DELAY,
    SMART_REMOTER_PRESS_EVENTS,
    UPDATE_INTERVAL,
    mqtt_packet_msgid,
    mqtt_packet_time,
    smart_remoter_button_count,
    smart_remoter_button_unique_id,
    smart_remoter_pressed_buttons,
    smart_remoter_trigger_types,
)

_LOGGER = logging.getLogger(__name__)
# Called with the devices to build entities for (new devices, and known ones a
# later scan identified with another model) and the devices that were removed.
type DeviceRegistryListener = Callable[[list[Device], list[Device]], None]
type DeviceEventListener = Callable[[str, dict[str, Any]], None]

# Device types whose HTTP getState payload is shaped like their MQTT reports
# and is therefore normalized through the MQTT path.
FLAT_HTTP_STATE_DEVICE_TYPES = frozenset(
    {"Outlet", "WaterMeterController", LOCK_V2_DEVICE_TYPE}
)

TRANSIENT_DEVICE_UNREACHABLE = "000201"
# The hub refuses a live read while it is busy with another radio query, and a
# LockV2 answers getState with it while still processing (seen in captures).
# That says nothing about the device, so it backs off polling but never marks
# offline.
DEVICE_BUSY = "020104"
SETTINGS_READBACK_ATTEMPTS = 5
SETTINGS_READBACK_DELAY = 1.0
STALE_REPORT_AGE = timedelta(hours=12)
# A LockV2 answers getState with 000201 whenever it is busy or between radio
# windows, often for one 5-minute poll in several. A lock heard from this
# recently stays available through such a poll.
LOCK_OFFLINE_GRACE = timedelta(minutes=30)
# Device types whose getState the hub answers by querying the device over the
# radio. Such a query can time out (000201) while the device is fine and still
# reporting, so a failed read marks one of these offline only after this much
# silence. Battery valves report only every few hours, so for them a failed read
# never shortens STALE_REPORT_AGE. For a YS5009-UC the hub can also answer from
# its report cache; that reply carries the report's own time (reportAt).
LIVE_READ_OFFLINE_GRACE: dict[str, timedelta] = {
    "Outlet": timedelta(minutes=30),
    "WaterMeterController": STALE_REPORT_AGE,
}
# After repeated failed reads, skip polling a live-read device for a while so
# unanswerable queries do not keep the hub's radio busy for other devices.
LIVE_READ_BACKOFF_MAX = timedelta(hours=1)
# The hub publishes a report 10 to 20 ms after the time it gives it (reportAt), so
# a message this close is that report. A sleeping valve's next one came 0.7 s later.
SAME_REPORT = timedelta(milliseconds=250)
# Doublings applied to UPDATE_INTERVAL before the cap. Capping the exponent first
# keeps the multiplication finite: 2 ** 39 intervals overflow timedelta.
LIVE_READ_BACKOFF_MAX_DOUBLINGS = 8
SET_STATE_TRANSPORT_RETRY_DELAY = 2.0
DEVICE_DISCOVERY_MIN_SPACING = timedelta(seconds=10)
HUB_HEALTH_FAILURE_THRESHOLD = 2
MQTT_DUPLICATE_WINDOW = 300.0
MQTT_DUPLICATE_CACHE_LIMIT = 256
MQTT_CONTACT_EVENT_WINDOW = timedelta(hours=24)
MQTT_CONTACT_EVENT_CACHE_LIMIT = 1024
# Far more button presses than anyone makes in 30 minutes. Bounds the record of
# fired presses should the hub stamp them far in the future.
MQTT_PRESS_EVENT_CACHE_LIMIT = 256
# HA's Store refuses to load a file whose version differs when no migration is
# supplied, which would leave the store disabled and contacts unpersisted. The
# loader below validates each key permissively, so adding a payload key stays
# backward and forward compatible; raise this only together with a migrate
# function, and expect the contact ledger to be rebuilt from live traffic.
CONTACT_STORE_VERSION = 1
TH_MEASUREMENT_FIELDS = ("temperature", "humidity")
TH_MEASUREMENT_TIMES = "_thMeasurementTimes"


def device_contact_timestamp(state: dict[str, Any]) -> datetime | None:
    """Return the most recent device-originated contact time, if any.

    ``lastContactAt`` is maintained by the coordinator from either a device
    ``reportAt`` value or a new MQTT device event.  ``lastReportedAt`` remains
    only as a migration fallback for state created by older releases.
    """
    candidates = (
        _parse_timestamp(state.get("lastContactAt")),
        _parse_timestamp(state.get("lastSeenAt")),
        _parse_timestamp(state.get("reportAt")),
        _parse_timestamp(state.get("lastReportedAt")),
    )
    return max((timestamp for timestamp in candidates if timestamp is not None), default=None)


def _parse_timestamp(value: Any) -> datetime | None:
    """Parse a hub timestamp, accepting offset-naive UTC values."""
    if not value:
        return None
    try:
        parsed = dt_util.parse_datetime(value)
    except (TypeError, ValueError):
        return None
    if parsed is not None and parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed


def device_state_available(
    state: dict[str, Any], now: datetime, saved_contact: datetime | None
) -> bool:
    """Use the same liveness rules for device counts and entity availability.

    Contact is a device report timestamp or a newly received MQTT device event. A
    cached getState reply and its envelope timestamp cannot extend battery-device
    liveness. The state carries it only once a payload has arrived. Until then (a
    live read can wait behind others after a restart) the coordinator's
    ``saved_contact`` decides.
    """
    if not state.get("online", True):
        return False
    last_contact = device_contact_timestamp(state) or saved_contact
    return last_contact is None or now - last_contact <= STALE_REPORT_AGE


def _thsensor_measurement_timestamp(state: dict[str, Any], key: str) -> datetime | None:
    """Read a field's sample time, falling back to the full device report."""
    times = state.get(TH_MEASUREMENT_TIMES)
    measured_at = _parse_timestamp(times.get(key)) if isinstance(times, dict) else None
    return measured_at or _parse_timestamp(state.get("reportAt"))


def _is_measurement(value: Any) -> bool:
    """Accept a finite numeric TH reading, rejecting booleans and NaN."""
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return False
    try:
        return isfinite(value)
    except OverflowError:
        return False


def device_signal_strength(state: dict[str, Any]) -> int | float | None:
    """Return a valid negative dBm reading from a normalized device state."""
    info = state.get("loraInfo")
    signal = info.get("signal") if isinstance(info, dict) else None
    return signal if _is_measurement(signal) and signal < 0 else None


BATTERY_ENTITY_SUFFIX = "_battery"
NO_BATTERY_SENTINEL = 255


def reported_battery_level(state: dict[str, Any]) -> Any:
    """Return the raw battery level a payload carries, or None."""
    if not isinstance(state, dict):
        return None
    value = state.get("battery")
    if value is None:
        nested = state.get("state")
        if isinstance(nested, dict):
            value = nested.get("battery")
    return value


def state_has_battery(state: dict[str, Any]) -> bool:
    """Recognize battery support from a reported level.

    Capability itself is decided by ``Outlet.getState`` and friends, which carry
    this key in every poll for battery devices and in none of 8,494 polls for the
    mains powered plug. A raw value of 255 is outside the documented 0-4 scale, so
    it is treated as no reading and never as a level worth graphing.
    """
    value = reported_battery_level(state)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return value != NO_BATTERY_SENTINEL


def _diagnostic_timestamp(value: Any) -> str:
    """Format a timestamp without writing untrusted payload text to the log."""
    if value is None:
        return "<missing>"
    if not isinstance(value, str):
        return "<invalid>"
    try:
        parsed = dt_util.parse_datetime(value)
    except (TypeError, ValueError):
        return "<invalid>"
    if parsed is None:
        return "<invalid>"
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.isoformat()


def _diagnostic_payload_keys(payload: Any) -> str:
    """List payload field names only, never the values the hub sent us."""
    if not isinstance(payload, dict):
        return "<invalid>"
    names: list[str] = []
    for key in payload:
        if isinstance(key, str) and key.isidentifier() and len(key) <= 32:
            names.append(key)
    nested = payload.get("state")
    if isinstance(nested, dict):
        for key in nested:
            if isinstance(key, str) and key.isidentifier() and len(key) <= 32:
                names.append(f"state.{key}")
    unique = sorted(set(names))
    if not unique:
        return "<none>"
    shown = unique[:12]
    if len(unique) > len(shown):
        shown.append("...")
    return ",".join(shown)


def _diagnostic_online(value: Any) -> str:
    """Format only the expected API boolean, never an arbitrary payload."""
    if value is True:
        return "True"
    if value is False:
        return "False"
    return "<missing>" if value is None else "<invalid>"


def _went_offline(previous: dict[str, Any], current: dict[str, Any]) -> bool:
    """Return True only for a new explicit offline state."""
    return bool(previous.get("online", True)) and not bool(current.get("online", True))


@dataclass(slots=True)
class _ReadTicket:
    """What the coordinator knew about a device when it asked for its state.

    ``generation`` is captured when the read is queued; it changes when the
    device is removed or added again, so a read queued for the old device is
    never sent or applied for its replacement. The others are captured when a
    request goes out: 0 until then, and again for every retry, so they describe
    the request that was answered. ``sent_at`` is its monotonic time, which orders
    a LockV2 reply against MQTT updates field by field. ``sequence`` is its place
    in the coordinator's order of requests, commands and MQTT updates. It orders
    the reply against MQTT updates (``_FieldReport``), against replies to other
    reads (only one to a read sent later supersedes it), and against commands
    (``_CommandEvidence``: only a read sent after a command can confirm it).
    ``first_sequence`` is the place of the read's first request: a read fails
    only as a whole, so anything that showed the device online since then
    contradicts the failure (``_note_availability``). ``hub_time`` is when the
    hub answered, and ``clock`` the hub clock that time is from
    (``HubClock.changes``). If the reply says when the device reported (``timed``),
    they are that report's once the reply was applied. ``dropped`` is set once a new
    command replaced the read: nothing more is sent for it, but the reply to what
    went out counts.
    """

    device_id: str
    generation: int
    sent_at: float = 0.0
    sequence: int = 0
    first_sequence: int = 0
    hub_time: datetime | None = None
    clock: int = 0
    timed: bool = False
    dropped: bool = False


class _StaleReadError(Exception):
    """A queued read was dropped before it was sent: its device left or came back."""


class _CommandDroppedError(HomeAssistantError):
    """A command was dropped before it was sent; the message says why."""


@dataclass(slots=True)
class _PollResult:
    """One getState poll result and the ticket it was read under."""

    ticket: _ReadTicket
    state: dict[str, Any] | None
    status: str  # "ok", "unreachable", "busy", "error" or "stale"
    authoritative: bool


@dataclass(slots=True, eq=False)
class _CommandEvidence:
    """Whether the device showed a command's values after it was sent.

    ``after`` is the place in the send order of the command's latest setState
    attempt: a read sent before it can still answer afterwards, with the state
    from before the attempt, so only replies to reads with a later
    ``_ReadTicket.sequence`` count. ``sent_at`` is that attempt's ``monotonic()``
    time: a report made before it can still arrive, or be what the hub answers a
    read with, afterwards. Both are taken as the request goes out. Before that,
    while the client is still getting a token or a connection, ``after`` is None
    and nothing counts. ``confirmed`` is set once a single report from after the
    attempt shows the command's values (see ``_note_command_evidence``), never
    from older cached values that an unrelated update (power only, say) left in
    place. ``compared_on`` is the hub clock (``HubClock.changes``) that showed the
    report to be from after the attempt, None if the send order did. Each attempt
    starts afresh. Trackers compare by identity, so commands that overlap on one
    device each keep their own. ``superseded`` is set when a
    newer command for any of the same fields starts: this one is then never sent
    again over it, and its failure says nothing about the device any more.

    ``carried_out`` is stricter than ``confirmed``: the device's own reports show
    that it did this command, and not that it was in the requested state anyway or
    did another command for it. It is set by the device's answer to a command
    (its ``setState`` event) if no other command for the same fields was in
    progress (``alone``), or by a change to the command's values from others that
    it is known to have had (``differed``). Neither counts once another command for
    the same values went out (``contested``). A report of other values clears it.
    Like ``confirmed``, it no longer counts once the hub's clock turns out to have
    been set since the attempt, when that clock was ``sent_on``.

    ``hub_time`` and ``clock`` say when the hub answered the attempt, as in
    ``_ReadTicket``, and ``answered`` whether that said what the device answered.
    ``shown`` is set once that answer is in the cache, usually from its MQTT event.
    ``unanswered`` counts the attempts that went out and got no reply from the hub:
    the device may have carried those out.
    """

    params: dict[str, Any]
    after: int | None = None
    sent_at: float = 0.0
    confirmed: bool = False
    compared_on: int | None = None
    superseded: bool = False
    carried_out: bool = False
    sent_on: int = 0
    alone: bool = False
    differed: bool = False
    contested: bool = False
    hub_time: datetime | None = None
    clock: int = 0
    answered: bool = False
    shown: bool = False
    unanswered: int = 0


# The path of one reported value, such as ("power",) or ("attributes", "autoLock").
FieldPath = tuple[str, ...]


@dataclass(slots=True, frozen=True)
class _FieldReport:
    """When an MQTT update last reported a field.

    ``sequence`` is the update's place in the coordinator's send order,
    ``timed`` whether it carried a device report time, ``hub_time`` when the hub
    sent it, ``clock`` the hub clock that time is from (``HubClock.changes``), and
    ``answer`` whether it was the device's answer to a command. If the clock isn't
    sure, ``sent_on`` is the first it can be from, and ``clock`` the last
    (``MessageTime``).
    """

    sequence: int
    timed: bool
    hub_time: datetime | None = None
    clock: int = 0
    sent_on: int | None = None
    answer: bool = False


def _sent_later(
    one: _FieldReport | _ReadTicket, other: _ReadTicket | _CommandEvidence
) -> bool | None:
    """Return whether the hub sent one thing after another; None if it can't be told."""
    if one.hub_time is None or other.hub_time is None or one.clock != other.clock:
        return None
    return one.hub_time > other.hub_time


# Payload keys that are not device values reported under their own name.
PAYLOAD_KEYS = ("state", "online", "reportAt", "lastReportedAt", TH_MEASUREMENT_TIMES)


def _reported_fields(state: dict[str, Any]) -> set[FieldPath]:
    """Return the path of every device value in a normalized payload.

    A value has the same path wherever the payload carries it: an outlet's
    getState reports ``power`` beside ``state``, its MQTT reports inside it.
    """
    paths: set[FieldPath] = set()

    def collect(values: dict[str, Any], prefix: FieldPath) -> None:
        for key, value in values.items():
            if isinstance(value, dict) and value:
                collect(value, (*prefix, key))
            else:
                paths.add((*prefix, key))

    collect({key: value for key, value in state.items() if key not in PAYLOAD_KEYS}, ())
    nested = state.get("state")
    if isinstance(nested, dict):
        collect(nested, ())
    elif nested is not None:
        paths.add(("state",))
    return paths


def _touches(path: FieldPath, fields: set[FieldPath]) -> bool:
    """Return whether a path is one of the fields, or a block holding one."""
    return any(other[: len(path)] == path for other in fields)


def _merge_newer_block(
    block: dict[str, Any], current: Any, newer: set[FieldPath], prefix: FieldPath
) -> dict[str, Any]:
    """Return a reply's block (``attributes``, say) with newer fields as cached.

    Merging replaces a block as a whole, so its newer fields are filled in.
    """
    current = current if isinstance(current, dict) else {}
    result: dict[str, Any] = {}
    for key, value in block.items():
        path = (*prefix, key)
        if not _touches(path, newer) or key not in current:
            # A later partial update can have replaced the block since, leaving
            # nothing newer to keep.
            result[key] = value
        elif isinstance(value, dict) and path not in newer:
            result[key] = _merge_newer_block(value, current.get(key), newer, path)
    for key, value in current.items():
        if key not in result and _touches((*prefix, key), newer):
            result[key] = value
    return result


# The settings that say what a WaterMeterController's flowRate is measured in.
RATE_SETUP = ("meterUnit", "meterStepFactor")


def _rate_setup(state: dict[str, Any]) -> tuple[Any, ...]:
    """Return the settings in a normalized payload that its flowRate depends on."""
    nested = state.get("state")
    attributes = nested.get("attributes") if isinstance(nested, dict) else None
    known = attributes if isinstance(attributes, dict) else {}
    return tuple(known.get(key) for key in RATE_SETUP)


def _without_fields(
    reply: dict[str, Any], current: dict[str, Any], newer: set[FieldPath]
) -> dict[str, Any]:
    """Return a payload without the fields that a newer update reported.

    Availability is not one of them: see ``_note_availability``. A flowRate goes
    too if a newer update reported the unit it is in, and that is another one now.
    """
    if any(("attributes", key) in newer for key in RATE_SETUP) and (
        _rate_setup(reply) != _rate_setup(current)
    ):
        newer = {*newer, ("flowRate",)}
    nested = current.get("state")
    cached = {**current, **nested} if isinstance(nested, dict) else current

    def keep(values: dict[str, Any]) -> dict[str, Any]:
        kept = {}
        for key, value in values.items():
            if not _touches((key,), newer):
                kept[key] = value
            elif isinstance(value, dict) and (key,) not in newer:
                kept[key] = _merge_newer_block(value, cached.get(key), newer, (key,))
        return kept

    result = {key: reply[key] for key in PAYLOAD_KEYS if key in reply}
    result.update(keep({k: v for k, v in reply.items() if k not in PAYLOAD_KEYS}))
    if isinstance(reply.get("state"), dict):
        result["state"] = keep(reply["state"])
    elif ("state",) in newer:
        result.pop("state", None)
    return result


def _with_online_of(state: dict[str, Any], other: dict[str, Any]) -> dict[str, Any]:
    """Return a state with the online flag of another one, or without if it has none."""
    state = {key: value for key, value in state.items() if key != "online"}
    if "online" in other:
        state["online"] = other["online"]
    return state


def _attributes_match(state: dict[str, Any], requested: dict[str, Any]) -> bool:
    """Return True if a device state reports every requested attribute value."""
    nested = state.get("state") if isinstance(state.get("state"), dict) else {}
    reported = nested.get("attributes")
    if not isinstance(reported, dict):
        return False
    return all(reported.get(key) == value for key, value in requested.items())


LOCK_STATE_FIELDS = ("lock", "door")


class FieldMark(NamedTuple):
    """When a LockV2 field was last set.

    ``at`` is its local monotonic ordering point: when an MQTT event with it
    arrived, or when the read that showed it was sent. ``hub_time`` is when the
    hub sent that event (for a confirmed setting, the hub's time when that read was
    sent), and ``clock`` the hub clock that is from (``HubClock.changes``). What set
    the field may not have a hub time. It is then not ``dated``, and ``hub_time``
    is still the one from before. ``sent_on`` is as in ``_FieldReport``, for an event.
    """

    at: float
    hub_time: datetime | None
    clock: int
    dated: bool
    sent_on: int | None = None


def _sent_before(message: MessageTime, update: FieldMark | _FieldReport) -> bool:
    """Return whether the hub sent an MQTT message before the update that set a field.

    Of two messages that arrived soon after the hub's clock was set, one can be known
    to be from after that, and the other not. Then the other is the older one: its
    connection brings what the hub sent in order, and has yet to bring the first.
    What didn't come over MQTT says nothing about that, so if a message can be from
    after the clock was set, its time decides.
    """
    if update.hub_time is None:
        return False
    if update.sent_on is None:
        return (message.clock, message.at) < (update.clock, update.hub_time)
    return (message.sent_on, message.at) < (update.sent_on, update.hub_time)


def _lock_field_paths(state: dict[str, Any]) -> set[str]:
    """The LockV2 fields a payload reports: lock, door, each setting and loraInfo."""
    paths = {"loraInfo"} & state.keys()
    nested = state.get("state")
    if not isinstance(nested, dict):
        return paths
    paths.update(field for field in LOCK_STATE_FIELDS if field in nested)
    attributes = nested.get("attributes")
    if isinstance(attributes, dict):
        paths.update(f"attributes.{key}" for key in attributes)
    return paths


def _keep_current_fields(
    incoming: dict[str, Any], current: dict[str, Any], paths: set[str]
) -> dict[str, Any]:
    """Keep stale fields and settings omitted from a partial LockV2 reply."""
    if "loraInfo" in paths:
        incoming = {key: value for key, value in incoming.items() if key != "loraInfo"}
        paths = paths - {"loraInfo"}
    nested = incoming.get("state")
    if not isinstance(nested, dict):
        return incoming
    incoming_attributes = nested.get("attributes")
    if not paths and "attributes" not in nested:
        return incoming
    nested = dict(nested)
    current_nested = current.get("state") if isinstance(current.get("state"), dict) else {}
    current_attributes = current_nested.get("attributes")
    if not isinstance(current_attributes, dict):
        current_attributes = {}
    attributes = (
        {**current_attributes, **incoming_attributes}
        if isinstance(incoming_attributes, dict)
        else None
    )
    for path in paths:
        if path.startswith("attributes."):
            if attributes is None:
                continue
            key = path.split(".", 1)[1]
            if key in current_attributes:
                attributes[key] = current_attributes[key]
            else:
                attributes.pop(key, None)
        else:
            nested.pop(path, None)
    if attributes is not None:
        nested["attributes"] = attributes
    else:
        nested.pop("attributes", None)
    return {**incoming, "state": nested}


# Device types whose readings and entities depend on the model: how a
# WaterMeterController's meter converts, and whether it has a Daily usage count
# and a Temperature.
MODEL_DEPENDENT_DEVICE_TYPES = frozenset({"WaterMeterController"})


def depends_on_model(device: Device) -> bool:
    """Return whether a device's readings and entities depend on its model.

    Only for these devices is a confirmed model kept across device lists and
    restarts, and a newly named one announced. Other device types follow the
    device list as it comes.
    """
    return device.device_type in MODEL_DEPENDENT_DEVICE_TYPES


def _with_attributes(state: dict[str, Any], confirmed: dict[str, Any]) -> dict[str, Any]:
    """Return a copy of a device state with only the confirmed attributes changed."""
    nested = dict(state.get("state")) if isinstance(state.get("state"), dict) else {}
    nested["attributes"] = {**(nested.get("attributes") or {}), **confirmed}
    return {**state, "state": nested}


def _drop_rate_of_another_setup(
    existing: dict[str, Any], incoming: dict[str, Any], merged: dict[str, Any]
) -> None:
    """Forget a cached flowRate once an update changes the unit it was measured in.

    An update can bring a new meter unit or step factor without a rate. The rate
    is then unknown until the meter reports the next one.
    """

    def nested(state: dict[str, Any]) -> dict[str, Any]:
        value = state.get("state")
        return value if isinstance(value, dict) else {}

    if (
        "flowRate" in nested(merged)
        and "flowRate" not in nested(incoming)
        and _rate_setup(existing) != _rate_setup(merged)
    ):
        merged["state"] = {
            key: value for key, value in nested(merged).items() if key != "flowRate"
        }


class YoLocalCoordinator(DataUpdateCoordinator[dict[str, dict[str, Any]]]):
    """Coordinator for YoLink Local devices.

    Manages MQTT subscription for real-time updates and provides
    device state to entities. Falls back to HTTP polling every 5 minutes
    to ensure state stays current if MQTT events are missed.
    """

    def __init__(
        self,
        hass: HomeAssistant,
        client: YoLinkClient,
        token_manager: TokenManager,
        session: aiohttp.ClientSession,
        config_entry_id: str,
        net_id: str,
        mqtt_port: int = 18080,
        hub_clock: HubClock | None = None,
    ) -> None:
        """Initialize the coordinator; ``hub_clock`` is the one its client teaches."""
        super().__init__(
            hass,
            _LOGGER,
            name="YoLink Local",
            update_interval=None,
        )
        self._client = client
        self._token_manager = token_manager
        self._session = session
        self._config_entry_id = config_entry_id
        self._net_id = net_id
        self._mqtt_port = mqtt_port
        self._hub_clock = hub_clock or HubClock()
        self._mqtt_clients: dict[str, YoLinkMQTTClient] = {}
        self._retired_mqtt_clients: list[YoLinkMQTTClient] = []
        self._devices: dict[str, Device] = {}
        self._states: dict[str, dict[str, Any]] = {}
        self._reconnect_task: asyncio.Task[None] | None = None
        self._mqtt_reconnect_wakeup = asyncio.Event()
        self._discovery_task: asyncio.Task[None] | None = None
        self._device_discovery_wakeup = asyncio.Event()
        self._last_discovery_at: datetime | None = None
        self._discovery_hinted: set[str] = set()
        self._state_refresh_task: asyncio.Task[None] | None = None
        self._device_registry_listeners: list[DeviceRegistryListener] = []
        self._shutdown = False
        self._hub_health_failures = 0
        self._recent_mqtt_events: dict[str, float] = {}
        # Per-device raw MQTT event listeners (LockV2 lock and event entities)
        self._device_event_listeners: dict[str, list[DeviceEventListener]] = {}
        # The raw MQTT event whose state is being published, per device, so
        # entities can read it during that same state update.
        self._applying_events: dict[str, tuple[str, dict[str, Any]]] = {}
        # LockV2 reads (getState over HTTP or MQTT) carry no report time, so
        # the latest MQTT event that reported each field (lock, door, a
        # setting, loraInfo) is remembered: local receipt time, and hub send
        # time when present.
        self._field_marks: dict[str, dict[str, FieldMark]] = {}
        self._settings_locks: dict[str, asyncio.Lock] = {}
        self._contact_events: dict[str, str] = {}
        self._contacts: dict[str, dict[str, str]] = {}
        self._th_measurements: dict[str, dict[str, list[Any]]] = {}
        self._battery_device_ids: set[str] = set()
        # Devices whose battery support a read in this session has shown,
        # either way (see battery_support_settled).
        self._battery_settled: set[str] = set()
        self._poll_backoff: dict[str, tuple[int, datetime]] = {}
        self._live_read_lock = asyncio.Lock()
        # Last accepted, non-empty live read per device. It can defer an offline
        # decision, but only for a bounded time (see _offline_deadline_base), and
        # it is never recorded as proof of radio contact, because the hub may
        # have answered from its cache.
        self._last_good_read: dict[str, datetime] = {}
        # When the coordinator started tracking each device. It bounds the grace
        # that reads give a device that has never been heard from.
        self._tracking_started: dict[str, datetime] = {}
        # Live-read devices whose latest read was unanswered (000201). Only these
        # are taken offline by the silence deadline; a device whose latest read
        # was accepted keeps the reply's availability, like any other device.
        self._live_reads_failing: set[str] = set()
        # Per device, when an MQTT update last reported each field. An HTTP
        # reply never overwrites a field that a newer update reported.
        self._field_reports: dict[str, dict[FieldPath, _FieldReport]] = {}
        # The last device report a reply was seen to carry, as its report time, and
        # the hub clock that is from (_report_clock).
        self._report_clocks: dict[str, tuple[datetime, int]] = {}
        # Per device, the place in the send order of the newest thing that
        # showed it online (True) and offline (False), see _note_availability.
        self._availability: dict[str, dict[bool, int]] = {}
        # Each device's latest read, by send order, among those whose reply was
        # applied, and among those of them without a report time. A reply is
        # superseded only by the reply to a read sent after it.
        self._applied_reads: dict[str, int] = {}
        self._applied_untimed_reads: dict[str, int] = {}
        # Per device, the read whose reply last showed each field.
        self._field_reads: dict[str, dict[FieldPath, _ReadTicket]] = {}
        # Per device, the commands in progress and whether the device has shown
        # them (see _async_send_command_with_transport_recovery).
        self._command_evidence: dict[str, list[_CommandEvidence]] = {}
        # The read that is to follow a device's latest command after a delay, and
        # the devices that such a read is due for once their commands have ended.
        self._delayed_reads: dict[str, tuple[_ReadTicket, asyncio.Task[None] | Any]] = {}
        self._reads_due: set[str] = set()
        self._device_generations: dict[str, int] = {}
        # One order for reads and commands as they are sent and MQTT updates as
        # they are applied.
        self._send_order = itertools.count(1)
        self._live_lane: asyncio.Task[None] | Any | None = None
        # Models a device list named for devices whose readings depend on the
        # model (see depends_on_model), saved so a restart keeps them.
        self._device_models: dict[str, str] = {}
        # Per device and count, the last count and the volume it was shown as,
        # saved so a restart keeps them (see settled_meter_volume).
        self._meter_volumes: dict[str, dict[str, list[float]]] = {}
        # Water meters already logged as having no model to convert with.
        self._unnamed_models_logged: set[str] = set()
        self._contact_store: Store[dict[str, Any]] = Store(
            hass,
            CONTACT_STORE_VERSION,
            f"{DOMAIN}.{config_entry_id}.contacts",
        )
        self._contact_store_enabled = False
        # Unique ids of SmartRemoter button entities subscribed to presses.
        self._listening_buttons: set[str] = set()
        # SmartRemoters of an unsupported model, already warned about once.
        self._unsupported_remoters_logged: set[str] = set()
        # Fired SmartRemoter presses: event identity -> hub time of the press.
        self._press_events: dict[str, str] = {}
        self._logged_stale_offline_reports: dict[str, str] = {}
        self._hub_gateway_id: str | None = None
        self._hub_reports_signal_strength = False
        self._registered_hub_metadata: tuple[str | None, str] | None = None
        self._hub_addresses: dict[str, tuple[str, ...]] = {}
        self._hub_listeners: list[Callable[[], None]] = []
        self._last_mqtt_message: datetime | None = None

    @property
    def hub_device_id(self) -> str:
        """Stable registry identifier for the configured local hub."""
        return f"hub:{self._config_entry_id}"

    @property
    def hub_gateway_id(self) -> str | None:
        """The Local Hub's observed gateway/device ID, if unambiguous."""
        return self._hub_gateway_id

    @property
    def hub_reports_signal_strength(self) -> bool:
        """One valid signal reading establishes support across this hub."""
        if not self._hub_reports_signal_strength:
            self._hub_reports_signal_strength = any(
                device_signal_strength(state) is not None
                for state in self._states.values()
            )
        return self._hub_reports_signal_strength

    @property
    def hub_model(self) -> str:
        """The model identified by the gateway's device ID."""
        return "YS1606-UC" if self._hub_gateway_id is not None else "Local Hub"

    @property
    def hub_net_id(self) -> str:
        """The configured YoLink local network ID."""
        return self._net_id

    @property
    def hub_hosts(self) -> tuple[str, ...]:
        """The configured primary and secondary endpoints."""
        return self._mqtt_hosts

    @property
    def hub_active_host(self) -> str:
        """The endpoint currently selected for ordinary HTTP operations."""
        return self._client.host

    def hub_http_status(self, host: str) -> HubHttpStatus:
        """Return the latest API observation for one endpoint."""
        if hasattr(self._client, "http_status"):
            return self._client.http_status(host)
        return HubHttpStatus()

    def hub_ip_addresses(self, host: str) -> tuple[str, ...]:
        """Return the currently resolved addresses of one configured endpoint."""
        return self._hub_addresses.get(host, ())

    def hub_mqtt_connected(self, host: str) -> bool:
        """Return whether the coordinator has a connected MQTT client on this endpoint."""
        return host in self._mqtt_clients

    @property
    def hub_last_http_response(self) -> datetime | None:
        """The most recent authenticated API response from either endpoint."""
        return max(
            (
                status.last_response
                for host in self.hub_hosts
                if (status := self.hub_http_status(host)).last_response is not None
            ),
            default=None,
        )

    @property
    def hub_last_mqtt_message(self) -> datetime | None:
        """The receipt time of the latest MQTT device message."""
        return self._last_mqtt_message

    @property
    def hub_last_communication(self) -> datetime | None:
        """The latest observed HTTP response or MQTT message."""
        return max(
            (
                seen
                for seen in (self.hub_last_http_response, self._last_mqtt_message)
                if seen is not None
            ),
            default=None,
        )

    @property
    def hub_available_devices(self) -> int:
        """Count devices using the same availability rule as device entities."""
        now = dt_util.utcnow()
        return sum(
            device_state_available(
                self.get_state(device_id), now, self.last_contact_at(device_id)
            )
            for device_id in self._devices
        )

    @property
    def hub_device_info(self) -> dr.DeviceInfo:
        """Device registry metadata shared by all hub diagnostics."""
        return dr.DeviceInfo(
            identifiers={(DOMAIN, self.hub_device_id)},
            name="YoLink Local Hub",
            manufacturer="YoLink",
            model=self.hub_model,
            serial_number=self.hub_gateway_id,
        )

    @callback
    def async_register_hub_device(self) -> None:
        """Register the hub and update its identity when confirmed by a report."""
        registry = dr.async_get(self.hass)
        identifiers = {(DOMAIN, self.hub_device_id)}
        candidates = set()
        for state in self._states.values():
            info = state.get("loraInfo")
            gateway_id = info.get("gatewayId") if isinstance(info, dict) else None
            if isinstance(gateway_id, str) and re.fullmatch(
                r"[0-9a-fA-F]{6}1606[0-9a-fA-F]{6}", gateway_id
            ):
                candidates.add(gateway_id.lower())
        if len(candidates) == 1:
            self._hub_gateway_id = next(iter(candidates))
        elif candidates:
            # A subnet can have more than one gateway. Don't choose arbitrarily.
            self._hub_gateway_id = None
        elif self._registered_hub_metadata is None:
            # A previous session may have verified the ID already.
            entry = registry.async_get_device(identifiers=identifiers)
            serial = getattr(entry, "serial_number", None)
            if isinstance(serial, str) and re.fullmatch(
                r"[0-9a-fA-F]{6}1606[0-9a-fA-F]{6}", serial
            ):
                self._hub_gateway_id = serial.lower()

        metadata = (self._hub_gateway_id, self.hub_model)
        if metadata == self._registered_hub_metadata:
            return
        hub = registry.async_get_or_create(
            config_entry_id=self._config_entry_id,
            identifiers=identifiers,
            name="YoLink Local Hub",
            manufacturer="YoLink",
            model=self.hub_model,
            serial_number=self._hub_gateway_id,
        )
        if self._registered_hub_metadata is None:
            # Clear links created by the initial hub diagnostics implementation.
            for entry in dr.async_entries_for_config_entry(
                registry, self._config_entry_id
            ):
                if entry.via_device_id == hub.id:
                    registry.async_update_device(entry.id, via_device_id=None)
        self._registered_hub_metadata = metadata

    def async_add_hub_listener(self, listener: Callable[[], None]) -> Callable[[], None]:
        """Subscribe to connectivity changes that don't update device states."""
        self._hub_listeners.append(listener)
        return lambda: self._hub_listeners.remove(listener)

    def _notify_hub_listeners(self) -> None:
        """Publish hub-only diagnostics without changing device availability."""
        if self._shutdown:
            return
        for listener in list(self._hub_listeners):
            try:
                listener()
            except Exception:
                _LOGGER.exception("YoLink hub diagnostic listener failed")

    async def _async_refresh_hub_diagnostics(self) -> None:
        """Resolve endpoints and check inactive HTTP paths without failover."""
        if not hasattr(self._client, "probe_host"):
            return

        async def refresh(host: str) -> None:
            try:
                async with asyncio.timeout(5):
                    addresses = await asyncio.get_running_loop().getaddrinfo(
                        host, None, type=socket.SOCK_STREAM
                    )
                self._hub_addresses[host] = tuple(sorted({row[4][0] for row in addresses}))
            except (OSError, TimeoutError):
                self._hub_addresses.pop(host, None)
            if host != self._client.host:
                try:
                    await self._client.probe_host(host)
                except Exception as err:
                    _LOGGER.debug(
                        "Hub diagnostic probe for %s failed: %s", host, type(err).__name__
                    )

        await asyncio.gather(*(refresh(host) for host in self.hub_hosts))
        self._notify_hub_listeners()

    @property
    def devices(self) -> dict[str, Device]:
        """Return the device registry."""
        return self._devices

    def device_has_battery(self, device_id: str, state: dict[str, Any]) -> bool:
        """Recognize battery support from durable payload evidence only.

        The cache is deliberately not consulted: merging keeps earlier keys, so a
        stray battery field once stored would keep the entity alive forever. Only
        a raw payload that actually carried a level adds a device to the set.
        """
        return device_id in self._battery_device_ids

    def battery_support_settled(self, device_id: str) -> bool:
        """Return whether a read in this session showed if a device reports a battery.

        Until then, a device without a saved battery record may still turn out
        to have one: live reads run in the background after setup, and a read
        can fail. A battery entity row is retired only once this is True.
        """
        return device_id in self._battery_settled

    def _device_label(self, device_id: str) -> tuple[str, str]:
        """Return a log-safe name and model for a device id."""
        device = self._devices.get(device_id)
        if device is None:
            return "<unknown>", "<unknown>"
        return device.name, device.model

    def _remember_battery_capability(
        self, device_id: str, source: str, payload: dict[str, Any] | None = None
    ) -> None:
        """Record durable evidence that a device reports a battery level.

        Only the authoritative ``getState`` path calls this, and it must pass the
        raw payload rather than merged cache state, which always keeps its earlier
        keys and would promote one stray field into permanent capability.
        """
        self._battery_settled.add(device_id)
        if device_id in self._battery_device_ids:
            return
        self._battery_device_ids.add(device_id)
        self._schedule_contact_store_save()
        name, model = self._device_label(device_id)
        _LOGGER.warning(
            "YoLink battery capability added for %s (%s): source=%s payload_keys=%s",
            name,
            model,
            source,
            _diagnostic_payload_keys(payload),
        )

    def _forget_battery_capability(
        self, device_id: str, source: str, payload: dict[str, Any] | None = None
    ) -> None:
        """Drop capability when an authoritative read reports no battery.

        Callers may only pass a read whose raw payload carried contents, so an
        empty success cannot strip a real battery device. The command read-back
        path never calls this at all.
        """
        self._battery_settled.add(device_id)
        if device_id not in self._battery_device_ids:
            return
        self._battery_device_ids.discard(device_id)
        self._schedule_contact_store_save()
        self._retire_battery_entity_row(device_id)
        name, model = self._device_label(device_id)
        _LOGGER.warning(
            "YoLink battery capability removed for %s (%s): source=%s payload_keys=%s",
            name,
            model,
            source,
            _diagnostic_payload_keys(payload),
        )

    async def _async_load_contact_state(self) -> None:
        """Restore durable device-contact and replay-detection state."""
        try:
            stored = await self._contact_store.async_load()
        except Exception:  # Storage must not prevent integration startup.
            # Availability inference depends on this ledger, so losing it is
            # worth a line the user can find without debug logging enabled.
            _LOGGER.warning(
                "Could not load YoLink device contact state; offline detection"
                " and duplicate filtering start empty for this session",
                exc_info=True,
            )
            return

        self._contact_store_enabled = True
        if not isinstance(stored, dict):
            return

        contacts = stored.get("contacts")
        if isinstance(contacts, dict):
            self._contacts = {
                device_id: {"at": record["at"], "source": record["source"]}
                for device_id, record in contacts.items()
                if isinstance(device_id, str)
                and isinstance(record, dict)
                and isinstance(record.get("at"), str)
                and _parse_timestamp(record["at"]) is not None
                and record.get("source")
                in {"reportAt", "mqtt_event", "getState", "setState"}
            }

        contact_events = stored.get("contact_events")
        if isinstance(contact_events, dict):
            self._contact_events = {
                event_id: seen_at
                for event_id, seen_at in contact_events.items()
                if isinstance(event_id, str)
                and isinstance(seen_at, str)
                and _parse_timestamp(seen_at) is not None
            }
        self._prune_contact_events(dt_util.utcnow())

        press_events = stored.get("press_events")
        if isinstance(press_events, dict):
            self._press_events = {
                event_id: sent_at
                for event_id, sent_at in press_events.items()
                if isinstance(event_id, str)
                and isinstance(sent_at, str)
                and _parse_timestamp(sent_at) is not None
            }
        self._prune_press_events(dt_util.utcnow())

        th_measurements = stored.get("th_measurements")
        if isinstance(th_measurements, dict):
            for device_id, fields in th_measurements.items():
                if not isinstance(device_id, str) or not isinstance(fields, dict):
                    continue
                valid = {
                    key: [entry[0], entry[1]]
                    for key, entry in fields.items()
                    if key in TH_MEASUREMENT_FIELDS
                    and isinstance(entry, list)
                    and len(entry) == 2
                    and _is_measurement(entry[0])
                    and isinstance(entry[1], str)
                    and _parse_timestamp(entry[1]) is not None
                }
                if valid:
                    self._th_measurements[device_id] = valid

        battery_devices = stored.get("battery_devices")
        if isinstance(battery_devices, list):
            self._battery_device_ids = {
                device_id for device_id in battery_devices if isinstance(device_id, str)
            }

        device_models = stored.get("device_models")
        if isinstance(device_models, dict):
            self._device_models = {
                device_id: model
                for device_id, model in device_models.items()
                if isinstance(device_id, str) and isinstance(model, str) and model
            }

        meter_volumes = stored.get("meter_volumes")
        if isinstance(meter_volumes, dict):
            for device_id, volumes in meter_volumes.items():
                if not isinstance(device_id, str) or not isinstance(volumes, dict):
                    continue
                valid = {
                    name: entry
                    for name, entry in volumes.items()
                    if isinstance(name, str)
                    and isinstance(entry, list)
                    and len(entry) == 2
                    and all(_is_measurement(value) for value in entry)
                }
                if valid:
                    self._meter_volumes[device_id] = valid

    def _contact_store_data(self) -> dict[str, Any]:
        """Return the bounded contact ledger persisted for the next restart."""
        return {
            "contacts": self._contacts,
            "contact_events": self._contact_events,
            "press_events": self._press_events,
            "th_measurements": self._th_measurements,
            "battery_devices": sorted(self._battery_device_ids),
            "device_models": self._device_models,
            "meter_volumes": self._meter_volumes,
        }

    def _record_th_measurements(self, device_id: str, state: dict[str, Any]) -> None:
        """Persist each TH reading with its sample time when it advances.

        ``getState`` carries only the last full report, so after a restart it
        would otherwise replace newer ``DataRecord`` samples for up to 4 hours.
        """
        device = self._devices.get(device_id)
        nested = state.get("state")
        if device is None or device.device_type != "THSensor" or not isinstance(nested, dict):
            return
        stored = self._th_measurements.setdefault(device_id, {})
        changed = False
        for key in TH_MEASUREMENT_FIELDS:
            value = nested.get(key)
            measured_at = _thsensor_measurement_timestamp(state, key)
            if not _is_measurement(value) or measured_at is None:
                continue
            previous = stored.get(key)
            previous_at = _parse_timestamp(previous[1]) if previous else None
            if previous_at is not None and measured_at <= previous_at:
                continue
            stored[key] = [value, measured_at.isoformat()]
            changed = True
        if not stored:
            self._th_measurements.pop(device_id, None)
        if changed:
            self._schedule_contact_store_save()

    def _with_stored_th_measurements(
        self, device_id: str, state: dict[str, Any]
    ) -> dict[str, Any]:
        """Fold in each persisted TH reading newer than the cached one.

        Applied by sample time rather than only to an empty cache: an MQTT
        event without readings can arrive before the first poll after a restart.
        """
        stored = self._th_measurements.get(device_id)
        if not stored:
            return state
        nested = state.get("state")
        nested = dict(nested) if isinstance(nested, dict) else {}
        times = state.get(TH_MEASUREMENT_TIMES)
        times = dict(times) if isinstance(times, dict) else {}
        changed = False
        for key, (value, stored_at) in stored.items():
            current_at = _thsensor_measurement_timestamp(state, key)
            if (
                nested.get(key) is not None
                and current_at is not None
                and _parse_timestamp(stored_at) <= current_at
            ):
                continue
            nested[key] = value
            times[key] = stored_at
            changed = True
        if not changed:
            return state
        return {**state, "state": nested, TH_MEASUREMENT_TIMES: times}

    def _schedule_contact_store_save(self) -> None:
        """Persist contact evidence without blocking MQTT event processing."""
        if self._contact_store_enabled:
            self._contact_store.async_delay_save(self._contact_store_data, 1)

    def _prune_contact_state(self, device_ids: set[str]) -> None:
        """Discard contact records for devices no longer owned by this entry."""
        before = (
            len(self._contacts)
            + len(self._th_measurements)
            + len(self._battery_device_ids)
            + len(self._device_models)
            + len(self._meter_volumes)
        )
        self._contacts = {
            device_id: record
            for device_id, record in self._contacts.items()
            if device_id in device_ids
        }
        self._th_measurements = {
            device_id: fields
            for device_id, fields in self._th_measurements.items()
            if device_id in device_ids
        }
        self._battery_device_ids = {
            device_id
            for device_id in self._battery_device_ids
            if device_id in device_ids
        }
        self._device_models = {
            device_id: model
            for device_id, model in self._device_models.items()
            if device_id in device_ids
        }
        self._meter_volumes = {
            device_id: volumes
            for device_id, volumes in self._meter_volumes.items()
            if device_id in device_ids
        }
        presses_before = len(self._press_events)
        self._press_events = {
            event_id: sent_at
            for event_id, sent_at in self._press_events.items()
            if event_id.split("|", 1)[0] in device_ids
        }
        if (
            len(self._contacts)
            + len(self._th_measurements)
            + len(self._battery_device_ids)
            + len(self._device_models)
            + len(self._meter_volumes)
        ) != before or len(self._press_events) != presses_before:
            self._schedule_contact_store_save()

    def _prune_contact_events(self, now: datetime) -> None:
        """Bound durable replay detection to the stale-contact interval."""
        cutoff = now - MQTT_CONTACT_EVENT_WINDOW
        self._contact_events = {
            event_id: seen_at
            for event_id, seen_at in self._contact_events.items()
            if (parsed := _parse_timestamp(seen_at)) is not None and parsed >= cutoff
        }
        if len(self._contact_events) > MQTT_CONTACT_EVENT_CACHE_LIMIT:
            newest = sorted(
                self._contact_events.items(),
                key=lambda item: _parse_timestamp(item[1]) or datetime.min.replace(tzinfo=UTC),
                reverse=True,
            )[:MQTT_CONTACT_EVENT_CACHE_LIMIT]
            self._contact_events = dict(newest)

    def _record_contact(
        self,
        device_id: str,
        timestamp: datetime,
        source: str,
    ) -> bool:
        """Record newer device contact and return whether it advanced."""
        existing = self._contacts.get(device_id)
        existing_at = _parse_timestamp(existing.get("at")) if existing else None
        if existing_at is not None and timestamp <= existing_at:
            return False
        self._contacts[device_id] = {"at": timestamp.isoformat(), "source": source}
        self._schedule_contact_store_save()
        return True

    def _apply_contact_record(
        self,
        device_id: str,
        state: dict[str, Any],
    ) -> dict[str, Any]:
        """Overlay the durable contact record onto an API state payload."""
        record = self._contacts.get(device_id)
        if record is None:
            return state
        return {
            **state,
            "lastContactAt": record["at"],
            "lastContactSource": record["source"],
        }

    def last_contact_at(self, device_id: str) -> datetime | None:
        """Return the durable proof of contact before any state is cached.

        The ledger is overlaid onto state only when a payload arrives, so right
        after a restart the entities would otherwise read nothing while the
        contact record is already loaded.
        """
        record = self._contacts.get(device_id)
        if record is None:
            return None
        return _parse_timestamp(record.get("at"))

    def _record_report_contact(self, device_id: str, state: dict[str, Any]) -> bool:
        """Use a device-provided report timestamp as authoritative contact evidence."""
        if (reported_at := _parse_timestamp(state.get("reportAt"))) is None:
            return False
        return self._record_contact(device_id, reported_at, "reportAt")

    def _accept_command_http_state(
        self,
        device_id: str,
        incoming_state: dict[str, Any],
        *,
        ticket: _ReadTicket,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """Merge a command follow-up read; also return the part of it applied."""
        current_state = self._states.get(device_id, {})
        if self._is_older_report(current_state, incoming_state):
            return current_state, {}
        device = self._devices.get(device_id)
        accepted = (
            self._drop_superseded_fields(device, incoming_state, ticket)
            if device is not None
            else incoming_state
        )
        merged = self._merge_state_payload(current_state, accepted)
        return (
            self._apply_http_liveness(
                device_id, incoming_state, current_state, merged, ticket
            ),
            accepted,
        )

    def _apply_http_liveness(
        self,
        device_id: str,
        observed: dict[str, Any],
        previous: dict[str, Any],
        merged: dict[str, Any],
        ticket: _ReadTicket,
    ) -> dict[str, Any]:
        """Settle whether a device is online after a reply to a read.

        A valid LockV2 device read is contact; an incomplete reply is not. What
        the reply says about availability counts only if nothing newer says the
        opposite.
        """
        self._record_report_contact(device_id, merged)
        device = self._devices.get(device_id)
        lock_v2 = device is not None and device.device_type == LOCK_V2_DEVICE_TYPE
        contact = lock_v2 and self._lock_http_is_contact(observed)
        if contact:
            self._record_contact(device_id, dt_util.utcnow(), "getState")
        state = self._battery_liveness_state(
            device_id, self._apply_contact_record(device_id, merged), previous
        )
        reported = observed.get("online")
        if lock_v2:
            if contact:
                reported = True
                state = {**state, "online": True}
            else:
                reported = False if reported is False else None
                if reported is False or previous.get("online") is False:
                    state = {**state, "online": False}
        if reported is not None and not self._note_availability(
            device_id, bool(reported), ticket.sequence
        ):
            state = _with_online_of(state, previous)
        return state

    def _note_availability(self, device_id: str, online: bool, sequence: int) -> bool:
        """Record what showed a device online or offline; return whether it counts.

        Replies and failed reads, commands that succeeded or failed, and MQTT
        updates all pass here. Each is placed in the send order: a read or
        command by when it was sent, an MQTT update by when it arrived. It
        doesn't count if something newer showed the opposite, so an old result
        that comes in late changes nothing. A failure takes several requests in
        a row, so it is placed at the first of them. Silence alone
        (``_enforce_live_read_deadlines``) is not recorded: any later reply or
        update ends it.
        """
        if self._shown_since(device_id, not online, sequence):
            return False
        shown = self._availability.setdefault(device_id, {})
        shown[online] = max(shown.get(online, 0), sequence)
        return True

    def _shown_since(self, device_id: str, online: bool, sequence: int) -> bool:
        """Return whether anything since a place in the send order showed this."""
        return self._availability.get(device_id, {}).get(online, 0) > sequence

    @staticmethod
    def _lock_http_is_contact(observed: dict[str, Any]) -> bool:
        """Check for the lock value required by LockV2.getState."""
        nested = observed.get("state")
        return (
            observed.get("online") is not False
            and isinstance(nested, dict)
            and nested.get("lock") in ("locked", "unlocked")
        )

    def _apply_command_readback(
        self, device: Device, ticket: _ReadTicket, raw_state: dict[str, Any]
    ) -> bool:
        """Apply a command follow-up read under the same guards as polling.

        Nothing is applied for a stale ticket or an empty live-read reply, and
        the cached state wins over a reply that is older, and over the fields a
        newer update reported while it was in flight. Returns whether the reply
        was applied.
        """
        device_id = device.device_id
        if not self._ticket_is_current(ticket):
            return False
        if not raw_state and self._live_read_grace(device_id) is not None:
            return False
        incoming_state = self._normalize_http_state(raw_state, device)
        current_state = self._states.get(device_id, {})
        older = self._is_older_report(current_state, incoming_state)
        applied = not older and not self._reply_is_superseded(ticket, incoming_state)
        if applied:
            merged, accepted = self._accept_command_http_state(
                device_id, incoming_state, ticket=ticket
            )
            self._note_answered_read(device_id, incoming_state)
            self._update_device_state(device_id, merged)
            self._note_reported(device_id, accepted, read=ticket)
        else:
            _LOGGER.debug(
                "Keeping newer state for %s over a command follow-up read", device_id
            )
        if not older:
            self._note_command_evidence(device_id, incoming_state, read=ticket)
        return applied

    def _mqtt_contact_identity(self, event: DeviceEvent) -> str | None:
        """Return the durable identity of an event, when the hub supplies one."""
        msgid = mqtt_packet_msgid(event.raw)
        if msgid is not None:
            return f"{event.device_id}|{event.event}|{msgid}"
        return None

    def _claim_contact_event(self, event: DeviceEvent) -> bool:
        """Claim an event identity, or report that it was already claimed.

        Registers the identity and schedules a save, so this is not a pure test.
        """
        event_id = self._mqtt_contact_identity(event)
        if event_id is None:
            return False
        now = dt_util.utcnow()
        self._prune_contact_events(now)
        if event_id in self._contact_events:
            return True
        self._contact_events[event_id] = now.isoformat()
        self._prune_contact_events(now)
        self._schedule_contact_store_save()
        return False

    def _battery_liveness_state(
        self,
        device_id: str,
        state: dict[str, Any],
        previous: dict[str, Any],
    ) -> dict[str, Any]:
        """Use report age, without undoing a prior offline state on a heartbeat."""
        if not self.device_has_battery(device_id, state):
            return state
        last_contact = device_contact_timestamp(state)
        if last_contact is None:
            return state
        age = dt_util.utcnow() - last_contact
        if age < timedelta(0):
            return state
        if age > STALE_REPORT_AGE:
            return {**state, "online": False}
        previous_contact = device_contact_timestamp(previous)
        previous_report = _parse_timestamp(previous.get("reportAt"))
        current_report = _parse_timestamp(state.get("reportAt"))
        newer_device_report = (
            previous_report is not None
            and current_report is not None
            and current_report > previous_report
        )
        if (
            previous.get("online") is False
            and previous_contact is not None
            and last_contact <= previous_contact
            and not newer_device_report
        ):
            return {**state, "online": False}
        return {**state, "online": True}

    def register_device_registry_listener(
        self, listener: DeviceRegistryListener
    ) -> Callable[[], None]:
        """Subscribe to device registry changes."""
        self._device_registry_listeners.append(listener)

        def unsubscribe() -> None:
            if listener in self._device_registry_listeners:
                self._device_registry_listeners.remove(listener)

        return unsubscribe

    def register_device_event_listener(
        self, device_id: str, listener: DeviceEventListener
    ) -> Callable[[], None]:
        """Subscribe to raw MQTT events (event name, data) for one device."""
        listeners = self._device_event_listeners.setdefault(device_id, [])
        listeners.append(listener)

        def unsubscribe() -> None:
            if listener in listeners:
                listeners.remove(listener)

        return unsubscribe

    def _mark_fields(
        self, device_id: str, paths: set[str], hub_time: datetime | None, *,
        observed_at: float | None = None, sent: MessageTime | None = None,
    ) -> None:
        if not paths:
            return
        marks = self._field_marks.setdefault(device_id, {})
        observed_at = monotonic() if observed_at is None else observed_at
        sent_on, hub_time, clock = sent or (None, hub_time, self._hub_clock.changes)
        mark = FieldMark(observed_at, hub_time, clock, hub_time is not None, sent_on)
        for path in paths:
            if path in marks and not mark.dated:
                marks[path] = marks[path]._replace(at=observed_at, dated=False)
            else:
                marks[path] = mark

    def _drop_superseded_lock_fields(
        self, device: Device, incoming: dict[str, Any], read_started: float, *, record: bool = False
    ) -> dict[str, Any]:
        """Keep LockV2 fields that changed after an HTTP read was sent.

        Each of lock, door, loraInfo and every setting is checked on its own, so a read
        that predates a lock-only event still applies its door reading.
        """
        if device.device_type != LOCK_V2_DEVICE_TYPE:
            return incoming
        marks = self._field_marks.get(device.device_id, {})
        paths = _lock_field_paths(incoming)
        stale = {
            path
            for path in paths
            if path in marks and marks[path].at > read_started
        }
        if stale:
            _LOGGER.debug(
                "Keeping newer %s for %s over an older read", sorted(stale), device.name
            )
        if record:
            self._mark_fields(device.device_id, paths - stale, None, observed_at=read_started)
        return _keep_current_fields(
            incoming, self._states.get(device.device_id, {}), stale
        )

    def _report_clock(self, device_id: str, reported_at: datetime) -> int:
        """Return the hub clock (``HubClock.changes``) that a reply's report time is from.

        The hub repeats its last report until the device sends a new one. However
        often its clock is set meanwhile, that report's time stays from the first.
        That is known once MQTT has brought the report too. Until then, it is the
        clock at the time it is first seen here, except that a time which that has yet
        to reach is from before it was set back.
        """
        seen = self._report_clocks.get(device_id)
        clock = self._hub_clock.clock_of(device_id, reported_at, SAME_REPORT)
        if clock is None and seen is not None and seen[0] == reported_at:
            return seen[1]
        if clock is None:
            clock = self._hub_clock.changes
            latest = self._hub_clock.latest_time_at(monotonic())
            if latest is not None and reported_at > latest:
                clock -= 1
        self._report_clocks[device_id] = (reported_at, clock)
        return clock

    def _newer_reported_fields(
        self, ticket: _ReadTicket, incoming: dict[str, Any]
    ) -> set[FieldPath]:
        """Return the fields an MQTT update reported more recently than a reply.

        The hub can answer from the last full report it has. Its saved copy
        doesn't take in what the device sends in between: a valve confirmed a
        changed setting 2 s after its report, and getState kept returning the old
        one. Such a reply carries the report's time. An update from after that
        time is newer, however long ago the read was, and one from before it is
        older, even if it only arrives now. Both times come from the hub's clock.
        If that was set in between, an update that came after the report was first
        seen is still newer (``_report_clock``).

        The rest is about updates that arrived while the read was in flight. A
        reply and an update that both carry report times are ordered by them
        (``_is_older_report``), so such an update doesn't hold back a reply that
        got this far. Any other update that arrived after the request went out
        counts as newer, unless the reply has no report time and
        ``_outlet_read_is_later`` shows that it is the newer one. An outlet's
        answer to a command sent before the read is newer if the hub sent it
        later.
        """
        reported_at = _parse_timestamp(incoming.get("reportAt"))
        clock = (
            None if reported_at is None else self._report_clock(ticket.device_id, reported_at)
        )

        def is_newer(report: _FieldReport) -> bool:
            if reported_at is not None and clock is not None:
                if report.timed:
                    return False
                if report.clock > clock:
                    return True
                if report.hub_time is not None and report.clock == clock:
                    since = report.hub_time - reported_at
                    if abs(since) > SAME_REPORT:
                        return since > timedelta(0)
            elif _sent_later(report, ticket):
                return True
            elif report.clock == ticket.clock and self._outlet_read_is_later(ticket, report):
                return False
            return report.sequence > ticket.sequence

        reports = self._field_reports.get(ticket.device_id, {})
        return {path for path, report in reports.items() if is_newer(report)}

    def _drop_superseded_fields(
        self, device: Device, incoming: dict[str, Any], ticket: _ReadTicket
    ) -> dict[str, Any]:
        """Return the part of a reply that no newer update has replaced."""
        if device.device_type == LOCK_V2_DEVICE_TYPE:
            return self._drop_superseded_lock_fields(
                device, incoming, ticket.sent_at, record=True
            )
        newer = self._newer_reported_fields(ticket, incoming)
        if not newer:
            return incoming
        _LOGGER.debug(
            "Keeping fields of %s reported during a read: %s",
            device.name,
            sorted(".".join(path) for path in newer),
        )
        return _without_fields(incoming, self._states.get(device.device_id, {}), newer)

    def applying_device_event(self, device_id: str) -> tuple[str, dict[str, Any]] | None:
        """Return the MQTT event behind the state update now being published.

        None means the update came from a poll or a command readback, which
        don't say who operated the device.
        """
        return self._applying_events.get(device_id)

    def _dispatch_device_event(
        self, device: Device, event_name: str, event_data: dict[str, Any]
    ) -> None:
        """Hand a raw MQTT event to the entities that subscribed to its device."""
        for listener in list(self._device_event_listeners.get(device.device_id, ())):
            try:
                listener(event_name, event_data)
            except Exception:
                _LOGGER.exception("Device event listener failed for %s", device.name)

    def _create_background_task(
        self,
        coro: Coroutine[Any, Any, Any],
        name: str,
    ) -> asyncio.Task[None] | Any:
        """Create a background task without blocking HA startup."""
        if hasattr(self.hass, "async_create_background_task"):
            return self.hass.async_create_background_task(coro, name)
        return self.hass.async_create_task(coro)

    async def _async_setup(self) -> None:
        """Set up the coordinator: fetch devices and connect MQTT."""
        await self._async_load_contact_state()
        devices = await self._client.get_devices()
        self._devices = {d.device_id: self._keep_known_model(d) for d in devices}
        now = dt_util.utcnow()
        self._tracking_started = dict.fromkeys(self._devices, now)
        self._prune_contact_state(set(self._devices))
        self._remove_stale_registry_devices(set(self._devices))

        self._on_mqtt_disconnect()

        if self._discovery_task is None:
            self._discovery_task = self._create_background_task(
                self._async_device_discovery_loop(),
                "yolocal_device_discovery",
            )
        if self._state_refresh_task is None:
            self._state_refresh_task = self._create_background_task(
                self._async_state_refresh_loop(),
                "yolocal_state_refresh",
            )

    async def _fetch_all_states(self) -> None:
        """Fetch current state for all devices via HTTP API."""
        self._states = await self._async_update_data()

    async def _async_update_data(self) -> dict[str, dict[str, Any]]:
        """Refresh device state from the hub and merge it into the cache.

        Cached reads (the hub answers sensors from its report cache) run
        concurrently and are applied before this returns. Live reads, which the
        hub answers over the radio one query at a time, run in a background lane
        that applies and announces each result as it arrives. A refresh never
        waits for that lane: offline deadlines are checked first, and the next
        refresh's cached reads run on time even while the lane is still busy.
        Each read takes its ticket here, when it is queued.
        """
        self._enforce_live_read_deadlines()
        cached_reads: list[tuple[Device, _ReadTicket]] = []
        live_reads: list[tuple[Device, _ReadTicket]] = []
        for device_id, device in self._devices.items():
            if device.device_type not in LIVE_READ_OFFLINE_GRACE:
                cached_reads.append((device, self._queue_read(device_id)))
            elif not self._poll_backed_off(device_id):
                live_reads.append((device, self._queue_read(device_id)))
        if live_reads and not self._live_lane_running():
            self._live_lane = self._create_background_task(
                self._async_run_live_reads(live_reads), "yolocal_live_reads"
            )

        results = await asyncio.gather(
            *(
                self._async_refresh_device_state(device, ticket)
                for device, ticket in cached_reads
            )
        )
        for result in results:
            self._apply_poll_result(result)
        return self._states.copy()

    def _live_lane_running(self) -> bool:
        """Return True while live reads from an earlier refresh are still running."""
        lane = self._live_lane
        return lane is not None and not lane.done()

    async def _async_run_live_reads(
        self, reads: list[tuple[Device, _ReadTicket]]
    ) -> None:
        """Read live-read devices one at a time, applying and announcing each result."""
        try:
            for device, ticket in reads:
                if not self._ticket_is_current(ticket) or self._poll_backed_off(
                    ticket.device_id
                ):
                    continue
                try:
                    result = await self._async_refresh_device_state(device, ticket)
                    if self._apply_poll_result(result):
                        self.async_set_updated_data(self._states.copy())
                except Exception:
                    # One device's fault must not skip the rest of the pass.
                    _LOGGER.warning(
                        "Failed to refresh YoLink live-read device %s",
                        device.name,
                        exc_info=True,
                    )
        finally:
            self._live_lane = None

    async def _async_stop_live_lane(self) -> None:
        """Cancel the live lane and wait until it has stopped."""
        lane = self._live_lane
        self._live_lane = None
        if lane is None:
            return
        lane.cancel()
        if isinstance(lane, asyncio.Future):
            # wait() neither raises the lane's CancelledError nor swallows a
            # cancellation of the caller.
            await asyncio.wait([lane])

    def _queue_read(self, device_id: str) -> _ReadTicket:
        """Take the ticket for a read of a device that is being queued now."""
        return _ReadTicket(device_id, self._device_generations.get(device_id, 0))

    def _ticket_is_current(self, ticket: _ReadTicket) -> bool:
        """Return whether a read may still be sent, or its reply applied, at all."""
        return self._device_is_current(ticket.device_id, ticket.generation)

    def _device_is_current(self, device_id: str, generation: int) -> bool:
        """Return whether a device is still the one a read or command was for.

        False once it left the hub, came back (a new generation), or YoLink is
        stopping; nothing is then sent to it or applied for it.
        """
        return (
            not self._shutdown
            and device_id in self._devices
            and self._device_generations.get(device_id, 0) == generation
        )

    def _check_device_is_current(
        self, device: Device, generation: int, before: str
    ) -> None:
        """Raise _CommandDroppedError, saying ``before`` what, if a device is gone."""
        if self._shutdown:
            raise _CommandDroppedError(f"YoLink was stopped before {before}")
        if not self._device_is_current(device.device_id, generation):
            raise _CommandDroppedError(f"{device.name} was removed before {before}")

    def _reply_is_superseded(
        self, ticket: _ReadTicket, incoming_state: dict[str, Any]
    ) -> bool:
        """Return whether newer updates leave nothing of a reply to apply.

        The reply to a read sent later supersedes the whole reply, unless both
        carry report times (``_is_older_report`` orders those). A reply that was
        applied late but answers an earlier read does not. MQTT updates that
        arrived while the reply was in flight take only the fields they
        reported (``_drop_superseded_fields``), so they supersede the reply only
        when they reported all of it. A LockV2 reply is ordered by its own field
        marks instead (``_drop_superseded_lock_fields``).
        """
        device_id = ticket.device_id
        device = self._devices.get(device_id)
        if device is not None and device.device_type == LOCK_V2_DEVICE_TYPE:
            return False
        timed = _parse_timestamp(incoming_state.get("reportAt")) is not None
        applied = self._applied_untimed_reads if timed else self._applied_reads
        if applied.get(device_id, 0) > ticket.sequence:
            return True
        fields = _reported_fields(incoming_state)
        return bool(fields) and fields <= self._newer_reported_fields(ticket, incoming_state)

    def _apply_poll_result(self, result: _PollResult) -> bool:
        """Merge one poll result into the cache; return whether the state changed.

        A result read under a stale ticket changes nothing: not the state, the
        backoff, nor the offline grace. A reply that can't be applied is logged
        and skipped, so it never stops the other devices of a refresh, the live
        lane or a discovery pass.
        """
        try:
            return self._apply_poll_result_unguarded(result)
        except Exception:
            _LOGGER.warning(
                "Failed to apply getState for %s", result.ticket.device_id, exc_info=True
            )
            return False

    def _apply_poll_result_unguarded(self, result: _PollResult) -> bool:
        ticket = result.ticket
        device_id = ticket.device_id
        if result.status == "stale" or not self._ticket_is_current(ticket):
            _LOGGER.debug(
                "Discarding getState for %s: it was removed, added again, "
                "or YoLink is stopping",
                device_id,
            )
            return False
        current_state = self._states.get(device_id, {})
        if result.status == "busy":
            self._note_poll_failure(device_id)
            _LOGGER.debug("Hub busy for %s (getState 020104); backing off", device_id)
            return False
        if result.status == "unreachable":
            self._note_poll_failure(device_id)
            if self._shown_since(device_id, True, ticket.first_sequence):
                _LOGGER.debug(
                    "Keeping %s online after getState 000201: it was reached since",
                    device_id,
                )
                return False
            if self._live_read_grace(device_id) is not None:
                self._live_reads_failing.add(device_id)
            if not self._poll_failure_marks_offline(device_id, current_state):
                last_contact = self._offline_deadline_base(device_id, current_state)
                _LOGGER.debug(
                    "Keeping %s online after getState 000201; last contact or read %s",
                    device_id,
                    last_contact.isoformat() if last_contact else "<missing>",
                )
                return False
            self._note_availability(device_id, False, ticket.first_sequence)
            refreshed = self._mark_unreachable(device_id, current_state)
            if refreshed is current_state:
                return False
            self._store_state(device_id, refreshed)
            if _went_offline(current_state, refreshed):
                self._log_device_unavailable(device_id, "getState", "000201", current_state)
            return True
        incoming_state = result.state
        if result.status != "ok" or incoming_state is None:
            return False
        if not result.authoritative and self._live_read_grace(device_id) is not None:
            # An empty reply says nothing about a live-read device; applying the
            # injected online flag would revive it without evidence.
            _LOGGER.debug("Ignoring empty getState for %s", device_id)
            return False
        if self._is_older_report(current_state, incoming_state):
            # Keep the stale-response policy, but record any rejected
            # offline flag because these clocks can have different origins.
            _LOGGER.debug(
                "Ignoring stale getState for %s (reported %s, have %s)",
                device_id,
                _diagnostic_timestamp(incoming_state.get("lastReportedAt")),
                _diagnostic_timestamp(current_state.get("lastReportedAt")),
            )
            if incoming_state.get("online") is False and current_state.get("online", True):
                self._log_ignored_offline_snapshot(device_id, current_state, incoming_state)
            return False
        observed = incoming_state
        if state_has_battery(observed):
            # Battery support comes from the whole reply, even if a newer update
            # already reported the level.
            self._remember_battery_capability(device_id, "getState", observed)
        if self._reply_is_superseded(ticket, incoming_state):
            _LOGGER.debug(
                "Discarding getState for %s: newer updates replaced all of it",
                device_id,
            )
            self._note_command_evidence(device_id, observed, read=ticket)
            return False
        device = self._devices[device_id]
        lock_v2 = device.device_type == LOCK_V2_DEVICE_TYPE
        incoming_state = self._drop_superseded_fields(device, incoming_state, ticket)
        if (
            not state_has_battery(observed)
            and result.authoritative
            and (not lock_v2 or self._lock_http_is_contact(observed))
        ):
            self._forget_battery_capability(device_id, "getState", incoming_state)
        merged = self._merge_state_payload(
            self._with_stored_th_measurements(device_id, current_state),
            incoming_state,
        )
        self._record_th_measurements(device_id, merged)
        self._note_answered_read(device_id, incoming_state)
        refreshed = self._apply_http_liveness(
            device_id, observed, current_state, merged, ticket
        )
        self._store_state(device_id, refreshed)
        self._note_reported(device_id, incoming_state, read=ticket)
        self._note_command_evidence(device_id, observed, read=ticket)
        if (
            incoming_state.get("online") is False
            and current_state.get("online", True)
            and refreshed.get("online", True)
        ):
            self._log_ignored_offline_snapshot(device_id, current_state, incoming_state)
        if _went_offline(current_state, refreshed):
            self._log_device_unavailable(
                device_id,
                "getState",
                "success",
                current_state,
                incoming_state,
            )
        return True

    def _store_state(self, device_id: str, state: dict[str, Any]) -> None:
        """Store a device state."""
        self._states[device_id] = state

    def _note_reported(
        self,
        device_id: str,
        payload: dict[str, Any],
        *,
        read: _ReadTicket | None = None,
        sent: MessageTime | None = None,
        brought: Iterable[FieldPath] = (),
        sequence: int | None = None,
        answer: bool = False,
    ) -> None:
        """Record the device payload behind the state that was just stored.

        Every path that applies a device's reported state (MQTT reports,
        polls, discovery and command reads) calls this right after storing it.
        An MQTT update, which the hub ``sent`` then, marks the fields it ``brought``
        (see ``_drop_overtaken_fields``) as newer than any reply still in flight, and
        the device as online unless it says otherwise. A read reply (``read``) is
        recorded by its read's send order instead, since it supersedes only
        replies to reads sent before it. An outlet's ``answer`` to a command counts
        like an MQTT update. Its HTTP copy keeps its place in the send order
        (``sequence``).
        The coordinator's own changes (an offline mark, a placeholder) are never
        recorded, and MQTT getState echoes never get here (see
        ``_on_device_event``).
        """
        reported_at = _parse_timestamp(payload.get("reportAt"))
        timed = reported_at is not None
        if read is not None:
            if reported_at is not None:
                read.timed, read.hub_time = True, reported_at
                read.clock = self._report_clock(device_id, reported_at)
            for applied in (
                (self._applied_reads,)
                if timed
                else (self._applied_reads, self._applied_untimed_reads)
            ):
                applied[device_id] = max(applied.get(device_id, 0), read.sequence)
            self._field_reads.setdefault(device_id, {}).update(
                dict.fromkeys(_reported_fields(payload), read)
            )
            return
        sent_on, hub_time, clock = sent or (None, None, self._hub_clock.changes)
        if sequence is None:
            sequence = next(self._send_order)
        else:
            sent_on = None  # It didn't come over MQTT (see _sent_before).
        report = _FieldReport(sequence, timed, hub_time, clock, sent_on, answer)
        self._field_reports.setdefault(device_id, {}).update(
            dict.fromkeys(brought, report)
        )
        self._note_availability(device_id, payload.get("online") is not False, sequence)
        for evidence in self._command_evidence.get(device_id, ()) if answer else ():
            if evidence.alone and self._state_matches_command(payload, evidence.params):
                evidence.shown = True

    def _note_command_evidence(
        self,
        device_id: str,
        payload: dict[str, Any],
        *,
        read: _ReadTicket | None = None,
        sent: MessageTime | None = None,
        answer: bool = False,
    ) -> None:
        """Give an update that was just applied to the commands waiting for evidence.

        Callers pass each device update once the cache has taken it in: the
        reply to a read (``read``), or an MQTT report other than a getState echo,
        which the hub ``sent`` then. It confirms a command only if

        - it is from after the command's latest setState attempt. A read must
          have been sent after it. Values that carry a time (their report's, or
          else the MQTT packet's) must also be from after it on the hub's clock:
          a report made earlier can arrive, or be what the hub answers with,
          later (see ``HubClock.shows_since``). A report that can be from before
          that clock was last set doesn't count.
        - it shows the command's values, and the cache does too. The cache keeps
          the newer value of every field, by the rules of the device type, so a
          reply that a newer update contradicts confirms nothing.

        Once confirmed, a command stays confirmed, unless it turns out that the
        hub's clock was set (``_is_confirmed``). If a later report shows other
        values, the device changed after carrying it out, and sending the command
        again would undo that change.

        MQTT reports from after the attempt also show whether the device carried
        the command out (``_CommandEvidence.carried_out``); ``answer`` marks the
        device's answer to a setState.
        """
        reported_at = _parse_timestamp(payload.get("reportAt")) or (sent and sent.at)
        if reported_at is not None:
            clock = sent.sent_on if sent else self._report_clock(device_id, reported_at)
            if clock != self._hub_clock.changes:
                return
        current = self._states.get(device_id, {})
        for evidence in self._command_evidence.get(device_id, ()):
            if evidence.after is None or (
                read is not None and read.sequence <= evidence.after
            ):
                continue
            if reported_at is not None and not self._hub_clock.shows_since(
                reported_at, evidence.sent_at
            ):
                continue
            if read is None and self._reports_command_fields(payload, evidence.params):
                shown = self._state_matches_command(payload, evidence.params)
                evidence.carried_out = shown and (
                    evidence.carried_out
                    or (
                        not evidence.contested
                        and (evidence.differed or (answer and evidence.alone))
                    )
                )
                evidence.differed = evidence.differed or not shown
            if self._state_matches_command(
                payload, evidence.params
            ) and self._state_matches_command(current, evidence.params):
                if reported_at is None:
                    evidence.confirmed, evidence.compared_on = True, None
                elif not self._is_confirmed(evidence):
                    evidence.confirmed = True
                    evidence.compared_on = self._hub_clock.changes

    def _is_confirmed(self, evidence: _CommandEvidence) -> bool:
        """Return whether a command is confirmed by what is known now.

        A reply can show, after a dated report confirmed a command, that the
        hub's clock was set. The report may then be from before the command.
        """
        return evidence.confirmed and evidence.compared_on in (
            None,
            self._hub_clock.changes,
        )

    async def _async_read_state(
        self,
        device: Device,
        ticket: _ReadTicket,
        attempts: int = 3,
    ) -> dict[str, Any] | None:
        """Send getState under a ticket; live reads take the shared lock first.

        Every live read (polling, discovery and command follow-ups) goes through
        the same lock, because the hub answers those queries one at a time. The
        ticket is checked when the read's turn comes, so a read queued for a
        device that has since left or come back is never sent. It is stamped as
        each request goes out.

        Raises _StaleReadError when the read was dropped instead of sent.
        """
        send = partial(
            self._async_get_state_with_retry, device, attempts=attempts, ticket=ticket
        )
        if device.device_type not in LIVE_READ_OFFLINE_GRACE:
            return await send()
        async with self._live_read_lock:
            return await send()

    def _check_ticket(self, ticket: _ReadTicket) -> None:
        """Raise _StaleReadError if a read must not be sent any more.

        Its device left or came back, YoLink is stopping, or a new command
        replaced the read.
        """
        if ticket.dropped or not self._ticket_is_current(ticket):
            raise _StaleReadError(ticket.device_id)

    def _stamp_ticket(self, ticket: _ReadTicket) -> None:
        """Record that a request for a ticket's read goes out now, if it still may.

        Called only for that (``notify_requests``): a request can wait for a token
        and a connection first, and what arrives in that time is older.
        """
        self._check_ticket(ticket)
        ticket.sent_at = monotonic()
        ticket.hub_time, ticket.clock = None, self._hub_clock.changes
        ticket.sequence = next(self._send_order)
        ticket.first_sequence = ticket.first_sequence or ticket.sequence

    async def _async_refresh_device_state(
        self,
        device: Device,
        ticket: _ReadTicket,
        attempts: int = 3,
    ) -> _PollResult:
        """Fetch one device state and return it as a ticketed poll result.

        ``authoritative`` reports whether the hub returned any contents at all.
        It is checked on the raw payload because normalization can add
        ``online``.
        """
        device_id = device.device_id

        def result(
            state: dict[str, Any] | None, status: str, authoritative: bool = False
        ) -> _PollResult:
            return _PollResult(ticket, state, status, authoritative)

        try:
            state = await self._async_read_state(device, ticket, attempts)
            if state is None:
                return result(None, "unreachable")
            # Normalized here, so a malformed reply fails this device's read
            # only, never the refresh or discovery pass it belongs to.
            normalized = self._normalize_http_state(state, device)
        except _StaleReadError:
            return result(None, "stale")
        except ApiError as err:
            if err.code == DEVICE_BUSY and device.device_type in LIVE_READ_OFFLINE_GRACE:
                return result(None, "busy")
            self._log_get_state_failure(device_id, device, err)
            return result(None, "error")
        except Exception as err:
            self._log_get_state_failure(device_id, device, err)
            return result(None, "error")

        return result(normalized, "ok", bool(state))

    def _log_get_state_failure(self, device_id: str, device: Device, err: Exception) -> None:
        """Log a failed getState with the cached state that it leaves in place."""
        cached = self._states.get(device_id, {})
        error_code = (
            err.code
            if isinstance(err, ApiError)
            and isinstance(err.code, str)
            and len(err.code) == 6
            and err.code.isascii()
            and err.code.isdigit()
            else "<none>"
        )
        errno = getattr(err, "errno", None)
        if not isinstance(errno, int):
            errno = getattr(getattr(err, "os_error", None), "errno", None)
        if not isinstance(errno, int):
            errno = None
        _LOGGER.warning(
            "YoLink getState request failed for %s (%s): "
            "error_type=%s error_code=%s errno=%s "
            "cached_online=%s cached_reportAt=%s "
            "cached_lastReportedAt=%s lastSeenAt=%s",
            device.name,
            device.model,
            type(err).__name__,
            error_code,
            errno,
            _diagnostic_online(cached.get("online")),
            _diagnostic_timestamp(cached.get("reportAt")),
            _diagnostic_timestamp(cached.get("lastReportedAt")),
            _diagnostic_timestamp(cached.get("lastSeenAt")),
        )

    def _is_older_report(
        self,
        current_state: dict[str, Any],
        incoming_state: dict[str, Any],
    ) -> bool:
        """Compare device report times, falling back when one is unavailable."""
        current_report = _parse_timestamp(current_state.get("reportAt"))
        incoming_report = _parse_timestamp(incoming_state.get("reportAt"))
        if current_report is not None and incoming_report is not None:
            if incoming_report != current_report:
                return incoming_report < current_report
            # Equal reports cannot replace a later MQTT-delivered state.
            current_envelope = _parse_timestamp(current_state.get("lastReportedAt"))
            return current_envelope is not None and current_envelope > current_report

        current = _parse_timestamp(current_state.get("lastReportedAt"))
        incoming = _parse_timestamp(incoming_state.get("lastReportedAt"))
        return current is not None and incoming is not None and incoming < current

    async def _async_get_state_with_retry(
        self,
        device: Device,
        attempts: int = 3,
        *,
        ticket: _ReadTicket | None = None,
    ) -> dict[str, Any] | None:
        """Fetch device state, tolerating transient hub-to-device failures.

        With a ticket, each request is sent only while the ticket is current, so
        a device that left or came back stops using the shared live-read lock.
        The ticket is stamped for every request, including the client's own
        transport retries: an update that arrived before the request that was
        answered is older than the reply.
        """

        def replied(hub_time: datetime | None) -> None:
            if hub_time is not None:
                ticket.hub_time, ticket.clock = hub_time, self._hub_clock.changes

        for attempt in range(1, attempts + 1):
            try:
                if ticket is None:
                    return await self._client.get_state(device)
                self._check_ticket(ticket)
                with notify_requests(lambda: self._stamp_ticket(ticket), replied):
                    return await self._client.get_state(device)
            except ApiError as err:
                if err.code != TRANSIENT_DEVICE_UNREACHABLE:
                    raise
                if attempt < attempts:
                    await asyncio.sleep(1)
                    continue
                _LOGGER.debug(
                    "Device state temporarily unavailable for %s: code=000201",
                    device.name,
                )
                return None
        return None

    async def _async_set_state_with_retry(
        self,
        device: Device,
        params: dict[str, Any],
        attempts: int = 3,
        *,
        generation: int,
        evidence: _CommandEvidence,
        resend: bool = False,
    ) -> dict[str, Any]:
        """Set device state, retrying transient hub-to-device failures.

        ``generation`` is the device generation the command was issued for. An
        attempt is sent, and a final failure marks the device offline, only
        while the device is still that one, and while no newer command for the
        same fields (``evidence.superseded``) has started. A ``resend`` is also
        dropped if the attempt before it has been confirmed. That is checked as
        each request goes out, since the client can take a while to get a token
        and a connection first. An attempt that is dropped raises the last error, or
        _CommandDroppedError if there was none.

        Each attempt starts ``evidence`` afresh as it goes out: what was seen
        before that says nothing about whether it reached the device. One that
        never goes out, for want of a connection, leaves it to the attempt before.

        An outlet that is still busy with its previous exchange gets a command
        late: the hub gives up with 000201 after 4 s, and the outlet carries the
        command out and reports it half a second later (captured in
        ``Outlet-1/http_set_state_busy.json``). So an outlet's 000201 is judged
        after the pause. If the outlet's reports show by then that it carried the
        command out, that is a success, and sending the command again would only
        keep the outlet busy.
        """
        device_id = device.device_id
        outlet = device.device_type == "Outlet"
        first_sent = 0
        last_error: ApiError | None = None

        def about_to_send() -> None:
            nonlocal first_sent
            self._check_device_is_current(device, generation, "the command was sent")
            if evidence.superseded:
                raise _CommandDroppedError(
                    f"The command to {device.name} was not sent: a newer one replaced it"
                )
            if resend and self._is_confirmed(evidence):
                raise _CommandDroppedError(f"{device.name} already shows the change")
            evidence.after = next(self._send_order)
            evidence.sent_at = monotonic()
            evidence.confirmed = evidence.carried_out = evidence.shown = False
            evidence.sent_on = evidence.clock = self._hub_clock.changes
            evidence.hub_time = None
            others = [
                other
                for other in self._command_evidence.get(device_id, ())
                if other is not evidence and other.params.keys() & params.keys()
            ]
            evidence.alone = not others
            for other in others:
                if other.params == params:  # From now on, it shows what this one does.
                    other.contested = True
            # Another command's report may be missing from the cache yet.
            cached = self._states.get(device_id, {})
            evidence.differed = (
                evidence.alone
                and self._reports_command_fields(cached, params)
                and not self._state_matches_command(cached, params)
            )
            first_sent = first_sent or evidence.after
            evidence.unanswered += 1

        def replied(hub_time: datetime | None) -> None:
            if hub_time is not None:
                evidence.hub_time, evidence.clock = hub_time, self._hub_clock.changes
            evidence.unanswered -= 1

        for attempt in range(1, attempts + 1):
            try:
                with notify_requests(about_to_send, replied):
                    result = await self._client.set_state(device, params)
            except _CommandDroppedError as err:
                raise last_error or err from None
            except ApiError as err:
                if err.code != TRANSIENT_DEVICE_UNREACHABLE:
                    raise
                last_error = err
                if attempt < attempts or outlet:
                    await asyncio.sleep(1)
                if (
                    outlet
                    and evidence.carried_out
                    and evidence.sent_on == self._hub_clock.changes
                ):
                    self._note_write_succeeded(device_id, generation, evidence.after)
                    return {}
                if evidence.superseded or not self._device_is_current(
                    device_id, generation
                ):
                    raise
                if attempt < attempts:
                    continue
                if self._note_availability(device_id, False, first_sent):
                    self._update_device_state(
                        device_id,
                        {**self._states.get(device_id, {}), "online": False},
                    )
                raise
            if outlet and self._device_is_current(device_id, generation):
                self._apply_outlet_answer(device, evidence, result or {})
            self._note_write_succeeded(device_id, generation, evidence.after)
            return result
        raise RuntimeError("Failed to set device state")

    def _apply_outlet_answer(
        self, device: Device, evidence: _CommandEvidence, reply: dict[str, Any]
    ) -> None:
        """Show the state an outlet answered a command with.

        The hub passes the outlet's answer on twice, a few milliseconds apart: as
        an MQTT event and as the reply to setState. Taking it from the reply too
        means that the new state is there when the action returns. It is recorded
        with the hub's time, so an MQTT report from before it changes nothing.
        """
        device_id = device.device_id
        evidence.answered = self._reports_command_fields(reply, evidence.params)
        if not evidence.answered or self._answer_is_outdated(device_id, evidence):
            return
        answer = {
            "state": {
                key: self._state_command_value(reply, key) for key in evidence.params
            }
        }
        hub_time = evidence.hub_time or self._earliest_answer(evidence)
        sent = hub_time and MessageTime(evidence.clock, hub_time, evidence.clock)
        sequence = evidence.after
        report = self._field_reports.get(device_id, {}).get(("state",))
        if report is not None and report.sequence > sequence:
            # Most often the MQTT event of this answer, which was contact already.
            sequence = report.sequence
        else:
            self._record_contact(device_id, dt_util.utcnow(), "setState")
        current = self._states.get(device_id, {})
        merged = self._apply_contact_record(
            device_id, self._merge_state_payload(current, answer)
        )
        if merged != current:
            self._update_device_state(device_id, merged)
        self._note_reported(
            device_id,
            answer,
            sent=sent,
            brought=_reported_fields(answer),
            sequence=sequence,
            answer=True,
        )
        # The MQTT event says the same to the other commands in progress, but may
        # arrive after this and then no longer count.
        self._note_command_evidence(device_id, answer, sent=sent, answer=True)

    def _earliest_answer(self, request: _ReadTicket | _CommandEvidence) -> datetime | None:
        """Return the earliest time the hub can have answered a request, on its ``clock``."""
        return self._hub_clock.earliest_time_at(
            request.sent_at, before=request.clock < self._hub_clock.changes
        )

    def _answer_is_outdated(self, device_id: str, evidence: _CommandEvidence) -> bool:
        """Return whether the state is newer than an outlet's answer already.

        So it is if the answer's MQTT event came first: what has changed the state
        since then was newer than that. Otherwise it is if the hub sent the reply to
        a read, an MQTT report or the answer to another command later. Once a newer
        command has started, any report since this one was sent counts, because it
        can be that command's. If the times can't be compared, a read sent after the
        command counts as newer, and so does a report that is sure to be from after
        it, unless it can be an earlier command's.
        """
        if evidence.shown:
            return True
        read = self._field_reads.get(device_id, {}).get(("state",))
        if read is not None:
            later = _sent_later(read, evidence)
            if later or (later is None and read.sequence > evidence.after):
                return True
        report = self._field_reports.get(device_id, {}).get(("state",))
        if report is None:
            return False
        if report.sequence <= evidence.after:
            # The answer to an earlier command, which the hub may have sent later.
            return bool(_sent_later(report, evidence))
        if evidence.superseded:
            return True
        if (later := _sent_later(report, evidence)) is not None:
            return later
        return (
            evidence.alone
            and report.hub_time is not None
            and self._hub_clock.shows_since(report.hub_time, evidence.sent_at)
        )

    def _note_write_succeeded(
        self, device_id: str, generation: int, sequence: int
    ) -> None:
        """Record that a device answered a write sent at a place in the send order.

        The hub reports 000201 when it can't reach the device, so a success
        shows that it is online.
        """
        if not self._device_is_current(
            device_id, generation
        ) or not self._note_availability(device_id, True, sequence):
            return
        # Any device that answers a write would have answered a read.
        self._note_answered_read(device_id, {"online": True})
        state = self._states.get(device_id, {})
        if state.get("online") is False:
            self._update_device_state(device_id, {**state, "online": True})

    async def _async_call_method(
        self,
        device: Device,
        generation: int,
        method: str,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Call a device method once, only if the device is still that one by then."""
        sequence = 0

        def about_to_send() -> None:
            nonlocal sequence
            self._check_device_is_current(device, generation, "the command was sent")
            sequence = next(self._send_order)

        with notify_requests(about_to_send):
            result = await self._client.call_method(device, method, params)
        self._note_write_succeeded(device.device_id, generation, sequence)
        return result

    async def _async_send_command_with_transport_recovery(
        self,
        device: Device,
        params: dict[str, Any],
        evidence: _CommandEvidence | None = None,
    ) -> dict[str, Any]:
        """Send a command, recovering one ambiguous transport failure.

        After a timeout the command may or may not have reached the device. It
        is confirmed only by fresh evidence that reports the command's own fields
        with the requested values: a read sent after it (the check read, say) or
        an MQTT report other than a getState echo (see ``_note_command_evidence``).
        Otherwise it is sent once more, unless a newer command for the same
        fields has started, and only to the device it was issued for: the
        generation is taken before the first setState, so a device that left or
        came back is never written again.
        """
        device_id = device.device_id
        generation = self._device_generations.get(device_id, 0)
        evidence = evidence or _CommandEvidence(params)
        pending = self._command_evidence.setdefault(device_id, [])
        for older in pending:
            if older.params.keys() & params.keys():
                older.superseded = True
        pending.append(evidence)
        try:
            try:
                return await self._async_set_state_with_retry(
                    device, params, generation=generation, evidence=evidence
                )
            except (TimeoutError, aiohttp.ClientConnectionError) as err:
                if hasattr(self._client, "switch_host"):
                    self._client.switch_host()
                await asyncio.sleep(SET_STATE_TRANSPORT_RETRY_DELAY)
                ticket = _ReadTicket(device_id, generation)
                try:
                    state = await self._async_read_state(device, ticket, attempts=1)
                    if state is not None:
                        self._apply_command_readback(device, ticket, state)
                except _StaleReadError:
                    # The device left the hub or YoLink is stopping: do not resend.
                    raise err from None
                except Exception:
                    _LOGGER.debug(
                        "Failed to verify state after transport error for %s",
                        device.name,
                        exc_info=True,
                    )
                if not self._device_is_current(device_id, generation):
                    raise err from None
                if self._is_confirmed(evidence):
                    return {}
                if evidence.superseded:
                    # Sending it again could undo the newer command.
                    _LOGGER.debug(
                        "Not resending a command to %s: a newer one for it was sent",
                        device.name,
                    )
                    raise err from None

                try:
                    return await self._async_set_state_with_retry(
                        device,
                        params,
                        attempts=1,
                        generation=generation,
                        evidence=evidence,
                        resend=True,
                    )
                except (
                    _CommandDroppedError,
                    TimeoutError,
                    aiohttp.ClientConnectionError,
                ):
                    if self._is_confirmed(evidence):
                        return {}
                    raise err from None
        finally:
            if (pending := self._command_evidence.get(device_id)) is not None:
                # By identity: another command's tracker may hold the same fields.
                pending[:] = [other for other in pending if other is not evidence]
                if not pending:
                    del self._command_evidence[device_id]

    def _reports_command_fields(
        self, state: dict[str, Any], params: dict[str, Any]
    ) -> bool:
        """Return True when a state says what each field of a command is now.

        An outlet's power report has a ``state`` block but no switch position.
        """
        nested = state.get("state")
        fields = nested if isinstance(nested, dict) else state
        return all(fields.get(key) is not None for key in params)

    def _state_matches_command(
        self,
        state: dict[str, Any],
        params: dict[str, Any],
    ) -> bool:
        """Return True when current state already reflects the command params."""
        for key, expected_value in params.items():
            if not self._value_matches_command(
                self._state_command_value(state, key),
                expected_value,
            ):
                return False
        return True

    def _state_command_value(self, state: dict[str, Any], key: str) -> Any:
        """Return a comparable state value for a command key."""
        nested_state = state.get("state")
        if isinstance(nested_state, dict) and key in nested_state:
            return nested_state.get(key)
        return state.get(key)

    def _value_matches_command(self, current_value: Any, expected_value: Any) -> bool:
        """Compare a current state value with a requested command value."""
        if isinstance(expected_value, dict):
            if not isinstance(current_value, dict):
                return False
            return all(
                self._value_matches_command(current_value.get(key), value)
                for key, value in expected_value.items()
            )
        if expected_value == "close":
            return current_value == "close" or current_value == "closed"
        return current_value == expected_value

    async def async_shutdown(self) -> None:
        """Shut down the coordinator."""
        self._shutdown = True
        # Stop polling before the final save. The live lane is awaited, not just
        # cancelled, so it cannot apply or announce a result during the save.
        if self._discovery_task:
            self._discovery_task.cancel()
            self._discovery_task = None
        if self._state_refresh_task:
            self._state_refresh_task.cancel()
            self._state_refresh_task = None
        await self._async_stop_live_lane()
        for device_id in list(self._delayed_reads):
            self._cancel_delayed_read(device_id)
        if self._contact_store_enabled:
            await self._contact_store.async_save(self._contact_store_data())
        if self._reconnect_task:
            self._reconnect_task.cancel()
            self._reconnect_task = None
        clients = [
            *self._retired_mqtt_clients,
            *self._mqtt_clients.values(),
        ]
        results = await asyncio.gather(
            *(mqtt_client.disconnect() for mqtt_client in clients),
            return_exceptions=True,
        )
        for mqtt_client, result in zip(clients, results, strict=True):
            if isinstance(result, Exception):
                _LOGGER.warning(
                    "Error disconnecting MQTT client at %s: %s",
                    mqtt_client.host,
                    result,
                )
        self._retired_mqtt_clients.clear()
        self._mqtt_clients.clear()
        await self._session.close()

    async def _async_connect_hosts(self, hosts: list[str]) -> dict[str, Exception]:
        """Connect hosts concurrently and return failures keyed by host.

        Interfaces are attempted in parallel so a dead address cannot make a
        healthy one wait out the connect timeout before it is even tried.
        """
        if not hosts:
            return {}
        results = await asyncio.gather(
            *(self._connect_mqtt_host(host) for host in hosts),
            return_exceptions=True,
        )
        failures: dict[str, Exception] = {}
        for host, result in zip(hosts, results, strict=True):
            if isinstance(result, BaseException):
                if not isinstance(result, Exception):
                    raise result
                failures[host] = result
        return failures

    async def _async_close_retired_clients(self) -> None:
        """Close retired clients concurrently so one wedge delays no other."""
        if not self._retired_mqtt_clients:
            return
        retired = list(self._retired_mqtt_clients)
        self._retired_mqtt_clients.clear()
        results = await asyncio.gather(
            *(client.disconnect() for client in retired),
            return_exceptions=True,
        )
        for client, result in zip(retired, results, strict=True):
            if isinstance(result, BaseException):
                if not isinstance(result, Exception):
                    raise result
                _LOGGER.warning(
                    "Failed to close disconnected MQTT client at %s: %s",
                    client.host,
                    type(result).__name__,
                )

    async def _connect_mqtt(self) -> None:
        """Connect to all configured MQTT brokers."""
        hosts = list(self._mqtt_hosts)
        if not hosts:
            raise ConnectionError("No YoLink MQTT hosts configured")

        failures = await self._async_connect_hosts(hosts)
        for host, err in failures.items():
            _LOGGER.warning(
                "Failed to connect to YoLink MQTT broker at %s",
                host,
                exc_info=err,
            )
        if len(failures) == len(hosts):
            raise list(failures.values())[-1]

    @property
    def _mqtt_hosts(self) -> tuple[str, ...]:
        """Return configured MQTT hosts."""
        hosts = getattr(self._client, "hosts", None)
        if hosts:
            return tuple(hosts)
        return (self._client.host,)

    async def _connect_mqtt_host(self, host: str) -> None:
        """Connect to one MQTT broker address."""
        if host in self._mqtt_clients:
            return
        if hasattr(self._token_manager, "get_token_for_host"):
            token = await self._token_manager.get_token_for_host(host)
        else:
            token = await self._token_manager.get_token()

        mqtt_client = YoLinkMQTTClient(
            host=host,
            net_id=self._net_id,
            client_id=self._token_manager.client_id,
            access_token=token,
            port=self._mqtt_port,
        )
        mqtt_client.subscribe(
            partial(self._on_device_event, connection=self._hub_clock.new_connection())
        )
        mqtt_client.on_disconnect(
            lambda host=host, client=mqtt_client: self._on_mqtt_disconnect(host, client)
        )

        try:
            await mqtt_client.connect()
            self._mqtt_clients[host] = mqtt_client
            self._notify_hub_listeners()
            _LOGGER.info("Connected to YoLink MQTT broker at %s", host)
        except Exception as err:
            if isinstance(err, MQTTAuthError) and hasattr(
                self._token_manager, "invalidate_token"
            ):
                # The hub no longer accepts this token; fetch a new one next try.
                self._token_manager.invalidate_token(host)
            try:
                await mqtt_client.disconnect()
            except Exception:
                _LOGGER.debug(
                    "Error while cleaning up failed MQTT client",
                    exc_info=True,
                )
            raise

    @callback
    def _on_device_event(
        self, event: DeviceEvent, connection: MqttConnection | None = None
    ) -> None:
        """Handle a device event from MQTT, and from which ``connection`` it came.

        What a message follows on its connection shows whether the hub's clock was
        set back in between, so that is noted first, whatever the message says.
        """
        if self._shutdown:
            # The final save has started or finished; nothing changes after it.
            return
        sent = None
        if not self._mqtt_event_is_delayed(event):
            sent = self._hub_clock.note_message(
                event.device_id,
                self._mqtt_event_timestamp(event),
                connection,
                copy=self._mqtt_contact_identity(event) in self._contact_events,
            )
        self._last_mqtt_message = dt_util.utcnow()
        device_id = event.device_id
        device = self._devices.get(device_id)
        if device is None:
            if device_id in self._discovery_hinted:
                _LOGGER.debug("Ignoring event for unknown device: %s", device_id)
                return
            # The hub has started reporting a device we never learned about,
            # most often one that was just paired. One hint per device keeps a
            # report flush for a removed device from spamming the log.
            self._discovery_hinted.add(device_id)
            _LOGGER.info(
                "MQTT event from untracked device %s; refreshing the device list",
                device_id,
            )
            self._request_device_discovery()
            return
        if event.event.endswith(".getState") and device.device_type in LIVE_READ_OFFLINE_GRACE:
            # The hub's copy of its reply to a live read. The HTTP reply to one
            # of our reads carries the same state and is ordered against updates
            # that arrived while the read was in flight. The echo can't be
            # matched to the read it repeats, so applying it would bypass that
            # ordering, and a read is not radio contact (_apply_http_liveness).
            # A read by another client shows up at our next poll.
            _LOGGER.debug("Ignoring MQTT read echo for %s", device_id)
            return
        # Capability is decided only by the authoritative HTTP read. Hub-pushed
        # Outlet.Report frames carry a battery field for mains powered plugs and
        # fill it with 0xFF, occasionally with an in-range stray value, so an
        # MQTT payload can never establish that a device has a battery.
        if (
            device.device_type == "SmartRemoter"
            and event.event in SMART_REMOTER_PRESS_EVENTS
            and not self._press_delivery_ready(device, event)
        ):
            # Checked before the duplicate and replay checks so that a press
            # we cannot deliver yet is not recorded as handled. A copy arriving
            # once the buttons are listening can still fire.
            _LOGGER.debug(
                "Ignoring SmartRemoter press for %s: its buttons are not ready",
                device_id,
            )
            return
        if self._is_duplicate_mqtt_event(event):
            _LOGGER.debug(
                "Ignoring duplicate MQTT event for %s: %s",
                device_id,
                event.event,
            )
            return
        if self._mqtt_event_is_delayed(event):
            _LOGGER.debug(
                "Ignoring delayed MQTT event for %s: %s",
                device_id,
                event.event,
            )
            return
        if self._claim_contact_event(event):
            _LOGGER.debug(
                "Ignoring replayed MQTT event for %s: %s",
                device_id,
                event.event,
            )
            return

        if event.event.endswith((".userManagement", ".userManagementEvent")):
            # User/credential replies and credential progress reports carry no
            # device state (and may include credential secrets); never merge
            # them into the state cache.
            return

        if device.device_type == "THSensor" and event.event == "THSensor.DataRecord":
            self._on_thsensor_data_record(event)
            return
        event_data = event.data if isinstance(event.data, dict) else {}
        normalized_event = self._normalize_mqtt_event(device, event_data)
        if device.device_type == "THSensor":
            measured_at = (
                _parse_timestamp(normalized_event.get("reportAt"))
                or self._mqtt_event_timestamp(event)
                or dt_util.utcnow()
            )
            normalized_event = self._timestamp_thsensor_measurements(
                normalized_event, measured_at
            )
        cached_report = _parse_timestamp(self._states.get(device_id, {}).get("reportAt"))
        event_report = _parse_timestamp(normalized_event.get("reportAt"))
        if (
            cached_report is not None
            and event_report is not None
            and event_report < cached_report
        ):
            _LOGGER.debug("Ignoring older MQTT report for %s", device_id)
            return
        read_echo = event.event.endswith(".getState")
        answer = event.event.endswith(".setState")
        stale_fields: set[str] = set()
        cached_read = False
        brought: set[FieldPath] = set()
        if device.device_type == LOCK_V2_DEVICE_TYPE:
            normalized_event, stale_fields, cached_read = self._order_lock_event(
                device, event, normalized_event, sent
            )
        else:
            normalized_event, brought = self._drop_overtaken_fields(
                device, normalized_event, sent, answer=answer
            )
            if read_echo:
                # Only the values count, as for a LockV2. The read may have been
                # sent before what last showed the device online or offline, and
                # its echo can't be matched to it. What the reply says about that,
                # and when the device reported, is taken from its HTTP copy.
                normalized_event = {
                    key: value
                    for key, value in normalized_event.items()
                    if key not in ("online", "reportAt", "lastReportedAt")
                }
        merged = self._merge_state_payload(
            self._states.get(device_id, {}),
            normalized_event,
        )
        prior = self._states.get(device_id, {})
        state_only = cached_read or "lock" in stale_fields
        if state_only or read_echo:
            # Rejected operations and MQTT read echoes can contribute unaffected
            # fields, but are not fresh radio contact or proof of an operation.
            pass
        elif self._record_report_contact(device_id, normalized_event):
            merged["online"] = True
        elif "reportAt" not in normalized_event and "online" not in normalized_event:
            # The report topic is a device-event stream. For payloads without
            # reportAt, a new non-replayed event is the best available contact
            # evidence, but its local receipt time is kept distinct from a
            # device-originated report timestamp.
            if self._record_contact(device_id, dt_util.utcnow(), "mqtt_event"):
                merged["online"] = True
        merged = self._apply_contact_record(device_id, merged)
        merged = self._battery_liveness_state(device_id, merged, prior)
        if state_only and prior.get("online") is False:
            merged["online"] = False
        if _went_offline(prior, merged):
            self._log_device_unavailable(
                device_id, "mqtt", "event", prior, normalized_event
            )
        if not state_only:
            self._applying_events[device_id] = (event.event, event_data)
        try:
            self._update_device_state(device_id, merged)
        finally:
            self._applying_events.pop(device_id, None)
        if device.device_type == "SmartRemoter":
            # Fired after the state update: that marks the hub reachable again,
            # so a button entity recovers its availability before the press
            # reaches it, and HA's Event received trigger sees the press.
            self._fire_smart_remoter_events(event)
        if not state_only:
            if not read_echo:
                # A getState echo repeats the reply to a read, which may have
                # been sent before a command, and often arrives just before the
                # HTTP reply to the same read. Like a read, it supersedes no
                # reply in flight; the HTTP reply, not the echo, is what can
                # confirm a command (LockV2 echoes are state_only above).
                self._note_reported(
                    device_id, normalized_event, sent=sent, brought=brought, answer=answer
                )
                self._note_command_evidence(
                    device_id, normalized_event, sent=sent, answer=answer
                )
            self._dispatch_device_event(device, event.event, event_data)

    def _drop_overtaken_fields(
        self,
        device: Device,
        update: dict[str, Any],
        sent: MessageTime | None,
        *,
        answer: bool = False,
    ) -> tuple[dict[str, Any], set[FieldPath]]:
        """Return the part of an MQTT update to apply, and the fields it brings.

        With a connection to each of the hub's addresses, updates can arrive in
        another order than the hub ``sent`` them. A setting that an update sent later
        has reported already keeps its value (``_sent_before``). So does an outlet's
        state, which its answers to commands also report, and everything that the
        reply to a later read of an outlet showed (see ``_outlet_read_is_later``).
        Everything else always applies as it arrives, so that no doubt about the hub's
        clock can hold back a leak alert. A LockV2 has its own ordering
        (``_order_lock_event``).
        """
        fields = _reported_fields(update)
        if sent is None:
            return update, fields
        device_id = device.device_id
        arriving = _FieldReport(0, False, sent.at, sent.clock, sent.sent_on, answer)
        outlet = device.device_type == "Outlet"
        newer = {
            path
            for path, read in self._field_reads.get(device_id, {}).items()
            if self._outlet_read_is_later(read, arriving)
        } | {
            path
            for path, report in self._field_reports.get(device_id, {}).items()
            if (path[0] == "attributes" or (outlet and path == ("state",)))
            and _sent_before(sent, report)
        }
        if not newer:
            return update, fields
        _LOGGER.debug(
            "An MQTT update of %s arrived after a later one; keeping %s",
            device.name,
            sorted(".".join(path) for path in newer),
        )
        kept = _without_fields(update, self._states.get(device_id, {}), newer)
        brought = {path for path in fields if not _touches(path, newer)}
        return kept, brought & _reported_fields(kept)

    def _outlet_read_is_later(self, read: _ReadTicket, report: _FieldReport) -> bool:
        """Return whether a read's reply replaces what an outlet reported over MQTT.

        An outlet itself answers a read, so nothing it reported before the read
        went out is newer than the reply. What it reports during the read can be
        from after it answered. That is only known for its answer to a command,
        which is ordered against its answer to the read by when the hub sent them.
        For other devices, and in a reply with a report time, the hub can answer
        from an older report. Of an outlet, that time then counts. A report that is
        sure to be from before the hub's clock was set is older than a reply since.
        """
        device = self._devices.get(read.device_id)
        if device is None or device.device_type != "Outlet" or report.hub_time is None:
            return False
        answered_at = read.hub_time if report.answer or read.timed else None
        answered_at = answered_at or self._earliest_answer(read)
        return answered_at is not None and (
            (report.clock, report.hub_time) < (read.clock, answered_at)
        )

    def _order_lock_event(
        self,
        device: Device,
        event: DeviceEvent,
        normalized: dict[str, Any],
        sent: MessageTime | None,
    ) -> tuple[dict[str, Any], set[str], bool]:
        """Order a LockV2 MQTT event against newer values, field by field.

        Returns the payload to merge, the fields it reported that were older
        than the cached ones, and whether it is a cached getState reply.
        """
        cached_read = event.event.endswith(".getState")
        if cached_read:
            normalized = {
                key: value
                for key, value in normalized.items()
                if key not in ("online", "reportAt", "lastReportedAt")
            }
        paths = _lock_field_paths(normalized)
        if not paths:
            return normalized, set(), cached_read
        marks = self._field_marks.get(device.device_id, {})
        stale = {
            path
            for path in paths
            if sent is not None and path in marks and _sent_before(sent, marks[path])
        }
        if stale:
            _LOGGER.debug(
                "Ignoring older %s from %s for %s", sorted(stale), event.event, device.name
            )
            if "lock" in stale:
                normalized = {
                    key: value
                    for key, value in normalized.items()
                    if key not in ("online", "reportAt", "lastReportedAt")
                }
        self._mark_fields(device.device_id, paths - stale, None, sent=sent)
        return (
            _keep_current_fields(normalized, self._states.get(device.device_id, {}), stale),
            stale,
            cached_read,
        )

    def _on_thsensor_data_record(self, event: DeviceEvent) -> None:
        """Apply recorded measurements without confusing sample and receipt times."""
        records = event.data.get("records")
        if not isinstance(records, list):
            return

        valid_records: list[dict[str, Any]] = []
        latest: dict[str, tuple[datetime, int | float]] = {}
        for record in records:
            if not isinstance(record, dict) or not isinstance(record.get("time"), str):
                continue
            recorded_at = _parse_timestamp(record["time"])
            if recorded_at is None:
                continue
            valid_record: dict[str, Any] = {"time": record["time"]}
            for key in TH_MEASUREMENT_FIELDS:
                value = record.get(key)
                if not _is_measurement(value):
                    continue
                valid_record[key] = value
                if key not in latest or recorded_at > latest[key][0]:
                    latest[key] = (recorded_at, value)
            if len(valid_record) > 1:
                valid_records.append(valid_record)

        if not latest:
            return
        previous = self._with_stored_th_measurements(
            event.device_id,
            self._states.get(event.device_id, {}),
        )
        previous_nested = previous.get("state")
        updates = {}
        for key, (recorded_at, value) in latest.items():
            current_at = _thsensor_measurement_timestamp(previous, key)
            if (
                isinstance(previous_nested, dict)
                and previous_nested.get(key) is not None
                and current_at is not None
                and recorded_at <= current_at
            ):
                continue
            updates[key] = (recorded_at, value)
        incoming = {
            "state": {key: value for key, (_, value) in updates.items()},
            TH_MEASUREMENT_TIMES: {
                key: recorded_at.isoformat() for key, (recorded_at, _) in updates.items()
            },
        }
        merged = self._merge_state_payload(previous, incoming)
        merged["state"].pop("records", None)
        # A historical sample proves contact no earlier than its sample time.
        # Receiving an old batch now must not reset the twelve-hour timeout.
        contact_at = max(recorded_at for recorded_at, _ in latest.values())
        source = "mqtt_event"
        reported_at = _parse_timestamp(event.data.get("reportAt"))
        if reported_at is not None and reported_at >= contact_at:
            contact_at = reported_at
            source = "reportAt"
        if self._record_contact(event.device_id, contact_at, source):
            merged["online"] = True
            self._note_availability(event.device_id, True, next(self._send_order))
        merged = self._apply_contact_record(event.device_id, merged)
        merged = self._battery_liveness_state(event.device_id, merged, previous)
        if _went_offline(previous, merged):
            self._log_device_unavailable(event.device_id, "mqtt", "event", previous)
        # Not noted as a reported payload: historical samples are ordered per
        # measurement by their own sample times, not against replies in flight.
        self._update_device_state(event.device_id, merged)
        self.hass.bus.async_fire(
            EVENT_DATA_RECORD,
            {"device_id": event.device_id, "records": valid_records},
        )

    def _registered_device(self, device_id: str) -> dr.DeviceEntry | None:
        """Return the Home Assistant device registry entry for a YoLink device."""
        return dr.async_get(self.hass).async_get_device(
            identifiers={(DOMAIN, device_id)}
        )

    @callback
    def async_set_button_listening(self, unique_id: str, listening: bool) -> None:
        """Record whether a SmartRemoter button entity is receiving presses."""
        if listening:
            self._listening_buttons.add(unique_id)
        else:
            self._listening_buttons.discard(unique_id)

    def _press_delivery_ready(self, device: Device, event: DeviceEvent) -> bool:
        """Return True once a press can reach the entities of its buttons.

        The device registry entry outlives restarts and reloads, so it exists
        before the event platform has set the entities up. Until the entity of
        each pressed button is listening, the press is ignored without being
        claimed, and a later copy of it can still be delivered. Only pressed
        buttons are checked, so a button whose entity is waiting for a reload
        (e.g. just re-enabled) does not hold up the others. A button whose
        entity the user disabled is not waited for, so device triggers work.
        """
        if self._registered_device(device.device_id) is None:
            return False
        entity_registry = er.async_get(self.hass)
        button_count = smart_remoter_button_count(device.model)
        for button in smart_remoter_pressed_buttons(event.data, button_count):
            unique_id = smart_remoter_button_unique_id(device.device_id, button)
            if unique_id in self._listening_buttons:
                continue
            entity_id = entity_registry.async_get_entity_id("event", DOMAIN, unique_id)
            entry = entity_registry.async_get(entity_id) if entity_id else None
            if entry is None or not entry.disabled:
                return False
        return True

    def _fire_smart_remoter_events(self, event: DeviceEvent) -> None:
        """Fire one button event per pressed key of a new, timely press.

        Duplicate, replayed and unregistered-device packets were already
        rejected by the caller, so each physical press fires at most once.
        """
        if event.event not in SMART_REMOTER_PRESS_EVENTS:
            return
        device = self._devices.get(event.device_id)
        model = device.model if device else None
        button_count = smart_remoter_button_count(model)
        if button_count == 0:
            if event.device_id not in self._unsupported_remoters_logged:
                self._unsupported_remoters_logged.add(event.device_id)
                _LOGGER.warning(
                    "Ignoring button presses from SmartRemoter %s: model %s is not "
                    "supported. Please report it at "
                    "https://github.com/madbrain76/yolink-local-ha/issues",
                    event.device_id,
                    model,
                )
            return
        trigger_types = smart_remoter_trigger_types(event.data, button_count)
        if not trigger_types:
            _LOGGER.debug(
                "Ignoring SmartRemoter event without a known press for %s: %s",
                event.device_id,
                event.data.get("event"),
            )
            return
        # Without the hub's time the delivery delay check cannot apply, and
        # without its msgid a replay cannot be recognized, so it is dropped.
        sent_at = self._mqtt_event_timestamp(event)
        event_id = self._mqtt_contact_identity(event)
        if sent_at is None or event_id is None:
            _LOGGER.info(
                "Dropping SmartRemoter press for %s without a usable time or "
                "msgid: %s",
                event.device_id,
                ", ".join(trigger_types),
            )
            return
        # The generic delay check skips packets carrying a reportAt. A press is
        # never exempt: the record of fired presses relies on this limit.
        if dt_util.utcnow() - sent_at > MQTT_EVENT_MAX_DELAY:
            _LOGGER.debug(
                "Ignoring delayed SmartRemoter press for %s: %s",
                event.device_id,
                ", ".join(trigger_types),
            )
            return
        device_entry = self._registered_device(event.device_id)
        if device_entry is None:
            return
        if self._claim_press(event_id, sent_at):
            _LOGGER.debug(
                "Ignoring SmartRemoter press for %s that already fired: %s",
                event.device_id,
                ", ".join(trigger_types),
            )
            return
        for trigger_type in trigger_types:
            self.hass.bus.async_fire(
                EVENT_BUTTON,
                {
                    "device_id": device_entry.id,
                    "type": trigger_type,
                    "yolink_device_id": event.device_id,
                },
            )

    def _prune_press_events(self, now: datetime) -> None:
        """Forget fired presses whose copies the delay check would now reject."""
        cutoff = now - MQTT_EVENT_MAX_DELAY
        recent = {
            event_id: sent_at
            for event_id, sent_at in self._press_events.items()
            if (parsed := _parse_timestamp(sent_at)) is not None and parsed >= cutoff
        }
        if len(recent) > MQTT_PRESS_EVENT_CACHE_LIMIT:
            recent = dict(
                sorted(
                    recent.items(),
                    key=lambda item: _parse_timestamp(item[1]),
                    reverse=True,
                )[:MQTT_PRESS_EVENT_CACHE_LIMIT]
            )
        self._press_events = recent

    def _claim_press(self, event_id: str, sent_at: datetime) -> bool:
        """Claim a press, or report that it already fired.

        The shared replay cache keeps only the newest reports of all devices,
        so on a busy hub it can forget a press while a copy would still pass
        the delivery delay check. Fired presses are kept here, by hub time,
        for exactly as long as that check accepts a copy of them.
        """
        self._prune_press_events(dt_util.utcnow())
        if event_id in self._press_events:
            return True
        self._press_events[event_id] = sent_at.isoformat()
        self._schedule_contact_store_save()
        return False

    def _mqtt_event_timestamp(self, event: DeviceEvent) -> datetime | None:
        """Read the transport clock for ordering, independently of radio contact."""
        return mqtt_packet_time(event.raw)

    def _mqtt_event_is_delayed(self, event: DeviceEvent) -> bool:
        """Reject an old transport packet without treating its time as contact."""
        # A device report time is stronger than the hub transport clock. Hub/HA
        # clock skew must not discard that authoritative contact evidence.
        if _parse_timestamp(event.data.get("reportAt")) is not None:
            return False
        event_time = self._mqtt_event_timestamp(event)
        if event_time is None:
            return False
        age = dt_util.utcnow() - event_time
        return age > MQTT_EVENT_MAX_DELAY

    def _is_duplicate_mqtt_event(self, event: DeviceEvent) -> bool:
        """Return True when the same MQTT event was recently processed."""
        now = monotonic()
        cutoff = now - MQTT_DUPLICATE_WINDOW
        for key, seen_at in list(self._recent_mqtt_events.items()):
            if seen_at < cutoff:
                self._recent_mqtt_events.pop(key, None)

        event_key = self._mqtt_event_key(event)
        if event_key is None:
            return False
        if event_key in self._recent_mqtt_events:
            self._recent_mqtt_events[event_key] = now
            return True

        self._recent_mqtt_events[event_key] = now
        if len(self._recent_mqtt_events) > MQTT_DUPLICATE_CACHE_LIMIT:
            oldest_key = min(self._recent_mqtt_events, key=self._recent_mqtt_events.get)
            self._recent_mqtt_events.pop(oldest_key, None)
        return False

    def _mqtt_event_key(self, event: DeviceEvent) -> str | None:
        """Identify copies of one report, not separate reports of the same state."""
        identity = self._mqtt_contact_identity(event)
        if identity is None:
            # The envelope clock identifies a packet here, never radio contact.
            timestamp = self._mqtt_event_timestamp(event) or _parse_timestamp(
                event.data.get("reportAt")
            )
            if timestamp is None:
                return None
            identity = timestamp.isoformat()
        event_data = dict(event.data)
        event_data.pop("lastReportedAt", None)
        try:
            raw = json.dumps(
                {
                    "device_id": event.device_id,
                    "event": event.event,
                    "identity": identity,
                    "data": event_data,
                },
                sort_keys=True,
                separators=(",", ":"),
            )
        except TypeError:
            raw = repr((event.device_id, event.event, identity, event_data))
        return hashlib.sha256(raw.encode()).hexdigest()

    def _update_device_state(self, device_id: str, state: dict[str, Any]) -> None:
        """Store updated device state and notify listeners."""
        self._store_state(device_id, state)
        self._record_th_measurements(device_id, state)
        self.async_set_updated_data(self._states.copy())

    def _log_device_unavailable(
        self,
        device_id: str,
        source: str,
        result: str,
        cached: dict[str, Any],
        incoming: dict[str, Any] | None = None,
    ) -> None:
        """Log only status fields needed to distinguish read and event failures."""
        device = self._devices[device_id]
        incoming = incoming or {}
        report_at = incoming.get("reportAt") or incoming.get("lastReportedAt")
        _LOGGER.warning(
            "YoLink device unavailable: %s (%s); source=%s result=%s "
            "online=%s reportAt=%s cached_online=%s cached_reportAt=%s "
            "cached_lastReportedAt=%s lastSeenAt=%s",
            device.name,
            device.model,
            source,
            result,
            _diagnostic_online(incoming.get("online")),
            _diagnostic_timestamp(report_at),
            _diagnostic_online(cached.get("online")),
            _diagnostic_timestamp(cached.get("reportAt")),
            _diagnostic_timestamp(cached.get("lastReportedAt")),
            _diagnostic_timestamp(cached.get("lastSeenAt")),
        )

    def _log_ignored_offline_snapshot(
        self,
        device_id: str,
        cached: dict[str, Any],
        incoming: dict[str, Any],
    ) -> None:
        """Record a discarded offline flag once per distinct HTTP report."""
        report_at = _diagnostic_timestamp(
            incoming.get("reportAt") or incoming.get("lastReportedAt")
        )
        if self._logged_stale_offline_reports.get(device_id) == report_at:
            return
        self._logged_stale_offline_reports[device_id] = report_at
        device = self._devices[device_id]
        _LOGGER.warning(
            "YoLink ignored getState online=False for %s (%s): "
            "reportAt=%s cached_online=%s cached_reportAt=%s "
            "cached_lastReportedAt=%s lastSeenAt=%s",
            device.name,
            device.model,
            report_at,
            _diagnostic_online(cached.get("online")),
            _diagnostic_timestamp(cached.get("reportAt")),
            _diagnostic_timestamp(cached.get("lastReportedAt")),
            _diagnostic_timestamp(cached.get("lastSeenAt")),
        )

    def _normalize_http_state(
        self, state: dict[str, Any], device: Device | None = None
    ) -> dict[str, Any]:
        """Normalize an HTTP getState payload to the coordinator's canonical shape."""
        normalized_state = (
            self._normalize_mqtt_event(device, state)
            if device is not None and device.device_type in FLAT_HTTP_STATE_DEVICE_TYPES
            else self._sanitize_state_payload(state)
        )
        if device is None or device.device_type != LOCK_V2_DEVICE_TYPE:
            normalized_state.setdefault("online", True)
        if normalized_state.get("reportAt") and "lastReportedAt" not in normalized_state:
            normalized_state["lastReportedAt"] = normalized_state["reportAt"]
        if device is not None and device.device_type == "THSensor":
            normalized_state = self._timestamp_thsensor_measurements(
                normalized_state, _parse_timestamp(normalized_state.get("reportAt"))
            )
        return normalized_state

    def _poll_backed_off(self, device_id: str) -> bool:
        """Return True while a live-read device is skipped after failed reads."""
        backoff = self._poll_backoff.get(device_id)
        return backoff is not None and dt_util.utcnow() < backoff[1]

    def _note_poll_failure(self, device_id: str) -> None:
        """Back off polling a live-read device after consecutive failed reads."""
        device = self._devices.get(device_id)
        if device is None or device.device_type not in LIVE_READ_OFFLINE_GRACE:
            return
        failures = self._poll_backoff.get(device_id, (0, dt_util.utcnow()))[0] + 1
        doublings = min(failures - 1, LIVE_READ_BACKOFF_MAX_DOUBLINGS)
        delay = (
            min(UPDATE_INTERVAL * 2**doublings, LIVE_READ_BACKOFF_MAX)
            if failures > 1
            else timedelta(0)
        )
        self._poll_backoff[device_id] = (failures, dt_util.utcnow() + delay)

    def _poll_failure_marks_offline(self, device_id: str, state: dict[str, Any]) -> bool:
        """Decide whether a failed getState marks a device offline.

        Devices answered from the hub's cache go offline at once, except a
        LockV2 heard from within LOCK_OFFLINE_GRACE. A live-read device goes
        offline only when it has also been silent for its grace period, or when
        there is no contact or accepted read to measure from.
        """
        grace = self._live_read_grace(device_id)
        if grace is None:
            return not self._lock_heard_recently(device_id)
        base = self._offline_deadline_base(device_id, state)
        return base is None or dt_util.utcnow() - base > grace

    def _live_read_grace(self, device_id: str) -> timedelta | None:
        """Return the offline grace period of a live-read device, else None."""
        device = self._devices.get(device_id)
        return LIVE_READ_OFFLINE_GRACE.get(device.device_type) if device else None

    def _note_answered_read(self, device_id: str, incoming_state: dict[str, Any]) -> None:
        """Record that a live-read device answered a read that was applied.

        Callers pass only applied, non-empty replies: a discarded, older or
        empty reply never resets the backoff, ends a failing streak or extends
        the grace. A reply reporting the device offline resets the backoff and
        ends the streak without extending the grace.
        """
        if self._live_read_grace(device_id) is None:
            return
        self._poll_backoff.pop(device_id, None)
        self._live_reads_failing.discard(device_id)
        if incoming_state.get("online") is False:
            return
        now = dt_util.utcnow()
        self._tracking_started.setdefault(device_id, now)
        self._last_good_read[device_id] = now

    def _offline_deadline_base(
        self, device_id: str, state: dict[str, Any]
    ) -> datetime | None:
        """Return when a live-read device's offline grace period started.

        That is its newest radio contact, or its last accepted read if that is
        newer. A read is not proof of contact (the hub may have answered from
        its cache), so reads can move the start at most one grace period past
        the newest contact, or past when tracking started for a device never
        heard from: reads alone keep a silent device available for at most
        twice its grace period. Returns None with no contact and no read.
        """
        contact = self._latest_contact(device_id, state)
        read = self._last_good_read.get(device_id)
        grace = self._live_read_grace(device_id)
        if read is not None and grace is not None:
            anchor = contact if contact is not None else self._tracking_started.get(device_id)
            if anchor is not None:
                read = min(read, anchor + grace)
        return max((c for c in (contact, read) if c is not None), default=None)

    def _enforce_live_read_deadlines(self) -> None:
        """Take silent live-read devices with failing reads offline.

        This runs at the start of every refresh and never waits for the live
        lane, so a device that is backed off, or still waiting behind other
        live reads, goes offline on time. That is published right away: the
        refresh's cached reads can take long to answer.
        """
        went_offline = False
        for device_id in list(self._live_reads_failing):
            # After a restart a failing device may have no cached state yet.
            state = self._states.get(device_id, {})
            if state.get("online") is False:
                continue
            # The same rule as another failed read, without sending one.
            if not self._poll_failure_marks_offline(device_id, state):
                continue
            self._store_state(device_id, self._mark_unreachable(device_id, state))
            self._log_device_unavailable(device_id, "deadline", "silence", state)
            went_offline = True
        if went_offline:
            # Not async_set_updated_data: silence is no sign of a working hub.
            self.async_update_listeners()

    def _latest_contact(self, device_id: str, state: dict[str, Any]) -> datetime | None:
        """Return the newest contact from cached state or the durable ledger.

        Right after a restart the cache is empty while the ledger already holds
        the last contact, so a startup read failure must consult both.
        """
        candidates = (device_contact_timestamp(state), self.last_contact_at(device_id))
        return max((c for c in candidates if c is not None), default=None)

    def _lock_heard_recently(self, device_id: str) -> bool:
        """Whether a LockV2 has had device contact within LOCK_OFFLINE_GRACE."""
        device = self._devices.get(device_id)
        if device is None or device.device_type != LOCK_V2_DEVICE_TYPE:
            return False
        record = self._contacts.get(device_id)
        last = _parse_timestamp(record.get("at")) if record else None
        return last is not None and dt_util.utcnow() - last < LOCK_OFFLINE_GRACE

    def _mark_unreachable(
        self,
        device_id: str,
        state: dict[str, Any],
    ) -> dict[str, Any]:
        """Mark a device offline after three explicit getState 000201 errors."""
        if state.get("online") is False:
            return state
        _LOGGER.debug("Marking %s offline after repeated getState 000201", device_id)
        return {**state, "online": False}

    def _normalize_mqtt_event(
        self,
        device: Device,
        event_data: dict[str, Any],
    ) -> dict[str, Any]:
        """Normalize a flat MQTT event into the nested HTTP-like state shape."""
        normalized: dict[str, Any] = {}

        for key in ("online", "reportAt", "lastReportedAt"):
            if key in event_data:
                normalized[key] = event_data[key]

        nested_state: dict[str, Any] = {}
        event_state = event_data.get("state")
        if isinstance(event_state, dict):
            nested_state.update(event_state)
            wrapped = nested_state.get("state")
            if device.device_type == "WaterMeterController" and isinstance(wrapped, dict):
                # The hub can answer getState for a battery valve from its report
                # cache, with the whole report one level down inside `state`.
                del nested_state["state"]
                nested_state.update(wrapped)
        elif event_state is not None:
            nested_state["state"] = event_state

        for key, value in event_data.items():
            if key in {"state", "online", "reportAt", "lastReportedAt"}:
                continue
            if (
                device.device_type == "THSensor"
                and value is None
                and key in {"temperature", "humidity", "mode", "version"}
            ):
                continue
            nested_state[key] = value

        if nested_state:
            normalized["state"] = nested_state

        return self._sanitize_state_payload(normalized)

    def _timestamp_thsensor_measurements(
        self,
        state: dict[str, Any],
        measured_at: datetime | None,
    ) -> dict[str, Any]:
        """Version TH readings without changing the device's report/contact time."""
        nested = state.get("state")
        if measured_at is None or not isinstance(nested, dict):
            return state
        times = {
            key: measured_at.isoformat()
            for key in TH_MEASUREMENT_FIELDS
            if nested.get(key) is not None
        }
        return {**state, TH_MEASUREMENT_TIMES: times} if times else state

    def _merge_thsensor_measurements(
        self,
        existing: dict[str, Any],
        incoming: dict[str, Any],
        merged: dict[str, Any],
    ) -> None:
        """Keep each TH reading's newest timestamp across MQTT and HTTP merges."""
        existing_times = existing.get(TH_MEASUREMENT_TIMES, {})
        incoming_times = incoming.get(TH_MEASUREMENT_TIMES, {})
        if not existing_times and not incoming_times:
            return
        existing_nested = existing.get("state")
        incoming_nested = incoming.get("state")
        if not isinstance(incoming_nested, dict):
            return
        if not isinstance(existing_nested, dict):
            existing_nested = {}
        times = dict(existing_times)
        for key in TH_MEASUREMENT_FIELDS:
            if key not in incoming_nested:
                continue
            current_at = _thsensor_measurement_timestamp(existing, key)
            incoming_at = _parse_timestamp(incoming_times.get(key))
            if (
                key in existing_nested
                and current_at is not None
                and (incoming_at is None or incoming_at < current_at)
            ):
                merged["state"][key] = existing_nested[key]
            elif incoming_at is not None:
                times[key] = incoming_at.isoformat()
        merged[TH_MEASUREMENT_TIMES] = times

    def _merge_state_payload(
        self,
        existing_state: dict[str, Any],
        incoming_state: dict[str, Any],
    ) -> dict[str, Any]:
        """Merge canonical state payloads while preserving nested HTTP shape."""
        merged_state = self._sanitize_state_payload({**existing_state, **incoming_state})
        merged_nested_state = self._merge_nested_state(
            existing_state.get("state"),
            incoming_state.get("state"),
        )
        if isinstance(merged_nested_state, dict):
            merged_state["state"] = self._sanitize_nested_state(merged_nested_state)
        elif merged_nested_state is not None:
            merged_state["state"] = merged_nested_state
        self._merge_thsensor_measurements(existing_state, incoming_state, merged_state)
        _drop_rate_of_another_setup(existing_state, incoming_state, merged_state)
        self._apply_event_availability(existing_state, incoming_state, merged_state)
        return merged_state

    def _merge_device_state(
        self,
        device_id: str,
        event_data: dict[str, Any],
    ) -> dict[str, Any]:
        """Merge a raw device event into the cached state shape."""
        device = self._devices[device_id]
        normalized_event = self._normalize_mqtt_event(device, event_data)
        return self._merge_state_payload(
            self._states.get(device_id, {}),
            normalized_event,
        )

    def _merge_thsensor_state(
        self,
        device_id: str,
        event_data: dict[str, Any],
    ) -> dict[str, Any]:
        """Merge a raw THSensor event into the cached state shape."""
        return self._merge_device_state(device_id, event_data)

    def _apply_event_availability(
        self,
        existing_state: dict[str, Any],
        event_data: dict[str, Any],
        merged_state: dict[str, Any],
    ) -> None:
        """Mark a device online again when a fresh report arrives."""
        if "online" in event_data:
            return

        reported_at = event_data.get("lastReportedAt")
        if reported_at and reported_at != existing_state.get("lastReportedAt"):
            merged_state["online"] = True

    def _sanitize_state_payload(self, state: dict[str, Any]) -> dict[str, Any]:
        """Remove inaccurate fields from a state payload; keep loraInfo in one place.

        Payloads carry loraInfo beside `state` or inside it. It is always kept
        beside it, so a newer one replaces the last one, wherever that was. In
        a payload with both, the one beside `state` counts.
        """
        sanitized = dict(state)
        sanitized.pop("batteryType", None)
        nested_state = sanitized.get("state")
        if isinstance(nested_state, dict):
            nested_state = self._sanitize_nested_state(nested_state)
            if "loraInfo" in nested_state:
                sanitized.setdefault("loraInfo", nested_state.pop("loraInfo"))
            sanitized["state"] = nested_state
        return sanitized

    def _sanitize_nested_state(self, state: dict[str, Any]) -> dict[str, Any]:
        """Remove inaccurate fields from a nested state object."""
        sanitized = dict(state)
        sanitized.pop("batteryType", None)
        return sanitized

    def _merge_nested_state(
        self,
        existing_state: Any,
        event_state: Any,
    ) -> Any | None:
        """Merge the payload's nested `state` field while preserving prior details."""
        if event_state is None:
            return None
        if isinstance(event_state, dict):
            if isinstance(existing_state, dict):
                merged = {**existing_state, **event_state}
                known = existing_state.get("attributes")
                reported = event_state.get("attributes")
                if isinstance(known, dict) and isinstance(reported, dict):
                    # The device's settings. An update can carry only some of
                    # them, and says nothing about those it leaves out.
                    merged["attributes"] = {**known, **reported}
                return merged
            return event_state
        if isinstance(existing_state, dict):
            return {**existing_state, "state": event_state}
        return event_state

    @callback
    def _on_mqtt_disconnect(
        self,
        host: str | None = None,
        client: YoLinkMQTTClient | None = None,
    ) -> None:
        """Reconnect MQTT when the broker disconnects."""
        if self._shutdown:
            return
        if host is not None:
            current_client = self._mqtt_clients.get(host)
            if current_client is None or (
                client is not None and current_client is not client
            ):
                return
            self._mqtt_clients.pop(host)
            self._retired_mqtt_clients.append(current_client)
            self._notify_hub_listeners()
        if self._reconnect_task and not self._reconnect_task.done():
            self._mqtt_reconnect_wakeup.set()
            return
        self._reconnect_task = self._create_background_task(
            self._async_reconnect_mqtt(),
            "yolocal_mqtt_reconnect",
        )

    async def _async_reconnect_mqtt(self) -> None:
        """Reconnect missing MQTT clients with backoff."""
        backoff_seconds = 5
        while not self._shutdown:
            await self._async_close_retired_clients()

            missing_hosts = [
                host for host in self._mqtt_hosts if host not in self._mqtt_clients
            ]
            if not missing_hosts:
                return

            failures = await self._async_connect_hosts(missing_hosts)
            for host, err in failures.items():
                _LOGGER.warning(
                    "Failed to reconnect YoLink MQTT broker at %s",
                    host,
                    exc_info=err,
                )

            if (
                all(host in self._mqtt_clients for host in self._mqtt_hosts)
                and not self._retired_mqtt_clients
            ):
                return

            try:
                await asyncio.wait_for(
                    self._mqtt_reconnect_wakeup.wait(), timeout=backoff_seconds
                )
            except TimeoutError:
                backoff_seconds = min(backoff_seconds * 2, 300)
            else:
                backoff_seconds = 5
            finally:
                self._mqtt_reconnect_wakeup.clear()

    def _request_device_discovery(self) -> None:
        """Ask the discovery loop to run a pass as soon as spacing allows."""
        self._device_discovery_wakeup.set()

    async def _async_device_discovery_loop(self) -> None:
        """Periodically check for device additions/removals."""
        await self._async_refresh_hub_diagnostics()
        interval = DEVICE_DISCOVERY_INTERVAL.total_seconds()
        min_spacing = DEVICE_DISCOVERY_MIN_SPACING.total_seconds()
        while not self._shutdown:
            last = self._last_discovery_at
            if last is None:
                wait_for = interval
            else:
                wait_for = interval - (dt_util.utcnow() - last).total_seconds()
            if wait_for > 0:
                try:
                    await asyncio.wait_for(
                        self._device_discovery_wakeup.wait(), timeout=wait_for
                    )
                except TimeoutError:
                    pass
                finally:
                    self._device_discovery_wakeup.clear()
            if self._shutdown:
                return
            if last is not None:
                # A hub flushes queued reports for many devices at once, so
                # hints must not be able to turn discovery into a tight loop.
                since_last = (dt_util.utcnow() - last).total_seconds()
                if since_last < min_spacing:
                    await asyncio.sleep(min_spacing - since_last)
                    if self._shutdown:
                        return
            self._last_discovery_at = dt_util.utcnow()
            try:
                await self._async_refresh_devices()
            except Exception:
                # Discovery must outlive an unexpected fault, or a hub can
                # never be learned again until Home Assistant restarts.
                _LOGGER.warning(
                    "Unexpected error in YoLink device discovery", exc_info=True
                )
            await self._async_refresh_hub_diagnostics()

    async def _async_state_refresh_loop(self) -> None:
        """Periodically poll getState independent of HA coordinator scheduling."""
        interval = UPDATE_INTERVAL.total_seconds()
        while not self._shutdown:
            await asyncio.sleep(interval)
            try:
                refreshed_states = await self._async_update_data()
            except Exception:
                _LOGGER.warning("Failed to refresh YoLink device states", exc_info=True)
                continue
            self.async_set_updated_data(refreshed_states)

    async def _async_refresh_devices(self) -> bool:
        """Refresh the device registry; notify listeners if membership or a model changed."""
        try:
            devices = await self._client.get_devices()
        except Exception as err:
            _LOGGER.warning("Failed to refresh device list", exc_info=True)
            self._mark_hub_api_failure(err)
            return False

        self._mark_hub_api_available()
        new_devices = {
            device.device_id: self._keep_known_model(device) for device in devices
        }
        self._discovery_hinted.difference_update(new_devices)
        existing_device_ids = set(self._devices)
        added_ids = sorted(set(new_devices) - existing_device_ids)
        removed_ids = sorted(existing_device_ids - set(new_devices))
        # A device list can leave a model out and a later one name it. The
        # model decides how readings convert and which entities a device has.
        remodeled_ids = sorted(
            device_id
            for device_id in set(new_devices) & existing_device_ids
            if depends_on_model(new_devices[device_id])
            and new_devices[device_id].model != self._devices[device_id].model
        )
        if not (added_ids or removed_ids or remodeled_ids):
            self._devices = new_devices
            return False

        added_devices = [new_devices[device_id] for device_id in added_ids]
        removed_devices = [self._devices[device_id] for device_id in removed_ids]
        remodeled_devices = [new_devices[device_id] for device_id in remodeled_ids]
        _LOGGER.info(
            "Device registry changed; added=%s removed=%s model changed=%s.",
            added_ids,
            removed_ids,
            remodeled_ids,
        )
        self._devices = new_devices

        for device_id in removed_ids:
            self._forget_device_polling(device_id)
            self._states.pop(device_id, None)
            self._logged_stale_offline_reports.pop(device_id, None)
            self._field_marks.pop(device_id, None)
            if self._meter_volumes.pop(device_id, None) is not None:
                # Its entities and statistics go too, so it starts afresh.
                self._schedule_contact_store_save()
            self._remove_device_from_registry(device_id)

        now = dt_util.utcnow()
        for device in added_devices:
            self._forget_device_polling(device.device_id)
            self._tracking_started[device.device_id] = now

        for device in added_devices:
            # The initial read is applied like a poll result, so an MQTT update
            # that arrives while it waits for the live-read lock is kept, and a
            # reply that fails to normalize or apply affects only this device:
            # it gets a placeholder and the listeners below are still notified.
            ticket = self._queue_read(device.device_id)
            result = await self._async_refresh_device_state(device, ticket, attempts=1)
            if result.status == "stale":
                continue
            if result.status in ("unreachable", "busy"):
                # Other failures were already logged with their details.
                _LOGGER.warning("Failed to get initial state for %s", device.name)
            elif result.status == "ok" and self._apply_poll_result(result):
                continue
            if self._ticket_is_current(ticket) and device.device_id not in self._states:
                self._store_state(device.device_id, {})

        for listener in list(self._device_registry_listeners):
            try:
                listener(added_devices + remodeled_devices, removed_devices)
            except Exception:
                _LOGGER.exception("Device registry listener failed")

        self.async_set_updated_data(self._states.copy())
        return True

    def _forget_device_polling(self, device_id: str) -> None:
        """Drop polling state for a device that left or joined the hub.

        Bumping the generation makes any queued result for it stale, so a read
        that finishes after a removal (or a removal and re-add) is discarded.
        """
        self._poll_backoff.pop(device_id, None)
        self._last_good_read.pop(device_id, None)
        self._tracking_started.pop(device_id, None)
        self._live_reads_failing.discard(device_id)
        self._field_reports.pop(device_id, None)
        self._report_clocks.pop(device_id, None)
        self._availability.pop(device_id, None)
        self._battery_settled.discard(device_id)
        self._applied_reads.pop(device_id, None)
        self._applied_untimed_reads.pop(device_id, None)
        self._field_reads.pop(device_id, None)
        # A command still recovering for the old device must not take the
        # replacement's updates as evidence (it stops on the generation anyway).
        self._command_evidence.pop(device_id, None)
        self._cancel_delayed_read(device_id)
        self._reads_due.discard(device_id)
        self._device_generations[device_id] = self._device_generations.get(device_id, 0) + 1

    def settled_meter_volume(
        self, device_id: str, name: str, count: float, volume: float | None
    ) -> float | None:
        """Return the volume of a meter count, which stays what it first was.

        ``volume`` is the count converted with the latest unit and step factor.
        If those change while the count does not, no water has run, so the count
        keeps the volume it was first shown as. It is saved, so that also holds
        across a restart. A count that never had a volume takes the first one.
        A usage count can't show that it is a new one of the same size, so after
        such a change an equal run keeps the volume of the one before.
        """
        volumes = self._meter_volumes.get(device_id, {})
        if name in volumes and volumes[name][0] == count:
            return volumes[name][1]
        if volume is not None:
            self._meter_volumes[device_id] = {**volumes, name: [count, volume]}
            self._schedule_contact_store_save()
        return volume

    def _keep_known_model(self, device: Device) -> Device:
        """Return a listed device with its confirmed model, saving a newly named one.

        Only for devices whose readings depend on the model. A list that names
        a model confirms it, and it is saved for the next restart. A list
        without one tells nothing new: the model confirmed earlier, in this
        session or before a restart, is kept, so the meter conversion never
        switches back and the device's entities don't churn. A device with no
        model named or remembered is logged once, since its readings stay
        unknown until one is.
        """
        if not depends_on_model(device):
            return device
        if device.model is not None:
            if self._device_models.get(device.device_id) != device.model:
                self._device_models[device.device_id] = device.model
                self._schedule_contact_store_save()
            return device
        known = self._device_models.get(device.device_id)
        if known is None:
            if device.device_id not in self._unnamed_models_logged:
                self._unnamed_models_logged.add(device.device_id)
                _LOGGER.warning(
                    "The hub did not name the model of %s; its meter and usage "
                    "volumes stay unknown until it does",
                    device.name,
                )
            return device
        return replace(device, model=known)

    def _mark_hub_api_available(self) -> None:
        """Clear coordinator update error after a successful hub API call."""
        self._hub_health_failures = 0
        if not self.last_update_success:
            self.async_set_updated_data(self._states.copy())

    def _mark_hub_api_failure(self, err: Exception) -> None:
        """Mark coordinator unhealthy only after repeated hub API failures."""
        self._hub_health_failures += 1
        if self._hub_health_failures >= HUB_HEALTH_FAILURE_THRESHOLD:
            self.async_set_update_error(err)

    def async_clear_entity_statistics(self, entity_ids: list[str]) -> None:
        """Drop long-term statistics for entities this integration is deleting.

        Home Assistant keeps long-term statistics after an entity registry row is
        removed, on every route including its own delete button, and the rows
        then outlive the device by the recorder retention window. A device that
        is gone from the hub can never produce another reading, so the history
        is unreachable from the UI and only surfaces as an orphaned-statistics
        repair. The integration's own availability state lives in the contact
        store, so nothing here depends on these rows.
        """
        if not entity_ids:
            return
        data = getattr(self.hass, "data", None)
        if not isinstance(data, dict):
            return
        instance = data.get(DATA_INSTANCE)
        if instance is None:
            return
        try:
            instance.async_clear_statistics(list(entity_ids))
        except Exception:
            _LOGGER.warning(
                "Failed to clear YoLink long-term statistics for %s",
                entity_ids,
                exc_info=True,
            )

    def _remove_device_from_registry(self, device_id: str) -> None:
        """Remove a deleted device from the HA device registry."""
        self._remove_entity_registry_entries(device_id)
        registry = dr.async_get(self.hass)
        device_entry = registry.async_get_device(identifiers={(DOMAIN, device_id)})
        if device_entry is not None:
            registry.async_remove_device(device_entry.id)

    def _remove_stale_registry_devices(self, active_device_ids: set[str]) -> None:
        """Remove registry devices that no longer exist on the hub."""
        registry = dr.async_get(self.hass)
        if hasattr(dr, "async_entries_for_config_entry"):
            device_entries = dr.async_entries_for_config_entry(
                registry,
                self._config_entry_id,
            )
        else:
            device_entries = list(getattr(registry, "devices", {}).values())

        for entry in list(device_entries):
            normalized_identifiers = set(getattr(entry, "identifiers", set()))
            if len(normalized_identifiers) != 1:
                continue
            domain, device_id = next(iter(normalized_identifiers))
            if (
                domain != DOMAIN
                or device_id == self.hub_device_id
                or device_id in active_device_ids
            ):
                continue
            self._remove_entity_registry_entries(device_id)
            registry.async_remove_device(entry.id)

    @property
    def config_entry_id(self) -> str:
        """Return the ID of the config entry this coordinator serves."""
        return self._config_entry_id

    def _entity_registry_rows(self) -> list[Any]:
        """Return entity-registry rows owned by this config entry."""
        registry = er.async_get(self.hass)
        if hasattr(er, "async_entries_for_config_entry"):
            return list(
                er.async_entries_for_config_entry(
                    registry,
                    self._config_entry_id,
                )
            )
        return list(getattr(registry, "entities", {}).values())

    def _retire_battery_entity_row(self, device_id: str) -> None:
        """Delete a battery row the hub gives no evidence for.

        Home Assistant restores a registry row even though the platform never
        created the entity, so the sensor shows up in the UI and stays there
        until the next reload clears it. Removing the row when the evidence goes
        is what stops that appear-then-vanish behaviour.
        """
        unique_id = f"{device_id}{BATTERY_ENTITY_SUFFIX}"
        registry = er.async_get(self.hass)
        removed: list[str] = []
        for row in self._entity_registry_rows():
            if getattr(row, "unique_id", None) != unique_id:
                continue
            entity_id = getattr(row, "entity_id", None)
            if entity_id is not None:
                registry.async_remove(entity_id)
                removed.append(entity_id)
        self.async_clear_entity_statistics(removed)

    def _remove_entity_registry_entries(self, device_id: str) -> None:
        """Remove orphaned entity-registry entries for a missing device."""
        registry = er.async_get(self.hass)
        entity_entries = self._entity_registry_rows()

        removed: list[str] = []
        for entry in list(entity_entries):
            entity_id = getattr(entry, "entity_id", None)
            unique_id = getattr(entry, "unique_id", None)
            if unique_id == device_id or (
                isinstance(unique_id, str) and unique_id.startswith(f"{device_id}_")
            ):
                if entity_id is not None:
                    registry.async_remove(entity_id)
                    removed.append(entity_id)
        self.async_clear_entity_statistics(removed)

    def get_state(self, device_id: str) -> dict[str, Any]:
        """Get the current state for a device."""
        return self._states.get(device_id, {})

    async def async_toggle(self, device_id: str) -> None:
        """Send a single, non-retried toggle to a garage door controller."""
        device = self._devices.get(device_id)
        if not device:
            raise ValueError(f"Unknown device: {device_id}")
        generation = self._device_generations.get(device_id, 0)
        await self._async_call_method(device, generation, "toggle")

    async def async_set_attributes(
        self, device_id: str, attributes: dict[str, Any]
    ) -> None:
        """Change device settings via <type>.setAttributes, then refresh state.

        Writes to one device run one at a time, each through its
        confirmation, so a slow confirmation for an earlier value can't land
        after a later write and show a value the device no longer has.
        """
        device = self._devices.get(device_id)
        if not device:
            raise ValueError(f"Unknown device: {device_id}")
        # Taken before waiting for an earlier write: this one, and what confirms
        # it, are for the device as it is now, not for one added in its place.
        generation = self._device_generations.get(device_id, 0)
        lock = self._settings_locks.setdefault(device_id, asyncio.Lock())
        async with lock:
            await self._async_set_attributes_confirmed(device, generation, attributes)

    async def _async_set_attributes_confirmed(
        self, device: Device, generation: int, attributes: dict[str, Any]
    ) -> None:
        device_id = device.device_id
        attempts = 3
        last_error: ApiError | None = None
        for attempt in range(1, attempts + 1):
            try:
                await self._async_call_method(
                    device, generation, "setAttributes", attributes
                )
                break
            except _CommandDroppedError as err:
                raise last_error or err from None
            except ApiError as err:
                # Settings writes are idempotent, so the transient hub-to-device
                # failure is retried the same way setState is.
                if err.code != TRANSIENT_DEVICE_UNREACHABLE or attempt == attempts:
                    raise
                last_error = err
                await asyncio.sleep(1)

        # Show only what the lock reports back. The lock can answer getState
        # with 020104 (busy) right after a change, or still report the old
        # value, so the readback is retried within a bound. Confirmation
        # comes from the attributes in a fresh reply alone, never from the
        # cache; and nothing is published unless confirmed, so a failed
        # confirmation can't overwrite newer state with an old reply. The lock is
        # checked as each request goes out, and before its reply is applied.
        check_device = partial(
            self._check_device_is_current, device, generation, "the change was confirmed"
        )
        asked_at, asked_on = 0.0, 0

        def about_to_ask() -> None:
            nonlocal asked_at, asked_on
            check_device()
            asked_at, asked_on = monotonic(), self._hub_clock.changes

        for attempt in range(1, SETTINGS_READBACK_ATTEMPTS + 1):
            try:
                with notify_requests(about_to_ask):
                    state = await self._client.get_state(device)
            except ApiError as err:
                if err.code not in (TRANSIENT_DEVICE_UNREACHABLE, DEVICE_BUSY):
                    raise
                state = None
            check_device()
            if state is not None:
                fresh = self._normalize_http_state(state, device)
                if _attributes_match(fresh, attributes):
                    self._apply_confirmed_settings(
                        device_id, attributes, asked_at, asked_on
                    )
                    return
            if attempt < SETTINGS_READBACK_ATTEMPTS:
                await asyncio.sleep(SETTINGS_READBACK_DELAY)

        raise HomeAssistantError(
            f"{device.name} accepted the change but didn't confirm it "
            f"({', '.join(f'{key}={value}' for key, value in attributes.items())}); "
            "the value shown is the last one the lock reported"
        )

    def _apply_confirmed_settings(
        self, device_id: str, attributes: dict[str, Any], asked_at: float, asked_on: int
    ) -> None:
        """Show the settings that the reply to a read sent at ``asked_at`` confirmed.

        Only those are applied, to the state as it is now. The rest of the reply
        (lock, door) may be older than an MQTT update that arrived while the read
        was pending. So may a confirmed setting: one that a report or a later read
        brought since is kept, unless the hub sent that report before this read.
        In turn, a read or MQTT report sent before this one must not revert what it
        confirmed, and one sent after it can. Reports carry the hub's time, so the
        read is placed on the hub's clock too. That was ``asked_on`` when the read
        was sent, and a report that is sure to be from an earlier clock is older.
        """
        hub_asked_at = self._hub_clock.earliest_time_at(asked_at)
        marks = self._field_marks.get(device_id, {})

        def replaced(path: str) -> bool:
            if path not in marks or marks[path].at <= asked_at:
                return False
            mark = marks[path]
            return not (
                mark.dated
                and (
                    mark.clock < asked_on
                    or (
                        hub_asked_at is not None
                        and mark.clock == self._hub_clock.changes
                        and mark.hub_time < hub_asked_at
                    )
                )
            )

        confirmed = {
            key: value
            for key, value in attributes.items()
            if not replaced(f"attributes.{key}")
        }
        if not confirmed:
            return
        self._mark_fields(
            device_id,
            {f"attributes.{key}" for key in confirmed},
            hub_asked_at,
            observed_at=asked_at,
        )
        self._update_device_state(
            device_id, _with_attributes(self._states.get(device_id, {}), confirmed)
        )

    async def async_user_management(
        self, device_id: str, params: dict[str, Any]
    ) -> dict[str, Any]:
        """Run one <type>.userManagement sub-command (never retried)."""
        device = self._devices.get(device_id)
        if not device:
            raise ValueError(f"Unknown device: {device_id}")
        generation = self._device_generations.get(device_id, 0)
        return await self._async_call_method(device, generation, "userManagement", params)

    async def async_send_command(
        self, device_id: str, params: dict[str, Any], *, read_delay: float | None = None
    ) -> dict[str, Any]:
        """Send a command to a device and refresh its authoritative state.

        With ``read_delay`` this returns once the command is done, and the device
        is read that many seconds later. Another command before then postpones
        the read. It is also read at once, as without ``read_delay``, if the hub
        accepted the latest command without the device's answer, or if the device
        shows other values by then.
        """
        device = self._devices.get(device_id)
        if not device:
            raise ValueError(f"Unknown device: {device_id}")
        # Taken before the first setState: the follow-up read stays with the
        # device the command was for, even if it is removed and added again.
        generation = self._device_generations.get(device_id, 0)
        if read_delay is None:
            result = await self._async_send_command_with_transport_recovery(device, params)
            await self._async_read_back(device, _ReadTicket(device_id, generation))
            return result
        if self._cancel_delayed_read(device_id, if_sent=False):
            self._reads_due.add(device_id)
        evidence = _CommandEvidence(params)
        try:
            result = await self._async_send_command_with_transport_recovery(
                device, params, evidence
            )
        except BaseException:
            # If it was refused or never sent, only a read that it postponed is due.
            if evidence.unanswered:
                self._reads_due.add(device_id)
            raise
        else:
            self._reads_due.add(device_id)
            if not (
                evidence.superseded
                or device_id in self._command_evidence
                or (
                    (evidence.answered or self._is_confirmed(evidence))
                    and self._state_matches_command(
                        self._states.get(device_id, {}), params
                    )
                )
            ):
                await self._async_read_back(device, _ReadTicket(device_id, generation))
            return result
        finally:
            self._start_delayed_read(device, generation, read_delay)

    def _start_delayed_read(self, device: Device, generation: int, delay: float) -> None:
        """Schedule the read due for a device, unless a command is still in progress.

        That one starts the read when it ends.
        """
        device_id = device.device_id
        if device_id not in self._reads_due or device_id in self._command_evidence:
            return
        self._reads_due.discard(device_id)
        if not self._device_is_current(device_id, generation):
            return
        ticket = _ReadTicket(device_id, generation)
        task = self._create_background_task(
            self._async_read_back_later(device, ticket, delay), "yolocal_delayed_read"
        )
        self._delayed_reads[device_id] = ticket, task

    def _cancel_delayed_read(self, device_id: str, *, if_sent: bool = True) -> bool:
        """Drop the read that was to follow a device's latest command, if any.

        A request that has gone out keeps the hub busy whether or not anyone waits
        for the reply. So with ``if_sent=False`` it may finish, but is not retried.
        """
        if device_id not in self._delayed_reads:
            return False
        ticket, task = self._delayed_reads.pop(device_id)
        ticket.dropped = True
        if if_sent or not ticket.sequence:
            task.cancel()
        return True

    async def _async_read_back_later(
        self, device: Device, ticket: _ReadTicket, delay: float
    ) -> None:
        """Read a commanded device once it has settled."""
        try:
            await asyncio.sleep(delay)
            await self._async_read_back(device, ticket)
        finally:
            if self._delayed_reads.get(ticket.device_id, (None,))[0] is ticket:
                del self._delayed_reads[ticket.device_id]

    async def _async_read_back(self, device: Device, ticket: _ReadTicket) -> None:
        """Read a commanded device, if its ticket is still current by then."""
        try:
            state = await self._async_read_state(device, ticket)
            if state is not None:
                self._apply_command_readback(device, ticket, state)
        except _StaleReadError:
            _LOGGER.debug(
                "Skipped the follow-up read for %s: it left the hub, YoLink is "
                "stopping or a new command was given",
                device.name,
            )
        except Exception:
            _LOGGER.warning(
                "Failed to refresh state after command for %s",
                device.name,
                exc_info=True,
            )


async def create_coordinator(
    hass: HomeAssistant,
    host: str,
    client_id: str,
    client_secret: str,
    config_entry_id: str,
    net_id: str,
    http_port: int = 1080,
    mqtt_port: int = 18080,
    hosts: list[str] | None = None,
) -> YoLocalCoordinator:
    """Create a coordinator.

    Home Assistant's first coordinator refresh performs setup and initial polling.

    Raises:
        AuthenticationError: If credentials are invalid.
        Exception: If setup fails.
    """
    session = create_session()
    try:
        token_manager = TokenManager(
            host,
            client_id,
            client_secret,
            session,
            http_port,
            hosts=hosts,
        )
        await token_manager.get_token()

        clock = HubClock()
        client = YoLinkClient(
            host, token_manager, session, http_port, hosts=hosts, clock=clock
        )

        return YoLocalCoordinator(
            hass,
            client,
            token_manager,
            session,
            config_entry_id,
            net_id,
            mqtt_port,
            hub_clock=clock,
        )
    except Exception:
        await session.close()
        raise

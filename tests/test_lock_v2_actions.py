"""LockV2 user, PIN and temporary-code actions."""
from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, time, timedelta
from types import SimpleNamespace

import pytest
import voluptuous as vol
from homeassistant.core import Context, ServiceCall
from homeassistant.exceptions import (
    HomeAssistantError,
    ServiceValidationError,
    Unauthorized,
    UnknownUser,
)
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import target as target_stub
from lock_v2_helpers import (
    LOCK_V2_CAPTURES,
    make_lock_v2,
)

import custom_components.yolocal.lock_services as lock_services
from custom_components.yolocal.api.client import ApiError
from custom_components.yolocal.lock_users import (
    LockUserManagementMixin,
    _decode_secret,
    _describe_credential,
    _encode_secret,
    strict_int,
    time_of_day,
)


def test_lock_credentials_are_masked_unless_requested() -> None:
    """PINs decode from the hub's base64 and are masked by default."""
    credential = {"id": 7, "cipher": {"type": "Code", "secret": _encode_secret("482913")}}

    assert _decode_secret(_encode_secret("482913")) == "482913"
    assert _decode_secret("not base64!") is None
    assert _describe_credential(credential, include_codes=False) == {
        "id": 7,
        "type": "pin",
        "code": "••••",
    }
    assert _describe_credential(credential, include_codes=True)["code"] == "482913"



class RecordingLockUsers(LockUserManagementMixin):
    """Lock user actions that record the userManagement params they send.

    Writes go to sent; the credential reads an add makes first go to reads.
    """

    def __init__(self) -> None:
        self._device = make_lock_v2("lockv2-users")
        self.sent: list[dict] = []
        self.reads: list[dict] = []

        self.reply: dict | None = None

        async def async_user_management(_device_id, params):
            (self.reads if params["command"].startswith("get") else self.sent).append(params)
            return self.reply if self.reply is not None else {"command": params["command"]}

        self.coordinator = SimpleNamespace(async_user_management=async_user_management)



def test_lock_credentials_always_send_a_daily_window() -> None:
    """addUserCredential requires daily times; omitted means all day (0:0-0:0)."""
    lock = RecordingLockUsers()
    asyncio.run(lock.async_add_pin(user_id=0, pin="482913"))
    asyncio.run(lock.async_enroll_credential(user_id=2, credential_type="fingerprint"))
    asyncio.run(
        lock.async_add_pin(
            user_id=3, pin="1234", daily_start="08:30:00", daily_end="17:05:00"
        )
    )

    assert [(p["userId"], p["effectiveStartTime"], p["effectiveEndTime"]) for p in lock.sent] == [
        (0, "0:0", "0:0"),
        (2, "0:0", "0:0"),
        (3, "8:30", "17:5"),
    ]
    with pytest.raises(ServiceValidationError):
        asyncio.run(lock.async_add_pin(user_id=3, pin="1234", daily_start="08:30:00"))



def test_recurring_temporary_codes_require_daily_times(monkeypatch) -> None:
    """PeriodTime codes are refused before sending when the daily window is missing."""
    monkeypatch.setattr(
        "custom_components.yolocal.lock_users.dt_util.as_utc", lambda value: value, raising=False
    )
    lock = RecordingLockUsers()
    start = datetime(2026, 12, 1, tzinfo=UTC)
    end = datetime(2026, 12, 31, tzinfo=UTC)

    with pytest.raises(ServiceValidationError, match="daily_start and daily_end"):
        asyncio.run(
            lock.async_add_temporary_code(
                code="2468", code_type="recurring", start=start, end=end,
                repeat="weekly", days=["1", "3"],
            )
        )
    assert lock.sent == []

    asyncio.run(
        lock.async_add_temporary_code(
            code="2468", code_type="recurring", start=start, end=end,
            repeat="weekly", days=["1", "3"], daily_start="09:00:00", daily_end="12:00:00",
        )
    )
    assert lock.sent[0]["effectiveStartTime"] == "9:0"
    assert lock.sent[0]["effectiveEndTime"] == "12:0"



def test_lock_codes_must_be_ascii_digits() -> None:
    """Non-ASCII digits pass str.isdigit() but cannot be encoded for the lock."""
    lock = RecordingLockUsers()
    for pin in ("١٢٣٤", "12³4", "12a4", "123"):
        with pytest.raises(ServiceValidationError):
            asyncio.run(lock.async_add_pin(user_id=1, pin=pin))
    assert lock.sent == []

    # Secrets the hub returns that are not plain digits are not shown, even masked.
    assert _decode_secret(_encode_secret("12*\x00")) is None



def test_temporary_code_daily_window_is_kept_or_refused(monkeypatch) -> None:
    """Daily limits only apply to recurring codes, and only to the minute."""
    monkeypatch.setattr(
        "custom_components.yolocal.lock_users.dt_util.as_utc", lambda value: value, raising=False
    )
    lock = RecordingLockUsers()
    start = datetime(2026, 12, 1, tzinfo=UTC)
    end = datetime(2026, 12, 31, tzinfo=UTC)

    # A time range code cannot carry a daily window, so it is refused, not dropped.
    with pytest.raises(ServiceValidationError, match="only apply to recurring"):
        asyncio.run(
            lock.async_add_temporary_code(
                code="2468", code_type="time_range", start=start, end=end,
                daily_start="09:00:00", daily_end="17:00:00",
            )
        )

    # 00:00:30-00:00:45 would truncate to 0:0-0:0, which means all day.
    for daily_start, daily_end in (
        ("00:00:30", "00:00:45"),
        (time(0, 0, 30), time(0, 0, 45)),
        ("09:00:00.5", "17:00"),
        ("24:00", "17:00"),
    ):
        with pytest.raises(ServiceValidationError):
            asyncio.run(
                lock.async_add_temporary_code(
                    code="2468", code_type="recurring", start=start, end=end,
                    repeat="weekly", days=["1"], daily_start=daily_start, daily_end=daily_end,
                )
            )
        with pytest.raises(ServiceValidationError):
            asyncio.run(
                lock.async_add_pin(
                    user_id=1, pin="2468", daily_start=daily_start, daily_end=daily_end
                )
            )
    assert lock.sent == []

    # Whole minutes, as the time selector sends them, are accepted.
    asyncio.run(
        lock.async_add_pin(user_id=1, pin="2468", daily_start=time(0, 0), daily_end="00:01:00")
    )
    assert lock.sent[0]["effectiveStartTime"] == "0:0"
    assert lock.sent[0]["effectiveEndTime"] == "0:1"



@pytest.mark.parametrize("bad", [2.7, True, False, "1.5", "-1", "two", "", None, -1])
def test_lock_ids_are_validated_before_any_request(bad) -> None:
    """Coercion must not turn a bad id into a different user, credential or code."""
    lock = RecordingLockUsers()
    calls = (
        lambda: lock.async_delete_user(user_id=bad),
        lambda: lock.async_delete_credential(user_id=bad, credential_id=1, credential_type="pin"),
        lambda: lock.async_delete_credential(user_id=1, credential_id=bad, credential_type="pin"),
        lambda: lock.async_delete_temporary_code(code_id=bad),
    )
    for call in calls:
        with pytest.raises(ServiceValidationError):
            asyncio.run(call())
    assert lock.sent == []



def test_lock_ids_accept_whole_numbers_only() -> None:
    """Whole numbers in any form the UI or YAML sends map to themselves."""
    assert [strict_int(value) for value in (3, 3.0, "3", " 12 ")] == [3, 3, 3, 12]
    for bad in (2.5, True, "3.0", "1e3", "٣"):
        with pytest.raises(ValueError):
            strict_int(bad)

    lock = RecordingLockUsers()
    asyncio.run(lock.async_delete_temporary_code(code_id="7"))
    asyncio.run(lock.async_delete_credential(user_id=2.0, credential_id=0, credential_type="pin"))
    assert lock.sent == [
        {"command": "delTemporaryCredential", "credentialId": 7},
        {"command": "delUserCredential", "userId": 2, "credentialId": 0, "cipherType": "Code"},
    ]



def test_lock_code_readback_skips_malformed_values() -> None:
    """Only 4-8 ASCII digit codes are shown; anything else is left out, not raised."""
    assert _decode_secret(_encode_secret("12")) is None
    assert _decode_secret(_encode_secret("123456789")) is None
    assert _decode_secret("MTI€") is None
    assert _decode_secret(_encode_secret("4829")) == "4829"

    lock = RecordingLockUsers()
    lock.reply = {
        "credentials": [
            {"id": 1, "cipher": {"type": "Password", "secret": _encode_secret("12")}},
            {"id": 2, "cipher": {"type": "Password", "secret": "MTI€"}},
            {"id": 3, "cipher": {"type": "Password", "secret": _encode_secret("482913")}},
        ]
    }
    result = asyncio.run(lock.async_get_temporary_codes(code_type="one_time"))
    assert [code.get("code") for code in result["codes"]] == [None, None, "••••"]



class LockActionsHarness:
    """The lock actions as registered, with fake locks, users and targets."""

    def __init__(self, monkeypatch, locks=("lock.back_door", "lock.front_door")) -> None:
        self.locks = {}
        for entity_id in locks:
            lock = RecordingLockUsers()
            lock.entity_id = entity_id
            lock._is_v2 = True
            lock.available = True
            lock.async_set_context = lambda _context: None
            self.locks[entity_id] = lock
        self.users: dict[str, bool] = {}
        self.writes: dict[str, tuple] = {}

        async def async_get_user(user_id):
            if user_id not in self.users:
                return None
            return SimpleNamespace(is_admin=self.users[user_id])

        def async_register(domain, service, handler, schema=None, supports_response=None):
            self.writes[service] = (schema, handler)

        self.hass = SimpleNamespace(
            services=SimpleNamespace(async_register=async_register),
            registered_entity_services={},
            auth=SimpleNamespace(async_get_user=async_get_user),
            entity_platforms_stub=[SimpleNamespace(domain="lock", entities=self.locks)],
        )
        monkeypatch.setattr(target_stub, "indirect", {}, raising=False)
        lock_services.async_register_lock_services(self.hass)

    def schema(self, name):
        if name in self.writes:
            return self.writes[name][0]
        return vol.Schema(self.hass.registered_entity_services[name]["schema"])

    def write(self, name, data, *, user_id=None, return_response=False):
        schema, handler = self.writes[name]
        call = ServiceCall(
            "yolocal", name, schema(dict(data)),
            context=Context(user_id=user_id), return_response=return_response,
        )
        return asyncio.run(handler(call))

    def read(self, name, entity_id, data, *, user_id=None):
        func = self.hass.registered_entity_services[name]["func"]
        call = ServiceCall("yolocal", name, self.schema(name)({"entity_id": entity_id, **data}),
                           context=Context(user_id=user_id), return_response=True)
        return asyncio.run(func(self.locks[entity_id], call))

    def sent(self):
        return {entity_id: lock.sent for entity_id, lock in self.locks.items() if lock.sent}



def test_lock_action_schemas_validate_raw_daily_times(monkeypatch) -> None:
    """Malformed windows are refused by the action schema itself, before any coercion."""
    actions = LockActionsHarness(monkeypatch)
    pin_schema = actions.schema("add_lock_pin")
    code_schema = actions.schema("add_lock_temporary_code")
    base_pin = {"entity_id": "lock.back_door", "user_id": 1, "pin": "2468"}
    base_code = {"code": "2468", "code_type": "recurring", "repeat": "weekly", "days": ["1"]}

    for bad in ("00:00:00:99", "08:30:15", "08:30:00.5", "8:3", "24:00", "٠٨:٣٠", " 08:30", 830, None):
        with pytest.raises(vol.Invalid):
            pin_schema({**base_pin, "daily_start": bad, "daily_end": "17:00"})
        with pytest.raises(vol.Invalid):
            code_schema({**base_code, "daily_start": "09:00", "daily_end": bad})

    accepted = pin_schema({**base_pin, "daily_start": "08:30:00", "daily_end": time(17, 5)})
    assert accepted["daily_start"] == time(8, 30)
    assert accepted["daily_end"] == time(17, 5)
    # The lenient cv.time is not in any lock action schema.
    names = [*actions.writes, *actions.hass.registered_entity_services]
    assert cv.time not in {
        validator for name in names for validator in actions.schema(name).schema.values()
    }



def test_time_of_day_is_strict() -> None:
    assert time_of_day("8:05") == time(8, 5)
    assert time_of_day("23:59:00") == time(23, 59)
    for bad in ("23:59:01", time(1, 2, 3), datetime(2026, 1, 1, 8, 0), "08:30:00:00", "08h30"):
        with pytest.raises(ValueError):
            time_of_day(bad)



def test_non_recurring_codes_refuse_a_schedule(monkeypatch) -> None:
    """repeat and days only apply to recurring codes; they are refused, not dropped."""
    monkeypatch.setattr(
        "custom_components.yolocal.lock_users.dt_util.as_utc", lambda value: value, raising=False
    )
    lock = RecordingLockUsers()
    start = datetime(2026, 12, 1, tzinfo=UTC)
    end = datetime(2026, 12, 31, tzinfo=UTC)
    for extra in ({"repeat": "weekly"}, {"days": ["1"]}):
        for code_type in ("time_range", "one_time"):
            window = {"start": start, "end": end} if code_type == "time_range" else {}
            with pytest.raises(ServiceValidationError, match="only apply to recurring"):
                asyncio.run(
                    lock.async_add_temporary_code(
                        code="2468", code_type=code_type, **window, **extra
                    )
                )
    assert lock.sent == []



SLOT_WRITES = {
    "delete_lock_credential": {"user_id": 1, "credential_id": 2, "credential_type": "pin"},
    "delete_lock_user": {"user_id": 1},
    "delete_lock_temporary_code": {"code_id": 3},
    "add_lock_pin": {"user_id": 1, "pin": "2468"},
    "enroll_lock_credential": {"user_id": 1, "credential_type": "fingerprint"},
}



WRITES = {**SLOT_WRITES, "add_lock_temporary_code": {"code": "13579", "code_type": "one_time"}}



@pytest.mark.parametrize(
    "target",
    [
        {"area_id": "porch"},
        {"label_id": "locks"},
        {"entity_id": ["lock.back_door", "lock.front_door"]},
        {"entity_id": "all"},
        {"entity_id": "lock.no_such_lock"},
        {"area_id": "attic"},
        {},
    ],
)
def test_slot_writes_need_exactly_one_lock(monkeypatch, target) -> None:
    """Slots are local to each lock, so these must resolve to exactly one lock."""
    actions = LockActionsHarness(monkeypatch)
    target_stub.indirect.update(
        {"porch": ["lock.back_door", "lock.front_door"], "locks": ["lock.back_door", "lock.front_door"]}
    )
    for name, fields in SLOT_WRITES.items():
        with pytest.raises(ServiceValidationError):
            actions.write(name, {**target, **fields})
    assert actions.sent() == {}



@pytest.mark.parametrize("name", sorted(WRITES))
def test_writes_to_an_unavailable_lock_fail(monkeypatch, name) -> None:
    """Home Assistant would skip an unavailable lock and report success; we refuse."""
    actions = LockActionsHarness(monkeypatch)
    actions.locks["lock.back_door"].available = False
    target_stub.indirect["porch"] = ["lock.back_door", "lock.front_door"]
    with pytest.raises(ServiceValidationError, match="unavailable"):
        actions.write(name, {"entity_id": "lock.back_door", **WRITES[name]})
    # By area: slot actions are refused for the area target itself; a
    # temporary code is refused for the unavailable lock.
    with pytest.raises(ServiceValidationError):
        actions.write(name, {"area_id": "porch", **WRITES[name]})
    assert actions.sent() == {}



def test_writes_refuse_non_lockv2(monkeypatch) -> None:
    actions = LockActionsHarness(monkeypatch)
    actions.locks["lock.back_door"]._is_v2 = False
    with pytest.raises(ServiceValidationError, match="LockV2"):
        actions.write("delete_lock_user", {"entity_id": "lock.back_door", "user_id": 1})
    assert actions.sent() == {}



def test_slot_write_resolving_to_one_lock_is_sent(monkeypatch) -> None:
    actions = LockActionsHarness(monkeypatch)
    target_stub.indirect["back_porch"] = ["lock.back_door"]
    # A slot action needs the lock named, even when an area holds only it.
    with pytest.raises(ServiceValidationError, match="area_id"):
        actions.write("delete_lock_temporary_code", {"area_id": "back_porch", "code_id": 3})
    actions.write("delete_lock_temporary_code", {"entity_id": "lock.back_door", "code_id": 3})
    actions.locks["lock.back_door"].reply = {"credentialId": 4}
    response = actions.write(
        "add_lock_pin", {"entity_id": "lock.back_door", "user_id": 1, "pin": "2468"}, return_response=True
    )
    assert actions.sent() == {
        "lock.back_door": [
            {"command": "delTemporaryCredential", "credentialId": 3},
            actions.locks["lock.back_door"].sent[1],
        ]
    }
    assert actions.locks["lock.back_door"].sent[1]["userId"] == 1
    assert set(response) == {"lock.back_door"}



def test_temporary_code_needs_one_named_lock(monkeypatch) -> None:
    """Every credential write takes one lock named by entity_id."""
    actions = LockActionsHarness(monkeypatch)
    target_stub.indirect["porch"] = ["lock.back_door", "lock.front_door"]
    for target in ({"area_id": "porch"}, {"entity_id": "all"}, {"entity_id": ["lock.back_door", "lock.front_door"]}):
        with pytest.raises(ServiceValidationError):
            actions.write("add_lock_temporary_code", {**target, **WRITES["add_lock_temporary_code"]})
    assert actions.sent() == {}
    actions.write("add_lock_temporary_code", {"entity_id": "lock.back_door", **WRITES["add_lock_temporary_code"]})
    assert set(actions.sent()) == {"lock.back_door"}



@pytest.mark.parametrize("name", sorted(WRITES))
def test_credential_writes_are_admin_only(monkeypatch, name) -> None:
    actions = LockActionsHarness(monkeypatch)
    actions.users.update({"member": False, "admin": True})
    data = {"entity_id": "lock.back_door", **WRITES[name]}
    for user_id, error in (("member", Unauthorized), ("ghost", UnknownUser)):
        with pytest.raises(error):
            actions.write(name, data, user_id=user_id)
    assert actions.sent() == {}
    actions.write(name, data, user_id="admin")
    actions.write(name, data)  # automations and scripts have no user
    assert len(actions.sent()["lock.back_door"]) == 2



@pytest.mark.parametrize(
    ("name", "data"),
    [("get_lock_user_credentials", {"user_id": 1}), ("get_lock_temporary_codes", {})],
)
def test_unmasked_reads_are_admin_only(monkeypatch, name, data) -> None:
    actions = LockActionsHarness(monkeypatch)
    actions.users.update({"member": False, "admin": True})
    actions.locks["lock.back_door"].reply = {"credentials": []}
    actions.read(name, "lock.back_door", data, user_id="member")  # masked: allowed
    with pytest.raises(Unauthorized):
        actions.read(name, "lock.back_door", {**data, "include_codes": True}, user_id="member")
    actions.read(name, "lock.back_door", {**data, "include_codes": True}, user_id="admin")
    registered = actions.hass.registered_entity_services
    assert registered[name]["entity_domain"] == "lock"



@pytest.mark.parametrize(
    ("repeat", "days", "expected"),
    [
        ("weekly", ["3", 0, "6"], ["0", "3", "6"]),
        ("monthly", [31, "1"], ["1", "31"]),
        ("weekly", ["7"], None),
        ("weekly", ["-1"], None),
        ("weekly", ["funday"], None),
        ("weekly", [1.5], None),
        ("weekly", [True], None),
        ("weekly", ["1", "1"], None),
        ("monthly", ["0"], None),
        ("monthly", ["32"], None),
    ],
)
def test_recurring_code_days_follow_the_api(monkeypatch, repeat, days, expected) -> None:
    """Weekly days are 0-6 (Sunday to Saturday), monthly days 1-31; nothing else is sent."""
    monkeypatch.setattr(
        "custom_components.yolocal.lock_users.dt_util.as_utc", lambda value: value, raising=False
    )
    lock = RecordingLockUsers()
    call = lock.async_add_temporary_code(
        code="2468", code_type="recurring",
        start=datetime(2026, 12, 1, tzinfo=UTC), end=datetime(2026, 12, 31, tzinfo=UTC),
        repeat=repeat, days=days, daily_start="09:00", daily_end="10:00",
    )
    if expected is None:
        with pytest.raises(ServiceValidationError):
            asyncio.run(call)
        assert lock.sent == []
    else:
        asyncio.run(call)
        assert lock.sent[0]["effectivePeriod"] == {"type": repeat, "value": expected}



def test_one_time_codes_refuse_start_and_end() -> None:
    """startAt/endAt only apply to time range and recurring codes."""
    lock = RecordingLockUsers()
    for window in ({"start": datetime(2026, 12, 1, tzinfo=UTC)}, {"end": datetime(2026, 12, 2, tzinfo=UTC)}):
        with pytest.raises(ServiceValidationError, match="only apply to time range"):
            asyncio.run(lock.async_add_temporary_code(code="2468", code_type="one_time", **window))
    assert lock.sent == []



@pytest.mark.parametrize("pin", ["4821", "48213", "48219357"])
def test_masked_codes_reveal_no_digits_or_length(pin) -> None:
    """Masked reads are open to non-admins, so they must not hint at the PIN."""
    described = _describe_credential(
        {"id": 1, "cipher": {"type": "Password", "secret": _encode_secret(pin)}}, include_codes=False
    )
    assert described["code"] == "••••"
    assert not any(digit in described["code"] for digit in "0123456789")
    full = _describe_credential(
        {"id": 1, "cipher": {"type": "Password", "secret": _encode_secret(pin)}}, include_codes=True
    )
    assert full["code"] == pin



@pytest.mark.parametrize("name", sorted(SLOT_WRITES))
def test_slot_writes_refuse_a_named_lock_that_is_missing(monkeypatch, name) -> None:
    """Naming two locks where one is missing must not narrow to the survivor."""
    actions = LockActionsHarness(monkeypatch)
    for named in (["lock.back_door", "lock.no_such_lock"], ["lock.no_such_lock"]):
        with pytest.raises(ServiceValidationError):
            actions.write(name, {"entity_id": named, **SLOT_WRITES[name]})
    assert actions.sent() == {}



def test_writes_refuse_a_yolocal_lock_that_is_not_loaded(monkeypatch) -> None:
    """A yolocal lock in the registry with no loaded entity is never skipped."""
    actions = LockActionsHarness(monkeypatch, locks=("lock.back_door",))
    registry = er.async_get(None)
    registry.entities["lock.front_door"] = SimpleNamespace(platform="yolocal", domain="lock")
    target_stub.indirect["porch"] = ["lock.back_door", "lock.front_door"]
    try:
        for target in ({"area_id": "porch"}, {"entity_id": ["lock.back_door", "lock.front_door"]}):
            with pytest.raises(ServiceValidationError):
                actions.write("add_lock_temporary_code", {**target, **WRITES["add_lock_temporary_code"]})
        with pytest.raises(ServiceValidationError):
            actions.write("delete_lock_user", {"entity_id": ["lock.back_door", "lock.front_door"], "user_id": 1})
        assert actions.sent() == {}
    finally:
        registry.entities.pop("lock.front_door", None)



@pytest.mark.parametrize("name", sorted(WRITES))
@pytest.mark.parametrize("field", ["exclude_entity_id", "exclude_area_id", "exclude", "floor_id"])
def test_writes_refuse_other_target_fields(monkeypatch, name, field) -> None:
    """Exclusions (HA 2026.11) and any other target field are refused, not passed on."""
    actions = LockActionsHarness(monkeypatch)
    with pytest.raises(ServiceValidationError, match=field):
        actions.write(name, {"entity_id": "lock.back_door", field: ["lock.front_door"], **WRITES[name]})
    assert actions.sent() == {}



@pytest.mark.parametrize("name", sorted(WRITES))
def test_all_is_refused(monkeypatch, name) -> None:
    actions = LockActionsHarness(monkeypatch)
    with pytest.raises(ServiceValidationError):
        actions.write(name, {"entity_id": "all", **WRITES[name]})
    assert actions.sent() == {}



@pytest.mark.parametrize(
    ("name", "data"),
    [("get_lock_user_credentials", {"user_id": 1}), ("get_lock_temporary_codes", {})],
)
def test_reads_pass_only_their_own_fields(monkeypatch, name, data) -> None:
    actions = LockActionsHarness(monkeypatch)
    actions.locks["lock.back_door"].reply = {"credentials": []}
    func = actions.hass.registered_entity_services[name]["func"]
    call = ServiceCall("yolocal", name, {"entity_id": ["lock.back_door"], **data, "exclude_entity_id": ["x"]},
                       context=Context(), return_response=True)
    asyncio.run(func(actions.locks["lock.back_door"], call))



class ScriptedLockUsers(LockUserManagementMixin):
    """Lock user actions whose userManagement replies are scripted.

    The add answers add_error (or succeeds); each read pops the next entry of
    reads: a dict is the reply, a str an error code, an exception is raised.
    """

    def __init__(self, add_error: str | None, reads: list) -> None:
        self._device = make_lock_v2("lockv2-scripted")
        self.sent: list[dict] = []
        self._reads = list(reads)

        async def async_user_management(_device_id, params):
            self.sent.append(params)
            if params["command"].startswith("add"):
                if add_error:
                    raise ApiError(add_error, "scripted", "LockV2.userManagement")
                return {}
            reply = self._reads.pop(0)
            if isinstance(reply, str):
                raise ApiError(reply, "scripted", "LockV2.userManagement")
            if isinstance(reply, Exception):
                raise reply
            return reply

        self.coordinator = SimpleNamespace(async_user_management=async_user_management)


def secret(code: str) -> str:
    import base64

    return base64.b64encode(code.encode()).decode()


START = datetime(2026, 11, 29, 9, 55, 1, 234000, tzinfo=UTC)
END = START + timedelta(minutes=15)


def stored_code(code_id: int, code: str, start: datetime = START, end: datetime = END, **extra) -> dict:
    return {
        "id": code_id,
        "cipher": {"type": "Password", "secret": secret(code)},
        "startAt": int(start.timestamp()) * 1000,  # whole seconds, as captured
        "endAt": int(end.timestamp()) * 1000,
        **extra,
    }


def codes(*stored: dict) -> dict:
    return {"command": "getTemporaryCredentials", "credentials": list(stored)}


@pytest.fixture
def no_wait(monkeypatch):
    monkeypatch.setattr("custom_components.yolocal.lock_users.ADD_CHECK_DELAY", 0)
    monkeypatch.setattr(
        "custom_components.yolocal.lock_users.dt_util.as_utc", lambda value: value, raising=False
    )


def add_range(lock: ScriptedLockUsers, code: str = "482913"):
    return lock.async_add_temporary_code(code=code, code_type="time_range", start=START, end=END)


def commands(lock: ScriptedLockUsers) -> list[str]:
    return [p["command"] for p in lock.sent]


def test_unconfirmed_add_succeeds_when_a_new_matching_code_reads_back(no_wait) -> None:
    """Captured: the hub answered the add with 000201, yet the lock stored the code."""
    lock = ScriptedLockUsers("000201", [codes(), "020104", codes(stored_code(65, "482913"))])
    asyncio.run(add_range(lock))
    assert commands(lock) == [
        "getTemporaryCredentials", "addTemporaryCredential",
        "getTemporaryCredentials", "getTemporaryCredentials",
    ]


def test_preexisting_code_with_the_same_secret_is_not_taken_for_the_new_one(no_wait) -> None:
    same = stored_code(40, "482913")
    lock = ScriptedLockUsers("000201", [codes(same)] + [codes(same)] * 9)
    with pytest.raises(HomeAssistantError, match="could not be confirmed"):
        asyncio.run(add_range(lock))


def test_new_code_with_a_different_window_is_not_a_match(no_wait) -> None:
    other = stored_code(65, "482913", start=START + timedelta(hours=1), end=END + timedelta(hours=1))
    lock = ScriptedLockUsers("000201", [codes()] + [codes(other)] * 9)
    with pytest.raises(HomeAssistantError, match="could not be confirmed"):
        asyncio.run(add_range(lock))


def test_unconfirmed_recurring_code_must_match_days_and_daily_hours(no_wait) -> None:
    def add(lock):
        return lock.async_add_temporary_code(
            code="482913", code_type="recurring", start=START, end=END + timedelta(days=30),
            repeat="weekly", days=["1", "3"], daily_start="09:00:00", daily_end="12:00:00",
        )

    def recurring(**overrides):
        fields = {"effectivePeriod": {"type": "weekly", "value": ["3", "1"]},
                  "effectiveStartTime": "9:0", "effectiveEndTime": "12:0", **overrides}
        return stored_code(70, "482913", end=END + timedelta(days=30), **fields)

    ok = ScriptedLockUsers("000201", [codes(), codes(recurring())])
    asyncio.run(add(ok))

    for wrong in (
        {"effectivePeriod": {"type": "weekly", "value": ["1"]}},
        {"effectivePeriod": {"type": "monthly", "value": ["1", "3"]}},
        {"effectiveStartTime": "8:0"},
        {"effectiveEndTime": "13:0"},
    ):
        lock = ScriptedLockUsers("000201", [codes()] + [codes(recurring(**wrong))] * 9)
        with pytest.raises(HomeAssistantError, match="could not be confirmed"):
            asyncio.run(add(lock))


def test_unconfirmed_add_is_reported_when_the_code_is_missing(no_wait) -> None:
    lock = ScriptedLockUsers("000201", [codes()] + [codes()] * 9)
    with pytest.raises(HomeAssistantError, match="could not be confirmed") as err:
        asyncio.run(add_range(lock))
    assert "482913" not in str(err.value)


@pytest.mark.parametrize(
    "gone",
    [HomeAssistantError("the lock was removed before the command was sent"), ValueError()],
    ids=["while the read is sent", "before the read"],
)
def test_unconfirmed_add_is_reported_when_the_lock_is_removed(no_wait, gone) -> None:
    """The lock can have stored the code, whatever stops the reads that check it."""
    lock = ScriptedLockUsers("000201", [codes()] + [gone] * 9)
    with pytest.raises(HomeAssistantError, match="It may still be applied"):
        asyncio.run(add_range(lock))


def test_unconfirmed_add_without_a_prior_list_is_reported(no_wait, caplog) -> None:
    """No list before the add means a new credential can't be told apart."""
    caplog.set_level("DEBUG", logger="custom_components.yolocal.lock_users")
    lock = ScriptedLockUsers("000201", ["000201", "000201", "000201"])
    with pytest.raises(HomeAssistantError, match="could not be confirmed"):
        asyncio.run(add_range(lock))
    assert commands(lock).count("addTemporaryCredential") == 1
    assert "pre-add getTemporaryCredentials" in caplog.text
    assert "no pre-add list" in caplog.text


def test_unconfirmed_add_logs_readback_outcomes_without_secrets(no_wait, caplog) -> None:
    caplog.set_level("DEBUG", logger="custom_components.yolocal.lock_users")
    code = "482913"
    different_window = stored_code(65, code, end=END + timedelta(minutes=1))
    lock = ScriptedLockUsers("000201", [codes(), "020104"] + [codes(different_window)] * 3)

    with pytest.raises(HomeAssistantError, match="could not be confirmed"):
        asyncio.run(add_range(lock, code))

    assert "pre-add getTemporaryCredentials" in caplog.text
    assert "post-timeout getTemporaryCredentials" in caplog.text
    assert "020104" in caplog.text
    assert "no new matching credential" in caplog.text
    assert code not in caplog.text
    assert secret(code) not in caplog.text
    assert commands(lock).count("addTemporaryCredential") == 1


def test_other_add_errors_are_not_read_back(no_wait) -> None:
    lock = ScriptedLockUsers("020104", [codes()])
    with pytest.raises(HomeAssistantError, match="020104"):
        asyncio.run(add_range(lock))
    assert commands(lock) == ["getTemporaryCredentials", "addTemporaryCredential"]


def pins(*entries: tuple[int, str]) -> dict:
    return {"command": "getUserCredentials", "credentials": [
        {"id": cid, "cipher": {"type": "Password", "secret": secret(pin)},
         "effectivePeriod": {"type": "disable", "value": []},
         "effectiveStartTime": "0:0", "effectiveEndTime": "0:0", "effectiveTimes": 0}
        for cid, pin in entries
    ]}


def test_unconfirmed_pin_add_succeeds_when_a_new_pin_reads_back(no_wait) -> None:
    """Captured: addUserCredential answered 000201, yet the PIN was stored (id 17)."""
    lock = ScriptedLockUsers("000201", [pins((16, "111111")), pins((16, "111111"), (17, "482913"))])
    result = asyncio.run(lock.async_add_pin(user_id=3, pin="482913"))
    assert commands(lock) == ["getUserCredentials", "addUserCredential", "getUserCredentials"]
    assert [c["id"] for c in result["credentials"]] == [16, 17]
    assert "482913" not in repr(result)


def test_unconfirmed_pin_add_needs_its_daily_hours(no_wait) -> None:
    stored = pins((16, "111111"), (17, "482913"))  # stored all day
    lock = ScriptedLockUsers("000201", [pins((16, "111111"))] + [stored] * 9)
    with pytest.raises(HomeAssistantError, match="could not be confirmed"):
        asyncio.run(lock.async_add_pin(user_id=3, pin="482913", daily_start="08:00:00", daily_end="17:00:00"))


def test_existing_pin_with_the_same_digits_is_not_taken_for_the_new_one(no_wait) -> None:
    same = pins((16, "482913"))
    lock = ScriptedLockUsers("000201", [same] + [same] * 9)
    with pytest.raises(HomeAssistantError, match="could not be confirmed"):
        asyncio.run(lock.async_add_pin(user_id=3, pin="482913"))


def test_pin_uses_option_is_gone() -> None:
    lock = RecordingLockUsers()
    with pytest.raises(TypeError):
        asyncio.run(lock.async_add_pin(user_id=1, pin="2468", uses=1))
    asyncio.run(lock.async_add_pin(user_id=1, pin="2468"))
    assert lock.sent[0]["effectiveTimes"] == 0


@pytest.mark.parametrize("missing_or_invalid_id", [None, True, -1, "65"])
def test_unconfirmed_add_requires_a_valid_new_id(no_wait, missing_or_invalid_id) -> None:
    candidate = stored_code(missing_or_invalid_id, "482913")
    if missing_or_invalid_id is None:
        del candidate["id"]
    lock = ScriptedLockUsers("000201", [codes()] + [codes(candidate)] * 12)
    with pytest.raises(HomeAssistantError, match="could not be confirmed"):
        asyncio.run(add_range(lock))
    assert commands(lock).count("addTemporaryCredential") == 1


def test_unconfirmed_add_does_not_match_the_wrong_credential_type(no_wait) -> None:
    candidate = stored_code(65, "482913")
    candidate["cipher"]["type"] = "Card"
    lock = ScriptedLockUsers("000201", [codes()] + [codes(candidate)] * 12)
    with pytest.raises(HomeAssistantError, match="could not be confirmed"):
        asyncio.run(add_range(lock))


def test_unconfirmed_add_requires_a_complete_baseline(no_wait) -> None:
    old = stored_code(65, "482913")
    incomplete = {key: value for key, value in old.items() if key != "id"}
    lock = ScriptedLockUsers("000201", [codes(incomplete)] + [codes(old)] * 12)
    with pytest.raises(HomeAssistantError, match="could not be confirmed"):
        asyncio.run(add_range(lock))


@pytest.mark.parametrize(
    ("method", "kwargs", "command"),
    [
        ("async_delete_credential", {"user_id": 0, "credential_id": 0, "credential_type": "pin"}, "delUserCredential"),
        ("async_delete_user", {"user_id": 0}, "delUser"),
        ("async_delete_temporary_code", {"code_id": 0}, "delTemporaryCredential"),
    ],
)
def test_credential_delete_requires_the_requested_acknowledgment(method, kwargs, command) -> None:
    lock = RecordingLockUsers()
    delete = getattr(lock, method)
    for reply in ({}, {"command": "getUserList"}):
        lock.reply = reply
        with pytest.raises(HomeAssistantError, match="did not acknowledge"):
            asyncio.run(delete(**kwargs))
    lock.reply = {"command": command}
    asyncio.run(delete(**kwargs))
    assert [params["command"] for params in lock.sent] == [command] * 3


def test_temporary_code_delete_timeout_is_unconfirmed_and_not_retried() -> None:
    lock = RecordingLockUsers()
    calls = []

    async def user_management(_device_id, params):
        calls.append(params["command"])
        raise ApiError("000201", "Cannot connect to the device", "LockV2.userManagement")

    lock.coordinator.async_user_management = user_management
    with pytest.raises(HomeAssistantError, match=r"did not confirm delTemporaryCredential \(000201\)"):
        asyncio.run(lock.async_delete_temporary_code(0))

    assert calls == ["delTemporaryCredential"]


def test_delete_pin_accepts_captured_acknowledgment() -> None:
    path = LOCK_V2_CAPTURES / "LockV2-2/user_pin/05_delete_http_reply.json"
    capture = json.loads(path.read_text())
    request = capture["request"]["params"]
    lock = RecordingLockUsers()
    lock.reply = capture["response"]["data"]
    asyncio.run(lock.async_delete_credential(request["userId"], request["credentialId"], "pin"))
    assert lock.sent == [request]


def test_overlapping_adds_do_not_confirm_the_same_new_slot(no_wait) -> None:
    lock = RecordingLockUsers()

    async def scenario():
        first_add = asyncio.Event()
        release_add = asyncio.Event()
        have_code = False
        commands_seen: list[str] = []

        async def user_management(_device_id, params):
            nonlocal have_code
            commands_seen.append(params["command"])
            if params["command"] == "getTemporaryCredentials":
                return codes(stored_code(65, "482913")) if have_code else codes()
            if not have_code:
                first_add.set()
                await release_add.wait()
                have_code = True
            raise ApiError("000201", "scripted", "LockV2.userManagement")

        lock.coordinator.async_user_management = user_management
        first = asyncio.create_task(add_range(lock))
        await first_add.wait()
        second = asyncio.create_task(add_range(lock))
        await asyncio.sleep(0)
        assert commands_seen == ["getTemporaryCredentials", "addTemporaryCredential"]
        release_add.set()
        await first
        with pytest.raises(HomeAssistantError, match="could not be confirmed"):
            await second

    asyncio.run(scenario())

"""MQTT event identity, connection lifecycle, and host failover."""

from __future__ import annotations

import asyncio
import json
import logging
import threading
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path
from time import monotonic
from types import SimpleNamespace

import pytest
from lock_v2_helpers import lock_v2_capture
from yolink_test_helpers import make_coordinator, make_device, make_device_id

from custom_components.yolocal.api.mqtt import (
    DeviceEvent,
    MQTTAuthError,
    YoLinkMQTTClient,
)
from custom_components.yolocal.binary_sensor import YoLocalBinarySensor


class FakeMqttClient:
    """Minimal MQTT client for coordinator tests."""

    def __init__(self, host: str = "fake.local", fail_disconnect: bool = False) -> None:
        self.host = host
        self.disconnect_calls = 0
        self._fail_disconnect = fail_disconnect

    async def disconnect(self) -> None:
        self.disconnect_calls += 1
        if self._fail_disconnect:
            raise ConnectionError("broker join failed")


class FakeHostTokenManager:
    """Fake token manager that returns host-specific MQTT tokens."""

    client_id = "client"

    def __init__(self) -> None:
        """Initialize token call tracking."""
        self.hosts: list[str] = []

    async def get_token_for_host(self, host: str) -> str:
        """Return a token tied to the requested host."""
        self.hosts.append(host)
        return f"token-for-{host}"


def test_duplicate_mqtt_events_are_ignored() -> None:
    """The same MQTT report received on two interfaces should update once."""
    coordinator = make_coordinator()
    device = make_device(device_id=make_device_id("dup"), device_type="MotionSensor")
    coordinator._devices[device.device_id] = device
    update_calls: list[dict[str, object]] = []

    def update_device_state(device_id: str, state: dict[str, object]) -> None:
        update_calls.append(state)
        coordinator._states[device_id] = state

    coordinator._update_device_state = update_device_state
    event = DeviceEvent(
        device_id=device.device_id,
        event="report",
        data={"state": "alert", "lastReportedAt": "2026-03-09T12:00:00+00:00"},
        raw={
            "deviceId": device.device_id,
            "event": "report",
            "time": int(datetime.now(UTC).timestamp() * 1000),
            "data": {"state": "alert"},
        },
    )

    coordinator._on_device_event(event)
    coordinator._on_device_event(event)

    assert len(update_calls) == 1


def test_distinct_mqtt_events_are_not_deduplicated() -> None:
    """Different reports from the same device should both be processed."""
    coordinator = make_coordinator()
    device = make_device(device_id=make_device_id("distinct"), device_type="MotionSensor")
    coordinator._devices[device.device_id] = device
    update_calls: list[dict[str, object]] = []

    def update_device_state(device_id: str, state: dict[str, object]) -> None:
        update_calls.append(state)
        coordinator._states[device_id] = state

    coordinator._update_device_state = update_device_state
    first = DeviceEvent(
        device_id=device.device_id,
        event="report",
        data={"state": "alert", "lastReportedAt": "2026-03-09T12:00:00+00:00"},
        raw={
            "deviceId": device.device_id,
            "event": "report",
            "time": int(datetime.now(UTC).timestamp() * 1000),
            "data": {"state": "alert"},
        },
    )
    second = DeviceEvent(
        device_id=device.device_id,
        event="report",
        data={"state": "normal", "lastReportedAt": "2026-03-09T12:00:01+00:00"},
        raw={
            "deviceId": device.device_id,
            "event": "report",
            "time": int(datetime.now(UTC).timestamp() * 1000) + 1,
            "data": {"state": "normal"},
        },
    )

    coordinator._on_device_event(first)
    coordinator._on_device_event(second)

    assert len(update_calls) == 2


@pytest.mark.parametrize("identity_field", ["msgid", "time"])
def test_repeated_motion_transitions_with_distinct_event_identities(
    monkeypatch, identity_field
) -> None:
    """Fresh motion reports must not disappear within the duplicate window."""
    coordinator = make_coordinator()
    device = make_device(device_type="MotionSensor")
    coordinator._devices[device.device_id] = device
    sensor = YoLocalBinarySensor(coordinator, device)
    observed: list[bool | None] = []
    now = datetime(2026, 10, 26, tzinfo=UTC)
    elapsed = 0
    monkeypatch.setattr(
        "custom_components.yolocal.coordinator.dt_util.utcnow",
        lambda: now + timedelta(seconds=elapsed),
    )
    monkeypatch.setattr(
        "custom_components.yolocal.coordinator.monotonic", lambda: elapsed
    )

    def update_device_state(device_id, state):
        coordinator._states[device_id] = state
        observed.append(sensor.is_on)

    coordinator._update_device_state = update_device_state
    for index, state in enumerate(("alert", "normal", "alert", "normal", "alert")):
        elapsed = index * 60
        payload = {
            "deviceId": device.device_id,
            "event": (
                "MotionSensor.Alert" if state == "alert" else "MotionSensor.StatusChange"
            ),
            "time": int((now + timedelta(seconds=elapsed)).timestamp() * 1000),
            "data": {"state": state, "battery": 4},
        }
        if identity_field == "msgid":
            payload["msgid"] = f"motion-{index}"
        event = DeviceEvent.from_payload(payload)
        coordinator._on_device_event(event)
        coordinator._on_device_event(event)

    assert observed == [True, False, True, False, True]


def test_mqtt_event_identity_survives_transport_time_changes(monkeypatch) -> None:
    """One identified event received over both interfaces is still a duplicate."""
    coordinator = make_coordinator()
    elapsed = 0
    monkeypatch.setattr(
        "custom_components.yolocal.coordinator.monotonic", lambda: elapsed
    )
    payload = {
        "deviceId": make_device_id(),
        "event": "MotionSensor.Alert",
        "msgid": "same-motion-event",
        "time": 1792972800000,
        "data": {"state": "alert"},
    }
    assert coordinator._is_duplicate_mqtt_event(DeviceEvent.from_payload(payload)) is False
    elapsed = 299
    payload["time"] += 1000
    assert coordinator._is_duplicate_mqtt_event(DeviceEvent.from_payload(payload)) is True
    payload["msgid"] = "new-motion-event"
    assert coordinator._is_duplicate_mqtt_event(DeviceEvent.from_payload(payload)) is False
    elapsed = 600
    payload["msgid"] = "same-motion-event"
    assert coordinator._is_duplicate_mqtt_event(DeviceEvent.from_payload(payload)) is False


def test_saved_motion_alerts_with_matching_data_are_distinct(monkeypatch) -> None:
    """Replay real captures whose repeated alert data is identical."""
    capture_dir = Path(__file__).resolve().parents[1] / "captures/devices/MotionSensor-1"
    payloads = [
        json.loads((capture_dir / filename).read_text())["mqtt_payload"]
        for filename in ("mqtt_0002.json", "mqtt_0009.json", "mqtt_0015.json")
    ]
    coordinator = make_coordinator()
    device = make_device(
        device_id=payloads[0]["deviceId"], device_type="MotionSensor"
    )
    coordinator._devices[device.device_id] = device
    updates = []

    def update_device_state(device_id, state):
        coordinator._states[device_id] = state
        updates.append(state)

    coordinator._update_device_state = update_device_state
    for payload in payloads:
        now = datetime.fromtimestamp(payload["time"] / 1000, UTC)
        monkeypatch.setattr(
            "custom_components.yolocal.coordinator.dt_util.utcnow",
            lambda now=now: now,
        )
        monkeypatch.setattr(
            "custom_components.yolocal.coordinator.monotonic",
            lambda now=now: now.timestamp(),
        )
        event = DeviceEvent.from_payload(payload)
        coordinator._on_device_event(event)
        coordinator._on_device_event(event)

    assert len(updates) == 3
    assert all(state["state"]["state"] == "alert" for state in updates)
    assert len({state["lastContactAt"] for state in updates}) == 3


@pytest.mark.parametrize("msgid", [None, "", True])
def test_unidentified_mqtt_events_are_not_content_deduplicated(msgid) -> None:
    """Matching state data alone cannot distinguish fresh reports from copies."""
    coordinator = make_coordinator()
    for state in ("alert", "normal", "alert"):
        event = DeviceEvent.from_payload(
            {
                "deviceId": make_device_id(),
                "event": "MotionSensor.Report",
                "msgid": msgid,
                "data": {"state": state},
            }
        )
        assert coordinator._is_duplicate_mqtt_event(event) is False


def test_connect_mqtt_subscribes_to_all_configured_hosts(monkeypatch) -> None:
    """MQTT should subscribe through every configured hub interface."""
    coordinator = make_coordinator()
    coordinator._client = SimpleNamespace(
        host="ethernet.local",
        hosts=("ethernet.local", "wifi.local"),
    )
    coordinator._token_manager = SimpleNamespace(
        client_id="client",
        get_token=lambda: asyncio.sleep(0, result="token"),
    )
    connected_hosts: list[str] = []

    async def connect_host(host: str) -> None:
        connected_hosts.append(host)
        coordinator._mqtt_clients[host] = FakeMqttClient()

    coordinator._connect_mqtt_host = connect_host

    asyncio.run(coordinator._connect_mqtt())

    assert connected_hosts == ["ethernet.local", "wifi.local"]
    assert set(coordinator._mqtt_clients) == {"ethernet.local", "wifi.local"}


def test_connect_mqtt_keeps_secondary_when_primary_fails() -> None:
    """Startup MQTT connection should continue when one interface is down."""
    coordinator = make_coordinator()
    coordinator._client = SimpleNamespace(
        host="ethernet.local",
        hosts=("ethernet.local", "wifi.local"),
    )
    connected_hosts: list[str] = []

    async def connect_host(host: str) -> None:
        if host == "ethernet.local":
            raise ConnectionError("ethernet down")
        connected_hosts.append(host)
        coordinator._mqtt_clients[host] = FakeMqttClient()

    coordinator._connect_mqtt_host = connect_host

    asyncio.run(coordinator._connect_mqtt())

    assert connected_hosts == ["wifi.local"]
    assert set(coordinator._mqtt_clients) == {"wifi.local"}


def test_connect_mqtt_raises_only_when_all_hosts_fail() -> None:
    """Startup MQTT connection should fail only when no interface connects."""
    coordinator = make_coordinator()
    coordinator._client = SimpleNamespace(
        host="ethernet.local",
        hosts=("ethernet.local", "wifi.local"),
    )

    async def connect_host(host: str) -> None:
        raise ConnectionError(f"{host} down")

    coordinator._connect_mqtt_host = connect_host

    try:
        asyncio.run(coordinator._connect_mqtt())
    except ConnectionError as err:
        assert "wifi.local down" in str(err)
    else:
        raise AssertionError("expected all-host MQTT failure")


def test_connect_mqtt_host_uses_host_specific_token(monkeypatch) -> None:
    """Each MQTT interface should authenticate against that exact host."""
    coordinator = make_coordinator()
    token_manager = FakeHostTokenManager()
    coordinator._token_manager = token_manager
    created_clients: list[object] = []

    class FakeYoLinkMQTTClient:
        def __init__(
            self,
            *,
            host: str,
            net_id: str,
            client_id: str,
            access_token: str,
            port: int,
        ) -> None:
            self.host = host
            self.net_id = net_id
            self.client_id = client_id
            self.access_token = access_token
            self.port = port
            self.callbacks = []
            self.disconnect_callbacks = []
            created_clients.append(self)

        def subscribe(self, callback):
            self.callbacks.append(callback)

        def on_disconnect(self, callback):
            self.disconnect_callbacks.append(callback)

        async def connect(self) -> None:
            return None

        async def disconnect(self) -> None:
            return None

    monkeypatch.setattr(
        "custom_components.yolocal.coordinator.YoLinkMQTTClient",
        FakeYoLinkMQTTClient,
    )

    asyncio.run(coordinator._connect_mqtt_host("wifi.local"))

    assert token_manager.hosts == ["wifi.local"]
    assert len(created_clients) == 1
    assert created_clients[0].host == "wifi.local"
    assert created_clients[0].access_token == "token-for-wifi.local"
    assert "wifi.local" in coordinator._mqtt_clients


def test_updates_are_ordered_by_the_connection_that_brings_them(monkeypatch) -> None:
    """Only between the connections to the hub's two addresses can one overtake another.

    Replays LockV2-1's locking (mqtt_0038.json) and unlocking (mqtt_0037.json).
    Unlocking six seconds earlier, but later on the same connection, happened after
    the hub's clock was set back, and so it did on a connection made since. On the
    other connection, it is merely late.
    """
    clients: list[object] = []

    class FakeYoLinkMQTTClient(FakeMqttClient):
        def __init__(self, *, host: str, **_kwargs: object) -> None:
            super().__init__(host)
            clients.append(self)

        def subscribe(self, callback) -> None:
            self.deliver = callback

        def on_disconnect(self, _callback) -> None:
            pass

        async def connect(self) -> None:
            pass

    monkeypatch.setattr(
        "custom_components.yolocal.coordinator.YoLinkMQTTClient", FakeYoLinkMQTTClient
    )
    unlocked, locked = (lock_v2_capture("LockV2-1", f"mqtt_00{n}.json") for n in (37, 38))
    assert (unlocked["time"], locked["time"]) == (1795014312729, 1795014318793)

    def connect(coordinator, host: str, seconds_ago: float) -> None:
        with monkeypatch.context() as patch:
            patch.setattr(
                "custom_components.yolocal.api.client.monotonic",
                lambda: monotonic() - seconds_ago,
            )
            asyncio.run(coordinator._connect_mqtt_host(host))

    def shown_after(*connections: int) -> str:
        now_ms = int(datetime.now(UTC).timestamp() * 1000)
        coordinator = make_coordinator()
        coordinator._token_manager = FakeHostTokenManager()
        lock = make_device(device_id="LockV2-1", device_type="LockV2", model="YS7616-UC")
        coordinator._devices[lock.device_id] = lock
        clients.clear()
        for host in ("ethernet.local", "wifi.local"):
            connect(coordinator, host, seconds_ago=10)
        for connection, payload in zip(connections, (locked, unlocked), strict=True):
            if connection == len(clients):
                del coordinator._mqtt_clients["ethernet.local"]  # It was lost.
                connect(coordinator, "ethernet.local", seconds_ago=0)
            # Now, as an event this old would be ignored.
            sent_at = now_ms + payload["time"] - locked["time"]
            event = DeviceEvent.from_payload({**payload, "time": sent_at})
            clients[connection].deliver(event)
        return coordinator.get_state(lock.device_id)["state"]["lock"]

    assert shown_after(0, 0) == "unlocked"
    assert shown_after(0, 1) == "locked"
    assert shown_after(0, 2) == "unlocked"
    assert shown_after(1, 2) == "unlocked"


def test_mqtt_disconnect_reconnects_missing_host_only() -> None:
    """A failed interface should reconnect without dropping the other MQTT path."""
    coordinator = make_coordinator()
    coordinator._client = SimpleNamespace(
        host="ethernet.local",
        hosts=("ethernet.local", "wifi.local"),
    )
    ethernet_client = FakeMqttClient()
    wifi_client = FakeMqttClient()
    coordinator._mqtt_clients = {
        "ethernet.local": ethernet_client,
        "wifi.local": wifi_client,
    }
    reconnected_hosts: list[str] = []

    async def connect_host(host: str) -> None:
        assert ethernet_client.disconnect_calls == 1
        reconnected_hosts.append(host)
        coordinator._mqtt_clients[host] = FakeMqttClient()

    coordinator._connect_mqtt_host = connect_host
    coordinator._on_mqtt_disconnect("ethernet.local", ethernet_client)
    reconnect_coro = coordinator.hass._scheduled_coroutines.pop()

    asyncio.run(reconnect_coro)

    assert reconnected_hosts == ["ethernet.local"]
    assert "wifi.local" in coordinator._mqtt_clients
    assert wifi_client.disconnect_calls == 0

    replacement = coordinator._mqtt_clients["ethernet.local"]
    coordinator._on_mqtt_disconnect("ethernet.local", ethernet_client)
    assert coordinator._mqtt_clients["ethernet.local"] is replacement
    assert coordinator.hass._scheduled_coroutines == []


def test_new_mqtt_disconnect_wakes_existing_reconnect_backoff() -> None:
    """A second interface failure must interrupt backoff for the first."""
    coordinator = make_coordinator()
    coordinator._client = SimpleNamespace(
        host="ethernet.local",
        hosts=("ethernet.local", "wifi.local"),
    )
    ethernet_client = FakeMqttClient()
    coordinator._mqtt_clients = {"ethernet.local": ethernet_client}

    async def scenario() -> None:
        wifi_attempted = asyncio.Event()
        ethernet_reconnected = asyncio.Event()

        async def connect_host(host: str) -> None:
            if host == "wifi.local":
                wifi_attempted.set()
                raise ConnectionError("wifi down")
            assert ethernet_client.disconnect_calls == 1
            coordinator._mqtt_clients[host] = FakeMqttClient()
            ethernet_reconnected.set()

        coordinator._connect_mqtt_host = connect_host
        coordinator.hass.async_create_background_task = (
            lambda coro, name: asyncio.create_task(coro, name=name)
        )
        coordinator._on_mqtt_disconnect()
        try:
            await asyncio.wait_for(wifi_attempted.wait(), timeout=1)
            await asyncio.sleep(0)
            coordinator._on_mqtt_disconnect("ethernet.local", ethernet_client)
            await asyncio.wait_for(ethernet_reconnected.wait(), timeout=1)
        finally:
            coordinator._shutdown = True
            task = coordinator._reconnect_task
            if task is not None:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task

    asyncio.run(scenario())


def test_dead_mqtt_host_does_not_delay_healthy_host() -> None:
    """A dead interface must not hold up reconnecting a healthy one."""
    coordinator = make_coordinator()
    coordinator._client = SimpleNamespace(
        host="ethernet.local",
        hosts=("ethernet.local", "wifi.local"),
    )
    coordinator._mqtt_clients = {}

    async def scenario() -> None:
        ethernet_release = asyncio.Event()
        wifi_connected = asyncio.Event()

        async def connect_host(host: str) -> None:
            if host == "ethernet.local":
                # A dead address holds its connect open until wifi gets its turn.
                await asyncio.wait_for(ethernet_release.wait(), timeout=2)
                raise ConnectionError("ethernet down")
            wifi_connected.set()
            coordinator._mqtt_clients[host] = FakeMqttClient()
            ethernet_release.set()

        coordinator._connect_mqtt_host = connect_host
        coordinator.hass.async_create_background_task = (
            lambda coro, name: asyncio.create_task(coro, name=name)
        )
        coordinator._on_mqtt_disconnect()
        try:
            # Serialised attempts would stall here on the dead host's timeout.
            await asyncio.wait_for(wifi_connected.wait(), timeout=1)
        finally:
            coordinator._shutdown = True
            task = coordinator._reconnect_task
            if task is not None:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task

    asyncio.run(scenario())


def test_retired_mqtt_clients_close_concurrently() -> None:
    """One wedged client must not hold up closing the others."""
    coordinator = make_coordinator()
    wedged = asyncio.Event()
    fast_closed = asyncio.Event()

    class WedgingClient:
        def __init__(self, host: str, *, block: bool) -> None:
            self.host = host
            self._block = block

        async def disconnect(self) -> None:
            if self._block:
                await wedged.wait()
                return
            fast_closed.set()

    coordinator._retired_mqtt_clients = [
        WedgingClient("ethernet.local", block=True),
        WedgingClient("wifi.local", block=False),
    ]

    async def scenario() -> None:
        task = asyncio.create_task(coordinator._async_close_retired_clients())
        try:
            # A serial drain would never reach the healthy client.
            await asyncio.wait_for(fast_closed.wait(), timeout=1)
            assert coordinator._retired_mqtt_clients == []
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

    asyncio.run(scenario())


def test_mqtt_client_disables_paho_auto_reconnect(monkeypatch) -> None:
    """Coordinator-controlled reconnects must not race Paho's own reconnects."""
    created_kwargs: list[dict] = []

    class FakePahoClient:
        def __init__(self, _version, **kwargs) -> None:
            created_kwargs.append(kwargs)

        def username_pw_set(self, *_args) -> None:
            pass

        def connect_async(self, *_args, **_kwargs) -> None:
            pass

        def loop_start(self) -> None:
            self.on_connect(self, None, None, 0)

        def subscribe(self, _topic) -> None:
            pass

        def loop_stop(self) -> None:
            pass

        def disconnect(self) -> None:
            pass

    monkeypatch.setattr("custom_components.yolocal.api.mqtt.mqtt.Client", FakePahoClient)
    client = YoLinkMQTTClient("hub.local", "net", "client", "token")

    async def connect_and_close() -> None:
        await client.connect()
        await client.disconnect()

    asyncio.run(connect_and_close())
    assert created_kwargs == [{"reconnect_on_failure": False}]


def test_mqtt_connect_rejects_immediate_disconnect(monkeypatch) -> None:
    """A dropped connection must not be registered as a live MQTT client."""

    class FakePahoClient:
        def __init__(self, *_args, **_kwargs) -> None:
            pass

        def username_pw_set(self, *_args) -> None:
            pass

        def connect_async(self, *_args, **_kwargs) -> None:
            pass

        def loop_start(self) -> None:
            self.on_connect(self, None, None, 0)
            self.on_disconnect(self, None, None, "Connection lost")

        def subscribe(self, _topic) -> None:
            pass

        def loop_stop(self) -> None:
            pass

        def disconnect(self) -> None:
            pass

    monkeypatch.setattr("custom_components.yolocal.api.mqtt.mqtt.Client", FakePahoClient)
    client = YoLinkMQTTClient("hub.local", "net", "client", "token")

    async def connect_and_close() -> None:
        try:
            await client.connect()
        except ConnectionError:
            pass
        else:
            raise AssertionError("a disconnected client was accepted")
        finally:
            await client.disconnect()

    asyncio.run(connect_and_close())


def test_mqtt_disconnect_bounds_blocking_loop_stop(monkeypatch, caplog) -> None:
    """A wedged paho thread must not hold MQTT disconnect open forever."""
    release = threading.Event()

    class BlockingPahoClient:
        def __init__(self, *_args, **_kwargs) -> None:
            pass

        def username_pw_set(self, *_args) -> None:
            pass

        def connect_async(self, *_args, **_kwargs) -> None:
            pass

        def loop_start(self) -> None:
            self.on_connect(self, None, None, 0)

        def subscribe(self, _topic) -> None:
            pass

        def loop_stop(self) -> None:
            release.wait(timeout=2)

        def disconnect(self) -> None:
            pass

    monkeypatch.setattr(
        "custom_components.yolocal.api.mqtt.mqtt.Client", BlockingPahoClient
    )
    monkeypatch.setattr(
        "custom_components.yolocal.api.mqtt._LOOP_STOP_TIMEOUT_SECONDS", 0.05
    )
    client = YoLinkMQTTClient("hub.local", "net", "client", "token")

    async def connect_and_close() -> None:
        await client.connect()
        await client.disconnect()
        release.set()

    with caplog.at_level(logging.WARNING, logger="custom_components.yolocal.api.mqtt"):
        asyncio.run(connect_and_close())

    release.set()
    assert "did not stop" in caplog.text


def test_shutdown_closes_retired_mqtt_client() -> None:
    """A client awaiting reconnect must still be closed on HA shutdown."""
    coordinator = make_coordinator()
    retired = FakeMqttClient()
    active = FakeMqttClient()
    coordinator._mqtt_clients = {
        "ethernet.local": retired,
        "wifi.local": active,
    }
    coordinator._session = SimpleNamespace(close=lambda: asyncio.sleep(0))

    coordinator._on_mqtt_disconnect("ethernet.local", retired)
    coordinator.hass._scheduled_coroutines.pop().close()
    asyncio.run(coordinator.async_shutdown())

    assert retired.disconnect_calls == 1
    assert active.disconnect_calls == 1



def test_shutdown_names_failing_mqtt_client_and_keeps_disconnecting_others(
    caplog,
) -> None:
    """A failed broker join is logged with its host and must not skip the rest."""
    coordinator = make_coordinator()
    failing = FakeMqttClient(host="ethernet.local", fail_disconnect=True)
    healthy = FakeMqttClient(host="wifi.local")
    coordinator._mqtt_clients = {"ethernet.local": failing, "wifi.local": healthy}
    coordinator._session = SimpleNamespace(close=lambda: asyncio.sleep(0))

    with caplog.at_level(
        logging.WARNING, logger="custom_components.yolocal.coordinator"
    ):
        asyncio.run(coordinator.async_shutdown())

    assert failing.disconnect_calls == 1
    assert healthy.disconnect_calls == 1
    assert "ethernet.local" in caplog.text


def test_stale_mqtt_client_disconnect_does_not_evict_live_client() -> None:
    """A replaced client's late disconnect must not drop its replacement."""
    coordinator = make_coordinator()
    stale_client = FakeMqttClient()
    live_client = FakeMqttClient()
    coordinator._mqtt_clients = {"127.0.0.1": live_client}

    coordinator._on_mqtt_disconnect("127.0.0.1", stale_client)

    assert coordinator._mqtt_clients == {"127.0.0.1": live_client}
    assert coordinator.hass._scheduled_coroutines == []
    assert live_client.disconnect_calls == 0


def test_mqtt_auth_refusal_invalidates_host_token(monkeypatch) -> None:
    """A refused MQTT login should drop that host's cached token."""
    coordinator = make_coordinator()
    invalidated: list[str] = []

    async def get_token_for_host(host: str) -> str:
        return f"token-for-{host}"

    coordinator._token_manager = SimpleNamespace(
        client_id="client",
        get_token_for_host=get_token_for_host,
        invalidate_token=invalidated.append,
    )

    class RefusingClient:
        def __init__(self, **_kwargs) -> None:
            self.disconnected = False

        def subscribe(self, _callback) -> None:
            return None

        def on_disconnect(self, _callback) -> None:
            return None

        async def connect(self) -> None:
            raise MQTTAuthError("refused")

        async def disconnect(self) -> None:
            self.disconnected = True

    monkeypatch.setattr(
        "custom_components.yolocal.coordinator.YoLinkMQTTClient",
        RefusingClient,
    )

    try:
        asyncio.run(coordinator._connect_mqtt_host("wifi.local"))
    except MQTTAuthError:
        pass
    else:
        raise AssertionError("expected MQTTAuthError")

    assert invalidated == ["wifi.local"]
    assert "wifi.local" not in coordinator._mqtt_clients


def _mqtt_client_for_test() -> YoLinkMQTTClient:
    client = YoLinkMQTTClient(
        host="hub.local", net_id="net", client_id="client", access_token="token"
    )
    client._loop = None
    return client


_PAHO = SimpleNamespace(subscribe=lambda *_args, **_kwargs: None)


def test_mqtt_client_notifies_one_lost_session_once() -> None:
    """A dropped session is reported once; later paho callbacks are ignored."""
    client = _mqtt_client_for_test()
    notified: list[None] = []
    client.on_disconnect(lambda: notified.append(None))

    client._on_connect(_PAHO, None, None, 0)
    client._on_disconnect(None, None, None, "Normal disconnection")
    client._on_disconnect(None, None, None, "Unspecified error")

    assert len(notified) == 1


def test_mqtt_client_refused_connect_is_not_reported_as_disconnect() -> None:
    """A refused login fails connect() instead of triggering a reconnect storm."""
    client = _mqtt_client_for_test()
    notified: list[None] = []
    client.on_disconnect(lambda: notified.append(None))

    client._on_connect(_PAHO, None, None, 5)
    client._on_disconnect(None, None, None, "Unspecified error")

    assert notified == []
    assert isinstance(client._connect_error, MQTTAuthError)


def test_mqtt_client_intentional_disconnect_is_not_reported() -> None:
    """Stopping a client ourselves must not schedule a reconnect."""
    client = _mqtt_client_for_test()
    notified: list[None] = []
    client.on_disconnect(lambda: notified.append(None))

    client._on_connect(_PAHO, None, None, 0)
    asyncio.run(client.disconnect())
    client._on_disconnect(None, None, None, "Normal disconnection")

    assert notified == []


def test_mqtt_connect_raises_auth_error_on_refused_login(monkeypatch) -> None:
    """A refused login fails connect() fast with MQTTAuthError."""
    import paho.mqtt.client as paho_client

    created: list[dict] = []

    class RecordingClient(paho_client.Client):
        def __init__(self, *args, **kwargs) -> None:
            created.append(kwargs)
            super().__init__(*args, **kwargs)

        def loop_start(self) -> None:
            # Simulate the hub refusing the login.
            client._on_connect(self, None, None, 5)

    monkeypatch.setattr(paho_client, "Client", RecordingClient)
    client = YoLinkMQTTClient(
        host="hub.local", net_id="net", client_id="client", access_token="token"
    )

    try:
        asyncio.run(client.connect())
    except MQTTAuthError:
        pass
    else:
        raise AssertionError("expected MQTTAuthError")

    assert created[0]["reconnect_on_failure"] is False

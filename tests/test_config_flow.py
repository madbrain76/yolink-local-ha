"""Setup and reconfiguration of the hub connection."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

import custom_components.yolocal as yolocal_module
import custom_components.yolocal.config_flow as config_flow_module
from custom_components.yolocal.hub_config import configured_hosts


class FakeClosableSession:
    """Minimal aiohttp session returned by config flow tests."""

    async def close(self) -> None:
        """Close the fake session."""
        return


@pytest.mark.parametrize(
    ("secondary_data", "expected"),
    [
        ({}, ["primary.local"]),
        ({"secondary_hub_ip": ""}, ["primary.local"]),
        ({"secondary_hub_ip": "secondary.local"}, ["primary.local", "secondary.local"]),
    ],
)
def test_configured_hosts_keeps_primary_first(
    secondary_data: dict[str, str], expected: list[str]
) -> None:
    """Setup and reconfigure use the same order and omit an empty secondary."""
    assert configured_hosts({"hub_ip": "primary.local", **secondary_data}) == expected


def test_config_flow_entry_title_lists_configured_hosts(monkeypatch) -> None:
    """Initial config entry title should include both hosts when configured."""

    async def fake_create_client(**_kwargs):
        return object(), object(), FakeClosableSession()

    monkeypatch.setattr(config_flow_module, "create_client", fake_create_client)
    flow = config_flow_module.YoLocalConfigFlow()

    result = asyncio.run(
        flow.async_step_user(
            {
                "hub_ip": "primary.local",
                "secondary_hub_ip": "secondary.local",
                "client_id": "client",
                "client_secret": "secret",
                "net_id": "net",
            }
        )
    )

    assert result["title"] == "Yolink local (primary.local, secondary.local)"


def test_setup_entry_updates_stale_title_with_secondary_host(monkeypatch) -> None:
    """Setup should normalize an existing entry title to include both hosts."""
    entry_updates: list[dict[str, object]] = []

    class FakeCoordinator:
        async def async_config_entry_first_refresh(self) -> None:
            return None

        def async_register_hub_device(self) -> None:
            pass

        def async_add_listener(self, _listener):
            return lambda: None

    async def fake_create_coordinator(**_kwargs):
        return FakeCoordinator()

    async def fake_forward_entry_setups(_entry, _platforms) -> None:
        return None

    def fake_update_entry(_entry, **kwargs) -> None:
        entry_updates.append(kwargs)

    monkeypatch.setattr(yolocal_module, "create_coordinator", fake_create_coordinator)
    hass = SimpleNamespace(
        data={},
        config_entries=SimpleNamespace(
            async_forward_entry_setups=fake_forward_entry_setups,
            async_update_entry=fake_update_entry,
        ),
    )
    entry = SimpleNamespace(
        entry_id="entry",
        title="YoLink Hub (primary.local)",
        async_on_unload=lambda _callback: None,
        data={
            "hub_ip": "primary.local",
            "secondary_hub_ip": "secondary.local",
            "client_id": "client",
            "client_secret": "secret",
            "net_id": "net",
        },
        options={"secondary_hub_ip": "legacy-secondary.local"},
    )

    assert asyncio.run(yolocal_module.async_setup_entry(hass, entry)) is True
    assert entry_updates == [
        {
            "title": "Yolink local (primary.local, secondary.local)",
            "options": {},
        }
    ]


def test_reconfigure_updates_hub_hosts(monkeypatch) -> None:
    """Reconfigure should update primary and secondary hub hosts."""
    calls: list[dict[str, object]] = []

    async def fake_create_client(**kwargs):
        calls.append(kwargs)
        return object(), object(), FakeClosableSession()

    monkeypatch.setattr(config_flow_module, "create_client", fake_create_client)
    flow = config_flow_module.YoLocalConfigFlow()
    flow._reconfigure_entry = SimpleNamespace(
        data={
            "hub_ip": "primary.local",
            "client_id": "client",
            "client_secret": "secret",
            "net_id": "net",
        }
    )

    result = asyncio.run(
        flow.async_step_reconfigure(
            {
                "hub_ip": "new-primary.local",
                "secondary_hub_ip": "secondary.local",
                "client_id": "new-client",
                "client_secret": "new-secret",
                "net_id": "new-net",
            }
        )
    )

    assert result["type"] == "abort"
    assert result["reason"] == "reconfigure_successful"
    assert result["title"] == "Yolink local (new-primary.local, secondary.local)"
    assert result["data"]["hub_ip"] == "new-primary.local"
    assert result["data"]["secondary_hub_ip"] == "secondary.local"
    assert result["data"]["client_id"] == "new-client"
    assert result["data"]["client_secret"] == "new-secret"
    assert result["data"]["net_id"] == "new-net"
    assert [call["host"] for call in calls] == [
        "new-primary.local",
        "secondary.local",
    ]
    assert [call["hosts"] for call in calls] == [
        ["new-primary.local"],
        ["secondary.local"],
    ]
    assert calls[0]["client_id"] == "new-client"
    assert calls[0]["client_secret"] == "new-secret"


def test_reconfigure_removes_empty_secondary_host(monkeypatch) -> None:
    """Reconfigure should remove a cleared secondary host."""
    calls: list[dict[str, object]] = []

    async def fake_create_client(**kwargs):
        calls.append(kwargs)
        return object(), object(), FakeClosableSession()

    monkeypatch.setattr(config_flow_module, "create_client", fake_create_client)
    flow = config_flow_module.YoLocalConfigFlow()
    flow._reconfigure_entry = SimpleNamespace(
        data={
            "hub_ip": "primary.local",
            "secondary_hub_ip": "old-secondary.local",
            "client_id": "client",
            "client_secret": "secret",
            "net_id": "net",
        }
    )

    result = asyncio.run(
        flow.async_step_reconfigure(
            {
                "hub_ip": "primary.local",
                "secondary_hub_ip": "  ",
                "client_id": "client",
                "client_secret": "secret",
                "net_id": "net",
            }
        )
    )

    assert result["data"]["hub_ip"] == "primary.local"
    assert result["title"] == "Yolink local (primary.local)"
    assert result["options"] == {}
    assert "secondary_hub_ip" not in result["data"]
    assert [call["hosts"] for call in calls] == [["primary.local"]]


def test_reconfigure_requires_secondary_host_connectivity(monkeypatch) -> None:
    """Reconfigure should fail if a configured secondary host cannot be reached."""
    calls: list[dict[str, object]] = []

    async def fake_create_client(**kwargs):
        calls.append(kwargs)
        if kwargs["host"] == "secondary.local":
            raise OSError("secondary unavailable")
        return object(), object(), FakeClosableSession()

    monkeypatch.setattr(config_flow_module, "create_client", fake_create_client)
    flow = config_flow_module.YoLocalConfigFlow()
    flow._reconfigure_entry = SimpleNamespace(
        data={
            "hub_ip": "primary.local",
            "secondary_hub_ip": "old-secondary.local",
            "client_id": "client",
            "client_secret": "secret",
            "net_id": "net",
        }
    )

    result = asyncio.run(
        flow.async_step_reconfigure(
            {
                "hub_ip": "primary.local",
                "secondary_hub_ip": "secondary.local",
                "client_id": "client",
                "client_secret": "secret",
                "net_id": "net",
            }
        )
    )

    assert result["type"] == "form"
    assert result["errors"] == {"base": "cannot_connect"}
    assert [call["hosts"] for call in calls] == [
        ["primary.local"],
        ["secondary.local"],
    ]


def test_reconfigure_form_uses_suggested_values_not_defaults() -> None:
    """Reconfigure optional fields should be clearable in the HA UI."""
    flow = config_flow_module.YoLocalConfigFlow()
    flow._reconfigure_entry = SimpleNamespace(
        data={
            "hub_ip": "primary.local",
            "secondary_hub_ip": "old-secondary.local",
            "client_id": "client",
            "client_secret": "secret",
            "net_id": "net",
        }
    )

    result = asyncio.run(flow.async_step_reconfigure())
    schema = result["data_schema"].schema

    assert {key.key: key.default for key in schema} == {
        "hub_ip": None,
        "secondary_hub_ip": None,
        "client_id": None,
        "client_secret": None,
        "net_id": None,
    }

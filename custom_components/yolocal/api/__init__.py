"""YoLink Local API client library.

This module contains pure Python code for communicating with the YoLink
Local Hub. It has no Home Assistant dependencies.
"""

from .auth import AuthenticationError, TokenManager
from .client import (
    ApiError,
    HubClock,
    YoLinkClient,
    create_client,
    create_session,
    notify_requests,
)
from .device import Device
from .mqtt import DeviceEvent, MQTTAuthError, YoLinkMQTTClient

__all__ = [
    "ApiError",
    "AuthenticationError",
    "Device",
    "DeviceEvent",
    "HubClock",
    "MQTTAuthError",
    "TokenManager",
    "YoLinkClient",
    "YoLinkMQTTClient",
    "create_client",
    "create_session",
    "notify_requests",
]

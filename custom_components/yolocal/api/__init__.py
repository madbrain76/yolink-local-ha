"""YoLink Local API client library.

This module contains pure Python code for communicating with the YoLink
Local Hub. It has no Home Assistant dependencies.
"""

from .auth import AuthenticationError, TokenManager
from .client import ApiError, YoLinkClient, create_client, notify_requests
from .device import Device
from .mqtt import DeviceEvent, MQTTAuthError, YoLinkMQTTClient

__all__ = [
    "ApiError",
    "AuthenticationError",
    "Device",
    "DeviceEvent",
    "MQTTAuthError",
    "TokenManager",
    "YoLinkClient",
    "YoLinkMQTTClient",
    "create_client",
    "notify_requests",
]

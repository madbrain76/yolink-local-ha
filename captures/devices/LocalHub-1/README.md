# LocalHub-1 (YS1606-UC)

Read-only Local API observations on 2026-12-29 from the maintainer's two configured
hub endpoints. Both endpoints answered Home.getDeviceList and returned the same
110 end devices. No Hub entry or hub device token appeared in that list.

- `outlet_get_state.json` is a sanitized subset of a successful YS6614-UC
  Outlet.getState response, preserving the relay state and the full loraInfo
  object. The gateway ID has a synthetic 16-digit hexadecimal alias that
  preserves the observed 1606 model code; the outlet ID is also aliased.
  The response reported one gateway.
- `Hub.getState` for the observed gateway ID returned `000103` (Token is invalid)
  without a hub device token. `Hub.getGeneralInfo` and `Hub.getNetworkInfo`
  returned `010203` (method unsupported).

The gateway ID is evidence of the LoRa gateway/device ID, not an independent
reading of the printed serial label. If multiple YS1606 gateway IDs are
observed, the integration does not choose one. Firmware, hardware revision,
MAC address, and uptime were not available through these calls.

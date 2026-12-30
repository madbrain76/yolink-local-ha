# Change history

## 0.5.10 (2026-12-29)

Changes since the [0.5.9 release](https://github.com/madbrain76/yolink-local-ha/releases/tag/0.5.9).

### Devices and diagnostics

- Add a toggle button for YS4906-UC garage door controllers. Each press sends
  a single relay pulse, with overlapping presses and automatic retries prevented (#17).
- Add YS7616-UC and YS7618-UC LockV2 support, including lock control, activity
  events, model-specific door and doorbell entities, settings, and user and
  credential management. Improve state ordering, contact tracking and
  confirmation of credential and setting changes (#15).
- Add YS3604-UC FlexFob and YS3614-UC Mini FlexFob support with short- and
  long-press device triggers, bus events, and event entities. Deduplicate
  presses across hub interfaces and reconnects (#23).
- Fix parsing of the YS5009-UC water meter's wrapped HTTP state (#26).
- Fix outlet power updates from HTTP after earlier MQTT reports (#27). Add an
  energy sensor using the outlet's cumulative energy counter (#28).
- Correct YS5018-UC FlowSmart meter and usage conversions for the configured
  measurement unit. Preserve accumulated volume across upgrades and unit
  changes, and retire unsupported meter entities (#21).
- Add model-specific YS5018-UC flow, volume, duration, temperature and reminder
  alarms (#24), and a flow-rate sensor for the confirmed meter configuration (#29).
- Report captured wet and dry leak sensor states accurately. Show valve leak
  alarms as moisture sensors in Home Assistant (#30).
- Add signal-strength readings for every device and a temperature sensor for
  the YS5018-UC. Normalize LoRa metadata across HTTP and MQTT and preserve
  newer LockV2 signal reports (#31).
- Expose the YoLink Local Hub as a separate Home Assistant device. Its model and
  device-registry serial number are derived from the observed YS1606 gateway ID
  when a single gateway is identified. End devices remain listed independently.
- Add hub diagnostics for the network ID, configured hosts and resolved IP
  addresses, active API endpoint, HTTP and MQTT connectivity, API response
  times, and last communication timestamps. Registered, available and
  unavailable device counts use the integration's existing availability rules.
  The inactive endpoint is checked periodically without triggering failover.
- Rename the integration entry to `Yolink local`, retaining the configured
  hostnames and existing configuration entry, device and entity identifiers.
- Enable every signal-strength sensor once the Local Hub reports a valid signal
  reading from any device. On upgrade, automatically enable signal sensors that
  were disabled by the integration, while respecting user-disabled entities and
  the integration's setting for enabling newly added entities. Tested on Local
  Hub firmware `060B` on December 29, 2026. All 110 devices returned valid
  readings, ranging from −87 to −21 dBm.

### Reliability and maintenance

- Run MQTT reconnects in the background so an unreachable hub cannot block
  Home Assistant startup (#16).
- Reject HTTP redirects from the device API to prevent unintended command replay.
- Share configuration handling between initial setup and reconfiguration,
  correct retired battery entity cleanup, and support sensor setup with an empty inventory.
- Require Home Assistant 2025.10.0 or later.
- Split the test suite by behavior, add captured-payload sanitization and
  diagnostic tooling, and document contribution and review requirements.

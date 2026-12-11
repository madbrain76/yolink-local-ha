# LockV2-1: YS7616-UC

YoLink smart lock, API type `LockV2`, model YS7616-UC
(`YOLINK_LOCKV2_7616_SERIAL`). Captured 2026-11-18 with
`tests/capture_yolink_payloads.py` through the YoLink Local Hub API, then
sanitized. The numbers are the capture's MQTT sequence; gaps are other
devices' traffic or repeats that were left out.

Each `mqtt_NNNN.json` holds one MQTT report. The matching
`http_after_mqtt_NNNN.json` holds that report plus the HTTP `getState` read
the capture script made right after it.

| Order | Files | What was exercised |
|---|---|---|
| 1 | `http_initial.json` | Baseline `getState`: locked, settings in `attributes` |
| 2 | `mqtt_0011` | MQTT `getState` reply; last alert `UnLockFailed` (Fingerprint) |
| 3 | `mqtt_0012` | `setState` echo: unlocked from the app |
| 4 | `mqtt_0013` | MQTT `getState` reply: unlocked, door open |
| 5 | `mqtt_0018` | `setState` echo: locked from the app |
| 6 | `mqtt_0037` | `Alert` Unlock, source Mechanism (key/thumb turn) |
| 7 | `mqtt_0038` | `Alert` Lock, source Automatic (auto-lock) |
| 8 | `mqtt_0046` | `Alert` Unlock, source Fingerprint |
| 9 | `mqtt_0064` | `Alert` Unlock, source Password (keypad) |
| 10 | `mqtt_0065` | `Alert` Lock, source Manual |

`getState` replies over MQTT carry no `reportAt`; the hub's envelope `time`
is the only ordering signal.

`device_list.json` is this lock's `Home.getDeviceList` entry (2026-12-11), with
the token and `appEui` redacted. The entry has no model field.

Captured separately on this lock:

- `at_lock/`: operation by hand and a Doorbell press (2026-12-11)

# LockV2-2: YS7618-UC

YoLink smart lock, API type `LockV2`, model YS7618-UC
(`YOLINK_LOCKV2_7618_SERIAL`), with a built-in door sensor. Captured
2026-11-18 with `tests/capture_yolink_payloads.py` through the YoLink Local
Hub API, then sanitized. The numbers are the capture's MQTT sequence; gaps
are other devices' traffic or repeats that were left out.

Each `mqtt_NNNN.json` holds one MQTT report. The matching
`http_after_mqtt_NNNN.json` holds that report plus the HTTP `getState` read
the capture script made right after it.

| Order | Files | What was exercised |
|---|---|---|
| 1 | `http_initial.json` | Baseline `getState`: locked, door closed, settings in `attributes` |
| 2 | `mqtt_0001` | MQTT `getState` reply; last alert `UnLockFailed` (Fingerprint) |
| 3 | `mqtt_0002` | `setState` echo: unlocked from the app |
| 4 | `mqtt_0003` | MQTT `getState` reply: unlocked, door closed |
| 5 | `mqtt_0006` | `setState` echo: locked from the app |
| 6 | `mqtt_0066` | `Alert` Unlock, source Mechanism |
| 7 | `mqtt_0071` | `Alert` Lock, source Manual |
| 8 | `mqtt_0075` | `Alert` Unlock, source LocalPassword (keypad); reports `lock` only, no `door` |

Exchanges captured separately on this lock, each with its own README:

- `temporary_code/`: add and delete of a time-range temporary code (2026-11-29)
- `user_pin/`: add and delete of a second PIN on an existing user (2026-11-29)
- `set_attributes/`: a settings write, its confirming readback, and the restore (2026-11-30)
- `at_lock/`: operation by hand (2026-12-11); this model has no doorbell button

`device_list.json` is this lock's `Home.getDeviceList` entry (2026-12-11), with
the token and `appEui` redacted. The entry has no model field.

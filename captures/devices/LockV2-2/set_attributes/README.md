# LockV2 setAttributes: write, confirm, restore (2026-11-30)

Model: YS7618-UC (LockV2-2). Files are numbered in the order they were sent
or received; the table gives each one's hub time. Device IDs, tokens, the net
ID, the gateway ID and the hub address are redacted.

`soundLevel` was changed from 1 to 2, confirmed by reading it back, then
restored to 1 and confirmed again, through the hub's local API.

| File | Hub time | What happened |
|---|---|---|
| 01 | …290690 | HTTP `getState`: `soundLevel` 1 (settings are in `data.attributes`, beside `data.state`) |
| 06 | …290693 | MQTT `getState` echo of that read |
| 02 | …291383 | HTTP `setAttributes` `{"soundLevel": 2}`: 000000, reply carries all settings with `soundLevel` 2 |
| 07 | …291385 | MQTT `LockV2.setAttributes`: same settings |
| 08 | …292117 | MQTT `LockV2.Report`: full state with `soundLevel` 2; repeats the last alert (`UnLockFailed`, Fingerprint) |
| 03 | …292686 | HTTP `getState` readback: `soundLevel` 2, confirming the write |
| 09 | …292687 | MQTT `getState` echo of that readback |
| 04 | …293450 | HTTP `setAttributes` `{"soundLevel": 1}` (restore): 000000 |
| 10 | …293453 | MQTT `LockV2.setAttributes`: `soundLevel` 1 |
| 11 | …294185 | MQTT `LockV2.Report`: `soundLevel` 1 |
| 05 | …294739 | HTTP `getState` readback: `soundLevel` 1, restore confirmed |
| 12 | …294740 | MQTT `getState` echo of that readback |

Findings:

- The integration confirms a settings change only from a fresh `getState`
  readback (03, 05), not from the `setAttributes` reply (02, 04).
- The `Report` after a settings change repeats the lock's last alert. It is
  not a new alert: Activity fires nothing for it (regression test
  `test_settings_report_repeating_the_last_alert_fires_nothing`).

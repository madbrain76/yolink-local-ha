# SmartRemoter-1: YS3614-UC

YoLink Mini FlexFob, a two-button remote, API type `SmartRemoter`, model
YS3614-UC (`YOLINK_MYNEWDEV_SERIAL`). Captured with
`tests/capture_yolink_payloads.py` through the YoLink Local Hub API, then
sanitized. Button 1 is the top button.

Each `mqtt_NNNN.json` holds one MQTT report. The matching
`http_after_mqtt_NNNN.json` holds that report plus the HTTP `getState` read
the capture script made right after it.

| Order | Files | What was exercised |
|---|---|---|
| 1 | `device_list.json` | `Home.getDeviceList` entry for the remote |
| 2 | `http_initial.json` | Baseline `getState`: `state.event` holds the last press made before the capture (button 1, `Press`) |
| 3 | `mqtt_0001`, `http_after_mqtt_0001` | `StatusChange`: button 1 short press (`keyMask: 1`, `Press`) |
| 4 | `mqtt_0002`, `http_after_mqtt_0002` | `StatusChange`: button 2 short press (`keyMask: 2`, `Press`) |
| 5 | `mqtt_0003`, `http_after_mqtt_0003` | `StatusChange`: button 1 long press (`keyMask: 1`, `LongPress`) |
| 6 | `mqtt_0004`, `http_after_mqtt_0004` | `StatusChange`: button 2 long press (`keyMask: 2`, `LongPress`) |
| 7 | `mqtt_0005` | `Report`: periodic check-in with no button pressed, repeating the last press (`keyMask: 2`, `Press`) |

Files 2-6 come from one capture on 2026-11-22. `mqtt_0005` comes from a
separate five-hour capture on 2026-11-23 in which no button was pressed. It
was renumbered to follow the others; it has no matching HTTP read.

Observed behavior:

- Every press arrived as one `SmartRemoter.StatusChange` report.
- The remote also sends a `SmartRemoter.Report` roughly every four hours,
  and that report repeats the last press. `getState` always returns the last
  press too. Neither is a new press, so neither should fire an event.

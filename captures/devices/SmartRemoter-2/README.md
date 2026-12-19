# SmartRemoter-2: YS3604-UC

YoLink FlexFob, a four-button remote, API type `SmartRemoter`, model
YS3604-UC (`YOLINK_REMOTE_3604_SERIAL`). The model is printed on the label on
the back of the fob. The buttons are numbered on the fob, 1 at the top and 4
at the bottom. Captured with `tests/capture_yolink_payloads.py` through
the YoLink Local Hub API, then sanitized.

Each `mqtt_NNNN.json` holds one MQTT report. The matching
`http_after_mqtt_NNNN.json` holds that report plus the HTTP `getState` read
the capture script made right after it.

| Order | Files | What was exercised |
|---|---|---|
| 1 | `device_list.json` | `Home.getDeviceList` entry for the remote |
| 2 | `http_initial.json` | Baseline `getState`: `state.event` holds the last press made before the capture (button 4, `LongPress`) |
| 3 | `mqtt_0001`, `http_after_mqtt_0001` | `StatusChange`: button 1 short press (`keyMask: 1`, `Press`) |
| 4 | `mqtt_0002`, `http_after_mqtt_0002` | `StatusChange`: button 2 short press (`keyMask: 2`, `Press`) |
| 5 | `mqtt_0003`, `http_after_mqtt_0003` | `StatusChange`: button 3 short press (`keyMask: 4`, `Press`) |
| 6 | `mqtt_0004`, `http_after_mqtt_0004` | `StatusChange`: button 4 short press (`keyMask: 8`, `Press`) |
| 7 | `mqtt_0005`, `http_after_mqtt_0005` | `StatusChange`: button 1 long press (`keyMask: 1`, `LongPress`) |
| 8 | `mqtt_0006`, `http_after_mqtt_0006` | `StatusChange`: button 2 long press (`keyMask: 2`, `LongPress`) |
| 9 | `mqtt_0007`, `http_after_mqtt_0007` | `StatusChange`: button 3 long press (`keyMask: 4`, `LongPress`) |
| 10 | `mqtt_0008`, `http_after_mqtt_0008` | `StatusChange`: button 4 long press (`keyMask: 8`, `LongPress`) |

All files come from one five-minute capture on 2026-12-19.

Observed behavior:

- Every press arrived as one `SmartRemoter.StatusChange` report.
- `keyMask` is a bitmask: buttons 1-4 report 1, 2, 4 and 8. This is what
  YoLink's Local API documents, and it matches the YS3614-UC captures in
  `SmartRemoter-1` for buttons 1 and 2.
- The reports carry the same fields as the YS3614-UC's.

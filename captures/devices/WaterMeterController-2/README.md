# WaterMeterController-2: YS5018-UC FlowSmart All-in-One

Model YS5018-UC (reported by `tests/list_yolink_devices.py`; `appEui` is redacted here), device firmware `1816`, YoLink Local Hub YS1606-UC. Read-only captures from `tests/capture_yolink_payloads.py`: no valve command was sent, and no alarm was triggered or observed. Two sessions:

- **Session A** (2026-12-01): device list entry and a successful HTTP `getState`.
- **Session B** (2026-12-09, 900 s, `YOLINK_WATER_5018_SERIAL`): a faucet was run twice, briefly. The script named the device `WaterMeterController-1`; it is renamed to `WaterMeterController-2` in every file here because `WaterMeterController-1` is the YS5009-UC capture.

Files, in order:

1. `device_list_entry.json` (A): the `Home.getDeviceList` entry (`type` is `WaterMeterController`).
2. `http_initial.json` (A): a successful HTTP `WaterMeterController.getState`.
3. `mqtt_0001.json` (B): baseline, a full `WaterMeterController.getState` result published on the report topic. `state.meter` 2598633, `waterFlowing` false, `recentUsage.amount` 16, `dailyUsage` 4610. At the same moment the YoLink cloud integration showed this meter as 68,648.62 gal = 259,863.3 L, which is `2598633 / meterStepFactor (10)` in liters (`meterUnit` 3).
4. `mqtt_0002.json` (B): first run starts. `Report` with `waterFlowing` true and `flowRate` 0.
5. `mqtt_0003.json` (B): about 2 s later, `Report` with `flowRate` 32.
6. `mqtt_0004.json` (B): first run stops, about 29 s after it started. `waterFlowing` false, `state.meter` 2598644 (+11), `recentUsage.amount` 11, `dailyUsage` 4621.
7. `mqtt_0006.json` (B): second run, `Report` with `waterFlowing` true and `flowRate` 29.
8. `http_after_mqtt_0006.json` (B): the HTTP `getState` read right after it, with the same values.
9. `mqtt_0010.json` (B): second run stops. `state.meter` 2598664 (+20 since `mqtt_0004`), `recentUsage.amount` 20, `dailyUsage` 4641. The YoLink cloud integration then showed 68,649.44 gal = 259,866.4 L.

What the captures show:

- **Units:** `meterStepFactor` 10 is steps per unit on this model. `state.meter` / 10 is liters, matching the YoLink cloud integration at both points of session B (and session A: 2545096 → 254,509.6 L, shown there as 67,234 gal).
- **Usage counts the same raw steps as the meter.** `recentUsage.amount` is the raw step count of the last flow run (11, then 20). `dailyUsage` is a bare integer, not the `{amount, times}` object the YS5009-UC sends, and it rose step for step with `state.meter` (4610 → 4641 while the meter rose 31 steps).
- **Every `Report` is a full payload.** All of them carry `attributes` (including `meterUnit` and `meterStepFactor`), the whole `alarm` object, `recentUsage` and `dailyUsage`. No partial report was seen.
- `flowRate` units are not confirmed. By meter count the two runs averaged about 2.3 and 2.4 L/min.
- `devNetType` is `D`. The YS5009-UC in `WaterMeterController-1` is `A`.
- **Not captured:** alarm transitions and valve commands.
- **Refused reads:** during session B, Home Assistant's own integration was polling the hub. 10 of the script's 13 HTTP reads came back `000201` (Cannot connect to the device) or `020104` (Device is busy), so only the successful pair is included. The hub answers live reads for this device one at a time.

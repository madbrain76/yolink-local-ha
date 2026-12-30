# WaterMeterController-2: YS5018-UC FlowSmart All-in-One

Model YS5018-UC (reported by `tests/list_yolink_devices.py`; `appEui` is redacted here), device firmware `1816`, YoLink Local Hub YS1606-UC. Read-only captures from `tests/capture_yolink_payloads.py`: no valve command was sent, and no alarm was triggered or observed. Sessions A and B; session C is under [Flow rate check](#flow-rate-check):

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
- `flowRate` counts 0.1 L/min with this setup (`meterUnit` 3, `meterStepFactor` 10), so 32 is 3.2 L/min. Whether it follows another unit or step factor is not known. These two short runs averaged about 2.3 and 2.4 L/min by meter count, start and stop included. Two later checks on the same meter settled the unit; see [Flow rate check](#flow-rate-check).
- `devNetType` is `D`. The YS5009-UC in `WaterMeterController-1` is `A`.
- **Not captured:** alarm transitions and valve commands.
- **Refused reads:** during session B, Home Assistant's own integration was polling the hub. 10 of the script's 13 HTTP reads came back `000201` (Cannot connect to the device) or `020104` (Device is busy), so only the successful pair is included. The hub answers live reads for this device one at a time.

## Flow rate check

### Session C: a steady run, with captures

`flow_run/` (2026-12-27): five consecutive messages for this device, about 12 minutes of steady flow with its start and stop. A passive listener on the report topic recorded them; the two `getState` messages are the hub's MQTT copies of Home Assistant's own polls, so there are no HTTP captures for this session. `meterStepFactor` is 10 and `meterUnit` 3 in all five.

| File | Seconds | Event | `meter` | `flowRate` | `waterFlowing` | `Flow rate` in Home Assistant |
| --- | --- | --- | --- | --- | --- | --- |
| `mqtt_0001.json` | 0.0 | Report | 2710012 | 0 | true | 0 |
| `mqtt_0002.json` | 0.8 | Report | 2710012 | 76 | true | 7.6 L/min |
| `mqtt_0003.json` | 155.6 | getState | 2710199 | 72 | true | 7.2 L/min |
| `mqtt_0004.json` | 456.2 | getState | 2710553 | 69 | true | 6.9 L/min |
| `mqtt_0005.json` | 718.8 | Report | 2710846 | 0 | false | 0 |

Read as steps per minute, the rates predict 191, 353 and 302 steps for the three intervals after `mqtt_0002.json`; `meter` rose 187, 354 and 293. That is 846 against 834 (83.4 L) over the run, or 1.4% too many, with the end of the flow included. As gallons per hour they would predict 534. The last column is the sensor's history for the same run, converted from gal/min, the unit it was set to show.

### 2026-12-21: two short runs

Values seen on the report topic on 2026-12-21 while water ran twice, with a `getState` read about every 10 s. Only these fields were recorded, so there are no capture files for it. `meterStepFactor` was 10 and `meterUnit` 3.

| Seconds | Event | `meter` | `flowRate` | `waterFlowing` |
| --- | --- | --- | --- | --- |
| 0.0 | Report | 2672740 | 0 | true |
| 0.8 | Report | 2672740 | 62 | true |
| 6.1 | getState | 2672746 | 55 | true |
| 33.2 | getState | 2672768 | 56 | true |
| 45.2 | getState | 2672776 | 26 | true |
| 51.4 | getState | 2672781 | 56 | true |
| 57.6 | getState | 2672786 | 56 | true |
| 69.6 | getState | 2672791 | 60 | true |
| 78.9 | Report | 2672791 | 0 | false |
| 81.6 | getState | 2672791 | 0 | false |
| 88.0 | Report | 2672797 | 0 | true |
| 88.8 | Report | 2672797 | 31 | true |
| 93.5 | getState | 2672802 | 31 | true |
| 105.5 | getState | 2672807 | 38 | true |
| 111.8 | Report | 2672807 | 0 | false |
| 117.5 | getState | 2672807 | 0 | false |

Read as steps per minute, the rates add up to about 58 steps between 0.8 s and 57.6 s and between 88.8 s and 105.5 s, where `meter` rose 56. As gallons per hour they would add up to about 36. The 60 at 69.6 s is left out: `meter` rose only 5 steps in the 12 s before it and then stopped, so the flow was already ending.

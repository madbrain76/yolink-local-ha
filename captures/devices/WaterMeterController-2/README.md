# WaterMeterController-2: YS5018-UC FlowSmart All-in-One

Model YS5018-UC (from the device's `appEui`, redacted here), device firmware `1816`, YoLink Local Hub YS1606-UC. Read-only captures; no valve command was sent.

1. `device_list_entry.json`: the `Home.getDeviceList` entry (`type` is `WaterMeterController`).
2. `http_initial.json`: a successful HTTP `WaterMeterController.getState`.

What the capture shows:

- `attributes.meterStepFactor` is `10` with `meterUnit` `3` (liters). On this model the factor is steps per unit, so `state.meter` 2545096 is 254,509.6 L. The YoLink cloud integration showed the same meter as 67,234 gal (254,509 L) at the time.
- `recentUsage.amount` and `dailyUsage` count the same raw steps: across two reads `state.meter` rose by exactly 1 while `recentUsage.amount` became `1` and `dailyUsage` went from `0` to `1`.
- `dailyUsage` is a bare integer, not the `{amount, times}` object that the YS5009-UC sends.
- `devNetType` is `D`. The YS5009-UC in `WaterMeterController-1` is `A`.
- No MQTT report was captured.

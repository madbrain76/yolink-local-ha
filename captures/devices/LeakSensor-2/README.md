# LeakSensor-2: YS7904-UC Water Leak Sensor 2

Model YS7904-UC (from the device label), device firmware `0475`, with the probe lead attached, on a YoLink Local Hub YS1606-UC. Device Mode is set to "Water Exhausted Monitor" in the YoLink app, which the hub reports as `sensorMode` `WaterPeak`. Captured on 2027-01-01 with `tests/capture_yolink_payloads.py` while the probe was lifted out of a water bowl and put back. The script named the device `LeakSensor-1`; it is renamed to `LeakSensor-2` here because `LeakSensor-1` is the YS7903-UC capture.

Files, in order:

1. `device_list_entry.json`: the `Home.getDeviceList` entry. It does not include a model.
2. `http_initial.json`: HTTP `LeakSensor.getState` with the probe in water, `state` `full`.
3. `mqtt_0001.json`: probe lifted out, `LeakSensor.Alert` with `state` `dry`.
4. `http_after_mqtt_0001.json`: the HTTP read right after it, also `dry`.
5. `mqtt_0002.json`: probe back in water 35 s later, `LeakSensor.StatusChange` with `state` `full`.
6. `http_after_mqtt_0002.json`: the HTTP read right after it, also `full`.

What the captures show:

- In this mode `state` is `full` with water at the probe and `dry` without, over both HTTP and MQTT. `alert` and `normal` were not seen.
- The `LeakSensor.Alert` event is sent when the water is gone, the opposite of `WaterLeak` mode.
- `supportChangeMode` is `true`. The YS7903-UC in `LeakSensor-1` reports `false`.
- Not captured: this model in `WaterLeak` mode.

# YoLink Local

[![hacs_badge](https://img.shields.io/badge/HACS-Custom-41BDF5.svg)](https://github.com/hacs/integration)

A Home Assistant integration for YoLink devices using the **Local API** - no cloud required.

This integration communicates directly with your YoLink Local Hub over your LAN using HTTP and MQTT, providing fast, reliable, and private control of your YoLink devices.

## ⚠️ Disclaimer

**USE AT YOUR OWN RISK.** This software controls physical devices in your home, including locks, sirens, and other security-related equipment. The author assumes no responsibility for:

- Unauthorized access to your home
- False alarms or failure to alarm
- Property damage or personal injury
- Any other damages arising from the use of this software

By installing this integration, you acknowledge that you understand these risks and accept full responsibility for the security and safety of your home and its occupants. This software is provided "as is" without warranty of any kind.

**If you are not comfortable with these risks, do not use this software.**

## Why use this instead of Matter or Yolink cloud integrations ?

The YoLink Local Hub supports both Matter and a native Local API, as well as the cloud API. While both Matter and Cloud works, the local API offers:

- **Full device information** - temperature, humidity, battery levels
- **Network state** - periodic check-ins are tracked and devices are marked offline if they stop reporting. The Yolink cloud integration does so, but the Matter integration does not, which was a showstopper for me, and the primary reason I started working on this project.
- **Faster response times** - direct HTTP/MQTT vs Matter's abstraction layer
- **Richer entity types** - sensors, binary sensors, and diagnostic entities

Matter can leave YoLink sensors stale when battery runs out, which can cause incorrect motion/status reporting and disrupt automations. YoLink devices are expected to check in periodically with the hub. This integration marks devices offline after 12 hours without device contact, matching YoLink cloud integration behavior. A device-provided report time is preferred; where a device omits it, a new MQTT device event is used as inferred contact. Cached HTTP state responses do not extend this timer.

For devices with a Battery entity, an offline device reports 0% so it appears in Home Assistant's battery dashboard. This is inferred from loss of contact, not measured by the device; radio or hub problems can also cause it.

## Tested devices

| Device Type | Entity Type | Features | Models               |
|-------------|-------------|----------|----------------------|
| DoorSensor | Binary Sensor | Open/closed state, battery | YS7704-UC
| GarageDoor | Button | Toggle (pulses the opener relay; no door position) | YS4906-UC
| LeakSensor | Binary Sensor | Leak detected, battery | YS7903-UC, YS7904-UC
| LockV2 | Lock, Event, Binary Sensor, Number, Select, Switch, Sensor | Lock/unlock with who operated it, activity events, doorbell (YS7616-UC only), built-in door sensor (YS7618-UC only), lock settings, user and PIN management actions, battery | YS7618-UC, YS7616-UC |
| Manipulator | Valve, Sensor | Open/closed control, battery | YS4909-UC
| MotionSensor | Binary Sensor | Motion detected, battery | YS7804-UC
| Outlet | Switch, Sensor | On/off state, power, energy | YS6614-UC
| SmartRemoter | Event, Device triggers, Sensor | Button short/long press, battery | YS3614-UC, YS3604-UC
| TempSensor | Sensor | Temperature, battery | YS8004-UC
| THSensor | Sensor | Temperature, humidity, battery | YS8003-UC, YS8005-UC, YS8007-UC
| TiltSensor | Binary Sensor | Open/closed state, battery | YS7706-UC
| WaterMeterController | Valve, Binary Sensor, Sensor | Valve control, water flow, alarms, meter and usage readings, battery | YS5009-UC, YS5018-UC

Additional device types can be added -- contributions welcome.

## Additional exposed entities/diagnostics

This project includes additional entities and diagnostics, not available in the Yolink cloud integration :

- All devices: `Firmware`, `Last reported`
- Battery-powered devices: `Battery`, `Low battery`
- DoorSensor: `Alert interval`, `Delay`, `Open remind delay`
- LockV2: `Activity` and `Doorbell` events, `Door` (models with a door sensor), `Auto-lock delay`, `Sound level`, `Door handing`, `Set button`, `Open remind delay`
- LeakSensor: `Detector error`, `Device temperature`, `Freeze error`, `Reminder`
  - The sensor itself reads `alert` as wet and `normal` as dry. A YS7904-UC set to "Water Exhausted Monitor" in the YoLink app sends `full` with water present and `dry` without, which also read as wet and dry. All four states were captured from real sensors. Any other state shows as unknown; please open an issue with a capture if yours reports one.
- MotionSensor : `Alert interval`, `Device temperature`, `LED alarm`, `No-motion delay`, `Sensitivity`
- Outlet: `Power`, `Energy`
- TempSensor : `Continuous alert interval`, `High humidity` (bug), `High temperature`, `Low humidity` (bug), `Low temperature`, `Temperature correction`
- THSensor 8003 : `Continuous alert interval`, `High humidity`, `High temperature`, `Humidity correction`, `LCD temperature unit`, `Low humidity`, `Low temperature`, `Temperature correction`
- THSensor 8005 : `Continuous alert interval`, `High humidity`, `High temperature`, `Humidity correction`, `Humidity max threshold`, `Humidity min threshold`, `LCD temperature unit` (bug), `Low humidity`, `Low temperature`, `Temperature correction`, `Temperature max threshold`, `Temperature min threshold`
- THSensor/TempSensor models that report `recordInterval`: `Record interval`
- TiltSensor: `Alert interval`, `Delay`, `Open remind delay`
- WaterMeterController: `Water flowing`, `Leak alarm`, `Daily amount alarm`, `Duration alarm`, `Daily usage count alarm`, `Reminder alarm`, `Valve error`, `Meter reading`, `Daily usage`, `Daily usage count`, `Recent usage`, `Recent usage duration`, `Flow rate` (YS5018-UC)
  - YS5018-UC alarms instead: `Leak alarm`, `Amount overrun alarm`, `Duration overrun alarm`, `Open reminder alarm`, `Reminder alarm`, `High temperature alarm`, `Low temperature alarm`, `High flow rate alarm`, `Low flow rate alarm`
  - `Leak alarm` is a moisture sensor like the LeakSensor's own, so it also shows on Home Assistant's Security page. The other alarms are diagnostic.

As in the cloud integration, every device also has a `Signal strength` sensor, and the YS5018-UC a `Temperature` sensor. Signal-strength sensors are enabled by default once the hub reports a valid negative dBm reading from any device. Existing signal sensors disabled by the integration are then enabled automatically, while user-disabled sensors retain their settings. A device that reports `0` has an unknown signal reading. Tested with Local Hub firmware `060B`, which reported valid signal-strength readings from all 110 devices in the test installation.

### Local Hub diagnostics

Each integration entry has a **YoLink Local Hub** diagnostic device in Home
Assistant. When a single YS1606 gateway ID is
reported in device `loraInfo.gatewayId`, it is shown as the hub's
device-registry serial number. The identity stays unknown if the hub has
not reported one or multiple Local Hub IDs are observed. The device ID is
not an independent reading of the printed serial label.

The hub exposes its network ID, configured primary and optional secondary host
and resolved IP addresses, the active HTTP endpoint, and independent HTTP and
MQTT connectivity for each endpoint. It also exposes registered, available
and unavailable device counts, the last HTTP response and MQTT message, their
most recent time, and each endpoint's response time for the device-list query.
The inactive HTTP endpoint is checked using the read-only device-list request
during discovery, without switching the active connection. These are
configured endpoint diagnostics; the integration does not assume which
interface is Ethernet or Wi-Fi. Hub firmware, MAC addresses and uptime are
not exposed by the verified Local Hub API responses.

Diagnostics entities listed as "bug" are being returned from the Yolink local API in JSON responses, but not actually applicable to the specific models. This integration merely exposes them. The values are bogus, and should be ignored.
This bug would be best fixed by Yolink in their local API implementation, rather than manually blacklisted in this project.

An outlet switch action returns as soon as the outlet has answered, usually within a second, and the switch shows a new state only once the outlet has reported it. An outlet that was read or switched in the last few seconds is still busy and takes about 5 seconds. The outlet is read once, about 8 seconds after the last command, which updates `Power`.

Outlet `Power` is derived from the local API `power` field, which reports deciwatts on the tested YS6614-UC smart plug. `Energy` is the outlet's own counter, read from the `watt` field, which despite its name counts hundredths of a kWh (`351` is 3.51 kWh). This was verified on a YS6614-UC against the YoLink cloud integration. It can be used in the energy dashboard. The counter sometimes restarts at `0` and counts up again, which Home Assistant treats as a new cycle.

GarageDoor controllers only pulse the opener's relay and report no door position, and the local API doesn't report which sensor is paired with them in the YoLink app. So the integration exposes a `Toggle` button: each press sends one `GarageDoor.toggle`, which is never retried, and a press while one is still being sent is ignored. A pulse can start, stop or reverse the door depending on the opener, so anything built on this button, such as a cover combined with a door sensor, has to make sure it never sends a second pulse before the sensor has reported the result of the first.

LockV2 locks also get Home Assistant actions to list users and credentials, add PINs and temporary codes, enroll fingerprints, cards or fobs at the lock, and delete credentials. Codes are hidden in responses (shown as `••••`, with no digits or length) unless `include_codes` is set. A PIN you pass to an action, or full codes you request, are visible in automation traces and action responses, so treat those like any other secret. Home Assistant also publishes every action's raw input, PIN included, on its event bus as a `call_service` event, and it can write that input to the debug log when validation fails. By default the recorder stores that event in the database, so a PIN you add stays there in plain text until it is purged (10 days by default) and is included in backups taken meanwhile. To keep PINs out of the database, exclude the event from the recorder:

```yaml
recorder:
  exclude:
    event_types:
      - call_service
```

That doesn't cover logging: when a non-blocking call (for example from an automation) fails after validation, Home Assistant logs the call, PIN included, at error level, so the PIN can appear in `home-assistant.log` even with the recorder exclusion. Masking also only applies to what Home Assistant returns. The PIN is sent to the hub base64-encoded, not encrypted, over the hub's local HTTP API, so anyone who can capture traffic on that network segment can read it; keep the hub on a trusted network or VLAN.

PINs and codes must be 4-8 ASCII digits. PINs work all day unless you set both `daily_start` and `daily_end`. Fingerprint, card, and fob enrollment always uses the all-day window (`0:0` to `0:0`). Recurring temporary codes require `daily_start` and `daily_end`, which the YoLink API marks as required for that type; other temporary codes can't have a daily window, `repeat` or `days`, so setting one is refused. Daily times are hours and minutes (`HH:MM`, or `HH:MM:00`), checked as entered, and anything else, including a time with seconds, is refused rather than truncated. Adding, enrolling and deleting credentials, adding temporary codes, and reading codes with `include_codes: true` need a Home Assistant admin user (automations and scripts are allowed); listing users and masked credentials keeps normal permissions. Every credential write (add PIN, enroll, add temporary code, and the deletes) takes exactly one lock, named by `entity_id`, which must be a loaded, available LockV2. Other target forms (area, device, floor, label, `all`, or exclusions) are refused, and nothing is sent: user and credential slots are local to each lock, and a broader target could silently skip a lock. To add the same temporary code to several locks, call the action once per lock. Recurring codes take `days` as 0-6 (Sunday to Saturday) for `weekly` or 1-31 for `monthly`; `start` and `end` only apply to time range and recurring codes. Lock settings such as the auto-lock delay take whole numbers, and a new value is shown only once the lock reports it back. The readback is retried for a few seconds while the lock answers busy (`020104`); if it never confirms, the action fails and the last reported value stays shown. User, credential and code IDs must be whole numbers: `2.5` or `true` is refused, not converted to another slot. Codes read back from the lock are only shown when they are 4-8 digits.

For LockV2, a direct HTTP `getState` that returns a valid lock state also proves device contact. MQTT copies of that reply can update the displayed state but do not count as fresh contact. A polling reachability error does not mark the lock unavailable when it was heard from in the past 30 minutes. Other devices keep their existing availability rules.

If a credential write is reported as unconfirmed, check the lock before retrying. In particular, a hub timeout does not mean that a PIN or temporary code was never added.

On the tested YS7618-UC, the hub sometimes returned `000201` after storing a time-range temporary code. Deletion also returned `000201` and left the codes on the lock, so time-range code deletion is not verified on that model. Verify the result by listing temporary codes with their values masked. The integration does not resend an unconfirmed credential write. To troubleshoot an unconfirmed add, temporarily enable debug logging for `custom_components.yolocal.lock_users`: it reports the pre-add and post-timeout credential read outcomes without including credential values or schedules. Review logs for secrets before sharing them.

WaterMeterController meter and usage readings are shown in liters. Recent usage duration is shown in minutes. The YS5009-UC's `meterStepFactor` is a scaled step size (`raw × factor / 100000`). The YS5018-UC reports steps per `meterUnit` (`raw / factor`), the same conversion the YoLink cloud integration uses; its readings are converted to liters from gallons, hundred cubic feet or cubic meters as `meterUnit` says, and show no value for an unknown unit. Other named models keep the YS5009-UC conversion, as in earlier releases: no report shows it to be wrong for them, and showing no value would remove readings that work today. A model gets its own conversion once captures confirm it, so please open an issue with a capture if yours reads wrong. The YS5018-UC's `Flow rate` is confirmed only for a meter that counts tenths of a liter (`meterUnit` 3, `meterStepFactor` 10) and shows no value for any other setup. The meter reports it when flow starts and stops; in between it changes only with the 5-minute poll. After a change of unit or step factor it shows no value until the meter reports a new rate. If a YS5018-UC's unit or step factor changes while a count stays the same, its volume is kept until the count changes, also across a restart. A meter whose model the hub has not named yet shows no `Meter reading`, `Daily usage` or `Recent usage` volume until it does, and logs a warning once; a model named once is remembered across restarts.

Upgrading a YS5018-UC from an earlier release: Meter reading and Recent usage were 1000x too small before, and Daily usage showed no value. The first corrected Meter reading is a large jump, which Home Assistant's long-term statistics record once as usage (on the Energy dashboard's water graph too); adjust that hour's sum in the statistics tools if it matters to you. Daily usage starts from its first value, so it causes no jump.

The THSensor `Continuous alert interval` diagnostic (previously named `Reporting interval`) controls repeated alerts. The separate `Record interval` diagnostic shows the configured sampling interval, in minutes, when the device supplies it. Existing alert-interval entity IDs are preserved.

## SmartRemoter (FlexFob) buttons

As with the YoLink cloud integration, button presses are exposed as device triggers and as a bus event:

- **Device triggers**: in the automation editor, choose Add trigger, then By type, then Device, then the remote, and a trigger such as `Button 1 short press` or `Button 2 long press`. The Mini FlexFob (YS3614-UC) offers buttons 1-2, with button 1 on top. The FlexFob (YS3604-UC) offers buttons 1-4, numbered on the fob. Other SmartRemoter models get no button triggers or entities, and their presses are ignored with a warning in the log; please open an issue with the model string so it can be added.
- **Bus event**: each press fires `yolocal_event` with `device_id` (the Home Assistant device id), `type` (for example `button_1_short_press`) and `yolink_device_id`. This mirrors the cloud integration's `yolink_event`.

In addition, this integration adds Home Assistant event entities, which the cloud integration does not have:

- **Event entities**: each button is an event entity (for example `event.fob_button_1`) with event types `short_press` and `long_press`. These appear when you add a trigger By target and work with the Event received trigger. They ignore the 12-hour contact timeout and only become unavailable when the hub is unreachable, so the first press after a long silence is never ignored.

A press is a command rather than a state, so:

- Only `SmartRemoter.StatusChange` MQTT reports fire events. The remote also checks in about every four hours with a `SmartRemoter.Report` that repeats its last press, and `getState` always returns the last press. Neither fires an event.
- Like any other MQTT report, a press that the hub stamped more than 30 minutes before Home Assistant receives it is dropped. As with the cloud integration, presses have no tighter age limit.
- A report naming a button the remote's model doesn't have is dropped entirely.
- A press whose MQTT report lacks the hub's `time` or `msgid` is dropped and logged, because without them neither its age nor a repeat of it can be recognized.
- A press heard before the pressed button's entity is listening, for example during startup or a reload, does not fire. A copy of it arriving once that entity is listening still can. Other buttons on the remote are not held up. Button entities you have disabled are not waited for, so device triggers keep working without them.
- A press delivered by both hub interfaces, or replayed after a reconnect or restart, fires only once, except in the case of a Home Assistant crash within about a second of the press.

## Prerequisites

Before installing this integration, you need:

1. A **YoLink Local Hub** (model YS1606-UC)
2. The hub connected to your network via Ethernet or Wi-Fi. If the hub is connected to both, you may configure both addresses for better resilience.
3. Devices migrated from YoLink Cloud to the Local Hub
4. HTTP and MQTT protocols enabled on the hub

For detailed setup instructions, see the excellent [YoLink Local Hub Setup Guide](https://community.home-assistant.io/t/yolink-local-hub-matter-integration-guide/911359) on the Home Assistant Community forums.

## Finding your credentials

You'll need four pieces of information from the YoLink app:

### Hub IP Address

1. Open the YoLink app
2. Tap on your **YoLink Local Hub** device
3. Tap the **⋮** menu (top right)
4. Find the **IP Address** under the Ethernet or Wi-fi section. Make sure you have a DHCP reservation for the hub with this IP address in your router/DHCP server.
5. If your router has local DNS for DHCP reservations, you may also use the FQDN, which is what I do.

If your hub is connected by both Ethernet and Wi-Fi, note both IP addresses or hostnames. The integration can use one as the primary address and the other as an optional secondary address. Both addresses must point to the same YoLink Local Hub.

![Hub main screen](images/IMG_2021.PNG)

![Hub details showing IP address](images/IMG_2022.PNG)

### Client ID, Client Secret, and Net ID

1. From the hub screen, tap **Local Network**
2. Go to the **Integrations** tab for Client ID and Client Secret
3. Go to the **General** tab for Net ID

![Integrations tab with API credentials](images/IMG_2023.PNG)

![General tab with Net ID](images/IMG_2024.PNG)

## Installation

Requires Home Assistant 2025.10.0 or later.

### HACS Installation (Recommended)

1. Open **HACS** in your Home Assistant instance
2. Click on the three dots in the top right corner and select **Custom repositories**
3. Paste `https://github.com/madbrain76/yolink-local-ha` into the **Repository** field
4. Select **Integration** as the **Category**
5. Click **Add**
6. Once added, search for **YoLink Local** and click **Download**
7. Restart Home Assistant

### Manual Installation

1. Download or clone this repository
2. Copy the `custom_components/yolocal` folder to your Home Assistant's `custom_components` directory
3. Restart Home Assistant

## Configuration

1. Go to **Settings -> Devices & Services**
2. Click **Add Integration**
3. Search for **YoLink Local**
4. Enter your credentials:
   - **Primary hub IP/hostname**: Your hub's normal IP address or hostname, typically the Ethernet address
   - **Secondary hub IP/hostname (optional)**: The same hub's other address, typically Wi-Fi when the primary address is Ethernet
   - **Client ID**: From the Integrations tab
   - **Client Secret**: From the Integrations tab
   - **Net ID**: From the General tab

The secondary address is optional. Configure it only when the same hub is reachable on two network interfaces, such as Ethernet and Wi-Fi.

To add, remove, or change the secondary address later, use **Settings -> Devices & Services -> YoLink Local -> Reconfigure**. The integration entry title lists both configured hostnames when two are set.

## How It Works

- **Device Discovery**: On startup, the integration queries the hub for all connected devices, then repeats every minute so newly paired devices appear without a restart. When the hub reports a device the integration has never seen, that event triggers a discovery pass immediately, subject to a ten second minimum spacing so a burst of queued reports cannot poll in a loop.
- **Initial State**: Each device's current state is fetched via HTTP
- **Real-time Updates**: MQTT subscription receives instant state changes (door opens, temperature changes, etc.)
- **Dual-host resilience**: When both hub addresses are configured, the integration keeps independent MQTT subscriptions to both interfaces and deduplicates copies of the same event for five minutes. Separate reports with identical sensor values are still processed, using the message ID (or packet timestamp when no ID is supplied) to distinguish them. HTTP reads can fail over between configured addresses.
- **Commands**: Lock/unlock, on/off, and other commands are sent via HTTP

### Temperature and humidity recordings

Some THSensor models send recorded samples in `THSensor.DataRecord` MQTT batches between full state reports. The integration updates temperature and humidity from the newest valid samples, using their individual timestamps. Older batches and cached HTTP readings cannot replace newer measurements. A recent full report also takes precedence over older recorded samples delivered afterward. Each reading is stored with its sample time, so after a restart a `getState` older than the newest recorded sample does not replace it.

For devices that send a batch every 30 minutes with a 10-minute sampling interval, readings may lag by about 40 minutes rather than waiting for the next full report. The sampling and delivery schedules depend on the model and firmware.

Each accepted, nonduplicate batch also fires a `yolocal_data_record` Home Assistant event containing the YoLink device serial in `device_id` and the valid `records` list. Each record contains `time`, `temperature`, and/or `humidity`. This lets automations export every sample with its original timestamp. For example:

```json
{
  "device_id": "example-device-serial",
  "records": [
    {"time": "2026-10-24T21:20:57Z", "temperature": 17.1, "humidity": 49.2}
  ]
}
```

Home Assistant records sensor state changes at arrival time; historical samples are not backfilled into its recorder. Recorded sample times are kept separate from full-report timestamps. An old batch received now does not reset the 12-hour offline timeout to its arrival time.

## Test Scripts

The `tests/` folder includes standalone test and diagnostics scripts that are not part of the Home Assistant runtime integration:

- `tests/wait_for_yolink_change.py` and wrappers:
  - `tests/wait_for_th.sh`
  - `tests/wait_for_temp.sh`
  - `tests/wait_for_motion.sh`
  - `tests/wait_for_door.sh`
  - `tests/wait_for_tilt.sh`
  - `tests/wait_for_leak.sh`
  - `tests/wait_for_lock.sh`
  - `tests/wait_for_button.sh` (SmartRemoter presses, with hub-to-local timing)
  - `tests/wait_for_any.sh` (generic, device-type agnostic)
  - `tests/list_yolink_devices.py`
  - `tests/list_yolink_device_types.py`
  - `tests/capture_yolink_payloads.py`

### Test Environment Variables

Set these before running tests:

Required connection/auth:

- `YOLINK_HOST` (hub host or URL)
- `YOLINK_HOST_SECONDARY` (optional secondary hub host or URL)
- `YOLINK_CLIENT_ID`
- `YOLINK_CLIENT_SECRET`
- `YOLINK_NET` or `YOLINK_NET_ID`

Required device serials for full live type coverage:

- `YOLINK_MOTION_7804_SERIAL` or `YOLINK_MOTION_7805_SERIAL`
- `YOLINK_TH_8003_SERIAL`
- `YOLINK_DOOR_7704_SERIAL`
- `YOLINK_LEAK_7903_SERIAL`
- `YOLINK_TEMP_8004_SERIAL`
- `YOLINK_TILT_7706_SERIAL`
- `YOLINK_LOCK_MODEL_NUMBER_SERIAL`
- `YOLINK_REMOTE_3614_SERIAL` (or `YOLINK_REMOTE_3604_SERIAL`)

Optional:

- `YOLINK_TIMEOUT` (wait script timeout, default `900`)
- `YOLINK_FIELD` (for TH waits: `temperature`, `humidity`, `unit`, `both`)

### Example Setup

```bash
export YOLINK_HOST=
export YOLINK_NET=
export YOLINK_CLIENT_ID="..."
export YOLINK_CLIENT_SECRET="..."

export YOLINK_MOTION_7805_SERIAL=
export YOLINK_TH_8003_SERIAL=
export YOLINK_DOOR_7704_SERIAL=
export YOLINK_LEAK_7903_SERIAL=
export YOLINK_TEMP_8004_SERIAL=
export YOLINK_TILT_7706_SERIAL=
export YOLINK_LOCK_MODEL_NUMBER_SERIAL=
export YOLINK_REMOTE_3614_SERIAL=
```

### Run Test Scripts

List detected type/model pairs:

```bash
uv run python tests/list_yolink_device_types.py
```

List device ids and names:

```bash
uv run python tests/list_yolink_devices.py
```

Wait for TH unit change:

```bash
./tests/wait_for_th.sh --field unit --timeout 120
```

Wait for a SmartRemoter button press:

```bash
./tests/wait_for_button.sh --timeout 120
```

This script uses the integration's own model table and press decoder, so it reports `PRESS DETECTED` only for a press the integration would fire. Other reports, and presses the integration rejects, are printed without ending the wait.

Capture payloads for configured devices:

```bash
uv run python tests/capture_yolink_payloads.py --duration 300
```

Monitor primary and secondary MQTT paths:

```bash
uv run python tests/monitor_yolink_mqtt_hosts.py --timeout 300
```

This script keeps retrying both configured hosts for transient startup or network failures. It reports which interface receives each event and marks exact duplicate YoLink payloads received from both interfaces.

## Adding New Device Types

To add support for a new YoLink device type, follow this procedure:

### Step 1: List available device types

```bash
uv run python tests/list_yolink_device_types.py
```

Identify the device type and model number of the new device.

### Step 2: Capture payloads

Set an environment variable with the device's serial (device ID) and run the capture script:

```bash
export YOLINK_MYNEWDEV_SERIAL=<device-id-from-step-1>
uv run python tests/capture_yolink_payloads.py --duration 300
```

This captures both HTTP state responses and MQTT events. By default, output is saved to a timestamped `captures/yolink-payloads-*` directory.

### Step 3: Validate device behavior

Use the generic wait script to confirm state changes are detected:

```bash
./tests/wait_for_any.sh --device-name "<device-name>" --timeout 120
```

Manually trigger the device (e.g., open/close a door, detect motion) and verify the script reports the change.

### Step 4: Analyze and implement

Study the captured payloads in `captures/yolink-payloads-*/` to understand the state format, field names, and MQTT event structure. Then add the device type to the appropriate platform file (`binary_sensor.py`, `sensor.py`, `switch.py`, etc.) in `custom_components/yolocal/`. Re-run the capture and wait scripts after implementation to confirm the new entity maps the same fields reported by the hub.

## Troubleshooting

### Integration doesn't appear after restart

Check the Home Assistant logs for import errors. The integration requires `paho-mqtt>=2.0.0`.

### Devices show as unavailable

- Verify the hub IP address is correct and reachable
- Check that HTTP (port 1080) and MQTT (port 18080) are enabled on the hub
- Ensure devices have been migrated to the Local Network in the YoLink app
- If using both Ethernet and Wi-Fi, verify both configured addresses belong to the same hub and both ports are reachable on each address

### State updates are delayed

Real-time updates require MQTT. If updates only happen on HA restart, check that:
- MQTT is enabled on the hub (port 18080)
- Your firewall allows the connection
- If a secondary hub address is configured, verify both primary and secondary MQTT connections are reachable. The integration should continue receiving events through either interface while the other is unavailable.

## Contributing

See the [contributor guidelines](CONTRIBUTING.md) for pull request scope,
required device captures, sanitization, and review criteria.

## License

GNU General Public License v3.0 -- see [LICENSE](LICENSE) for details.

## Credits

- [David Bruce Borenstein](https://github.com/borenstein) for the [original integration](https://github.com/borenstein/yolink-local-ha)
- [YoLink](https://www.yosmart.com/) for the Local Hub and API
- The Home Assistant community for testing and feedback

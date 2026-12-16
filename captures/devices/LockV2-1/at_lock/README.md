# LockV2 at the lock, with a Doorbell press

Model: YS7616-UC (LockV2-1). MQTT reports recorded while the lock was
operated by hand and the keypad's doorbell button was pressed once. Nothing
was sent to the lock during the recording. Files are numbered in the order
they were received. Device IDs, the net ID and the gateway ID are redacted.
User, credential, and message IDs are synthetic within this session. The hub
and receipt timestamps are shifted together to preserve order and intervals.

| File | What happened |
|---|---|
| `listen_0001` | `Alert` Unlock, source Mechanism (thumb turn) |
| `listen_0002` | `Alert` Lock, source Manual |
| `listen_0003` | `Alert` Unlock, source Mechanism |
| `listen_0004` | `Alert` Lock, source Automatic (auto-lock) |
| `listen_0005` | `Alert` LowBattery; `state.lock` unlocked |
| `listen_0006` | `Alert` Unlock, source Password (keypad), with `userId` and `credentialId` |
| `listen_0007` | `Alert` Lock, source Automatic |
| `listen_0008` | `Alert` DoorBell: `alert` carries only `type`; `state.lock` locked |
| `listen_0009` | `Alert` LowBattery; `state.lock` unlocked |
| `listen_0010` | `Alert` Unlock, source Fingerprint, with `userId` and `credentialId` |
| `listen_0011` | `Alert` Lock, source Manual |

The YS7618-UC (LockV2-2) keypad has no doorbell button, so there is no
Doorbell report for that model.

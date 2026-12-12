# LockV2 at the lock

Model: YS7618-UC (LockV2-2). MQTT reports recorded while the lock was
operated by hand. Nothing was sent to the lock during the recording. Files
are numbered in the order they were received. Device IDs, the net ID and the
gateway ID are redacted. User, credential, and message IDs are synthetic
within this session. The hub and receipt timestamps are shifted together to
preserve order and intervals.

| File | What happened |
|---|---|
| `listen_0001` | `Alert` Unlock, source Mechanism (thumb turn) |
| `listen_0002` | `Alert` Lock, source Manual |
| `listen_0003` | `Alert` Unlock, source Mechanism |
| `listen_0004` | `Alert` Lock, source Manual |
| `listen_0005` | `Alert` Unlock, source LocalPassword (keypad) |
| `listen_0006` | `Alert` Lock, source Manual |

This model's keypad has no doorbell button, so it has no Doorbell report.

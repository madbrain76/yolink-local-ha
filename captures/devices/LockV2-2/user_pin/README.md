# LockV2 user PIN: add and delete (2026-11-29)

Model: YS7618-UC (LockV2-2). Files are numbered in the
order they were sent or received; the table gives each one's hub time.

A second PIN added to an existing user (user 3, whose own PIN is credential
16) and then deleted, on a real YS7618-UC lock through the hub's local API.
Device IDs, tokens, the net ID, the hub address and every secret are
redacted. Times are hub milliseconds.

| File | Hub time | What happened |
|---|---|---|
| 01 | …844391 | getUserCredentials(3): credential 16 |
| 02 | …906450 | addUserCredential HTTP reply: **000201 Cannot connect to the device**, about 61 s after the request |
| 03 | …845333 | MQTT `LockV2.userManagementEvent` credentialProgressing `done`, credentialId 17, about 1 s after the request |
| 04 | …911368 | getUserCredentials(3): credentials 16 and 17 |
| 05 | …912427 | delUserCredential 17 HTTP reply: 000000, `data.command` = `delUserCredential` |
| 06 | …912429 | MQTT `LockV2.userManagement` reply with `data.command` = `delUserCredential` |
| 07 | …919421 | getUserCredentials(3): credential 16 only |

Findings:

- As with temporary codes, the add's 000201 is not a failure: the lock stored
  the PIN and reported it over MQTT. The integration applies the same check:
  a PIN that was not there before, with the same secret and daily hours.
- A successful delete is acknowledged with 000000 and `data.command` on both
  HTTP and MQTT. Compare the failed temporary-code delete in
  `../temporary_code`, whose MQTT echo had no data and whose code stayed.
- `effectiveTimes` was sent as 1 and read back as 0 (unlimited), so the
  add-PIN action offers no use limit.

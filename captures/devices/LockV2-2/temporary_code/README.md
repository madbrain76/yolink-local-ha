# LockV2 temporary code: add and delete (2026-11-29)

Model: YS7618-UC (LockV2-2). Files are numbered in the
order they were sent or received; the table gives each one's hub time.

One RangeTime code (15-minute window) added and then deleted on a real
YS7618-UC lock through the hub's local API. Device IDs, tokens, the net ID,
the hub address and the code itself are redacted. Times are hub milliseconds.

| File | Hub time | What happened |
|---|---|---|
| 01 | …101934 | getTemporaryCredentials: none |
| 02 | …111951 | addTemporaryCredential HTTP reply: **000201 Cannot connect to the device**, 10 s after the request |
| 03 | …102814 | MQTT `LockV2.userManagementEvent` credentialProgressing `done`, credentialId 65, under 1 s after the request |
| 04 | …117090 | getTemporaryCredentials: code 65 is stored |
| 05 | …162413 | delTemporaryCredential 65 HTTP reply: **000201**, 10 s after the request |
| 06 | …152423 | MQTT `LockV2.userManagement` echo with no data, right after the delete was sent |
| 07 | …167318 | getTemporaryCredentials: code 65 still stored |
| 08 | …234421 | delete retried: 020104 Device is busy |
| 09 | …308028 | delete retried: 000201 |
| 10 | …313112 | getTemporaryCredentials: code 65 still stored |

Findings:

- The add's 000201 is not a failure: the lock stored the code and said so
  over MQTT. The integration reads the code list before the add and again
  after a 000201; the add counts as done only if a code that was not there
  before matches the request's secret, window (to the second; the lock keeps
  whole seconds: sent …101940, stored …101000), recurrence and daily hours.
  Otherwise the action reports the write as unconfirmed.
- The delete's 000201 is a real failure: no progress report, and the code
  stayed. The integration reports the error, which is correct.
- credentialProgressing reports carry no device state, so they are ignored
  like `.userManagement` replies.
- The code was left to expire at the end of its window.

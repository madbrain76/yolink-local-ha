# Contributing to YoLink Local

## PR Description

Put a **1-10 line summary first**. Say what changed and why in plain language. A small PR does not need anything longer.

When the reviewer needs more context, add a separate **Details** section below the summary. Use it for reproduction steps, capture links, tested versions or models, or compatibility notes as relevant. Keep hardware test results distinct from fixture replays and mocks.

## Scope Pull Requests Independently

- Base each PR on current `main` and keep it focused on one change. Include the tests, captures, and documentation needed for that change in the same PR.
- Put unrelated bug fixes, refactors, and cleanups in separate PRs, even if you discover them while working in the same files. Include a prerequisite fix only if the main change cannot work correctly without it. Keep that fix as small as possible and explain in the PR's **Details** section what would fail without it.
- When adding a device, leave code for existing devices unchanged where possible. If a shared change is needed, explain why and add regression coverage for the existing behavior it affects.
- Note any refactoring worth doing later in the new-device PR's **Details** section. Authors are encouraged to submit that refactoring as a separate PR after the device support merges.
- Avoid stacked PRs. If a dependency is unavoidable, name and link the prerequisite in the PR description. Explain why the new PR cannot stand on its own. Once the prerequisite lands, rebase on `main` so reviewers see only the remaining changes.
- When updating a PR after review, summarize what changed and which findings the update addresses. Call out anything still open. Keep unrelated follow-up work in a separate PR.

## Required Evidence for New Devices

PRs that add support for a device type or model must include **sanitized captures from a real device using the YoLink Local Hub API**. Vendor documentation and synthetic fixtures are useful, but they do not replace captures. Include evidence for the models you claim to have tested. When models report different fields or behave differently, include representative captures of each variant you support.

Follow the [device capture procedure](README.md#adding-new-device-types) and [test environment setup](README.md#test-environment-variables). From the repo root:

1. Run `uv run python tests/list_yolink_device_types.py` to identify the reported API type and model. Use `uv run python tests/list_yolink_devices.py` if you need the device ID for the capture.
2. Set a `YOLINK_*_SERIAL` variable for the device. Keep unrelated serial variables out of the capture environment. Run `uv run python tests/capture_yolink_payloads.py --duration 300` and exercise the relevant device features while it listens.
3. Run `./tests/wait_for_any.sh --device-name "<device-name>" --timeout 120` and trigger a physical state change. Verify that the expected change is reported. Use the generic script for new device types unless a device-specific wrapper already exists.

Include a small, representative set under `captures/devices/<device-alias>/`, with a short `README.md` identifying the model, what was exercised, and the order of the files:

- **Discovery and baseline:** the relevant `Home.getDeviceList` entries and a successful HTTP `getState` response. Include related device entries if the feature depends on a pairing or parent reference.
- **Live changes:** MQTT reports for each state transition or event the PR exposes, with corresponding HTTP reads when useful. Where a device supplies no MQTT events or omits a field, document what you observed rather than inventing a payload.
- **Control:** for each newly supported write, include its request, HTTP response, and the MQTT report or readback that shows the result. The capture script records state reads and MQTT traffic; capture write exchanges separately. Include failures or partial replies when behavior depends on them. Test only on devices you control and do not send a write just to test connectivity.
- **Replay:** add a focused offline regression test using the captures where practical. Update the [tested devices table](README.md#tested-devices) with the supported models, entities, and any confirmed limitations.

### Sanitize Before Sharing

The capture script redacts known fields as it records. For existing JSON or JSONL captures, run the same sanitizer offline:

```sh
python3 tests/sanitize_yolink_captures.py path/to/raw-captures path/to/sanitized-captures
```

The command accepts a file or a directory and writes to a new path without modifying the originals. Pass related files in one directory so device references get consistent aliases. It does not process logs or screenshots.

Inspect **every file**, including filenames and metadata, before staging, attaching, or pasting it. The tool recognizes known fields and YoLink MQTT topics, but cannot guarantee that free-form text is safe. Do not share whole raw capture directories.

- Remove client credentials, authorization headers, access and refresh tokens, device tokens, PINs and other credential material, including encoded or base64 values. Replace private names, device and hub identifiers, network IDs, hostnames and addresses, and location data.
- Use consistent aliases across related files, including device relationships and MQTT topics. Preserve the field names, types, and ordering needed to reproduce the behavior. If a test needs to distinguish two secrets, use two distinct synthetic values, consistent across files; a single redaction placeholder would make them look equal.
- Review the staged diff as well as the files. If a real secret was pushed or posted, notify the maintainer and revoke or rotate it. Deleting it in a later commit does not remove it from history.

## Avoid Speculative Fallbacks

Don't substitute a default value, reuse another model's conversion, or switch to an alternate command just because the expected data is missing or unrecognized. Show the value as unknown or report the failure rather than guessing.

Add a fallback only when sanitized captures from a real device using the YoLink Local Hub API show both what triggers it and why the alternate behavior is correct. Include a regression test that replays those captures. Synthetic tests can cover edge cases, but they don't establish how a hub or device behaves in the field.

Keeping a previously verified value when a partial update omits it is not a speculative fallback, provided there is no evidence that the value changed or is no longer valid.

## Review Criteria

| Area | What reviewers look for |
| --- | --- |
| Functionality and evidence | Does the implementation work as described? Do the Local API docs and real captures support the payload interpretation, entity values, and commands? Are any required captures or regression tests missing? Distinguish what the hub reported from what the integration inferred. |
| Compatibility and regressions | Does it preserve existing device behavior, entity IDs, availability, and automation triggers? Check the supported Home Assistant versions, and cover startup, restart, reload, discovery, or removal when affected. Declare any new minimum Home Assistant version in `hacs.json` and the README. |
| State and delivery | Cover relevant partial, delayed, duplicate, and out-of-order HTTP and MQTT updates. An older reply must not erase a newer event. For failover changes, test startup with both interfaces or either one available, then verify event delivery when each interface drops and reconnects. Don't replay a command after an ambiguous failure unless repeating it is safe. |
| Security and privacy | Check authorization and target validation. Don't report a write as successful if no intended device received it or the outcome remains unconfirmed. Don't put secrets in captures, entity state, logs, or diagnostics. Document any unavoidable exposure through Home Assistant action data, traces, or transport. |
| Style and maintainability | Follow nearby integration patterns, use existing helpers where they fit, and keep changes scoped. Avoid unrelated refactors or duplicated platform logic. Keep blocking work off Home Assistant's event loop and clean up tasks, listeners, and timers on unload. Follow Ruff rules in [pyproject.toml](pyproject.toml). |

## Checks Before Requesting Review

Run the same lint and test commands as [CI](.github/workflows/ci.yml), using the Ruff version pinned there:

```sh
ruff check .
python -m pytest -q
```

Keep the automated tests runnable without a hub. For changes to Home Assistant action schemas, permissions, or lifecycle behavior, also test through Home Assistant with a test device or fake hub when practical; the unit-test stubs do not exercise the full runtime. Note any tests you could not run and any remaining hardware or compatibility limits in the PR.

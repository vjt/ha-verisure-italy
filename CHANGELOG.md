# Changelog

## Unreleased

### Features

- **Perimeter switch**: new `switch` entity (`Perimeter`) mirroring the
  "Perimeter Alarm" section of the Verisure app. On = perimeter armed
  (`E`, `B` or `A`). Created only when the user may arm the perimeter
  (effective family `PERI_CAPABLE`: partition `02` `enterStates` non-empty).
  It goes through the alarm entity, so the arm lock, audit log, error
  notifications and panel-health tracking are shared.
  Supported transitions are the ones verified live on an SDVECU:
  disarmed -> perimeter only (`PERI1`) and perimeter only -> disarmed
  (`DARM1DARMPERI`). With the interior armed, turning the switch on or off
  raises an error and sends nothing: `DARMPERI` is installation-owner
  only and falls back to `DARM1` (interior disarm) for other users, and
  `PERI1` over an armed interior has not been verified.

## 0.13.0 — 2026-11-28 (panel unresponsive sensor)

### Features

- **Panel unresponsive sensor**: new `binary_sensor` (device class
  `problem`) that turns on when the central unit stops answering the
  cloud. It is fed only by the answers to the arm/disarm commands the
  integration already sends: an `alarm-manager.error_no_response_to_request`
  refusal, a status-poll timeout, or a "success" whose `protomResponse`
  is not the requested state. It turns off when a later command is
  answered with its target state, or when xSStatus records something
  newer than the problem. No new API calls, and never `xSCheckAlarm`,
  which writes an entry in the Verisure app timeline. Attributes:
  `reason`, `since`, `operation`, `expected`, `got`. Survives restarts.
  See `docs/findings/panel-unresponsive.md`.
- **Proto in the log**: successful arm, disarm and force-arm now log the
  panel's answer at INFO (`Disarmed successfully (proto=D)`).

### Changes

- `GeneralStatus.timestamp_update` is now a timezone-aware `datetime`
  (epoch milliseconds on the wire) instead of a string.
- `OperationFailedError` carries the API `msg` as `response_msg`, with a
  `no_response` property.

## 0.12.5 — 2026-11-17 (reauth translations)

### Fixes

- **Reauth form labels**: `translations/en.json` was missing the
  `reauth_confirm`, `reauth_2fa_phone` and `reauth_2fa_code` steps and
  the `reauth_successful` abort message. Custom integrations read
  `en.json`, not `strings.json`, so the reauth form showed up without
  titles or field labels. `en.json` is now synced from `strings.json`,
  and a test fails if the two drift apart. Reported in the HACS review.
- **Client version in diagnostics**: `verisure_italy.__version__`
  still said 0.9.6, so HA diagnostics and the CLI `--version` reported
  the wrong client version. It now matches the package version, and a
  test checks that it agrees with `pyproject.toml` and `manifest.json`.

### Docs

- **README**: new section comparing this integration with
  `guerrerotook/securitas-direct-new-api`: how each one picks the
  commands it sends, the perimeter check, button-to-state mapping, and
  phantom-disarm handling.

## 0.12.4 — 2026-11-06 (version alignment)

No code changes. The `verisure-italy` Python package, the integration
manifest and the GitHub release carry the same version again.

### Changes

- **Versions aligned at 0.12.4**: `pyproject.toml`, `manifest.json`
  `version`, and the `verisure-italy>=0.12.4` requirement in
  `manifest.json`. The package is published to PyPI as 0.12.4; its code
  is the same as 0.12.2.
- 0.12.3 bumped only the integration manifest, so the v0.12.3 tag points
  at a commit whose package version is still 0.12.2. That tag is left as
  published; 0.12.4 supersedes it.

## 0.12.3 — 2026-11-06 (HACS default store)

Integration-only bump. No code changes; the `verisure-italy` Python
package stays at 0.12.2.

### Changes

- **HACS and hassfest validation workflows**
  (`.github/workflows/validate.yaml`, `.github/workflows/hassfest.yaml`),
  run on every push, pull request and nightly, as required for the
  HACS default repository list (the catalog the Home Assistant
  Marketplace reads).
- **`manifest.json`**: add `issue_tracker` (required by HACS) and the
  integration category `security_safety.alarm_systems`; declare
  `lovelace` in `after_dependencies` (the integration manages a Lovelace
  dashboard); drop the `homeassistant` key, which hassfest does not
  accept in a manifest. The minimum Home Assistant version (2026.2.0)
  stays in `hacs.json`, where HACS and the Marketplace read it.
- **`LICENSE`** is the plain MIT text again, so GitHub detects it as
  MIT. The trademark and non-affiliation notice moved to the README.

## 0.12.2 — 2026-11-02 (login backoff)

### Fixes

- **Rejected logins back off, then stop** (follow-up to Issue #13).
  When Verisure answered 403 to `mkLoginToken`, the coordinator
  logged in again on every 5 s poll — an account-lockout risk. After
  a rejection the client now waits 60 s, 2 min, 5 min, 15 min before
  the next login (no request sent in between; polls fail as
  `UpdateFailed`). One more rejection after that raises the new
  `LoginRejectedError` (an `AuthenticationError`): the coordinator
  raises `ConfigEntryAuthFailed`, HA stops polling and asks to
  re-enter credentials. A successful login resets the backoff.

### Tests

- `TestLoginBackoff` (`tests/test_client.py`), and
  `TestReloginRejected.test_exhausted_login_backoff_stops_polling`.

## 0.12.1 — 2026-11-02 (Issues #12, #13)

### Fixes

- **Null fields in `xSStatus` exceptions no longer make the alarm
  unavailable** (Issue #12). Verisure can list exception entries with
  null `deviceType` and `alias`; the strict arm-flow `ZoneException`
  model rejected the whole poll. `xSStatus` entries now parse into a
  dedicated `StatusException` with nullable fields. They are
  informational — nothing acts on them.
- **A 403 on login is no longer an "unexpected error"** (Issue #13).
  `mkLoginToken` answered 403 is reported as `APIResponseError`
  instead of `SessionExpiredError`, which escaped the coordinator's
  re-login handler. The poll now fails as a normal `UpdateFailed` and
  retries next interval.
- **Docs:** the force-arm automation example passed `entity_id` to
  `verisure_italy.force_arm`, which takes no fields and rejects it.

## 0.12.0 — 2026-10-17 (debug log redaction, installation identity)

Security release. Completes the 0.10.0 debug-log redaction.

### Fixes

- **`xSSrv` installation identity redacted from DEBUG logs.** `alias`
  (the installation street address), `sim` (SIM number) and `instIbs`
  were written in clear on every services fetch. They are now
  replaced with `<redacted>` at any depth, like the tokens and
  `numinst`. `alias` also hides zone names in logged arm-exception
  bodies; the raised error still names the zones.

### Tests

- `TestDebugLogRedaction` — xSSrv installation identity, and
  redaction at arbitrary nesting depth.

## 0.11.0 — 2026-10-17 (disarm confirmation)

Fixes phantom disarms: `xSStatus` briefly reporting "D" (~4 s) while
the panel stays armed, which HA published as `disarmed` and which
fired notifications, camera standby and the away safety net. Raw
captures and analysis in `docs/findings/phantom-disarm.md`.

### Changes

- **Externally-sourced "D" is confirmed before publishing.** When the
  client last tracked an armed state, a polled "D" is held (last
  confirmed state stays published, `currentStatus` untouched) and
  re-polled after the confirmation delay. Published only if "D"
  returns with the same `timestampUpdate`; any other state discards
  it (WARNING in the log), a new `timestampUpdate` restarts the wait.
  A "D" after our own disarm command, or on first refresh, is
  published immediately. Passive `xSStatus` only — no panel pings,
  nothing in the Verisure timeline.
- **New option `disarm_confirm_delay`** (seconds, 1–60, default 5 =
  one poll). Applied live from the options flow.
- `VerisureClient.observed_proto()` — public read of the last
  observed/commanded proto code.

### Tradeoff

A real disarm from the app or keypad reaches HA one confirmation
delay later (default ~5 s).

### Tests

- `TestDisarmConfirmation` (`tests/test_coordinator.py`) — phantom
  replayed from the 21:07 capture, real disarm from the 21:40
  capture, early re-poll, timestamp change, own disarm, first
  refresh, recheck scheduling.

## 0.10.0 — 2026-10-17 (debug log redaction)

Security release. Prerequisite for enabling `verisure_italy.client`
DEBUG logging on a live install, to capture the raw `xSStatus`
payloads behind phantom "D" (disarmed) reads.

### Fixes

- **Response bodies logged at DEBUG are now redacted.** `_execute_raw`
  wrote raw responses to the log, including the login JWT (`hash`)
  and `refreshToken` from `xSLoginToken` / `xSValidateDevice`, the
  capabilities JWT from `xSSrv`, and `numinst`. These keys are now
  replaced with `<redacted>` at any depth. Non-JSON bodies (WAF HTML)
  are logged unchanged.
- **`numinst` and `otpHash` redacted from logged request vars**,
  alongside `password`, `idDevice`, `idDeviceIndigitall`, `uuid`.

### Tests

- `TestDebugLogRedaction` (`tests/test_client.py`) — login, services,
  status and WAF bodies at DEBUG level.

## 0.9.6 — 2026-05-04 (Issue #7 — optional `configRepoUser`)

Bug-fix release for Issue #7 (`alan210874`, SDVFAST). The v0.9.4
partition gate added strict parsing of
`xSSrv.installation.configRepoUser`, which the API returns as
`null` on installs without per-user partition permissions. The
strict model raised `ValidationError` at `get_services()`,
crashed the coordinator's first refresh, and HA marked every
entity as "no longer provided".

### Fixes

- **`_ServiceInstallation.config_repo_user` now `Optional`.**
  Mirrors upstream `securitas-direct-new-api` (`responses.py:184`),
  which has always treated the field as `dict | None`.
- **`get_services()` falls back to empty partitions tuple** when
  `configRepoUser` is absent. `effective_family()` already demotes
  `PERI_CAPABLE` to `INTERIOR_ONLY` on empty partitions, so the
  fallback is the conservative path. `INTERIOR_ONLY` panels (e.g.
  SDVFAST) ignore partitions entirely — the empty tuple is a no-op
  there.

### Tests

- `TestSrvEnvelopeWithConfigRepoUser` — parses `null` and missing
  `configRepoUser` payloads (`tests/test_responses.py`).
- `TestGetServices.test_null_config_repo_user_yields_empty_partitions`
  — end-to-end through the client (`tests/test_client.py`).

## 0.9.5 — 2026-05-03 (HACS metadata fix)

Integration-only bump. No code changes; the `verisure-italy`
Python package stays at 0.9.4.

### Fixes

- **Lower `homeassistant` floor in `manifest.json`** from `2026.4.0`
  to `2026.2.0`, matching `hacs.json`. The 2026.4.0 floor was set
  arbitrarily during early-April work on Issue #3 and never
  required by code — every `homeassistant.*` symbol used by the
  integration has been stable since 2026.2 or earlier. Users on
  HA Core 2026.2.x–2026.3.x reported "Repository not found" /
  "Archivio digitale non trovato" because HACS hides repos whose
  `manifest.json` floor exceeds the installed HA version.

## 0.9.4 — 2026-05-01 (v0.9.3 superseded)

Bug-fix release for Issue #5 (`laurafabry`). The v0.9.3 fix
targeted the wrong root cause: the EST-based `effective_family`
demotion proved insufficient — laurafabry's SDVECU has `EST`
active in `xSSrv` and still rejects every `*PERI*` arm command.
The actual gate the official Verisure IT web app uses is the
per-user partition permission set in
`xSSrv.installation.configRepoUser.alarmPartitions`.

### Fixes

- **Partition-aware `effective_family`.** Signature changes to
  `effective_family(panel, alarm_partitions)`. A `PERI_CAPABLE`
  model whose `partition[id="02"].enterStates` is empty is demoted
  to `INTERIOR_ONLY` for arm-target selection, the proto→state
  reverse map, and the resolver's perimeter gate. Mirrors the web
  app's client-side `z()` function.
- **`SERVICES_QUERY` extended** to fetch
  `configRepoUser { alarmPartitions { id enterStates leaveStates } }`
  — same operation, additive field. New Pydantic models:
  `AlarmPartition`, `ConfigRepoUser`. Partition-id constants:
  `PARTITION_ID_MAIN`/`PERIMETRAL`/`ANNEX`.
- **Resolver diagnostic** for demoted PERI_CAPABLE installs now
  names the partition-permission gap rather than a missing service
  flag (the v0.9.3 message claimed `EST` was missing — wrong).
- **Diagnostics failure report** includes a partition snapshot, so
  future arm-failure reports self-diagnose.

### Removed

- The v0.9.3 EST-based demotion path. `ServiceRequest.EST` is
  retained as a recognised service code for visibility; it has
  zero capability-gate consumers as of v0.9.4. Same treatment as
  `PERI` (recognised, never gated on).
- `_DEFAULT_SERVICES` test fixture seed in
  `tests/test_alarm_panel_gate.py` (dead since the v0.9.4 entity
  reads `coordinator.alarm_partitions` only).

### Tests

- `TestAlarmPartition` — Pydantic round-trip + frozen.
- `TestEffectiveFamily` — rewritten around partitions; matrix:
  perimeter present, perimeter absent (laurafabry profile),
  INTERIOR_ONLY stable, missing PERIMETRAL row treated as no
  permission, every PERI_CAPABLE panel demotes uniformly.
- `TestResolverPerimeterGate` — SDVECU + empty partition-02 →
  `UnsupportedCommandError` with partition-permission detail
  (no `EST` in the message).
- `TestArmTargetsByFamily` — entity arm-target selection on the
  laurafabry profile picks `(PARTIAL, OFF)` and `(TOTAL, OFF)` for
  arm_home and arm_away respectively (covers both partition-02-empty
  and partition-row-absent shapes).
- `TestClientPartitionGate` — end-to-end through `client.arm()`:
  laurafabry-profile xSSrv response causes `UnsupportedCommandError`
  with no wire bytes sent.

### No changes to

- `PANEL_FAMILIES` (model-level classifier).
- `_PERI_COMMANDS` / `_COMMAND_REQUIRES`.
- The fail-secure proto→state mapping for INTERIOR_ONLY.

### Validation

- Live capture of maintainer's SDVECU+EST web session
  (`customers.verisure.it`) confirmed the wire shape and gate
  logic. See `docs/findings/configrepouser-partitions.md`.
- Live E2E on maintainer install: pending (Task 12 of the plan).
- Issue #5 fix verification by laurafabry: pending.

## 0.9.3 — 2026-04-30

Bug-fix release for Issue #4 (`laurafabry`). An SDVECU panel without
perimeter sensors provisioned (no `EST` service in `xSSrv`) rejected
every `arm_home` / `arm_away` from HA with `OperationFailedError`
code `101` / `error_mpj_exception`: the integration was sending
`ARMDAY1PERI1` / `ARM1PERI1` based on the model-level family, but
the panel has no perimeter to engage. Disarm worked.

### Fixes

- **Service-aware effective panel family.** New
  `verisure_italy.models.effective_family(panel, services)` is the
  single source of truth: a `PERI_CAPABLE` model whose `xSSrv` lacks
  `EST` is demoted to `INTERIOR_ONLY` for arm-target selection,
  proto→state mapping, and the resolver's perimeter gate. The HA
  entity reads `coordinator.active_services` at decision time, so
  the demoted install arms via `ARMDAY1` / `ARM1` (the correct
  Verisure-IT-web-app behaviour for that hardware).
- **`ServiceRequest.EST`** is now retained by `active_services()`.
  Previously dropped as "unknown" because no command requires it as
  a gate; in v0.9.3 it survives the parse so the family-demotion
  logic can read it.
- **Coordinator pre-fetches services on first refresh.** The xSSrv
  query now runs synchronously inside the first
  `_async_update_data` call, before any entity is constructed.
  Failure surfaces as `UpdateFailed` rather than silently falling
  back to model-level family — wrong family on a no-EST install
  means every arm command gets rejected on the wire.
- **Resolver reports the correct missing service.**
  `UnsupportedCommandError` raised against a runtime-demoted
  `PERI_CAPABLE` install names `EST` (sensors not provisioned);
  against a model-level `INTERIOR_ONLY` panel it still names `PERI`
  (no perimeter hardware at all). The two cases need different
  remediation, so the diagnostic block must distinguish them.

### Tests

- New `TestEffectiveFamily` in `tests/test_models.py` exhausts the
  matrix: PERI_CAPABLE with EST stays PERI_CAPABLE, without EST
  demotes; INTERIOR_ONLY is stable both ways; unknown panels raise
  `KeyError`; every PERI_CAPABLE model demotes uniformly.
- Resolver tests: SDVECU + no-EST → `UnsupportedCommandError(missing={EST})`
  for both `*_PERIMETER` arm targets, plus a positive case proving
  the demoted install accepts interior-only commands.
- Entity tests: SDVECU + no-EST coordinator services → arm targets
  `(PARTIAL/OFF)` and `(TOTAL/OFF)` instead of the perimeter-on
  variants.

### No changes to

- `PANEL_FAMILIES` (model-level classifier stays as-is).
- `_PERI_COMMANDS` and `_COMMAND_REQUIRES` tables.
- The fail-secure proto→state mapping for INTERIOR_ONLY (a
  perimeter proto on a demoted install is still a `KeyError`).

### Validation

Pending live E2E on maintainer's SDVECU+EST install (must still
arm/disarm cleanly). SDVECU-no-EST validation pending on reporter
side (Issue #4); will stay open until confirmed.

## 0.9.2 — 2026-04-24

Bug-fix release for Issue #3 (SDVFAST panel, `alan210874`). Every
arm/disarm button errored on `INTERIOR_ONLY`-family panels (SDVFAST,
SDVFSW): the entity layer hard-coded `PARTIAL/ON` and `TOTAL/ON` as
arm targets, so the resolver picked perimeter-inclusive commands
(`ARMDAY1PERI1`, `ARM1PERI1`) that the family gate correctly
rejected as unsupported on panels without perimeter sensors.

### Fixes

- **Panel-family-aware HA state mapping.** Arm targets and the
  reverse `AlarmState → AlarmControlPanelState` map are now keyed by
  `PanelFamily`. `PERI_CAPABLE` panels keep the existing
  `PARTIAL/ON` and `TOTAL/ON` targets; `INTERIOR_ONLY` panels
  collapse to `PARTIAL/OFF` and `TOTAL/OFF`, matching the Verisure
  IT web app (which emits `ARMDAY1` / `ARM1`, not the `PERI1`
  variants, on these panels). Proto codes `P` / `T` received from
  `INTERIOR_ONLY` panels now surface as `ARMED_HOME` / `ARMED_AWAY`
  rather than the semantically-wrong `ARMED_CUSTOM_BYPASS`.
- **Fail-secure on family-impossible states.** Perimeter-involving
  states are absent from the `INTERIOR_ONLY` reverse map by design —
  a panel returning one (shouldn't happen; sensor hardware isn't
  present) raises `KeyError` and crashes loud per the CLAUDE.md
  fail-secure contract.
- **No changes to the client, resolver, or models.** The fix is
  scoped entirely to the HA entity layer; `verisure_italy/` is
  byte-identical to 0.9.1 aside from the version bump.

### Validation

Full live E2E cycle on SDVECU (PERI_CAPABLE) — disarm → arm_home →
disarm → arm_away → disarm — confirms no regression on the
maintainer's panel. SDVFAST / SDVFSW validation pending on reporter
side; Issue #3 will stay open until confirmed.

## 0.9.1 — 2026-04-24

Hardening release. Follow-up to the 0.9.0 full codebase review (34
findings). All HIGH + MEDIUM items addressed, 0 CRITICAL outstanding.
Every change verified on a live installation with the full E2E cycle
(disarm → arm_home → disarm → arm_away → disarm → capture 6 cameras).

### Security / fail-secure

- **Race-free arm/disarm mutations.** `VerisureCoordinator` now exposes
  an async `suppress_updates()` context manager; the alarm entity
  wraps every mutation in it alongside `_arm_lock`. A background poll
  landing mid-transition can no longer overwrite the ARMING / DISARMING
  placeholder with a stale panel snapshot. (M3)
- **Fail-secure on `OperationTimeoutError`.** Arm/disarm timeout no
  longer reverts the UI to a guessed prior state. The entity now shows
  UNKNOWN and triggers a forced refresh — the real panel state resolves
  on the next poll. `OperationFailedError` (explicit panel rejection)
  keeps the old revert behaviour, since that outcome is unambiguous. (M6)
- **Force-arm context auto-expires when the panel moves on.** If the
  user arms via the Verisure mobile app (or another HA automation)
  while a 120s force-arm context is still live, the coordinator update
  handler clears the stale `reference_id` / `suid` instead of letting
  a future "Force Arm" press fire an invalid token. (M4)
- **Structured audit log for every force-arm attempt.** One grep-stable
  `FORCE_ARM_AUDIT { … }` line per attempt — success, noop, timeout,
  or failure — carrying reference_id, suid, mode, bypassed zones,
  proto-before, duration, and (on non-success) error class + message.
  Satisfies the CLAUDE.md audit-trail requirement for the most
  security-sensitive mutation in the codebase. (M17)

### Reliability

- **Typed `SameStateError`.** A benign race where the entity's cached
  view said "not in target" but the client's `_last_proto` had already
  caught up used to raise a bare `ValueError` and surface a raw
  traceback. Now returns through a typed `SameStateError(VerisureError)`;
  the client skips the failure report, the entity logs at INFO and
  returns silently. (M15)
- **Config-entry schema v2.** The config flow now persists the full
  `Installation` dump instead of three scalar strings with empty-string
  placeholders for missing metadata. `async_migrate_entry` synthesises
  v2 from the three v1 scalars; v1 entries stay readable for downgrade
  compatibility. (H2)
- **Session-expired re-login maps network errors correctly.** A
  transient `APIConnectionError` during the inner `client.login()` +
  `get_general_status()` retry was bubbling out unhandled; now wrapped
  as `UpdateFailed` (coordinator retries on the next interval) instead
  of masquerading as `ConfigEntryAuthFailed` (which would trigger HA's
  re-auth dialog even though the user's credentials are fine). (M9)

### UX

- **Config flow surfaces network / schema errors as form errors.**
  `APIConnectionError` / `APIResponseError` / `WAFBlockedError` now map
  to `cannot_connect`; pydantic `ValidationError` maps to `unknown`.
  No more raw tracebacks on login / 2FA / reauth / reconfigure
  screens. New translation strings added. (M10, M8)
- **Dashboard `except Exception` narrowed.** Both the Lovelace
  panel-register path and the dashboard-setup path now catch only the
  expected `AttributeError / KeyError / TypeError / ImportError /
  OSError` drift modes from HA's private Lovelace internals; real
  programming errors surface. (H1)
- **Thumbnail timestamp parse fallback is logged.** A non-ISO-8601
  upstream timestamp now emits a WARNING before falling back to local
  time; drift no longer goes unnoticed. (M16)

### Typing / code-hygiene

- **`CommandResolver` → Pydantic.** Last remaining `@dataclass` in the
  codebase converted to `BaseModel` + frozen config, matching the
  "Pydantic models only" rule in CLAUDE.md. (M1)
- **Lovelace cards are TypedDict.** `dashboard.py` now declares
  `PictureEntityCard / TileCard / MarkdownCard / AlarmPanelCard /
  VerticalStackCard / ConditionalCard / GridSection / SectionsView /
  LovelaceConfig`. A typo in a card-key name is now a pyright error
  instead of a silent runtime bug. (M12)
- **`tz=UTC` on every `datetime.now()` used for calculations.** Overlay
  text still uses local time (that's a display value, not a comparison
  operand). (M2)
- **Force-context clear paths unified.** The timer-expiry callback now
  routes through `_clear_force_context` rather than duplicating clear +
  notify logic inline. (M5)
- **Manifest declares HA 2026.4 minimum.** The thread-safety patterns
  the code relies on (deferred `hass.async_create_task` for
  `async_call_later` callbacks) were introduced in 2026.4. (M19)
- **`# type: ignore` now carries pyright error codes and justifications.**
  Architecture test `test_no_blanket_type_ignore` enforces it. (M18)

### Dev

- **`tests/test_coordinator.py` + expanded `tests/test_alarm_panel_gate.py`**
  cover the new race guard, `SameStateError` catch paths, stale-context
  eviction, fail-secure-on-timeout behaviour, and the force-arm audit
  format. 320 tests pass, 0 pyright errors, ruff clean.
- **`docs/reviews/2026-04-24-codebase-review.md`** — the full multi-agent
  review report that drove this release.

### Deferred

- M7 (client → HA model-leak boundary) — structural, deserves a design
  pass rather than a patch.
- M20 (gate tests full `__init__` path) — the current `__new__` bypass
  fixture costs less than a fake-HA harness would.

## 0.9.0 — 2026-04-24

### Added
- Support for all 8 Italian Verisure panel types: `SDVECU`, `SDVECUD`,
  `SDVECUW`, `SDVECU-D`, `SDVECU-W`, `MODPRO`, `SDVFAST`, `SDVFSW`.
  Classification (peri-capable vs interior-only) is encoded in
  `PANEL_FAMILIES`. See `docs/findings/arm-command-vocabulary.md`.
- `CommandResolver` — panel-aware, current-state-aware, capability-gated
  command selection. Matches the decoded Verisure web resolver.
- `ArmCommand` extended with the full wire vocabulary (`ARMINTFPART1`,
  `ARMPARTFINTDAY1`, `ARMPARTFINTNIGHT1`, `ARMNIGHT1`, `ARMANNEX1`,
  `DARMANNEX1`, `ARMINTEXT1`, `DARMPERI`).
- `ServiceRequest` enum + `active_services()` helper for capability gating.
- `StateNotObservedError` — raised when arm/disarm is attempted before
  the first `xSStatus` observation (integration reload race; surfaces
  as a visible HA notification instead of an unhandled traceback).
- `UnsupportedCommandError` — raised before any HTTP call when the
  panel's active services don't cover the requested command.
- Automation script `scripts/dissect-web-bundle.sh` — auto-detects the
  latest Verisure web bundle version, downloads it, and prints the
  panel roster + full `ArmCodeRequest` / `DisarmCodeRequest` enums +
  decoded target→command resolver. Run before each release to catch
  upstream API drift.
- Structured failure reports on arm/disarm errors. On failure, a single
  ERROR-level log entry is emitted wrapped in `=== VERISURE ARM FAILURE
  BEGIN ===` / `=== VERISURE ARM FAILURE END ===` (or `DISARM`) markers.
  The block contains panel, family, hashed numinst, current proto,
  selected command, active services, and the exception type/code/message.
  HA notifications now direct users to copy-paste this block into a new
  GitHub issue for diagnostics. PII-safe by construction.
- `format_failure_report()` added to `verisure_italy.diagnostics` (which
  now also hosts the existing `run_probe`); `verisure_italy/probe.py`
  was merged into `diagnostics.py`.
- HA entity layer short-circuits redundant arm/disarm presses at the
  entity layer (DEBUG log) instead of paying a round-trip or raising.

### Changed
- `client.arm()` / `client.disarm()` consult `CommandResolver` instead
  of a static lookup. `disarm()` no longer hardcodes `DARM1DARMPERI` —
  interior-only panels correctly get `DARM1`.
- Active services are fetched from `xSSrv` once per session and cached
  per installation; previously they would have been re-fetched on every
  arm/disarm. Cache invalidates on capabilities-token rotation.
- HA UI now hides arm buttons while the panel is armed. Mirrors the
  Verisure mobile app: armed → armed interior transitions
  (`arm_home` → `arm_away` etc.) are rejected by the panel with
  `error_code 106` / "Request not valid for Central Unit", so the
  user must disarm first. `supported_features` is now a dynamic
  property that only exposes `ARM_HOME | ARM_AWAY` when disarmed;
  `_async_arm` enforces the same rule in code as belt-and-braces
  against direct service calls (automations, REST).
- Cross-perimeter armed transitions are now rejected by
  `CommandResolver` instead of silently resolving to the wrong wire
  command. For example, `TOTAL_PERI` → `PARTIAL` (perimeter OFF) used
  to pick `ARMDAY1` under the old `STATE_TO_COMMAND` lookup — applied
  to an armed panel, that's the wrong command. The resolver now
  raises `ValueError("Cross-perimeter armed transition not supported")`;
  caller must disarm first. Fail-secure safety addition.

### Removed
- `STATE_TO_COMMAND` (replaced by `CommandResolver`).
- `tests/test_state_mapping.py` (coverage moved to `tests/test_resolver.py`
  and the primary `_STATE_MAP` asserts in `tests/test_alarm_panel_gate.py`).

### Fixed
- #3 — SDVFAST panel: no longer refused at the supported-panel gate;
  commands route correctly through the capability filter. First live
  arm/disarm from a SDVFAST user will confirm the proto response codes
  (fail-secure on unknown codes — crash loud, no silent defaults).

## 0.8.5 — 2026-04-20

Reliability — recover from server-side session invalidation (Mode C).

### Bugfixes
- **Stale capabilities token no longer traps the integration in an infinite `SessionExpiredError` loop**. On 2026-04-20 21:07 UTC — a few hours after v0.8.4 shipped — the alarm entity went `unavailable` and every 5s poll raised `SessionExpiredError` from the `Status` operation, indefinitely. The coordinator's existing `except SessionExpiredError → login() + retry` recovery refreshed `_auth_token` but **not** the per-installation capabilities JWT: `_ensure_auth` trusted the local JWT `exp` claim (fresh until tomorrow), skipped the `get_services()` refresh, and sent the same stale capabilities to the server, which kept rejecting it. The error then escaped every handler, logged as "Unexpected error fetching verisure_italy data", and the cycle continued until HA restart. Fix: `_execute` now catches `SessionExpiredError` from `_check_graphql_errors`, nukes `_auth_token` and the installation's capabilities cache, then re-raises. The next `_ensure_auth` sees tokens missing → full refresh (`login()` + `get_services()`) → recovery works on the next tick. See `docs/findings/unavailable-flapping.md` (Mode C).

## 0.8.4 — 2026-04-20

Reliability — absorb transient upstream failures, stop classifying server bugs as auth errors.

### Bugfixes
- **Transient Verisure backend errors no longer lock the integration out**. On 2026-04-20 a Node.js "Cannot read properties of undefined" bug on Verisure's login endpoint left `alarm_control_panel.verisure_alarm` unavailable for ~6 hours — the coordinator had classified the upstream JS error as `AuthenticationError`, which HA translates into `ConfigEntryAuthFailed` (Repair card, zero auto-retry). The blanket `APIResponseError → AuthenticationError` conversion inside `login()` has been removed. `AuthenticationError` is now reserved for confirmed credential problems (null auth token in response, malformed JWT); generic upstream errors propagate as `APIResponseError` and flow through the normal `UpdateFailed` path. True credential failures still surface via Repair card.
- **Transient HTTP / network blips no longer flap the entity to `unavailable`**. `APIConnectionError` (TCP reset, DNS hiccup) and 5xx `APIResponseError` are retried up to 3 times inside a single coordinator tick with exponential backoff (5s, 10s; ±20% jitter). Genuine persistent failures still surface as `UpdateFailed` after the third attempt. WAF blocks, session expiry, 2FA, and 4xx are never retried — each has its own recovery path. Observed pre-fix rate: ~8 single-tick unavailable flaps/day from Verisure backend instability. Expected post-fix rate: zero flaps from single blips.

### Docs
- `docs/findings/unavailable-flapping.md` — root cause, design constraints (no SMS without user approval, fail-secure preserved), fix rationale, and test strategy.

## 0.8.3 — 2026-04-20

Fail-secure gate against unverified panel types + diagnostic probe + CLI.

### Security & Correctness
- **SUPPORTED_PANELS allowlist gate** ([#1](https://github.com/vjt/ha-verisure-italy/issues/1)) — arm/disarm are refused with `UnsupportedPanelError` on panels not on the allowlist (currently: `SDVECU`). Zero bytes are sent to the panel. Previously, hardcoded `STATE_TO_COMMAND` mutation strings were sent blindly to whatever panel the account reported, silently failing against non-SDVECU hardware (e.g. `CENT`). No blind commands, no guessing — fail-secure.
- **Diagnostic probe** — new `verisure_italy.probe.run_probe()` dumps the panel's declared capabilities (services with attributes, raw device list, server-cached alarm status) as redacted JSON for diagnosing unsupported panels. Strictly read-only: only `xSSrv`, `xSDeviceList`, `xSStatus` — no `xSCheckAlarm` (that one pings the panel), no arm/disarm. PII (numinst, names, phones, addresses, device serials, JWT tokens, reference IDs) is stripped at the boundary; a unit test asserts every sensitive field is scrubbed.
- **Unsupported-panel notification + log emission** — when a user on an unverified panel tries to arm/disarm, the integration emits the probe to the HA log between `VERISURE PROBE BEGIN` / `END` markers and raises a persistent notification instructing the user to search existing issues or open a new one with the probe output.

### Tooling
- **`verisure-italy-cli`** — new read-only diagnostic CLI (`login` / `probe` / `logout`). Shares the library with HA: same output, two reporting paths. Optional for users (same data available in HA logs); meant for fast iteration when diagnosing new panel types without HA restarts. Installable via `pip install verisure-italy`, also runnable from a bare repo clone via `./scripts/verisure-italy-cli`. Session cached at `$XDG_CACHE_HOME/verisure-italy/session.json` with mode 0600; password never persisted.
- **Debug logging on arm/disarm paths** — every GraphQL call logs sanitized request variables and response envelope at DEBUG; arm/disarm entry, panel accept, poll iteration, and `_last_proto` transitions are all traced. Enable with `logger: custom_components.verisure_italy: debug` + `verisure_italy: debug`. Users on unsupported panels can send the probe plus these logs without installing anything.

### API Client
- **`Service.attributes` parsed** — the `attributes` wrapper returned by `xSSrv` was previously requested in GraphQL but discarded. Now parsed as `list[ServiceAttribute]` (name, value, active). Load-bearing for panel-type discovery.
- **`VerisureClient.get_raw_device_list()`** — unfiltered `list[RawDevice]` from `xSDeviceList` (pre-existing `list_camera_devices` now delegates to it).
- **`VerisureClient.refresh_token`** property — read-only accessor for the refresh token.

### Docs
- `docs/findings/panel-types.md` — supported-panel workflow and the process for adding new panels.
- `docs/findings/panel-SDVECU-probe.json` — redacted reference probe for the verified SDVECU panel.

## 0.8.2 — 2026-04-17

Bugfix release — config flow resilience (continued).

### Fixes
- **`Installation` metadata fields accept null** ([#2](https://github.com/vjt/ha-verisure-italy/issues/2)) — Verisure returns `null` for optional installation fields (`name`, `surname`, `address`, `city`, `postcode`, `province`, `email`, `phone`, `type`), crashing the config flow with Pydantic `string_type` errors when picking among multiple installations. These nine fields are pure metadata — the integration only reads `number`, `panel`, `alias` — so they are now `str | None`. The three load-bearing fields stay strict.

## 0.8.1 — 2026-04-17

Bugfix release — config flow resilience.

### Fixes
- **`RawDevice.is_active` accepts null** ([#1](https://github.com/vjt/ha-verisure-italy/issues/1)) — Verisure started returning `isActive: null` for some devices in `xSDeviceList`, breaking setup with a Pydantic `bool_type` validation error. Field is now `bool | None`. Camera filter changed to only skip explicit `False` (null devices treated as active), matching the upstream [guerrerotook/securitas-direct-new-api](https://github.com/guerrerotook/securitas-direct-new-api) behavior — three years of Spain traffic beats our guess.

## 0.8.0 — 2026-04-04

Full codebase review (8 parallel agents, 43 findings). All HIGH and MEDIUM items resolved. Clean pyright (0 errors, 14 seconds). 165 tests.

### Security & Correctness
- **Session recovery in arm/disarm** — `SessionExpiredError` during arm/disarm now triggers re-login + retry instead of failing with "unexpected error" while the panel may have actually armed
- **Honest state during force-arm** — entity shows DISARMED (the truth) instead of lying with ARMING for up to 120s. Force-arm status communicated via dashboard alert banner, buttons, and notifications
- **Deterministic force-arm expiry** — 120s timer via `async_call_later` instead of checking at poll boundaries (was up to 420s with long poll intervals)
- **Unknown state persistent notification** — unknown proto codes now create a persistent notification + fire `verisure_italy_unknown_state` event, not just a log entry
- **Duplicate installation guard** — config flow aborts if the same installation is already configured
- **Arm error details preserved** — non-force-arm errors now surface panel error code and type (was discarded by generic poll machinery)
- **`_last_proto` synced from polls** — first arm/disarm after startup sends real proto code, not empty string
- **PanelError.code and .type required** — malformed error responses crash at parse boundary instead of silently accepting null diagnostics
- **Undeclared GraphQL variables removed** — stopped sending `currentStatus` in queries that don't declare it

### Architecture
- **Arm/disarm moved to coordinator** — entity no longer calls `coordinator.client.*` directly. Session recovery lives in one place
- **`ConfigEntry.runtime_data`** — replaced `hass.data[DOMAIN]` dict pattern with typed `VerisureConfigEntry` for type-safe coordinator access
- **`CameraRefreshable` Protocol** — replaced `list[object]` + `hasattr` duck typing with proper Protocol
- **`_execute_raw` / `_execute` split** — `validate_device` OTP flow no longer re-parses response. One parse pass, no side channels
- **Entry-scoped background tasks** — dashboard setup and thumbnail refresh use `async_create_background_task` for auto-cancellation on unload
- **Thread-safe force context expiry** — timer callback dispatches state writes via `async_create_task`

### UI & UX
- **Buttons hidden from auto-generated dashboard** — all buttons marked as `EntityCategory.DIAGNOSTIC` with `entity_registry_visible_default=False`
- **Dashboard "Arming blocked" banner** — conditional alert card appears when force-arm is pending
- **Reauth strings** — reauth flow steps now have proper labels instead of raw field names
- **services.yaml cleaned** — removed phantom `entity_id` field that handlers ignored
- **CameraGroup sentinel fix** — empty-string sentinel replaced with `None` + explicit check
- **Reauth/reconfigure `.get()` removed** — direct subscript on required config data

### Tests & Tooling
- **7 new tests** — `validate_device` OTP flow, unknown proto code propagation, state map sync cross-check
- **`scripts/check.sh`** — chains pyright + pytest + ruff in one command
- **pyright runs in 14 seconds** — `include` config limits analysis to project sources only

### Docs
- **Example automations expanded** — 8 battle-tested recipes with prerequisites (presence sensors, binary sensor templates)
- **Force-arm screenshot** — dashboard with "Arming blocked" banner
- **Events reference** — `verisure_italy_arming_exception` and `verisure_italy_unknown_state`

### v0.7.0 post-release fixes (included)
- Config flow skips 2FA when device is already validated
- `asyncio.Lock` guards concurrent arm/disarm/force-arm
- `ValidationError` and `TwoFactorRequiredError` caught in coordinator polling
- Use HA's shared `ClientSession` instead of standalone sessions
- Dashboard setup wrapped in try/except with persistent notification on failure
- Disarm status poll preserves error codes from panel
- Camera overlay timestamps use local time, not UTC

## 0.7.0 — 2026-04-04

Security hardening, type safety, HA pattern fixes from full codebase review.

### Added
- **Reauth flow** — HA-initiated credential refresh on `ConfigEntryAuthFailed`, with full 2FA support. No more "remove and re-add" when credentials expire
- `ForceArmContext` Pydantic model — typed force-arm state replaces `dict[str, Any]` across coordinator, alarm entity, and buttons
- `ForceArmable` Protocol — typed `alarm_entity` back-reference replaces `Any`
- `_AlarmOperationBase` base class — eliminates triplicated `proto_code`/`alarm_state`/`is_pending` properties
- Startup assertion that `_STATE_MAP` covers all `PROTO_TO_STATE` values
- `asyncio.gather` exception logging in parallel camera capture

### Changed
- `parse_proto_code` raises `UnexpectedStateError` (was `ValueError` — the coordinator catch was dead code)
- `_STATE_MAP[]` crash-loud on unknown alarm states (was `.get()` returning `None`)
- Arm/disarm/force-arm catch all `VerisureError` + `ValidationError` with state recovery and persistent notification (was missing `APIConnectionError`, `WAFBlockedError`, `SessionExpiredError`)
- `_overlay_text` dispatched via `async_add_executor_job` in `_try_full_image` (was blocking event loop)
- Camera entities and capture buttons inherit `CoordinatorEntity` for proper availability tracking
- Module-level `_CAMERA_ENTITIES` global replaced with `coordinator.camera_entities`
- `VerisureStatusData` converted from `@dataclass` to Pydantic `BaseModel`
- All JWT/auth datetime comparisons use UTC-aware timestamps
- `check_request_images_status` raises `OperationFailedError` on ERROR response (was treating it as "done")
- `_check_graphql_errors` catch-all for unrecognized GraphQL errors (was silently swallowed)
- Dashboard entity matching uses `endswith()` instead of fragile substring contains
- Service schemas cleaned up (removed unused `entity_id` parameter)

### Removed
- Dead `ArmPanelResponse` model (never used, `ArmPanelEnvelope` had its own inline result)

## 0.6.0 — 2026-04-04

Force-arm UX, reconfigure flow, state management overhaul.

### Added
- **Force Arm / Cancel Force Arm button entities** — appear on the dashboard when arming is blocked by open zones. One tap to bypass, one tap to cancel. Auto-hide after use or 2-minute expiry
- Force Arm button exposes `open_zones` and `mode` as state attributes for automation use
- **Reconfigure flow** — change API credentials without removing the integration, with full 2FA support
- Conditional dashboard cards for force-arm buttons (hidden when unavailable)
- Smoke test script (`scripts/smoke_test.sh`) for post-HA-update verification
- INFO/WARNING logging for all arm, disarm, force-arm, and exception flows

### Changed
- Force context moved from alarm entity to coordinator (shared state between alarm and button entities)
- Alarm entity reference stored on coordinator (replaces fragile `entity_components` internal lookup)
- `_arm_in_progress` flag suppresses coordinator state updates during API calls
- Split `_clear_force_context` (immediate, for cancel/error) and `_expire_force_context` (silent, for success paths) to avoid stale-data state flicker
- Stale force context cleared on successful arm/disarm (not just on expiry)

### Fixed
- Force-arm `suid` parameter — Verisure API requires both `forceArmingRemoteId` and `suid`
- Spurious DISARMED→ARMING state transitions during arm operations (caused "Already running" on automations)
- Alarm state no longer flashes to DISARMED between ARMING and force context set

## 0.5.1 — 2026-04-03

### Changed
- Default poll timeout from 30s to 60s
- Auto-managed dashboard title to "Verisure" (was "Verisure Italy")
- Dashboard set as non-editable via frontend panel API

## 0.5.0 — 2026-04-03

Auto-managed dashboard, configurable poll parameters, entity ID cleanup.

### Added
- Auto-managed Lovelace dashboard in the sidebar (self-registering via `frontend.async_register_built_in_panel`)
- "Capture All Cameras" button entity on the alarm device
- Configurable poll interval (3–300s), poll timeout (15–120s), and poll delay (1–10s) from options UI — live-applied without restart
- Sections layout dashboard: alarm panel + capture-all on the left, camera grid on the right

### Changed
- Entity IDs cleaned up: `camera.verisure_{name}`, `button.verisure_{name}_capture`, `button.verisure_capture_all_cameras`
- Device names prefixed with "Verisure" for clear identification
- Dashboard entities grouped by `device_id` from entity registry (not string matching)
- Capture buttons become unavailable during capture (visual feedback)

## 0.4.1 — 2026-04-03

### Fixed
- Image overlay runs in executor to avoid blocking the HA event loop (Pillow font loading does scandir)

## 0.4.0 — 2026-04-03

Camera support for Verisure Italy panels.

### Added
- Camera entities: one per physical camera device (QR, YR, YP, QP types)
- Camera device discovery via xSDeviceList (filters active camera types)
- On-demand image capture via `verisure_italy.capture_cameras` service
- Per-camera capture button entities for one-tap image refresh from UI
- Camera name and timestamp overlay on captured images (Pillow)
- Full-resolution image upgrade when panel supports it (get_photo_images)
- Passive thumbnail refresh on startup from Verisure CDN (no panel ping)
- GraphQL queries: xSDeviceList, xSRequestImages, xSRequestImagesStatus, xSGetThumbnail, xSGetPhotoImages
- Pydantic models: CameraDevice, RawDevice, Thumbnail, PhotoImage, PhotoDevice, RequestImagesResult, RequestImagesStatusResult
- `ImageCaptureError` exception for capture timeouts and invalid image data
- 31 new tests for camera models, response envelopes, and client methods

### Changed
- Sequential camera capture (one at a time) to avoid overwhelming panel API
- `capture_image` client method raises `ImageCaptureError` instead of returning None
- Device type mapping uses direct dict lookup (crash on unknown type)
- Non-numeric camera device codes skip with warning instead of silently defaulting to 0
- Camera entities track availability via coordinator state

### Removed
- Periodic capture timer (thumbnails only change after active capture)
- Camera capture interval from options flow (captures are on-demand only)

## 0.3.4 — 2026-04-03

HA integration live on HACS. Published to PyPI as `verisure-italy`.

### Added
- Home Assistant integration (`custom_components/verisure_italy/`)
- AlarmControlPanelEntity: arm home (B), arm away (A), disarm (D)
- Three non-primary states displayed as ARMED_CUSTOM_BYPASS (E, P, T)
- Config flow with 2FA phone picker and installation selection
- DataUpdateCoordinator polling xSStatus every 5s (passive, no timeline spam)
- Force-arm flow: ArmingExceptionError, xSGetExceptions, forceArmingRemoteId
- `verisure_italy.force_arm` / `force_arm_cancel` services
- Persistent notifications for arm failures and open zones
- `verisure_italy_arming_exception` event for automation
- Device info with installation alias and panel model
- Italian shield flag brand icon (HA 2026.3+)
- services.yaml for service definitions
- HACS support (hacs.json)
- MIT license with Verisure non-affiliation disclaimer

### Changed
- Renamed `verisure_api` → `verisure_italy` (import name matches PyPI)
- Renamed `custom_components/verisure_it` → `custom_components/verisure_italy`
- Package published as `verisure-italy` on PyPI
- ARM_PANEL_MUTATION and ARM_STATUS_QUERY updated with forceArmingRemoteId
- `GeneralStatus` model now parses `exceptions` field from xSStatus

### Fixed
- Async service calls (sync `services.call` in async context caused deadlock)
- `APIResponseError` caught in coordinator (no more unavailable blips)
- `PanelError` model: added `suid` field

## 0.2.0 — 2026-04-02

E2E validated API client against live Verisure IT panel.

### Added
- Client integration tests with aioresponses (39 tests mocking HTTP boundary)
- `object` annotation ban in architecture tests (exempts `__eq__`/`__ne__` dunders)
- `PanelError` typed model for arm/disarm error details
- `asyncio.Lock` on token refresh preventing concurrent race condition
- E2E test scripts for manual live API testing (gitignored)

### Fixed
- `Installation.number` needs `Field(alias="numinst")` — real API field name
- `validate_device` returns `hash=null` on success (Verisure IT behavior)
- Poll result fields (numinst, protomResponse, etc.) are null during WAIT state
- `Service.description`, `_OtpResult.msg`, `ValidateResult.msg` can be null
- ERROR poll results now raise `OperationFailedError` instead of `ValueError`
- Explicit None crash on completed operations instead of `or ""` fallbacks

### Removed
- Dead `_try_extract_otp` method (always re-raised, never extracted)
- Dead `graphql_errors` field from `APIResponseError` (always None)
- `dict[str, object]` — replaced with typed `PanelError` model

## 0.1.0 — 2026-04-02

Initial foundation.

### Added
- Project scaffold with CLAUDE.md encoding security-first design tenets
- Six-state alarm model: two-axis (interior OFF/PARTIAL/TOTAL × perimeter OFF/ON)
- Proto response code mapping confirmed from live SDVECU panel (D, E, P, B, T, A)
- Pydantic data models for all API request/response types — zero `Any`
- Typed response envelopes: every GraphQL operation parsed from JSON into Pydantic models
- VerisureClient: async aiohttp client for Verisure Italy GraphQL API
- GraphQL query/mutation definitions (diffable against upstream securitas-direct-new-api)
- Exception hierarchy: one class per failure mode (auth, 2FA, WAF, timeout, etc.)
- AST architecture tests enforcing no `Any`, no bare `dict`, no `object`, no blanket `type: ignore`
- 43 tests passing, pyright strict 0 errors, ruff clean

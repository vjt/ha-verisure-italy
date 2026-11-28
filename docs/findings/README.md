# Findings

Reverse-engineered protocol behavior, API quirks, and tuning results
for the Verisure IT cloud API. These are captures from live systems —
timestamps on each file indicate when the observation was made.

The Verisure API is undocumented. Everything here was discovered by:
- Live E2E testing against the customer's own panel
- Capturing webapp traffic via browser DevTools
- Diffing behavior against the upstream
  `securitas-direct-new-api` project

## Contents

- [`verisure-api.md`](verisure-api.md) — auth flow, field quirks,
  open-zone behavior, trigger detection TODO
- [`arm-exception-flow.md`](arm-exception-flow.md) — full arm →
  exception → force-arm capture
- [`cameras.md`](cameras.md) — hardware limits, active vs passive
  capture, undiscovered APIs
- [`camera-capture-tuning.md`](camera-capture-tuning.md) — 2 s
  stagger sweet spot for parallel captures
- [`panel-types.md`](panel-types.md) — supported panel types and the
  workflow for adding a new one
- [`arm-command-vocabulary.md`](arm-command-vocabulary.md) — complete
  `ArmCodeRequest` / `DisarmCodeRequest` enum + decoded target→command
  resolver + panel roster (8 panels, two families) extracted from the
  web bundle
- [`configrepouser-partitions.md`](configrepouser-partitions.md) —
  per-user perimeter permission gate
  (`xSSrv.installation.configRepoUser.alarmPartitions[id="02"]`)
  that supersedes the v0.9.3 EST hypothesis (Issue #5)
- [`timeline-api.md`](timeline-api.md) — `xSActV2` / `ActV2Timeline`
  query shape + response, signal type codes observed, basis for a
  future dashboard card
- [`panel-SDVECU-probe.json`](panel-SDVECU-probe.json) — redacted
  reference probe for the verified SDVECU panel
- [`unavailable-flapping.md`](unavailable-flapping.md) — why the
  alarm entity flaps to `unavailable` and the 6h sticky outage root
  cause (over-broad `AuthenticationError` classification)
- [`phantom-disarm.md`](phantom-disarm.md) — `xSStatus` briefly
  reports "D" while the panel stays armed; raw captures vs a real
  disarm, and the timestampUpdate-based confirmation (v0.11.0)
- [`panel-unresponsive.md`](panel-unresponsive.md) — the panel stops
  answering while `xSStatus` keeps serving its last record; the 20:32
  `error_no_response_to_request` sequence and the panel unresponsive
  binary sensor built on it

Automation: [`scripts/dissect-web-bundle.sh`](../../scripts/dissect-web-bundle.sh)
auto-detects the latest web bundle, downloads it, and regenerates the
enum / resolver / panel-roster sections above.

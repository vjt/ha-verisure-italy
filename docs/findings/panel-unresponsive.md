# Panel unresponsive — the panel stops answering, `xSStatus` keeps serving

Observed 2026-11-28 on the maintainer's SDVECU with
`verisure_italy.client` DEBUG logging. Times are local (UTC+1). The
same `error_no_response_to_request` was already seen on 2026-10-23.

## What happened

- A disarm sent by HA logged `Disarmed successfully`. Its
  `protomResponse` was only logged at DEBUG, so what the panel answered
  is not known.
- Right after, `xSStatus` returned status `T` with a `timestampUpdate`
  one second before the disarm returned, and kept returning exactly that
  — same status, same `timestampUpdate` — on every 5 s poll for 2.5
  hours. The entity showed `armed_custom_bypass`; the panel was in fact
  disarmed.
- A manual disarm from HA at the end of that window got no answer from
  the panel (sequence below).
- Verisure later said they had run a remote update on the panel, and saw
  only one attempt, at 20:30.

## 20:32 sequence (redacted)

Summarised from the DEBUG log; reference ids and installation number
removed.

```
20:32:09  resolver: currentStatus 'T' -> DARM1
20:32:09  xSDisarmPanel   res=OK     msg="alarm-manager.processed.request"
          xSDisarmStatus  res=WAIT   (x3)
20:32:18  xSDisarmStatus  res=ERROR  msg="alarm-manager.error_no_response_to_request"
                          protomResponse=null  protomResponseDate=<set>
```

## Findings

1. **The cloud keeps serving the panel's last record while the panel is
   silent.** Nothing in `xSStatus` says so: valid status, well-formed
   response. The only trace is a `timestampUpdate` that stops moving.
2. **A still `timestampUpdate` is normal on its own.** A real disarm
   left alone repeats the same `timestampUpdate` for as long as nothing
   happens (`phantom-disarm.md`). It only means something once a
   command has gone unanswered.
3. **`error_no_response_to_request` comes back as an ordinary status
   poll `ERROR`**, not as an HTTP or GraphQL error. `verisure-api.md`
   records the same `msg` for a disarm attempted without permission, so
   on an install where the user cannot disarm, every disarm attempt
   counts as "no response".
4. **Hypothesis, not measured:** the first disarm "succeeded" with
   `protomResponse` `T`. The `T` record the cloud then served was stamped
   one second before the disarm returned, and `timestampUpdate` matches
   a command's `protomResponseDate` (`phantom-disarm.md`, finding 2).
   The answer is now logged at INFO (`Disarmed successfully (proto=…)`),
   so the next occurrence will tell.

## Handling

`binary_sensor.verisure_panel_unresponsive` (device class `problem`)
renders `VerisureCoordinator.panel_problem`. It reads only the answers
to calls the integration already makes: no extra polling, and never
`xSCheckAlarm`, which pings the panel and writes an entry in the user's
Verisure timeline.

On when an arm, disarm or force-arm:

- fails with `alarm-manager.error_no_response_to_request` — `no_response`;
- times out (`OperationTimeoutError`) — `timeout`;
- reports success with a `protomResponse` other than the target state —
  `state_mismatch`.

Off when a later arm/disarm is answered with its target state, or when
an `xSStatus` poll returns a `timestampUpdate` strictly newer than the
moment the problem was seen. Other refusals (permission, open zones,
state changed) leave it as it was: the panel answered them. The state
and its `since` survive a restart, unless `xSStatus` has a newer record
by the time the integration is back.

Attributes: `reason`, `since`, `operation` (`arm`, `disarm`,
`force_arm`), `expected` (target proto code), `got` (`protomResponse`,
null when the panel sent none).

## Limits

- `since` is Home Assistant's clock, `timestampUpdate` the cloud's. In
  this incident the margin was one second: a HA clock more than a
  second behind the cloud would have cleared the sensor on the first
  poll. Keep HA on NTP.
- A phantom-disarm episode (`phantom-disarm.md`) writes fresh
  `timestampUpdate`s without anyone acting on the panel, and clears the
  sensor.
- Anything the panel reports on its own (keypad, app, a remote update)
  clears it. That is the intent: the panel is talking again.

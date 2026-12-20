# Combined mode: HA-primary mode with MQTT push

This document holds the details of the combined mode (HA-primary mode with
"Also receive MQTT push", epic #312, #313–#317, #334, #343). They were in
`AGENTS.md` §3 and §4 before #348. `AGENTS.md` keeps a short summary and links here.

Where the code is (#348):

- `push_supervisor.PrimaryPushSupervisor`: the push client in both operation modes: start,
  stop and sync, the hourly retry, the push Repair issue, the outage grace timer, the link
  token and the push diagnostics. It does not know the coordinator (#358): it reads and asks
  its owner only through the `PushSupervisorHost` protocol (`sn8`, `data`,
  `last_update_success`, `appliance_code`, `client`, `async_update_listeners`,
  `disable_polling`, all read at call time) and gets `hass`, the config entry, the health
  machine and the frame handlers at construction. `schedule_sync` starts `async_sync()` itself.
  Its entry points for the events of the client are `handle_status`, `handle_energy` and
  `on_link`; each drops an event from a stopped client and then calls the coordinator's frame
  handler (`_on_push_status` / `_on_push_energy`) or the health machine. The coordinator keeps
  the delegates that production code uses (`push_live`, `push_diagnostics`, `async_sync_push`,
  `schedule_push_sync`, `async_stop_push`) and the frame handlers.
  `tests/test_architecture.py` keeps `push_supervisor.py` from importing the coordinator.
- `probe_runner.OptionalProbeRunner`: the optional subtype probes of a poll, their session
  state, the transient fallback and the reuse step. It returns a
  `ProbeRound(raw_frames, outcomes, reused)`.
- `health.AcquisitionHealthStateMachine`: the merge rules, the pending pushed status, the
  outage state and the stale flags.
- `protocols/push_energy.EnergyLedger`: the push energy frames (merged frame, literal last
  frame, retained guard record). The dialect gives the meaning of a push energy frame
  (`ProtocolAdapter.push_energy`; ATW: `atw.AtwPushEnergy`: subtype, `min_len`, merge and
  retained guard). `protocols.is_push_energy_frame` asks the rules of every dialect, so the
  MQTT client routes an energy frame without naming a subtype (#358). It takes the union of
  the rules, because the client has no `sn8`. The health machine applies a frame only when
  its subtype is the selected dialect's `rules.subtype`. A frame of another dialect only counts
  as push activity and is logged at DEBUG (#360; `tests/test_push_energy_ledger.py`,
  `tests/test_health.py`).
- `counter_source.py` (#358): the counter-source policy, which is session policy and not
  dialect logic: `Undecided` / `Latched`, `resolve_counter_source`, `observe_live_energy`,
  `UNDECIDED_POLLS_BEFORE_PUSH`, `CounterSourceTracker` (the session state that the health
  machine owns next to the ledger) and the `entry.data` record helpers
  (`counter_source_record`, `stored_counter_source`). `protocols/` must not import it.

## Gate, merge rules and counter source

- **Gate:** the options-flow toggle `CONF_HA_PRIMARY_PUSH` ("Also receive MQTT push", default
  off) is offered only when the dialect has `ProtocolAdapter.supports_primary_push` (ATW only).
  `const.PRIMARY_PUSH_AVAILABLE` is a kill switch (True since #317; False hides the option and
  treats a stored True as off). The push supervisor starts push only when `wanted()` (toggle
  on, dialect allows it, not inside the hourly retry after a failed start); while `sn8` is unknown
  the STANDARD default does not allow it, and `schedule_push_sync()` (`PrimaryPushSupervisor.schedule_sync`, which starts `async_sync()` as an entry background task) after each poll starts or
  stops push when the dialect settles or changes. Polling continues (`update_interval = None`
  only in phone app mode). The login war is unchanged: with one shared account the app loses its
  session at HA's next poll.
- **Merge rules (#314):** the health machine keys them on `_combined` (#347): HA-primary mode
  **and** push requested (`primary_push`, from `_primary_push_requested`, passed at construction).
  "Requested", not "running", so an outage or the hourly retry after a failed start never
  changes the rules. Plain HA-primary mode gets `OverlayContext(regular_polling=True,
  counter_source="undecided", reused_subtypes=…)`: it decides, latches and stores no counter
  source (diagnostics `counter_source` is null), never takes `0x04` counters, and keeps the
  counters-only reuse of a confirmed `0x10`/`0x0A` on a skipped probe (#331; the dialect's
  `reusable_subtypes(regular_polling=…)` gates the reuse on `allows_background_polling`). In combined mode the machine passes one
  `OverlayContext`
  (`regular_polling`, `counter_source`, `reused_subtypes`, `energy_flags_stale`) through
  `build_snapshot` to `apply_overlays`. The `0x04` state (merged frame and literal
  `raw_frames[0x04]`) is kept across polls. A push `0x01` between polls re-applies the whole
  retained `0x10` frame (at most one poll old). **Order (#314 decision, #347):** `_poll` records
  the poll start on the monotonic clock (`time.monotonic()`, just before the status query) and
  passes it as `on_poll_complete(poll_started_at=…)`; a pushed `0x01` whose monotonic receive
  time (`on_push_status(now=…)`) is at or after that start (a tie counts as after), or that arrives
  during a cache-fallback poll, wins over the poll's status, because the reply can show the state
  from before the push. A push before the poll start loses. The wall clock is not compared, so an
  NTP jump cannot change the order. When the push wins, the status time stays at the push time
  and the polled `0x05` is reconciled with its Silent bit.
- **Counter source, one per unit and session:** `counter_source_candidate(probe_outcomes)` (ATW:
  `atw_counter_source_candidate`, from this poll's `0x10` `ProbeOutcome`) proposes, and the
  health machine latches until a dialect change (and keeps it across restarts, see "Persisted
  counter source" below). The session state is one sealed,
  immutable value (#347), kept in the health machine's `CounterSourceTracker` (#358):
  `Undecided(candidate, polls, live_seen, prefer_poll)` or `Latched(source, final, polls,
  live_seen)` (`counter_source.py`); the pure `resolve_counter_source` (after a poll) and
  `observe_live_energy` (after a live `0x04`) are the only transitions:

  | `0x10` probe after this poll | candidate | latched |
  |---|---|---|
  | confirmed (`supported` True) | `poll` | at once |
  | rejected (`supported` False) | `push` | at once (#344; the probe is off for the session) |
  | asked this poll, undecided | `undecided` | no; after 3 undecided polls with live `0x04` → `push` |
  | not asked this poll, undecided | `push` | once a *live* `0x04` arrived |

  `poll`: `0x04` sets only its flags, and t4 only when the `0x10` frame has no t4. `push`: `0x10`
  sets no counters. `undecided`: no `0x04` counters. Only a latched source reaches the overlay
  (#344): until the source latches, the overlay sees `undecided`, so a retained `0x04` replay
  never publishes counters that a later confirmed `0x10` could lower. A rejected `0x10` is final
  (`ProtocolAdapter.counter_source_final`), so on such a unit (#129) the retained replay on
  subscribe publishes at once. Phone app mode passes no
  context and keeps the rule before #314 (the newest `0x04` counters win). An invalid or short optional reply
  before any valid one disables that probe for the session, like an `ApiError`.
- **Persisted counter source (#347):** in combined mode the coordinator stores the latched source
  per appliance in `entry.data[CONF_COUNTER_SOURCE]` (`{"source", "final", "dialect"}`, the
  dialect is `protocols.dialect_label(sn8)`), written only on a change (the update listener does
  not reload on a data-only change, as for `CONF_KJRH120L_ZONE1_CAPABLE`). Each poll, after
  `on_profile_check`, `_restore_counter_source` passes it to
  `health.on_counter_source_restored` (applied once per dialect). The record format and its
  validation are `counter_source.counter_source_record` / `stored_counter_source`; the
  coordinator keeps only the `entry.data` read and write (#358). **Rule (maintainer
  decision): across restarts the source changes at most once, `poll` → `push`, and only when
  `poll` cannot deliver:**
  - `push` (final or not) → `Latched("push", final as stored)`. A `0x10` confirmed later (also
    on the first poll after the restart, before push starts) never switches it. The retained
    `0x04` replay on subscribe publishes at once; the #334 guard applies within the session.
    **Accepted risk:** if the broker replays a frame *older* than the last value before the
    restart, the total can dip once (a small drop, under 10 %, that HA statistics do not count
    as a reset); the next live frame corrects it. Same trade-off as #334/#344. Pinned by
    `test_an_older_replay_after_a_restart_can_dip_the_total_once`.
    **Push not running:** with a stored `push`, if MQTT push cannot run in a session (the start
    fails, the broker is unreachable), Total Energy and Total Thermal Energy stay unknown until
    push runs, also when the unit answers `0x10`. The Repair "MQTT push is not running; polling
    continues" shows the cause. The integration does not switch to `poll` then: that would break
    "never `push` → `poll`" across restarts. Pinned by
    `test_a_stored_push_shows_no_counters_while_push_cannot_run`.
  - `poll` → `Undecided(prefer_poll=True)`: `poll` latches as soon as `0x10` is confirmed; no
    `0x04` counters apply while it waits (a non-final `push` candidate counts as undecided and a
    live frame does not latch). A rejected `0x10`, or `UNDECIDED_POLLS_BEFORE_PUSH` (3) polls
    without a confirmed `0x10` while live `0x04` frames arrive, fall back to `push` with one INFO
    line ("The stored counter source poll cannot deliver this session; using push") and the
    record is updated; later restarts keep that `push` (rule above). The stored record never
    leaves the counters unknown for a whole run. This one fallback changes the meter (`0x10` to
    `0x04`), so the total can step up or down once at that point; it happens at most once per
    unit.

  While `sn8` is unknown (STANDARD default) nothing is restored
  or cleared; a known `sn8` of another dialect, or a record that is not valid, clears it. Setup
  clears it when the entry is not in combined mode (phone app mode, push option off, kill
  switch), so turning the push option off and on (each reloads) or changing the operation mode
  resets it; that is the user's reset. Phone app mode and plain HA-primary mode never store it.
  Pinned by `tests/test_counter_source_persistence.py` and the random-restart property tests in
  `tests/test_combined_push_merge.py`: within each session never lower, one source, counters
  appear; across sessions at most one `poll` → `push` change, and only after a session that saw
  a rejected `0x10` or 3 undecided polls with live frames; with a realistic broker (a
  retained replay is the latest frame) each source never drops across restarts either.
- **Reused frames:** when `0x10` is confirmed and a poll does not ask for it (its `0x02` was not a
  template), `OptionalProbeRunner` reuses the last (serial-masked) `0x10` and `0x0A` frames
  (the ATW `reusable_subtypes`) as
  `reused_subtypes`, in HA-primary mode only (with or without push): counters (and run hours) only, never live
  telemetry or `sensors.raw_body`.
- **Sustained contradiction guard (#385):** `0x04` change notifications are best-effort; if a
  shutdown `0x04` is dropped, `health.py` marks `energy_flags_stale = True` after
  `ENERGY_FLAG_CONTRADICTION_THRESHOLD` (3) consecutive fresh polls whose status contradicts the
  cached push energy flags (`PushEnergyRules.flags_contradict_status`; on ATW: all heating zones
  OFF while `0x04` still reports Heating Active). Cache-fallback polls and bursts of `0x01` pushes
  never advance the counter, and a single agreeing status or live `0x04` resets it. As with an
  outage, only the `0x04` operating flags read unknown until the next **live** `0x04` frame
  (retained replays do not clear it), while cumulative counters, t4 and voltage keep their values.
  Never cross-check heating zones ON against Heating Active OFF (legitimate during startup and
  internal compressor pauses) or `dhw_power` OFF against DHW Active / IBH (scheduled disinfection).
- **Retained replay guard (#334):** `AGENTS.md` §3 "Retained `0x04` counter guard".
  **Availability (#315) and Repair/diagnostics (#316):** the sections below.

## Availability in HA-primary mode with push (#315)

polling alone drives overall availability
(cache fallback, the offline Repair after 5 degraded polls, `UpdateFailed`), as in plain HA-primary
mode. MQTT state never calls `async_set_update_error` there.
- `ViewContext.push_live` (`PrimaryPushSupervisor.push_live`, read as `coordinator.push_live`) is
  False only after requested push
  data could not arrive for longer than `PUSH_OUTAGE_GRACE_SECONDS` (60): the client is not
  running (failed start, retry pending) or the MQTT link is down. `PrimaryPushSupervisor.track_link`
  (after each poll, link change, start failure and client stop) runs an `async_call_later`
  grace timer and cancels it on reconnect or unload, so the about 2 s `rc=7` reconnects of #129
  never flap the entities. The supervisor owns only that timer (#347, #348): the health machine owns
  the outage state and the stale flags, through the events `on_link_outage_exceeded` (the grace
  ended with the link down), `on_link_restored` (link up) and `on_link_outage_cleared` (push no
  longer applies: no stale flags). `health.push_outage_exceeded` / `push_data_live` hold the
  result; the pure rules are tested in `tests/test_push_outage_machine.py`. The outage is armed only while push applies to the current dialect
  (the supervisor's `_primary_push_applies`: requested and allowed), so an unknown `sn8` or a
  non-push dialect is never an outage; it is not `wanted()`, which is also False during the
  hourly retry after a
  failed start. It is True in phone app mode and when HA-primary push is not requested. A setup
  that fails after the first refresh stops push (`async_setup_entry` calls `async_stop_push` and
  removes the coordinator from `hass.data`), because HA does not call unload for it.
- **After an outage that outlasted the grace period**, the reconnect calls
  `health.on_link_restored`: the `0x04` status flags (IBH Running, DHW Active, Heating Active, TBH Running) read
  unknown (`OverlayContext.energy_flags_stale`) until the next **live** `0x04` frame, because they
  may have changed unseen. A retained replay does not end it: it can be hours old (#334). It still
  applies its counters (with the #334 guard) and t4, but the flags stay unknown. The unit sends a
  live frame only when a flag changes, so **the flags can read unknown for hours after a long
  outage, by design**: a stale "on" would be a wrong current state. A poll in between keeps them
  unknown. Phone app mode follows the same rule since #368: `health.on_push_connected` measures
  the outage from the first disconnect (monotonic time from the push supervisor) and, after more
  than `PUSH_OUTAGE_GRACE_SECONDS` (now in `const.py`), marks the flags stale on the reconnect;
  `_overlay_context` then returns `OverlayContext(energy_flags_stale=True)` there (otherwise
  None, the rules from before #314). Only a dialect with push energy frames
  (`ProtocolAdapter.push_energy`) is marked stale; no other dialect has the flags.
  Known limit, in both modes: the outage is measured from when the disconnect is detected, on the
  monotonic clock. A half-open link that MQTT keepalive detects late, or a host that was suspended
  (the monotonic clock does not advance), can count as a shorter outage.
- Status, energy and link events carry a token of the client that sent them; an event from a
  stopped client is dropped (#346). A frame that paho queued before a stop (unload, reload,
  dialect change, client restart) can run on the loop after it, so
  `PrimaryPushSupervisor.accept_frame` (called by `handle_status` / `handle_energy` before the
  coordinator's frame handlers) also drops every frame after `async_stop_push`, in both
  operation modes.
  `coordinator.entity_capabilities` is cached per data snapshot, `sn8` and view context,
  because every entity's `available` reads it.
- Only the push-only data follows it: the ATW `push_operation` capability (DHW Active, Heating
  Active, TBH Running, Last Energy Update) and the new `EntityCapabilities.ibh_running` (ATW only; IBH comes only from
  `0x04`). Every other dialect keeps `ibh_running` at the default `ALWAYS_AVAILABLE`. Entities
  read it through `support_fn` on their description (`binary_sensor.py`, `sensor.py`), never
  coordinator internals. A link change calls `async_update_listeners` so they re-check.
- **Decision: the energy counters and t4 stay available with their last value** during an MQTT
  outage, also on the latched `push` source. A cumulative counter's last value is still a correct
  reading (it only grows), and HA statistics handle a flat line; t4 from `0x04` comes only on a
  change, so its age is unknown even while connected, and Last Energy Update shows it. A status
  flag (IBH, DHW Active) is different: a stale "on" is a wrong current state, so it goes
  unavailable. Short reconnects (about 2 s with `rc=7` on #129) therefore do not cut gaps into
  the energy statistics.
- Pushes publish through `coordinator._publish_without_poll_success` (`self.data = state` and
  `async_update_listeners`), not `async_set_updated_data`. That call sets
  `last_update_success=True`, which would hide a failed poll, and it reschedules the next poll,
  so pushes less than one interval apart would stop polling (pinned with frozen time in
  `tests/test_combined_availability.py`). After a failed poll the entities stay unavailable and the
  pushed data is kept for when the poll recovers. Phone app mode still uses
  `async_set_updated_data`: push is its only source.

## HA-primary push health (#316)

the diagnostics `coordinator.push` block shows `requested`,
`wanted`, `running`, the MQTT link flags (`mqtt_status_fresh` stays `null` when periodic
status-heartbeat tracking does not apply, i.e. HA-primary/combined mode and dialects with
`periodic_status_push = False` such as ATW, #385), `seconds_since_last_push` (live frames only; a retained
`0x04` broker replay does not count), the certificate expiry, the last start failure with
`next_start_retry_at` / `retry_due` (None and False when no retry is pending, e.g. after a
dialect change), and the last renewal failure (`last_renewal_error`, `last_renewal_failed_at`,
cleared by a successful renewal). Errors are `mqtt_credentials.error_summary`: the error class and
the vendor code (kept only when `int` or `str`), never the message, which can carry a token.
The `push_start_failed_<entry_id>` Repair issue (once per failure streak; polling continues) is
raised in HA-primary mode when a push start fails, or when a renewal fails while the certificate
has expired (renewal failure or link drop). Push running again (start or reconnect), the toggle
off, a dialect without `supports_primary_push`, or an unload removes it. Phone app mode never
creates it; a renewal failure there is diagnostics only.

## HA-primary merge state (#345)

the diagnostics `coordinator.merge` block explains the
combined-mode merge. It includes `counter_source` (the session candidate: `poll`, `push`,
`undecided`, or null before the first decision and always in phone app mode),
`counter_source_latched` (only a latched source reaches the overlay, #344; null/False in plain
HA-primary mode since #347),
`counter_source_final` (the dialect said the polled source cannot be confirmed later, or it is
confirmed), `undecided_polls`, `live_energy_seen` (a live, not retained, `0x04` frame arrived),
`reused_subtypes` (the optional subtypes the last poll reused without asking again, as
`raw_frames` keys such as `"0x10"`), `energy_flags_stale` (the `0x04` flags are unknown after an
outage longer than the grace), `push_live` and `push_outage_exceeded`. The first seven come from
the immutable `health.MergeSnapshot` (`AcquisitionHealthStateMachine.merge_snapshot`, read as
`coordinator.merge_snapshot`); the last two are coordinator properties that read the health
machine (`push_live`, from the push supervisor, also checks that the MQTT link is up). During an outage longer
than the grace, `push_outage_exceeded` is True and `push_live` False; after the reconnect both
go back and `energy_flags_stale` is True until the next live `0x04` frame. Values only, no
identifier.

## Tests (#358)

Tests drive push behaviour through the push-client seam in `tests/push_helpers.py`, never
through coordinator frame handlers: `start_push_callbacks` gives the real `on_status`,
`on_energy` and `on_connected_change` callbacks of a started fake client (with the thread hop
and the client token), and `push_status` / `push_energy` / `push_link` call the loop side of
those callbacks (`handle_status`, `handle_energy`, `on_link`), also where push is not running.

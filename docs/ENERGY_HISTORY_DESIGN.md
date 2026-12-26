# Energy history: parser and statistics planner (#276)

This note records the design of `energy_history.py` and `energy_statistics.py`
and the Home Assistant (HA) version findings. The epic is #275.

## Modules

| Module | Job | HA import |
|---|---|---|
| `energy_history.py` | Converts the `data` object of `getHourInfoList` / `getAllInfoList` (`DAY`) into `EnergyPoint(start_utc, metric, category, kwh)`. `parse_hourly(data, window, rule)`, `parse_daily(data, first_day, last_day, rule)`, `merge_results`, `RequestWindow`, `first_instant_of_day`. | None (stdlib only) |
| `energy_statistics.py` | `statistic_id`, `plan_rows`, `plan_reimport`, `build_metadata` (low-level: `reimport_delta`, `rebase_following`). | Only in `detect_metadata_form` / `_version_dependent_fields`, and types under `TYPE_CHECKING` |

## Decisions from the `--checks` results (#281)

The items marked **decided** use the first `--checks` results. The code does not decide the
other items yet.

- **Time zone and label position.** The caller must give a `TimeRule`. There is
  no default. The #265 runs show that a label is the **start** of the hour in
  UTC+1 in winter. Two candidates stay (`energy_sync.CANDIDATE_RULE_FIXED_UTC1`,
  `Etc/GMT-1`, and `energy_sync.CANDIDATE_RULE_EUROPE_WARSAW`); see
  "Release checklist (#280)". The general parser candidates are `TimeRule.local_start(tz)`,
  `TimeRule.local_end(tz)`, `UTC_START` and `UTC_END`
  (`candidate_rules(tz)` returns all four by name). The caller also chooses the
  local zone (HA configuration or device region).
- **Request day zone.** The `day` of `getHourInfoList` can be a local day or a
  UTC day. The caller gives it separately as a `RequestWindow`
  (`RequestWindow.local_day(day, tz)`), so a UTC label rule with a local
  request day does not lose hours.
- **End labels on DST days.** An end-of-hour rule is correct only if the
  vendor repeats the true end label (in Warsaw: `01, 02, 02, 03, …` in autumn
  and `01, 03, 04, …` in spring). If the vendor writes "local start + 1 h"
  (`01, 02, 03, 03, 04, …` in autumn, `01, 02, 04, …` in spring), one hour is
  lost on each DST day: in autumn the next hour gets the later value with a
  `DUPLICATE` issue, and in spring the label `02` does not exist. The
  `--checks` results must show which layout the vendor uses.
- **Thermal field (decided, #281).** The parser keeps the three fields as three
  metrics: `thermal_all_produce` (`allEnergyProduce`), `thermal_produce`
  (`energyProduce`) and `thermal_reproduce` (`energyReProduce`). The first
  `--checks` run (#265, `17100003`) showed that `allEnergyProduce` is always
  `energyProduce` + `energyReProduce` (96 of 96 hourly and 120 of 120 daily
  points). `allEnergyProduce` is therefore the thermal total, and it is the only
  thermal metric that #278 imports. `energyReProduce` is often zero and is
  probably the renewable (ambient) heat. The two parts stay **PROVISIONAL**:
  `statistic_id` refuses them unless `allow_provisional=True`.
- **Label layout.** Is it `day 00:00` to `day 23:00`, or `day 01:00` to
  `day+1 00:00`? Under an end-of-hour rule the parser accepts both. The label
  `24:00:00` is refused (`BAD_LABEL`); add it if the vendor uses it.
- **Statistic ID token of thermal energy (decided).** The tokens are in
  `METRIC_ID_TOKENS` / `CATEGORY_ID_TOKENS`, separate from the enum values. A
  golden test lists every ID string. The thermal total has the token `thermal`
  (`..._thermal_heat`, as in the epic). Statistic IDs are permanent, so do not
  change a token after the first write.

## Parser rules

- The parser never raises on bad data. It records a typed `ParseIssue`. The
  text of an issue has no label and no value.
- `null`, `""`, blank text and a missing field give no point (unknown is not
  zero).
- A value is a `Decimal` from the exact string (`1e-2` is accepted, `1,5`,
  `1_000`, `NaN` and `Infinity` are refused). `bool` is refused. A float is
  read from its `repr`. Negative values are dropped. `-0` becomes `0`.
- These values are dropped with `INVALID_VALUE`:
  - a value that is not finite as a float (for example `1e400`)
  - an hourly value above 100 kWh (`MAX_HOURLY_KWH`) or a daily value above
    2400 kWh (`MAX_DAILY_KWH`); the limits are inclusive
  - a sentinel: 32767, 65535, 2147483647 or 4294967295 (`SENTINEL_VALUES`,
    hourly and daily values). For hourly values only, also these markers
    divided by 10, 100 or 1000 (`SCALED_SENTINEL_VALUES`); a daily value such
    as 327.67 or 655.35 kWh is plausible and is kept. No sentinel was seen in a
    real response; this is a guard only.
- The `unit` of a point must be `kWh` (without case) or missing. Another unit
  drops the point (all three thermal fields) with `UNEXPECTED_UNIT`.
- `EnergyPoint`, `RowPlan`, `Baseline` and `ReimportPlan` do not show values in
  their `repr`.
- Duplicates for the same statistic and hour: the last one wins, with a
  `DUPLICATE` issue.
- Unknown category types are dropped with one `UNKNOWN_CATEGORY` issue for each
  series. Reason: a statistic ID is permanent, and two raw types can sanitise
  to the same ID. Types are compared without case.
- Unknown top-level keys (for example the outdoor-temperature series) give an
  `UNKNOWN_KEY` issue. The key is shown only if it matches `[A-Za-z0-9_]{1,64}`.
- COP (`copInfoListDTOS`, #563) is parsed into `Metric.COP` points for categories
  `all`, `heat`, `dhw`, and `cool`: dimensionless (unit must be absent or blank),
  plausibility limit `MAX_COP = 20`, idle `0.00` hours silently omitted (P2),
  stored as `ARITHMETIC` mean statistics (`has_sum=False`, `unit_of_measurement=None`,
  `unit_class=None` on HA 2025.11+) with permanent IDs
  `iletcomfort:<appliance_code>_cop_<category>`. Because HA aggregates hourly
  mean rows as an unweighted arithmetic mean over days/months rather than
  energy-weighted `sum(thermal) / sum(electricity)`, this caveat is documented
  in `docs/ENERGY_HISTORY.md`.

### DST (tested with Europe/Warsaw)

- A label in the spring gap (02:00 on 29 March 2026) does not exist. The point
  is dropped with `NONEXISTENT_LOCAL_TIME`.
- In one series, the first occurrence of an ambiguous autumn label (02:00 on
  25 October 2026) is the summer-time hour (`fold=0`). The second occurrence
  is the winter-time hour (`fold=1`). A third occurrence is a `DUPLICATE`.
  This depends on the order of the response list. A label that occurs once is
  the summer-time hour.
- For an end-of-hour rule, the parser converts the label to UTC first and then
  subtracts one hour.
- An hourly point is kept only if the instant of its label is in the
  `RequestWindow` `[start, end)` (`WRONG_DAY` if not). With an end-of-hour
  rule, a label at the window end is also kept. So both possible layouts keep
  all hours: `day 00:00` to `day 23:00`, and `day 01:00` to `day+1 00:00`.
- Every kept point starts in `window.point_range(rule)`: `[start, end)` for a
  start rule, `[start − 1 h, end)` for an end rule. Give this range to
  `plan_reimport` as `range_start` / `range_end`. A test chains
  `parse_hourly` → `plan_reimport` for both local rules, also on DST days.
- Cross-day duplicate: with an end rule and the first layout, the label
  `day 00:00:00` gives the last hour of the day before. If the response of the
  day before has `day 00:00:00` too, the same hour comes twice. Join the days
  with `merge_results` (the later result wins, with a `DUPLICATE` issue), or
  let the recorder replace the row (same `start`). #278 must parse the days in
  date order so that the newest response wins.
- A label at the edge of the datetime range (for example `0001-01-01` in a
  local zone) cannot be converted. It gives `BAD_LABEL`; the parser does not
  raise.
- A start that is not on a UTC hour (zones such as Asia/Kolkata) is dropped
  with `NOT_ON_UTC_HOUR`, because HA refuses it.
- A daily point starts at the first instant of its day in the rule zone:
  midnight, or the end of the DST gap if midnight does not exist (tested with
  America/Santiago on 6 September 2026: 01:00 −03, 04:00 UTC).
  `label_is_hour_end` has no effect on daily labels. A daily label outside
  `first_day`..`last_day` gives `WRONG_DAY`.

## Planner rules

- `plan_rows(points, last_row_before)` takes the points of one statistic. It
  returns hourly rows sorted by start: `state` is the kWh of the hour, `sum`
  continues from `last_row_before` (zero if it is `None`). A gap gives no row.
- Arithmetic is `Decimal`. `RowPlan.as_statistic_data()` gives floats.
- `plan_rows(..., range_start=...)` also checks that the baseline is before the
  range start, not only before the first point.
- Re-import in the middle: `plan_reimport(points, baseline, stored_in_range,
  stored_after, range_start=..., range_end=...)` returns a `ReimportPlan`.
  `plan.rows` is every row to write. A stored hour in the range without a new
  point keeps its old `state` (unknown is not zero) and gets a new `sum`, so
  the sums never go down. The rows after the range get `sum + delta`.
- Option for #278: do not rewrite the rows after the range. Write
  `plan.rows_in_range` and call
  `Recorder.async_adjust_statistics(statistic_id, plan.adjust_from,
  float(plan.delta), "kWh")` (`recorder/core.py`; it runs
  `statistics.adjust_statistics` → `_adjust_sum_statistics`, which adds the
  value to the `sum` of every row with `start >= start_time`). Call it only
  when `plan.adjust_from` is not None; it is None when `delta` is zero or no
  row follows the range.
- All caller errors raise `ValueError`. A baseline sum that is not finite is
  refused. `Baseline` start must be on a UTC hour.
- `statistic_id(appliance_code, metric, category)` gives
  `iletcomfort:<code>_<metric>_<category>`. The code is made lower-case and
  each run of other characters becomes `_`. The pattern is the same as HA's
  `VALID_STATISTIC_ID`; a test compares them.

## HA metadata findings

Source: the HA 2026.10.4 code in the development virtual environment
(`recorder/models/statistics.py`, `recorder/statistics.py`,
`recorder/table_managers/statistics_meta.py`, `recorder/db_schema.py`,
`recorder/const.py`, `recorder/migration.py`). There was no network access, so
the HA release of each recorder schema is not verified, except where the
source states it.

| Fact | Evidence |
|---|---|
| `mean_type` (`StatisticMeanType`: `NONE`, `ARITHMETIC`, `CIRCULAR`) came with recorder schema 49. | `CIRCULAR_MEAN_SCHEMA_VERSION = 49` |
| `unit_class` came with Home Assistant 2025.11.0. The schema number is not stable: `UNIT_CLASS_SCHEMA_VERSION` is 51 in 2025.11.0 and 52 in 2026.10.4. So we name the release, not the schema. | `UNIT_CLASS_SCHEMA_VERSION`; release tags checked in #278 |
| Schema 48 came with HA 2025.1. The 2025.11.0 tag has `mean_type` and `unit_class` in `StatisticMetaData`, and `SynchronizeTask` with a `future` field. The 2025.10.0 tag has no `UNIT_CLASS_SCHEMA_VERSION`. | `migration.py`; release tags checked in #278 |
| In 2026.10.4 (schema 53), `has_mean` is still a `NotRequired` key and a database column. A comment says "has_mean will be removed in 2026.4"; that did not occur. | `models/statistics.py`, `db_schema.py` |
| In 2026.10.4, metadata without `mean_type` or `unit_class` still works: the recorder fills them in. It also calls `report_usage(..., breaks_in_ha_version="2026.11")`. 2026.11 is released, but its code was not read here. Assume that 2026.11 and later need both keys. | `async_add_external_statistics` |
| In 2026.10.4, the recorder creates a new metadata row with `StatisticsMeta(**metadata)`. SQLAlchemy raises an error for a keyword that is not a column. So we expect that an HA version without a key (for example `mean_type` on 2024.1) fails the import in the recorder thread. This is inferred from the 2026.10.4 code; it was not run on 2024.1. | `StatisticsMeta.from_meta` |

So there are three forms: `has_mean` only (schema < 49, this includes the
old minimum 2024.1.0), `mean_type` without `unit_class` (releases before Home Assistant 2025.11.0), and
`mean_type` with `unit_class` (Home Assistant 2025.11.0 and later).

### What the code does

- `detect_metadata_form()` tests the keys (`__required_keys__ |
  __optional_keys__`) of the installed `StatisticMetaData` TypedDict. It does
  not compare version numbers. If the type has no key sets, it raises
  `RuntimeError`.
- `_version_dependent_fields(form)` is the only place with version-dependent
  keys: `{"has_mean": False}`, or `mean_type = StatisticMeanType.NONE`, plus
  `unit_class = EnergyConverter.UNIT_CLASS` when the form has it. The new forms
  never send `has_mean`.
- Tests: the installed version gives the full form. The real
  `StatisticsMeta.from_meta` accepts it. A round trip through the real recorder
  (`tests/test_energy_sync_recorder.py`) writes, re-imports and reads
  rows. The two older forms are tested as dicts only, because no older HA is
  installed.

### Recommendation

The `hacs.json` minimum is Home Assistant 2025.11.0 (#278, #280). It is the
first release with `mean_type` + `unit_class` and `SynchronizeTask.future`.
The three-form builder stays, at no extra cost.

Reasons:

- Only the newest form is tested against a real recorder. The two older forms
  have no test against a real HA of that age.
- 2026.10.4 announces that metadata without `mean_type` and `unit_class`
  breaks in 2026.11, and 2026.11 is released. So the newest form is necessary. The old forms
  only help users of old HA versions.
- With the old minimum (2024.1.0), a CI job with an old HA would be necessary
  to test the `HAS_MEAN` form against a real recorder.

The minimum release was found in the Home Assistant source at the release tags
(#278): 2025.11.0 has the two keys and `SynchronizeTask.future`, and 2025.10.0
does not have `unit_class`. Do not state the minimum as a schema number.

## Sync and recorder writes (#278)

`energy_sync.py` connects the client, the parser and the planner to the
recorder. The session rules are in AGENTS.md §3.

- **Time rule.** `energy_sync.LABEL_TIME_RULE` is set to
  `CANDIDATE_RULE_FIXED_UTC1` (`Etc/GMT-1`, fixed UTC+1; settled in #281 /
  #296). If patched to `None` in tests, the options flow hides "Import energy
  history", the service refuses, and no sync runs. The request day is the local
  day in the zone of the rule (`RequestWindow.local_day(day, rule.tz)`), and
  "today" is today in that zone.
- **Backfill.** From the start date to `today − LOOKBACK_DAYS`, one day per
  request, oldest first. The lookback pass of the same run covers the last
  three days.
- **Daily fallback (#529).** If `getHourInfoList` returns no imported points
  for one or more past days (`day < today`, e.g. `data: null` on EU Heiwa
  units where the vendor only keeps hourly history for today), `energy_sync.py`
  queries `getAllInfoList` (`type: DAY`) once for the missing past date span,
  parses it with `parse_daily` (one point per day at `first_instant_of_day` in
  `rule.tz`), and writes only to days that do not already have stored hourly
  rows (so a day synced hourly while it was "today" is never overwritten or
  double-counted when its hourly endpoint later turns `null`). `today` itself
  never uses the daily fallback. Diagnostics report `counts.daily_fallback_days`.
- **Recovery after a fallback (#577).** When v3 supplies a day again, the
  fallback rows of that day must not add to its total. The recorder does not
  store the source of a row, so the sync infers it. A stored `all` hour without
  a category row at the same hour comes from `/thermal/analysis/result`, which
  supplies only `all`. If the first hour of a past day is the only row with
  energy, it is a daily total. The sync writes 0 kWh to such an hour if v3 does not supply it.
  - Why 0 kWh: the recorder has no call to delete one row, and the import
    reader refuses a row without a `state`. Here 0 means "no part of the day
    total", not a measured value.
  - v3 is the authority also when its response is not complete. The day total
    is then too low until v3 sends the other hours. The alternative mixes two
    sources in one day and can count energy two times.
  - If v3 sends only zeros, fallback hours that v3 does not supply stay. Some
    units get zeros from v3, so zeros do not show that v3 supplies the day.
  - The thermal-analysis rows are not added to a day that already has a daily
    total. The sync finds this total by a category row at the same hour. If the
    daily response had only `all`, the rows are added and the day is too high.
  - Limits: without category data, thermal-analysis rows are not replaced. A
    real v3 hour without any valid category value looks the same as a fallback
    hour. A statistic with energy only in the first hour of a past day looks the
    same as a daily total: that hour can be lost, and the thermal-analysis
    fallback does not fill that day. COP rows have no 0 value and stay.
  - An import of only day D can write the 23:00Z thermal-analysis hour into day
    D+1 (UTC+1). An import of D+1 corrects it when v3 supplies the
    totals and the categories of that day.
- **Progress.** The last completed day is in `entry.data`
  (`energy_backfill_day`). Reasons: the repository already keeps a latched
  observation there (`CONF_KJRH120L_ZONE1_CAPABLE`), Home Assistant saves
  config entries with a delay (many updates make few file writes), the value
  goes away with the entry, and it needs no extra file or migration. The
  update listener does not reload the entry for a data-only change. The day is
  saved only after the recorder committed its rows.
- **Writes.** Each range (one backfill day, or the three lookback days joined
  with `merge_results`) is written with `plan_reimport`. The later rows are
  moved with `Recorder.async_adjust_statistics` when `adjust_from` is not
  `None`; `plan.rows_after` is never written as well. Reasons: one database
  UPDATE instead of a rewrite of every later row (a re-import of an old day
  can have years of rows after it), and the recorder does the same for a sum
  adjustment from the UI. An hour that has not ended is not written.
- **Stored rows.** The recorder has no "last row before a time" query. The
  store reads the newest row with `get_last_statistics`. When it is before the
  range (the usual backfill case), it is the baseline. Otherwise the store
  reads the rows in the range, and the first row after it, with
  `statistics_during_period`; the baseline sum is the `sum − state` of the
  first stored row at or after the range start.
- **Lookback.** `LOOKBACK_DAYS = 3` (today and the two days before). The
  late-change behaviour of the vendor is not known (#281).
- **Errors (review of #278).**
  - A failed backfill day ends the backfill of that run, but the lookback
    pass still runs, so one bad day cannot stop the hourly sync. A day that
    fails in `MAX_DAY_FAILURES` (3) runs one after the other is skipped; the
    count is in `energy_backfill_skipped` and in diagnostics.
  - One request is retried two times (after 5 s and 15 s) for a transport
    error, an HTTP 5xx or `errorCode 500` only. Auth, `3014`, `3114016` and
    `3010` are never retried.
  - A pass allows one re-auth. After that, a rejected token ends the pass.
  - `3014` and `3114016` stop the sync until a restart or a reload of the
    entry.
- **Commit check.** After the `SynchronizeTask` sync point (at most 300 s),
  the store reads the last written row back. If it is not there, the day
  fails and the progress does not move.
- **Lost adjust.** `plan_reimport` measures `delta` against the first stored
  row after the range (`sum − state`), so a later re-import repairs the later
  rows when an earlier adjust was lost.
- **Errors that are not from the energy service.** Only an energy-service
  error counts toward `MAX_DAY_FAILURES` and lets the lookback run after a
  failed backfill day. A recorder error (`RecorderTimeoutError`,
  `StatisticsNotStoredError`) or a `ValueError` ends the whole pass: no day
  failure is counted, the progress does not move, and the lookback does not
  run (it would read rows that can be partly written). A raw `requests`
  error (from the coordinator's re-auth login) is not retried, and a re-auth
  attempt that fails also uses the one re-auth of the pass.
- **User sum adjustments.** A re-import measures `delta` against the first
  stored row after the range. If a user adjusts the sum ("Adjust sum" in the
  statistics developer tools) from exactly that row, the next re-import of
  that range undoes the adjustment. An adjustment that starts at a later row
  stays.
- **One importer per appliance.** Two entries for the same appliance code
  would write the same statistic IDs. Only the first enabled entry with the
  option on imports; the other shows `duplicate_appliance`.
- **Option off.** Turning the option off clears the progress keys, so turning
  it on again imports the full history again (the stored hours are replaced).
- **Unload.** `async_stop` cancels and waits for the sync tasks before it
  closes the client, and runs before the coordinator leaves `hass.data`.

## Release status (#280 / #281 / #296)

Enabled in v0.50.0 (#296) with `energy_sync.LABEL_TIME_RULE = CANDIDATE_RULE_FIXED_UTC1`
(`Etc/GMT-1`, fixed UTC+1 all year) and `hacs.json` minimum Home Assistant
**2025.11.0**.

The two candidates evaluated during #281 remain module constants in
`energy_sync.py`:

| Candidate | Rule | Summer label `12:00` |
|---|---|---|
| `CANDIDATE_RULE_FIXED_UTC1` (active) | `TimeRule.local_start(ZoneInfo("Etc/GMT-1"))`, UTC+1 all year (POSIX sign: `Etc/GMT-1` is UTC+1) | 11:00 UTC |
| `CANDIDATE_RULE_EUROPE_WARSAW` | `TimeRule.local_start(ZoneInfo("Europe/Warsaw"))`, CET/CEST | 10:00 UTC |

Candidate behavior on DST transition days (pinned in `tests/test_energy_sync.py`):

- 2026-10-25, 24 labels `00:00`–`23:00` (the vendor response): FIXED gives
  24 consecutive hours. Europe/Warsaw gives 24 points with no issue, but the
  hour 01:00 UTC (the CET `02:00`) has no point.
- 2026-03-29, 24 labels: FIXED is clean. Europe/Warsaw drops `02:00` with a
  `NONEXISTENT_LOCAL_TIME` issue (23 points).
- 2026-03-29, 23 labels (no `02:00`): Europe/Warsaw is clean. FIXED gives 23
  points with no issue, but the hour 01:00 UTC has no point.

Notes:

- With the FIXED rule, the diagnostics `time_zone` shows `Etc/GMT-1`. That
  zone is UTC+1, not UTC−1.
- With the Europe/Warsaw rule, the autumn change day has one hour without a
  point and no parse issue, so diagnostics show nothing. If the vendor merges
  the repeated hour into one label, its energy is still in the sum.
- `hacs.json` raises the minimum to Home Assistant 2025.11.0. HACS then stops
  offering updates to users on older versions. Say "Requires Home Assistant
  2025.11.0" in the release notes (use a `BREAKING CHANGE` footer when you
  squash-merge).

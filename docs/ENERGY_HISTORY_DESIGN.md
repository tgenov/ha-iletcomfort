# Energy history: parser and statistics planner (#276)

This note records the design of `energy_history.py` and `energy_statistics.py`
and the Home Assistant (HA) version findings. The epic is #275.

## Modules

| Module | Job | HA import |
|---|---|---|
| `energy_history.py` | Converts the `data` object of `getHourInfoList` / `getAllInfoList` (`DAY`) into `EnergyPoint(start_utc, metric, category, kwh)`. | None (stdlib only) |
| `energy_statistics.py` | `statistic_id`, `plan_rows`, `reimport_delta`, `rebase_following`, `build_metadata`. | Only in `detect_metadata_form` / `_version_dependent_fields`, and types under `TYPE_CHECKING` |

## Decisions that are still open

These decisions need the `--checks` results (#281). The code does not decide them.

- **Time zone and label position.** The caller must give a `TimeRule`. There is
  no default. The candidates are `TimeRule.local_start(tz)`,
  `TimeRule.local_end(tz)`, `UTC_START` and `UTC_END`
  (`candidate_rules(tz)` returns all four by name). The caller also chooses the
  local zone (HA configuration or device region).
- **Thermal field.** The parser keeps the three fields as three metrics:
  `thermal_all_produce` (`allEnergyProduce`), `thermal_produce`
  (`energyProduce`) and `thermal_reproduce` (`energyReProduce`). The sync
  chooses which metrics become statistics.
- **Label layout.** Is it `day 00:00` to `day 23:00`, or `day 01:00` to
  `day+1 00:00`? Under an end-of-hour rule the parser accepts both. The label
  `24:00:00` is refused (`BAD_LABEL`); add it if the vendor uses it.
- **Statistic ID token of thermal energy.** `statistic_id` uses `Metric.value`,
  so a thermal statistic is `..._thermal_produce_heat` (for example), not the
  `..._thermal_heat` of the epic. Statistic IDs are permanent, so the sync
  (#278) must fix the mapping from metric to ID token before the first write.

## Parser rules

- The parser never raises on bad data. It records a typed `ParseIssue`. The
  text of an issue has no label and no value.
- `null`, `""`, blank text and a missing field give no point (unknown is not
  zero).
- A value is a `Decimal` from the exact string (`1e-2` is accepted, `1,5`,
  `1_000`, `NaN` and `Infinity` are refused). `bool` is refused. A float is
  read from its `repr`. Negative values are dropped. `-0` becomes `0`.
- Duplicates for the same statistic and hour: the last one wins, with a
  `DUPLICATE` issue.
- Unknown category types are dropped with one `UNKNOWN_CATEGORY` issue for each
  series. Reason: a statistic ID is permanent, and two raw types can sanitise
  to the same ID. Types are compared without case.
- Unknown top-level keys (for example the outdoor-temperature series) give an
  `UNKNOWN_KEY` issue. The key is shown only if it matches `[A-Za-z0-9_]{1,64}`.
  COP is known and ignored.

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
- An hourly point is kept only if the date of its label is the requested day
  (`WRONG_DAY` if not). With an end-of-hour rule, the label `day+1 00:00:00`
  is also kept. So both possible layouts keep all hours: `day 00:00` to
  `day 23:00`, and `day 01:00` to `day+1 00:00`. With an end rule and the
  first layout, the label `day 00:00:00` gives the last hour of the day before.
- A start that is not on a UTC hour (zones such as Asia/Kolkata) is dropped
  with `NOT_ON_UTC_HOUR`, because HA refuses it.
- A daily point starts at midnight of its day in the rule zone.
  `label_is_hour_end` has no effect on daily labels.

## Planner rules

- `plan_rows(points, last_row_before)` takes the points of one statistic. It
  returns hourly rows sorted by start: `state` is the kWh of the hour, `sum`
  continues from `last_row_before` (zero if it is `None`). A gap gives no row.
- Arithmetic is `Decimal`. `RowPlan.as_statistic_data()` gives floats.
- Re-import in the middle: `new_rows = plan_rows(points, baseline)`, then
  `delta = reimport_delta(new_rows, baseline, old_sum_at_range_end)`, then
  `rebase_following(rows_after, delta)`. Write the new rows and the rebased rows.
- Limit: the planner cannot delete rows. If a stored hour in the range has no
  point in the re-import, its old row keeps an old `sum`. The sync must handle
  this (for example, keep the old row and include it in the plan).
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
| `unit_class` came with recorder schema 52. | `UNIT_CLASS_SCHEMA_VERSION = 52` |
| Schema 48 came with HA 2025.1. The release of schemas 49 and 52 is not in the source. | `migration.py` comments stop at 48 |
| In 2026.10.4 (schema 53), `has_mean` is still a `NotRequired` key and a database column. A comment says "has_mean will be removed in 2026.4"; that did not occur. | `models/statistics.py`, `db_schema.py` |
| In 2026.10.4, metadata without `mean_type` or `unit_class` still works: the recorder fills them in. It also calls `report_usage(..., breaks_in_ha_version="2026.11")`. | `async_add_external_statistics` |
| In 2026.10.4, the recorder creates a new metadata row with `StatisticsMeta(**metadata)`. SQLAlchemy raises an error for a keyword that is not a column. So we expect that an HA version without a key (for example `mean_type` on 2024.1) fails the import in the recorder thread. This is inferred from the 2026.10.4 code; it was not run on 2024.1. | `StatisticsMeta.from_meta` |

So there are three forms: `has_mean` only (schema < 49, this includes the
current minimum 2024.1.0), `mean_type` without `unit_class` (schema 49–51), and
`mean_type` with `unit_class` (schema 52 and later, 2026.10.4).

### What the code does

- `detect_metadata_form()` tests the keys of the installed `StatisticMetaData`
  TypedDict. It does not compare version numbers.
- `_version_dependent_fields(form)` is the only place with version-dependent
  keys: `{"has_mean": False}`, or `mean_type = StatisticMeanType.NONE`, plus
  `unit_class = EnergyConverter.UNIT_CLASS` when the form has it. The new forms
  never send `has_mean`.
- Tests: the installed version gives the full form. The real
  `StatisticsMeta.from_meta` accepts it. A round trip through the real recorder
  (`tests/test_energy_statistics_recorder.py`) writes, re-imports and reads
  rows. The two older forms are tested as dicts only, because no older HA is
  installed.

### Recommendation

Raise the `hacs.json` minimum to an HA version with recorder schema 52 or later
when the energy sync (#278) ships. Keep the three-form builder until then, at
no extra cost.

Reasons:

- Only the newest form is tested against a real recorder. The two older forms
  have no test against a real HA of that age.
- The newest HA versions (2026.11 and later) may refuse metadata without
  `mean_type` and `unit_class`, so the newest form is necessary. The old forms
  only help users of old HA versions.
- If the minimum is not raised, a CI job with an old HA (for example 2024.1.0)
  is necessary to test the `HAS_MEAN` form against a real recorder.

Before you set the new minimum, find the HA release that has recorder schema 52
(read `SCHEMA_VERSION` in `recorder/db_schema.py` of each release). This note
does not state it, because it was not verified.

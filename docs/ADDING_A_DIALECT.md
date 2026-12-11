# Adding a Protocol Dialect

This guide walks through adding a new heat pump controller dialect end to end.
Because `ITSStatus`, `HeatPumpState`, and `ILetComfortClient` are dialect-agnostic,
adding a new dialect is **plugin-local**: you create one module/package under
`custom_components/iletcomfort/protocols/`, register its `sn8` model code, and pin
real captured frames in `tests/corpus/`. You do **not** touch `api.py`,
`coordinator.py`, `protocols/base.py`, or any entity platform unless the dialect
introduces a brand-new Home Assistant entity.

Before writing code, review the publication principles (`P1`–`P6`) in
[`AGENTS.md`](../AGENTS.md). Every decoded field must meet **P4** (a candidate
meaning plus a paired Dollin hardware observation); unknown fields stay `None` (**P2**).

---

## 1. Confirm scope and capture evidence

1. **In-scope check:** verify the unit works in the **iLetComfort / BTRI app**.
   Devices that only work in Midea MSmartHome (`*.appsmb.com`) are out of scope.
2. **Collect the `sn8` model code** from a diagnostics download
   (`appliance.sn8`, e.g. `17100007`) or from the serial number (`serial[9:17]`).
   Never gate decoding on a per-device serial.
3. **Capture real frames** paired with screenshots/readings from the official app
   at the same moment:
   - Use **Download diagnostics** or the `iletcomfort.capture_probe` service for
     standard C3 / page frames.
   - If the cloud rejects standard queries (`code=1214` or echoed frames),
     capture what the iLetComfort app sends (iPhone + mitmproxy).

---

## 2. Pin real frames in the hardware corpus

Create `tests/corpus/<dialect>_<sn8>.json` following the schema of existing files
(for example [`tests/corpus/kjrh120l2_17100007.json`](../tests/corpus/kjrh120l2_17100007.json)):

```json
[
  {
    "id": "my_model_heating_issue999",
    "source_issue": "#999",
    "sn8": "17109999",
    "expected_profile": "my_model",
    "expected_variant": "my_model",
    "frames": {
      "0x01": "01,00,...",
      "0x02": "02,00,..."
    },
    "expected_status": {
      "mode": 1,
      "error_code": 0,
      "my_model.zone1_power": true
    },
    "expected_sensors": {
      "twout_temp": 38.0,
      "t4_temp": 7.0
    }
  }
]
```

`tests/test_hardware_corpus.py` automatically discovers every `tests/corpus/*.json`
file and verifies decoding through `build_snapshot()`. Redact any ASCII serial
blocks in captured frames before committing.

---

## 3. Implement the dialect module or package

For a compact dialect, create `custom_components/iletcomfort/protocols/<dialect>.py`.
For larger dialects (like `atw/` or `kjrh120l/`), create a package with
`decode.py`, `control.py`, `adapter.py`, and `__init__.py`.

Keep the module **pure** (no Home Assistant, `requests`, `aiohttp`, or `paho`
imports — enforced by `tests/test_architecture.py`).

### Skeleton adapter

```python
from __future__ import annotations

import dataclasses
from dataclasses import dataclass
from typing import Any

from ..api import DialectStatus, ITSSensors, ITSStatus
from ..commands import HeatPumpCommand
from .adapter import BaseProtocolAdapter
from .base import DialectStateView
from .profile import ModelProfile
from .views import ClimateView, EntityCapabilities, ViewContext, legacy_climate_view
from .write import WriteContext, WritePlan, WriteRefused


@dataclass(frozen=True)
class MyModelStatus(DialectStatus):
    """Dialect-owned fields carried on ``ITSStatus.dialect_status``."""

    zone1_power: bool | None = None

    def flatten_for_diagnostics(self) -> dict[str, Any]:
        return {"my_model": dataclasses.asdict(self)}


_NO_STATUS = MyModelStatus()


def my_model_status(status: ITSStatus | None) -> MyModelStatus:
    if status is None or not isinstance(status.dialect_status, MyModelStatus):
        return _NO_STATUS
    return status.dialect_status


def decode_my_model_status(body: bytearray | bytes) -> ITSStatus:
    status = ITSStatus()
    status.raw_body = bytes(body)
    # P2: default unmapped fields to None, never 0 / False.
    status.comp_running = None
    status.ibh_running = None
    status.error_code = None
    # ... decode hardware-verified offsets into status and MyModelStatus ...
    status.dialect_status = MyModelStatus(zone1_power=True)
    return status


class MyModelAdapter(BaseProtocolAdapter):
    """Dialect adapter for MyModel controllers (sn8 17109999)."""

    profile = ModelProfile.MY_MODEL

    def describe_variant(self, status: ITSStatus | None) -> str:
        return "my_model"

    def decode_status(self, status: ITSStatus) -> ITSStatus:
        return decode_my_model_status(status.raw_body)

    def decode_sensors(
        self, sensors: ITSSensors, status: ITSStatus
    ) -> ITSSensors:
        # Return sensors unchanged, or build an allowlisted ITSSensors.
        return sensors

    def project_state(
        self, status: ITSStatus, sensors: ITSSensors | None
    ) -> DialectStateView:
        dm = my_model_status(status)
        return dataclasses.replace(
            super().project_state(status, sensors),
            zone1_power=dm.zone1_power,
        )

    def entity_capabilities(
        self, status: ITSStatus | None, ctx: ViewContext
    ) -> EntityCapabilities:
        return EntityCapabilities()

    def climate_view(
        self, status: ITSStatus | None, ctx: ViewContext
    ) -> ClimateView:
        return legacy_climate_view(
            status,
            default_climate_temp_bounds,
            read_only_reason="Write commands have not been validated for this model yet",
            controls_hidden=True,
        )

    def plan_write(
        self, command: HeatPumpCommand, ctx: WriteContext
    ) -> WritePlan:
        raise WriteRefused("Write commands have not been validated for this model yet")
```

### Key hooks on `BaseProtocolAdapter`

| Hook | When to override |
|---|---|
| `plan_status_read()` / `plan_sensors_read()` | The unit uses non-standard queries (e.g. page reads like `kjrh120l2.py` or table reads like `kjr86t3.py`). |
| `build_query(subtype)` | Standard 0x01/0x02 decoding, but a different query frame format (e.g. `kjrh120l`). |
| `optional_probes(...)` & `apply_overlays(...)` | Optional extended subtypes (0x10, 0x0A, 0x05, 0x07) with per-session disable-on-rejection. |
| `project_state(status, sensors)` | Maps your `DialectStatus` onto `DialectStateView` so `HeatPumpState` stays dialect-agnostic. |
| `plan_write(command, ctx)` | Returns a `WritePlan.static(...)` or `WritePlan.read_modify_write(...)` only for hardware-validated commands; refuses everything else with `WriteRefused`. |

---

## 4. Register the `sn8` model code

1. **`custom_components/iletcomfort/protocols/profile.py`**:
   - Add `MY_MODEL_SN8 = "17109999"` and `ModelProfile.MY_MODEL = "my_model"`.
   - Map `MY_MODEL_SN8: ModelProfile.MY_MODEL` in `_SN8_PROFILES`.
2. **`custom_components/iletcomfort/protocols/__init__.py`**:
   - Import `MyModelAdapter`, add `ModelProfile.MY_MODEL: MyModelAdapter()` to `_ADAPTERS`, and export `MyModelAdapter` in `__all__`.
3. **`tests/test_architecture.py`**:
   - Add `"my_model"` to `DIALECT_MODULES` so architectural fitness tests guard against direct imports outside `protocols/`.

---

## 5. Run the local quality gates

```bash
uv run ruff check .
uv run mypy custom_components/iletcomfort/
uv run pytest tests/ -q -n auto --cov=custom_components/iletcomfort --cov-report=term-missing:skip-covered
```

In particular, verify:
- `tests/test_hardware_corpus.py` — your new corpus JSON passes and no existing model regressed.
- `tests/test_architecture.py` — all module boundaries and pure-core invariants pass.
- `tests/test_protocols.py` — `test_every_registered_adapter_implements_the_full_protocol` passes.
- `tests/test_diagnostics_golden.py` — existing diagnostics snapshots are untouched.

Finally, document the model in [`docs/MODELS.md`](MODELS.md) and open a PR using a Conventional Commits title (e.g. `feat: add MyModel (17109999) protocol dialect`).

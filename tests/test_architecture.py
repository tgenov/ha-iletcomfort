"""Automated architectural fitness tests (#108-#113).

Enforces the module boundaries between the framework-independent core,
session/transport layer, and Home Assistant adapters using stdlib AST
inspection so architectural drift is caught immediately in CI with clear
pointers to the intended seam.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

PACKAGE_ROOT = Path(__file__).resolve().parent.parent / "custom_components" / "iletcomfort"
PROTOCOLS_DIR = PACKAGE_ROOT / "protocols"

PURE_CORE_FILES: tuple[Path, ...] = (
    PACKAGE_ROOT / "commands.py",
    PACKAGE_ROOT / "const.py",
    PACKAGE_ROOT / "dollin_protocol.py",
    PACKAGE_ROOT / "energy_history.py",
    PACKAGE_ROOT / "energy_policy.py",
    PACKAGE_ROOT / "error_codes.py",
    PACKAGE_ROOT / "health.py",
    PACKAGE_ROOT / "mqtt_credentials.py",
    PACKAGE_ROOT / "probe_runner.py",
    PACKAGE_ROOT / "session.py",
    PACKAGE_ROOT / "telemetry_merge.py",
    *sorted(PROTOCOLS_DIR.rglob("*.py")),
)

ENTITY_PLATFORM_FILES: tuple[Path, ...] = (
    PACKAGE_ROOT / "binary_sensor.py",
    PACKAGE_ROOT / "climate.py",
    PACKAGE_ROOT / "number.py",
    PACKAGE_ROOT / "select.py",
    PACKAGE_ROOT / "sensor.py",
    PACKAGE_ROOT / "switch.py",
    PACKAGE_ROOT / "water_heater.py",
)


def _parse(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def _imported_roots_and_names(tree: ast.Module) -> tuple[set[str], set[str]]:
    """Return (top-level/relative module names, imported symbol names)."""
    modules: set[str] = set()
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                modules.add(alias.name.split(".")[0])
                modules.add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                modules.add(node.module.split(".")[0])
                modules.add(node.module)
            for alias in node.names:
                names.add(alias.name)
    return modules, names


def test_pure_core_has_no_framework_or_transport_imports() -> None:
    """Core protocol, health, session, command, and cert modules stay HA/HTTP/MQTT-free."""
    forbidden = {"homeassistant", "requests", "paho"}
    violations: list[str] = []
    for path in PURE_CORE_FILES:
        modules, _ = _imported_roots_and_names(_parse(path))
        bad = sorted(modules & forbidden)
        if bad:
            violations.append(f"{path.relative_to(PACKAGE_ROOT)}: imports {bad}")
    assert not violations, (
        "Pure core modules must remain framework- and transport-independent:\n"
        + "\n".join(violations)
    )


def test_protocols_do_not_import_runtime_adapters() -> None:
    """Dialect modules under protocols/ must not depend on HA coordinator, MQTT, or session."""
    forbidden_modules = {
        "api",
        "cloud",
        "coordinator",
        "mqtt",
        "mqtt_credentials",
        "session",
        "health",
        "diagnostics",
        "config_flow",
        "entity",
        # The counter-source & merge policy is session policy outside protocols/ (#358, #513).
        "telemetry_merge",
        "push_supervisor",
    }
    forbidden_symbols = {
        "DollinCloudClient",
        "ILetComfortClient",
        "ILetComfortCoordinator",
        "CombinedTelemetryMerger",
        "CounterSourceTracker",
    }
    violations: list[str] = []
    for path in sorted(PROTOCOLS_DIR.rglob("*.py")):
        modules, names = _imported_roots_and_names(_parse(path))
        bad_mods = sorted(modules & forbidden_modules)
        bad_syms = sorted(names & forbidden_symbols)
        if bad_mods or bad_syms:
            violations.append(
                f"protocols/{path.relative_to(PROTOCOLS_DIR)}: modules={bad_mods} symbols={bad_syms}"
            )
    assert not violations, (
        "Dialect modules in protocols/ must stay pure and independent of runtime adapters:\n"
        + "\n".join(violations)
    )


def test_no_model_profile_branching_outside_protocols() -> None:
    """Callers outside protocols/ must ask ProtocolAdapter, never branch on ModelProfile (#110)."""
    forbidden_symbols = {"ModelProfile", "resolve_profile"}
    violations: list[str] = []
    for path in sorted(PACKAGE_ROOT.glob("*.py")):
        _, names = _imported_roots_and_names(_parse(path))
        bad = sorted(names & forbidden_symbols)
        if bad:
            violations.append(f"{path.name}: imports {bad}")
    assert not violations, (
        "Do not branch on ModelProfile outside protocols/ — add a behavior method "
        "or flag to ProtocolAdapter instead:\n" + "\n".join(violations)
    )


def test_entity_platform_files_match_const_platforms() -> None:
    """ENTITY_PLATFORM_FILES must cover every platform listed in const.PLATFORMS (#427)."""
    from custom_components.iletcomfort.const import PLATFORMS

    expected = {PACKAGE_ROOT / f"{platform}.py" for platform in PLATFORMS}
    assert set(ENTITY_PLATFORM_FILES) == expected


def _dotted(node: ast.expr) -> list[str] | None:
    """Return ``a.b.c`` as ``["a", "b", "c"]``, or None if the root is not a name."""
    parts: list[str] = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if not isinstance(node, ast.Name):
        return None
    parts.append(node.id)
    return parts[::-1]


def _dialect_ref(parts: list[str], dialects: set[str]) -> str | None:
    """Return ``protocols.<dialect>.<symbol>`` for a dotted path, if it names one.

    A path that ends at the dialect module itself gives the symbol ``*``
    (the whole module); the allowlist never grants it.
    """
    for i, (before, name) in enumerate(zip(parts, parts[1:], strict=False)):
        if before == "protocols" and name in dialects:
            symbol = parts[i + 2] if i + 2 < len(parts) else "*"
            return f"protocols.{name}.{symbol}"
    return None


def _dialect_symbols(tree: ast.Module, dialects: set[str]) -> set[str]:
    """Return every dialect symbol that ``tree`` uses, as ``protocols.<dialect>.<name>``.

    Catches ``from .protocols.atw import X``, the module imports
    ``import ....protocols.atw`` and ``from .protocols import atw`` (symbol
    ``*``, then ``atw.X``), and attribute access through an imported
    ``protocols`` package (``from . import protocols``, then
    ``protocols.atw.X``, also under an alias) (#360).
    """
    found: set[str] = set()
    bound: dict[str, list[str]] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                parts = alias.name.split(".")
                ref = _dialect_ref(parts, dialects)
                if ref:
                    found.add(ref)
                if alias.asname:
                    bound[alias.asname] = parts
                else:
                    bound[parts[0]] = parts[:1]
        elif isinstance(node, ast.ImportFrom):
            base = node.module.split(".") if node.module else []
            for alias in node.names:
                parts = [*base, alias.name]
                ref = _dialect_ref(parts, dialects)
                if ref:
                    found.add(ref)
                bound[alias.asname or alias.name] = parts
    # Only the outermost attribute of each chain: ``protocols.atw.X`` and
    # not also its inner ``protocols.atw``.
    inner = {
        id(node.value)
        for node in ast.walk(tree)
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Attribute)
    }
    for node in ast.walk(tree):
        if not isinstance(node, ast.Attribute) or id(node) in inner:
            continue
        parts = _dotted(node)
        if parts is None:
            continue
        ref = _dialect_ref([*bound.get(parts[0], parts[:1]), *parts[1:]], dialects)
        if ref:
            found.add(ref)
    return found


DIALECT_MODULES = {"atw", "aquapura", "kjrh120l", "kjrh120l2", "kjr86t3", "standard"}

# Shared modules that still use a dialect symbol, with the exact symbols
# allowed (#358, name-level since #360). Empty now that ITSStatus carries a
# generic DialectStatus instead of per-dialect sub-structs.
DIALECT_IMPORT_ALLOWLIST: dict[str, set[str]] = {}


def _dialect_violations(name: str, tree: ast.Module) -> list[str]:
    """Return the dialect symbols ``name`` uses that the allowlist does not grant."""
    found = _dialect_symbols(tree, DIALECT_MODULES)
    return sorted(found - DIALECT_IMPORT_ALLOWLIST.get(name, set()))


def test_shared_modules_do_not_import_a_dialect_module() -> None:
    """Code outside protocols/ asks the adapter, never names a dialect module (#348, #358).

    The optional subtype probes, their reuse and their outcomes come from
    ``ProtocolAdapter`` (``optional_probes``, ``probe_catalogue``,
    ``reusable_subtypes``), and the MQTT client routes an energy frame with
    ``protocols.is_push_energy_frame``. So the coordinator, its
    collaborators and the push client never import ``protocols.atw`` (or
    another dialect module) for a subtype number. The few remaining
    symbols are pinned by name in ``DIALECT_IMPORT_ALLOWLIST`` (#360).
    """
    violations: list[str] = []
    for path in sorted(PACKAGE_ROOT.glob("*.py")):
        bad = _dialect_violations(path.name, _parse(path))
        if bad:
            violations.append(f"{path.name}: uses {bad}")
    assert not violations, (
        "Ask the ProtocolAdapter instead of importing a dialect module:\n"
        + "\n".join(violations)
    )


def test_the_dialect_import_allowlist_has_no_stale_entry() -> None:
    """Remove an allowlist entry when its module stops using the dialect symbol."""
    for name, allowed in DIALECT_IMPORT_ALLOWLIST.items():
        found = _dialect_symbols(_parse(PACKAGE_ROOT / name), DIALECT_MODULES)
        assert allowed <= found, f"{name}: stale entries {sorted(allowed - found)}"
        assert not any(entry.endswith(".*") for entry in allowed), name


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("from .protocols.atw import X", {"protocols.atw.X"}),
        ("from .protocols.atw import X as Y\nY", {"protocols.atw.X"}),
        ("from .protocols.atw.decode import X", {"protocols.atw.decode"}),
        (
            "import custom_components.iletcomfort.protocols.atw.decode",
            {"protocols.atw.decode"},
        ),
        ("from .protocols import atw\natw.Y", {"protocols.atw.*", "protocols.atw.Y"}),
        ("from . import protocols\nprotocols.atw.Z", {"protocols.atw.Z"}),
        ("from . import protocols\nprotocols.atw.Z.attr()", {"protocols.atw.Z"}),
        ("from .. import protocols as p\np.kjrh120l.W()", {"protocols.kjrh120l.W"}),
        (
            "import custom_components.iletcomfort.protocols.atw\n"
            "custom_components.iletcomfort.protocols.atw.V",
            {"protocols.atw.*", "protocols.atw.V"},
        ),
        (
            "import custom_components.iletcomfort.protocols as p\np.atw.V",
            {"protocols.atw.V"},
        ),
        (
            "from . import protocols\nfrom .protocols import get_adapter\n"
            "protocols.get_adapter\nprotocols.probes.OptionalProbe",
            set(),
        ),
    ],
)
def test_dialect_symbols_finds_every_form(source: str, expected: set[str]) -> None:
    """``_dialect_symbols`` sees every way to reach a dialect symbol (#360)."""
    assert _dialect_symbols(ast.parse(source), DIALECT_MODULES) == expected


@pytest.mark.parametrize(
    "addition",
    [
        # A new symbol from an allowlisted dialect module (name-level, #360).
        "from .protocols.atw import ATW_ENERGY_SUBTYPE",
        # Attribute access through the protocols package (#360).
        "from . import protocols\nprotocols.atw.ATW_ENERGY_SUBTYPE",
        # The whole dialect module.
        "from .protocols import atw",
    ],
)
def test_a_new_dialect_symbol_in_an_allowlisted_module_fails(addition: str) -> None:
    """The allowlist check reports a new ATW symbol in api.py (#360)."""
    source = (PACKAGE_ROOT / "api.py").read_text(encoding="utf-8")
    assert not _dialect_violations("api.py", ast.parse(source))
    assert _dialect_violations("api.py", ast.parse(source + "\n" + addition + "\n"))


def test_push_supervisor_does_not_import_the_coordinator() -> None:
    """The push supervisor sees its owner only as a ``PushSupervisorHost`` (#358).

    Also an import under ``TYPE_CHECKING`` counts: ``ast.walk`` visits it.
    """
    modules, names = _imported_roots_and_names(_parse(PACKAGE_ROOT / "push_supervisor.py"))
    bad = sorted((modules | names) & {"coordinator", "ILetComfortCoordinator"})
    assert not bad, f"push_supervisor.py imports {bad}; use PushSupervisorHost"


def test_entity_platforms_use_semantic_commands_only() -> None:
    """Entity platforms must route writes through HeatPumpCommand, never build raw hex (#113)."""
    forbidden_modules = {"codecs", "c3_basic"}
    forbidden_calls = {
        "send_hex_command",
        "build_c3_frame",
        "build_c3_query",
        "build_c3_set",
        "build_basic_set",
        "build_feature_set",
    }
    violations: list[str] = []
    for path in ENTITY_PLATFORM_FILES:
        tree = _parse(path)
        modules, names = _imported_roots_and_names(tree)
        bad_mods = sorted(modules & forbidden_modules)
        bad_syms = sorted(names & forbidden_calls)
        bad_attrs: list[str] = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and node.attr in forbidden_calls:
                bad_attrs.append(node.attr)
        if bad_mods or bad_syms or bad_attrs:
            violations.append(
                f"{path.name}: modules={bad_mods} symbols={bad_syms} attrs={sorted(set(bad_attrs))}"
            )
    assert not violations, (
        "Entity platforms must send typed HeatPumpCommand objects via "
        "coordinator.async_send_command(), never build or send raw frames:\n"
        + "\n".join(violations)
    )


def test_diagnostics_uses_public_coordinator_projections() -> None:
    """Diagnostics and probe capture must read public coordinator seams, never _* (#112, #516)."""
    private_reads: list[str] = []
    for filename in ("diagnostics.py", "probe_capture.py"):
        tree = _parse(PACKAGE_ROOT / filename)
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Attribute)
                and isinstance(node.value, ast.Name)
                and node.value.id == "coordinator"
                and node.attr.startswith("_")
            ):
                private_reads.append(f"{filename}: coordinator.{node.attr} (line {node.lineno})")
    assert not private_reads, (
        "diagnostics.py and probe_capture.py must consume public coordinator seams "
        "instead of private coordinator attributes:\n" + "\n".join(private_reads)
    )


def test_protocol_adapter_is_sans_io() -> None:
    """ProtocolAdapter methods must never accept I/O callbacks (use ReadPlan / WritePlan)."""
    tree = _parse(PROTOCOLS_DIR / "base.py")
    adapter_cls = next(
        node
        for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name == "ProtocolAdapter"
    )
    violations: list[str] = []
    for item in adapter_cls.body:
        if isinstance(item, ast.AsyncFunctionDef):
            violations.append(f"ProtocolAdapter.{item.name} is async def")
            continue
        if not isinstance(item, ast.FunctionDef):
            continue
        for arg in (*item.args.posonlyargs, *item.args.args, *item.args.kwonlyargs):
            if arg.annotation is None:
                continue
            ann_src = ast.unparse(arg.annotation)
            if "Callable" in ann_src:
                violations.append(f"ProtocolAdapter.{item.name}({arg.arg}: {ann_src})")
    assert not violations, (
        "ProtocolAdapter dialects must remain pure / sans-I/O (return ReadPlan / WritePlan "
        "instead of taking transport Callable parameters):\n" + "\n".join(violations)
    )


def test_energy_cloud_client_has_no_home_assistant_imports() -> None:
    """energy_cloud.py must load without Home Assistant (dev scripts use it, #277).

    It may use ``requests``, so it is not in PURE_CORE_FILES. Its sibling
    imports must also stay HA-free.
    """
    allowed_siblings = {"const", "dollin_protocol", "session"}
    tree = _parse(PACKAGE_ROOT / "energy_cloud.py")
    modules, _ = _imported_roots_and_names(tree)
    assert "homeassistant" not in modules
    relative: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.level:
            if node.module:
                relative.add(node.module.split(".")[0])
            else:
                relative.update(alias.name for alias in node.names)
    assert relative <= allowed_siblings, relative - allowed_siblings
    for name in sorted(allowed_siblings):
        sibling_modules, _ = _imported_roots_and_names(_parse(PACKAGE_ROOT / f"{name}.py"))
        assert "homeassistant" not in sibling_modules, name


WIRE_BUILDER_SYMBOLS = {"build_c3_query", "build_c3_frame", "build_c3_set"}

# Top-level modules outside protocols/ that legitimately reference raw AA-framed
# C3 builders. New callers must ask ``get_adapter(sn8).build_query(...)`` or
# ``plan_write(...)`` instead so dialects with non-AA framing (e.g. KJRH-120L
# ``ffff<ss><ss><ss>ff``) are never silently bypassed (#413).
WIRE_BUILDER_ALLOWLIST: dict[str, set[str]] = {
    "api.py": {"build_c3_query"},
}


def _wire_builder_refs(tree: ast.Module) -> set[str]:
    """Return raw C3 wire-builder symbols imported, defined, or called in ``tree``."""
    _, imported = _imported_roots_and_names(tree)
    found = imported & WIRE_BUILDER_SYMBOLS
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name in WIRE_BUILDER_SYMBOLS:
            found.add(node.name)
        elif isinstance(node, ast.Attribute) and node.attr in WIRE_BUILDER_SYMBOLS:
            found.add(node.attr)
    return found


def test_shared_modules_do_not_call_raw_c3_wire_builders() -> None:
    """Shared modules must ask ProtocolAdapter instead of hardcoding AA wire builders (#413)."""
    violations: list[str] = []
    for path in sorted(PACKAGE_ROOT.glob("*.py")):
        used = _wire_builder_refs(_parse(path))
        extra = sorted(used - WIRE_BUILDER_ALLOWLIST.get(path.name, set()))
        if extra:
            violations.append(f"{path.name}: uses {extra}")
    assert not violations, (
        "Do not call raw AA C3 wire builders outside protocols/ — delegate to "
        "get_adapter(sn8).build_query(...) or plan_write(...) instead:\n"
        + "\n".join(violations)
    )


def test_wire_builder_allowlist_has_no_stale_entry() -> None:
    """Remove a wire-builder allowlist entry once its module no longer uses it."""
    for name, allowed in WIRE_BUILDER_ALLOWLIST.items():
        used = _wire_builder_refs(_parse(PACKAGE_ROOT / name))
        assert allowed <= used, f"{name}: stale entries {sorted(allowed - used)}"


def test_no_raw_aiohttp_client_session_instantiation() -> None:
    """Integration code must never instantiate standalone aiohttp.ClientSession()."""
    violations: list[str] = []
    for path in sorted(PACKAGE_ROOT.rglob("*.py")):
        tree = _parse(path)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            if isinstance(func, ast.Name) and func.id == "ClientSession":
                violations.append(
                    f"{path.relative_to(PACKAGE_ROOT)}:{node.lineno} calls ClientSession()"
                )
            elif (
                isinstance(func, ast.Attribute)
                and func.attr == "ClientSession"
            ):
                violations.append(
                    f"{path.relative_to(PACKAGE_ROOT)}:{node.lineno} calls .{func.attr}()"
                )
    assert not violations, (
        "Inject aiohttp.ClientSession via async_get_clientsession(hass) instead of "
        "instantiating ClientSession() directly:\n" + "\n".join(violations)
    )


def test_entity_platforms_define_parallel_updates() -> None:
    """Every Home Assistant entity platform module must explicitly define PARALLEL_UPDATES."""
    missing: list[str] = []
    for path in ENTITY_PLATFORM_FILES:
        tree = _parse(path)
        found = False
        for node in tree.body:
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name) and target.id == "PARALLEL_UPDATES":
                        if (
                            isinstance(node.value, ast.Constant)
                            and isinstance(node.value.value, int)
                            and not isinstance(node.value.value, bool)
                        ):
                            found = True
            elif (
                isinstance(node, ast.AnnAssign)
                and isinstance(node.target, ast.Name)
                and node.target.id == "PARALLEL_UPDATES"
                and isinstance(node.value, ast.Constant)
                and isinstance(node.value.value, int)
                and not isinstance(node.value.value, bool)
            ):
                found = True
        if not found:
            missing.append(path.name)
    assert not missing, (
        "Entity platform modules must define integer PARALLEL_UPDATES:\n"
        + "\n".join(missing)
    )


def test_protocols_have_no_ha_or_io_imports() -> None:
    """protocols/ must remain 100% sans-I/O with zero HA, HTTP, MQTT, or OS/network imports."""
    forbidden = {
        "homeassistant",
        "aiohttp",
        "requests",
        "paho",
        "socket",
        "ssl",
        "urllib",
        "http",
        "pathlib",
        "os",
        "subprocess",
        "tempfile",
        "shutil",
        "io",
    }
    violations: list[str] = []
    for path in sorted(PROTOCOLS_DIR.rglob("*.py")):
        modules, _ = _imported_roots_and_names(_parse(path))
        bad = sorted(modules & forbidden)
        if bad:
            violations.append(
                f"protocols/{path.relative_to(PROTOCOLS_DIR)}: imports {bad}"
            )
    assert not violations, (
        "protocols/ must remain 100% pure sans-I/O:\n" + "\n".join(violations)
    )


def test_ha_runtime_modules_do_not_import_requests() -> None:
    """Only the standalone-script transport module (cloud.py) may import requests.

    The Home Assistant runtime (coordinator, config_flow, energy_cloud,
    energy_sync, mqtt, probe_capture, probe_runner, entity platforms) must stay
    native async aiohttp.
    """
    allowed = {"cloud.py"}
    violations: list[str] = []
    for path in sorted(PACKAGE_ROOT.rglob("*.py")):
        if path.name in allowed:
            continue
        modules, _ = _imported_roots_and_names(_parse(path))
        if "requests" in modules:
            violations.append(str(path.relative_to(PACKAGE_ROOT)))
    assert not violations, (
        "HA runtime modules must use native async aiohttp, not requests:\n"
        + "\n".join(violations)
    )


def test_entity_platforms_do_not_import_platform_submodules() -> None:
    """Import HA entity platform symbols from top-level component modules (#138).

    Home Assistant splits internal platform submodules such as
    ``homeassistant.components.binary_sensor.const`` or ``.entity`` out in newer
    releases (2026.9+/2026.10+), which breaks integration setup with
    ModuleNotFoundError on older supported HA versions within our hacs.json
    floor (2025.11.0+). Top-level ``homeassistant.components.<platform>``
    modules re-export those symbols across all supported Home Assistant releases.
    """
    platform_roots = {
        f"homeassistant.components.{path.stem}" for path in ENTITY_PLATFORM_FILES
    }
    forbidden_submodule_names = {"const", "entity"}
    violations: list[str] = []
    for path in sorted(PACKAGE_ROOT.rglob("*.py")):
        tree = _parse(path)
        rel = path.relative_to(PACKAGE_ROOT)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if any(alias.name.startswith(f"{root}.") for root in platform_roots):
                        violations.append(f"{rel}:{node.lineno} imports {alias.name}")
            elif isinstance(node, ast.ImportFrom) and node.module:
                if any(node.module.startswith(f"{root}.") for root in platform_roots):
                    violations.append(f"{rel}:{node.lineno} imports from {node.module}")
                elif node.module in platform_roots:
                    for alias in node.names:
                        if alias.name in forbidden_submodule_names:
                            violations.append(
                                f"{rel}:{node.lineno} imports {alias.name} from {node.module}"
                            )
    assert not violations, (
        "Import Home Assistant entity platform symbols from top-level "
        "homeassistant.components.<platform> instead of internal submodules:\n"
        + "\n".join(violations)
    )


def test_api_only_imports_pure_protocol_primitives() -> None:
    """api.py may import pure protocol models/codecs, never concrete dialects (#511)."""
    allowed_protocol_modules = {"protocols.codecs", "protocols.its"}
    tree = _parse(PACKAGE_ROOT / "api.py")
    violations: list[str] = []

    class _RuntimeImportVisitor(ast.NodeVisitor):
        def visit_If(self, node: ast.If) -> None:
            is_type_checking = (
                isinstance(node.test, ast.Name) and node.test.id == "TYPE_CHECKING"
            ) or (
                isinstance(node.test, ast.Attribute)
                and node.test.attr == "TYPE_CHECKING"
            )
            if is_type_checking:
                for stmt in node.orelse:
                    self.visit(stmt)
                return
            self.generic_visit(node)

        def visit_Import(self, node: ast.Import) -> None:
            for alias in node.names:
                if "protocols" in alias.name.split("."):
                    violations.append(f"api.py:{node.lineno} imports {alias.name}")

        def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
            mod = node.module or ""
            if "protocols" in mod.split("."):
                if mod not in allowed_protocol_modules:
                    violations.append(f"api.py:{node.lineno} imports from {mod}")
                return
            for alias in node.names:
                if alias.name == "protocols":
                    violations.append(
                        f"api.py:{node.lineno} imports {alias.name} from {mod or '.'}"
                    )

    _RuntimeImportVisitor().visit(tree)
    assert not violations, (
        "api.py must not import dialect modules or protocols/__init__ at runtime "
        "(only pure protocols.its / protocols.codecs):\n"
        + "\n".join(violations)
    )


def test_protocols_are_transitively_sans_io() -> None:
    """Transitive import closure of protocols/ never touches transport or HA (#511)."""
    forbidden_external = {"homeassistant", "requests", "aiohttp", "paho"}
    forbidden_internal = {"api", "cloud", "coordinator", "mqtt", "energy_cloud"}

    def _resolve_module_path(base: Path, dotted: str) -> Path | None:
        target = base.joinpath(*dotted.split("."))
        if target.with_suffix(".py").is_file():
            return target.with_suffix(".py")
        if (target / "__init__.py").is_file():
            return target / "__init__.py"
        return None

    def _resolve_relative_targets(
        src: Path, level: int, module: str | None, names: list[ast.alias]
    ) -> list[Path]:
        base = src.parent
        for _ in range(level - 1):
            base = base.parent
        if module:
            resolved = _resolve_module_path(base, module)
            return [resolved] if resolved is not None else []
        targets: list[Path] = []
        for alias in names:
            resolved = _resolve_module_path(base, alias.name)
            if resolved is not None:
                targets.append(resolved)
        return targets

    def _resolve_absolute_internal(dotted: str) -> Path | None:
        prefix = "custom_components.iletcomfort."
        if not dotted.startswith(prefix):
            return None
        return _resolve_module_path(PACKAGE_ROOT, dotted.removeprefix(prefix))

    def _check_internal(rel: Path, lineno: int, target: Path) -> None:
        if not target.is_relative_to(PACKAGE_ROOT):
            return
        top = target.relative_to(PACKAGE_ROOT).parts[0].removesuffix(".py")
        if top in forbidden_internal:
            violations.append(f"{rel}:{lineno} -> {target.relative_to(PACKAGE_ROOT)}")
        elif target not in visited:
            queue.append(target)

    def _runtime_imports(tree: ast.Module) -> list[ast.Import | ast.ImportFrom]:
        found: list[ast.Import | ast.ImportFrom] = []

        class _Visitor(ast.NodeVisitor):
            def visit_If(self, node: ast.If) -> None:
                is_tc = (
                    isinstance(node.test, ast.Name) and node.test.id == "TYPE_CHECKING"
                ) or (
                    isinstance(node.test, ast.Attribute)
                    and node.test.attr == "TYPE_CHECKING"
                )
                if is_tc:
                    for stmt in node.orelse:
                        self.visit(stmt)
                    return
                self.generic_visit(node)

            def visit_Import(self, node: ast.Import) -> None:
                found.append(node)

            def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
                found.append(node)

        _Visitor().visit(tree)
        return found

    visited: set[Path] = set()
    queue: list[Path] = sorted(PROTOCOLS_DIR.rglob("*.py"))
    violations: list[str] = []

    while queue:
        path = queue.pop()
        if path in visited:
            continue
        visited.add(path)
        tree = _parse(path)
        rel = path.relative_to(PACKAGE_ROOT)
        for node in _runtime_imports(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    root = alias.name.split(".")[0]
                    if root in forbidden_external:
                        violations.append(f"{rel}:{node.lineno} imports {alias.name}")
                    elif (target := _resolve_absolute_internal(alias.name)) is not None:
                        _check_internal(rel, node.lineno, target)
            elif isinstance(node, ast.ImportFrom):
                if node.level == 0:
                    if node.module:
                        root = node.module.split(".")[0]
                        if root in forbidden_external:
                            violations.append(f"{rel}:{node.lineno} imports {node.module}")
                        elif (target := _resolve_absolute_internal(node.module)) is not None:
                            _check_internal(rel, node.lineno, target)
                    continue
                for target in _resolve_relative_targets(
                    path, node.level, node.module, node.names
                ):
                    _check_internal(rel, node.lineno, target)

    assert not violations, (
        "protocols/ must remain transitively sans-I/O:\n" + "\n".join(sorted(violations))
    )


def test_protocols_base_does_not_import_dialect_modules() -> None:
    """protocols/base.py (HeatPumpState & ProtocolAdapter) must stay dialect-agnostic."""
    tree = _parse(PROTOCOLS_DIR / "base.py")
    violations = sorted(_dialect_symbols(tree, DIALECT_MODULES))
    assert not violations, (
        "protocols/base.py must not import concrete dialect modules "
        "(project via ProtocolAdapter.project_state -> DialectStateView):\n"
        + "\n".join(violations)
    )


def test_protocols_redact_does_not_import_dialect_modules() -> None:
    """protocols/redact.py must dispatch via ProtocolAdapter.redact_frame (#499)."""
    tree = _parse(PROTOCOLS_DIR / "redact.py")
    violations = sorted(_dialect_symbols(tree, DIALECT_MODULES))
    assert not violations, (
        "protocols/redact.py must not import concrete dialect modules "
        "(implement ProtocolAdapter.redact_frame instead):\n"
        + "\n".join(violations)
    )


def test_dialects_do_not_import_sibling_dialects() -> None:
    """Concrete dialects must not import non-standard sibling dialect packages (#512)."""
    sibling_dialects = DIALECT_MODULES - {"standard"}
    violations: list[str] = []
    for dialect in sorted(DIALECT_MODULES):
        pkg_dir = PROTOCOLS_DIR / dialect
        files = sorted(pkg_dir.rglob("*.py")) if pkg_dir.is_dir() else [PROTOCOLS_DIR / f"{dialect}.py"]
        forbidden = sibling_dialects - {dialect}
        for path in files:
            tree = _parse(path)
            rel = path.relative_to(PROTOCOLS_DIR)
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        parts = alias.name.split(".")
                        if "protocols" in parts:
                            idx = parts.index("protocols")
                            if idx + 1 < len(parts) and parts[idx + 1] in forbidden:
                                violations.append(f"protocols/{rel}:{node.lineno} -> {alias.name}")
                elif isinstance(node, ast.ImportFrom):
                    if node.level >= 1:
                        if node.module:
                            root = node.module.split(".")[0]
                            if root in forbidden:
                                violations.append(f"protocols/{rel}:{node.lineno} -> {node.module}")
                        else:
                            for alias in node.names:
                                if alias.name in forbidden:
                                    violations.append(f"protocols/{rel}:{node.lineno} -> .{alias.name}")
                    elif node.module:
                        parts = node.module.split(".")
                        if "protocols" in parts:
                            idx = parts.index("protocols")
                            if idx + 1 < len(parts) and parts[idx + 1] in forbidden:
                                violations.append(f"protocols/{rel}:{node.lineno} -> {node.module}")
    assert not violations, (
        "Concrete dialects must stay isolated from non-standard sibling dialects:\n"
        + "\n".join(violations)
    )

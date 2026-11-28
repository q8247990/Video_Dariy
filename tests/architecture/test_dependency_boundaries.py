"""Architecture dependency boundary tests (Todo 2 — Wave 0 gate, locked at Todo 8).

This test module is the AST-driven, version-locked characterization of the
target layered architecture described in ``.omo/plans/architecture-consolidation.md``
(Wave 0, Todo 2). It exists **before** any structural cleanup and must stay
green at every commit; it is the only guard that prevents new
adapter-binding regressions from running code in.

Layer rules enforced here:

==========================  ========================  =================================
Source layer                Forbidden target module    Owner (per plan)
==========================  ========================  =================================
``src/api/**``              ``src.infrastructure.*``   Todo 6 (API/MCP use cases)
``src/api/mcp/**``              ``src.infrastructure.*``   Todo 6 (API/MCP use cases)
``src/tasks/**``            ``src.infrastructure.*``   Todo 7 (Celery task DI)
``src/services/**``         ``src.orchestration.*``      Todo 5 (composition root)
``src/services/**``         ``src.infrastructure.*``   Todo 5 (composition root)
``src/core/**``             ``src.db.session``         Todo 8 (boundary enforcement)
==========================  ========================  =================================

Todo 8 cleared the remaining ``KNOWN_VIOLATIONS`` rows; the table now
acts as a guardrail — any new row requires the same justification a
Wave 1 todo would, and ``test_no_remaining_violations`` asserts that
the AST-detected violation set is the empty set.

Detection is AST-only (no grep/text matching) to dodge comment/docstring
false positives, and walks every ``Import``/``ImportFrom`` node in the file —
including lazy imports inside functions and conditional branches — so a
``from src.infrastructure.foo import bar`` hidden behind ``if settings.FOO:``
cannot hide.

The target-matrix rules for ``orchestration`` / ``ports`` / ``contracts`` /
``domain`` / ``infrastructure`` use the same AST scan as the earlier layer
rules. A missing source root is skipped deliberately so future package
declarations activate when the root appears. The API ORM detector is likewise
AST-only and, since the Wave 4 endpoint migration closed out (Todo 52),
fail-closed across the **whole** ``src/api`` tree via
``test_api_orm_write_gate_is_whole_tree_zero_hits``: zero Session verbs
(``query`` / ``add`` / ``commit`` / ``delete`` / ``flush`` / ``rollback``).
``test_no_new_orm_writes_introduced`` survives only as a redundant
attribution layer; the tree gate is authoritative and must never be relaxed
back to diff-only semantics.
"""

from __future__ import annotations

import ast
import importlib
import subprocess
from collections import Counter
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]


# ---------------------------------------------------------------------------
# Architecture rules
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class BoundaryRule:
    """A single layer-boundary rule.

    Attributes:
        name: Stable identifier used in test ids and error messages.
        source_root: Filesystem root that the source layer scans.
        source_module_prefix: Dotted prefix the source file must live under
            (matched as ``str(path).replace(os.sep, '.')``).
        target_module_prefix: Dotted prefix that is **forbidden** in imports
            from files in the source layer.
        excluded_target_subprefixes: Optional iterable of dotted prefixes
            that are **allowed** even though they sit under
            ``target_module_prefix``. Used to carve out shared types (the
            ``src.ports.*`` Protocol definitions are
            intentionally importable from any layer).
        excluded_source_subpaths: Optional iterable of source files (relative
            to the repo root) exempt from the rule — e.g. the composition
            root in ``src/orchestration/bootstrap.py``.
        owner_todo: Which Wave 1 todo is responsible for clearing violations
            of this rule. Required, non-empty, must be one of ``Todo 5`` /
            ``Todo 6`` / ``Todo 7`` / ``Todo 8``.
        description: Human-readable description for test failure messages.
    """

    name: str
    source_root: str
    source_module_prefix: str
    target_module_prefix: str
    excluded_target_subprefixes: tuple[str, ...] = ()
    excluded_source_subpaths: tuple[str, ...] = ()
    owner_todo: str = ""
    description: str = ""
    # ``source_module_prefix == "src"`` (the ``src_no_tests_import`` rule) is a
    # whole-tree rule; the blanket ``src`` prefix would shadow the ``tests``
    # target, so those rules match the file's real ``src.<root>`` module
    # instead. Failure messages still record the offending module.
    whole_tree: bool = False

    def matches_source(self, module: str) -> bool:
        if not self.whole_tree:
            return module.startswith(self.source_module_prefix)
        if not module.startswith("src."):
            return False
        return not module.startswith("src.tests")


RULES: tuple[BoundaryRule, ...] = (
    BoundaryRule(
        name="api_no_infrastructure_import",
        source_root="src/api",
        source_module_prefix="src.api",
        target_module_prefix="src.infrastructure",
        owner_todo="Todo 6",
        description=(
            "API endpoints must route through orchestration use cases; "
            "binding Celery or LLM adapters directly from src/api is forbidden."
        ),
    ),
    BoundaryRule(
        name="mcp_no_infrastructure_import",
        source_root="src/api/mcp",
        source_module_prefix="src.api.mcp",
        target_module_prefix="src.infrastructure",
        owner_todo="Todo 6",
        description=(
            "MCP server and tools must call orchestration services; "
            "binding Celery or LLM adapters directly from src/api/mcp is forbidden."
        ),
    ),
    BoundaryRule(
        name="tasks_no_infrastructure_import",
        source_root="src/tasks",
        source_module_prefix="src.tasks",
        target_module_prefix="src.infrastructure",
        owner_todo="Todo 7",
        description=(
            "Celery task modules must obtain dispatcher / LLM gateway via "
            "the composition root (TaskDispatcherPort / LLMGatewayFactoryPort), "
            "not by importing src.infrastructure.* directly."
        ),
    ),
    BoundaryRule(
        name="services_no_orchestration_import",
        source_root="src/services",
        source_module_prefix="src.services",
        target_module_prefix="src.orchestration",
        owner_todo="Todo 5",
        description=(
            "Services are pure business rules; they must not depend on "
            "orchestration-layer use cases / orchestrators / schemas."
        ),
    ),
    BoundaryRule(
        name="services_no_infrastructure_import",
        source_root="src/services",
        source_module_prefix="src.services",
        target_module_prefix="src.infrastructure",
        owner_todo="Todo 5",
        description=(
            "Adapter binding lives in src/orchestration/bootstrap.py only; "
            "services must not import src.infrastructure.* directly."
        ),
    ),
    BoundaryRule(
        name="services_no_tasks_import",
        source_root="src/services",
        source_module_prefix="src.services",
        target_module_prefix="src.tasks",
        owner_todo="Todo 5",
        description=(
            "Services must receive dispatchers / factories from the caller; "
            "importing the Celery task container from src.services is a "
            "downward dependency on the entry-point layer."
        ),
    ),
    BoundaryRule(
        name="core_only_domain_imports",
        source_root="src/core",
        source_module_prefix="src.core",
        target_module_prefix="src",
        excluded_target_subprefixes=("src.core", "src.domain"),
        owner_todo="Todo 8",
        description=(
            "src/core provides shared primitives and may import only stdlib, "
            "third-party packages, core-local modules, and domain leaf values."
        ),
    ),
    BoundaryRule(
        name="db_no_services_import",
        source_root="src/db",
        source_module_prefix="src.db",
        target_module_prefix="src.services",
        owner_todo="Todo 8",
        description=(
            "src/db owns session / readiness primitives; domain enums and "
            "business constants belong in src.core so this layer never "
            "imports src.services."
        ),
    ),
    BoundaryRule(
        name="mcp_no_api_import",
        source_root="src/api/mcp",
        source_module_prefix="src.api.mcp",
        target_module_prefix="src.api",
        excluded_target_subprefixes=("src.api.mcp",),
        owner_todo="Todo 6",
        description=(
            "MCP may import its own modules, but not REST dependencies, "
            "versioned routers, or pagination; shared configuration belongs "
            "in src.services."
        ),
    ),
    BoundaryRule(
        name="models_no_services_import",
        source_root="src/models",
        source_module_prefix="src.models",
        target_module_prefix="src.services",
        owner_todo="Todo 5",
        description=(
            "ORM models may depend on core primitives only; business "
            "services and crypto helpers live outside the persistence layer."
        ),
    ),
    BoundaryRule(
        name="schemas_no_services_import",
        source_root="src/schemas",
        source_module_prefix="src.schemas",
        target_module_prefix="src.services",
        owner_todo="Todo 5",
        description=(
            "Request / response schemas must not import business services; "
            "shared value helpers belong in src.core."
        ),
    ),
    BoundaryRule(
        name="core_no_db_session_import",
        source_root="src/core",
        source_module_prefix="src.core",
        target_module_prefix="src.db.session",
        owner_todo="Todo 8",
        description=(
            "src/core must not create or hold ORM Sessions; "
            "i18n DB lookups belong in an orchestration/system-config provider."
        ),
    ),
    # Todo 9 renamed the former application package to src/orchestration.
    BoundaryRule(
        name="orchestration_no_api_import",
        source_root="src/orchestration",
        source_module_prefix="src.orchestration",
        target_module_prefix="src.api",
        owner_todo="Todo 8",
        description=(
            "Orchestration is below every transport; it must not import REST "
            "or MCP modules (including src.api.mcp)."
        ),
    ),
    BoundaryRule(
        name="orchestration_no_tasks_import",
        source_root="src/orchestration",
        source_module_prefix="src.orchestration",
        target_module_prefix="src.tasks",
        owner_todo="Todo 8",
        description="Use cases must not depend on the Celery entry-point layer.",
    ),
    BoundaryRule(
        name="orchestration_no_infrastructure_import",
        source_root="src/orchestration",
        source_module_prefix="src.orchestration",
        target_module_prefix="src.infrastructure",
        excluded_source_subpaths=("src/orchestration/bootstrap.py",),
        owner_todo="Todo 8",
        description=(
            "Only the orchestration composition root may bind infrastructure "
            "adapters; all other use cases receive ports from their caller."
        ),
    ),
    # Wave 1 / todo 10 creates src/ports from src/orchestration/ports.
    # ``target=src`` plus exclusions is a deny-by-default allowlist: a new
    # internal dependency is forbidden unless ADR 0018 explicitly permits it.
    BoundaryRule(
        name="ports_only_contracts_domain_imports",
        source_root="src/ports",
        source_module_prefix="src.ports",
        target_module_prefix="src",
        excluded_target_subprefixes=("src.ports", "src.contracts", "src.domain"),
        owner_todo="Todo 8",
        description=(
            "Ports are pure Protocol seams: only port-local types, frozen "
            "contracts, and domain values are importable."
        ),
    ),
    # Wave 1 / todo 10 creates src/contracts from orchestration/pipeline/commands.
    BoundaryRule(
        name="contracts_only_domain_imports",
        source_root="src/contracts",
        source_module_prefix="src.contracts",
        target_module_prefix="src",
        excluded_target_subprefixes=("src.contracts", "src.domain"),
        owner_todo="Todo 8",
        description=(
            "Contracts are frozen DTOs and may depend only on contract-local "
            "types and domain values."
        ),
    ),
    # Wave 2 / todo 27 creates src/domain; unlike the Wave 1 roots above, this
    # rule intentionally stays dormant through the orchestration/ports rename.
    BoundaryRule(
        name="domain_no_src_imports",
        source_root="src/domain",
        source_module_prefix="src.domain",
        target_module_prefix="src",
        owner_todo="Todo 8",
        description=(
            "Domain enums/constants/errors are leaf values and must not import "
            "any other src module, including core or sibling domain modules."
        ),
    ),
    # Wave 4 / todo 52 closes the matrix with the adapter layer, mirroring the
    # ADR 0018 §4 row for ``src/infrastructure/``. deny-by-default allowlist
    # (same pattern as ports/contracts): adapters implement ports and may
    # depend downward on persistence / services / providers, but importing
    # ``src.api`` (incl. ``src.api.mcp``), ``src.tasks`` or ``src.orchestration``
    # inverts the direction — wiring toward transports only happens in the
    # composition root (``src/orchestration/bootstrap.py``), which imports
    # *them*.
    BoundaryRule(
        name="infrastructure_only_downward_imports",
        source_root="src/infrastructure",
        source_module_prefix="src.infrastructure",
        target_module_prefix="src",
        excluded_target_subprefixes=(
            "src.infrastructure",
            "src.ports",
            "src.contracts",
            "src.domain",
            "src.core",
            "src.models",
            "src.db",
            "src.services",
            "src.providers",
        ),
        owner_todo="Todo 8",
        description=(
            "Infrastructure adapters may import only adapter-local modules, "
            "ports/contracts/domain/core seams, models/db, services and "
            "providers; src.api, src.tasks and src.orchestration are upward "
            "dependencies that belong to the composition root only."
        ),
    ),
    # Wave 2 / todo 11 moves the test doubles and the hermetic test
    # container out of the production package into ``tests/fakes`` /
    # ``tests/support``. Production code must never import test code.
    BoundaryRule(
        name="src_no_tests_import",
        source_root="src",
        source_module_prefix="src",
        target_module_prefix="tests",
        whole_tree=True,
        owner_todo="Todo 8",
        description=(
            "Production packages must not import test code: fakes, the "
            "hermetic test container, or any other tests.* helper are "
            "test-only seams. The rule is scoped to the ``src.<root>`` "
            "packages so the ``tests`` target is not shadowed by the "
            "``src`` prefix."
        ),
    ),
)


@dataclass(frozen=True)
class OrmWriteRule:
    """Declared Session-call target for the AST ORM-write detector."""

    name: str
    source_root: str
    source_module_prefix: str
    session_method_names: tuple[str, ...]
    session_receiver_names: tuple[str, ...] = ("db", "session")
    session_type_names: tuple[str, ...] = ("Session", "AsyncSession")
    excluded_source_subpaths: tuple[str, ...] = ()
    owner_todo: str = ""
    description: str = ""


ORM_WRITE_RULES: tuple[OrmWriteRule, ...] = (
    OrmWriteRule(
        name="api_no_orm_writes",
        source_root="src/api",
        source_module_prefix="src.api",
        # Todo 52 final verb set: the Wave 4 thinning removed every one of
        # these from src/api, so the whole-tree gate (see
        # test_api_orm_write_gate_is_whole_tree_zero_hits) is fail-closed.
        session_method_names=("query", "add", "commit", "delete", "flush", "rollback"),
        # Reserved for the operational probe extraction in todo 53. The path
        # does not exist yet and must not be created by this gate definition.
        excluded_source_subpaths=("src/api/ops/",),
        owner_todo="Todo 52",
        description=(
            "REST/MCP transports delegate persistence to orchestration/services; "
            "Session query/add/commit/delete calls are forbidden in src/api."
        ),
    ),
)


VALID_OWNER_TODOS = frozenset({"Todo 5", "Todo 6", "Todo 7", "Todo 8"})


# ---------------------------------------------------------------------------
# Known violations — explicit, time-bounded exceptions.
#
# Cleared under Todo 8 (architecture consolidation, Wave 1 close-out). The
# table is kept as an **empty contract** so the load-bearing tests below
# still fail loudly if a future contributor reintroduces a forbidden
# import without registering it. New rows are forbidden; if a layer
# boundary genuinely needs an exception, the table grows back **with**
# the justification that the matching Wave 1 todo (5/6/7/8) would have
# required.
# ---------------------------------------------------------------------------


KNOWN_VIOLATIONS: tuple[tuple[str, str, str, str], ...] = ()


# ---------------------------------------------------------------------------
# AST scanning helpers
# ---------------------------------------------------------------------------


def _iter_python_files(root: Path) -> Iterator[Path]:
    """Yield every regular ``.py`` file under ``root`` (excluding caches)."""

    for path in sorted(root.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        if path.name.startswith("."):
            continue
        yield path


def _path_to_module(path: Path, *, root: Path) -> str:
    """Best-effort dotted module path for a file under ``root``.

    Used only for diagnostic messages and to match the rule's
    ``source_module_prefix``. AST node modules already give us the absolute
    target dotted path; this helper just round-trips the source file path.
    """

    rel = path.relative_to(root)
    parts = list(rel.parts)
    if parts and parts[-1].endswith(".py"):
        parts[-1] = parts[-1][:-3]
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def _iter_import_modules(path: Path) -> Iterator[tuple[str, int]]:
    """Walk every import statement in ``path`` and yield (module, lineno).

    Uses ``ast.walk`` so that **lazy** imports inside functions and
    conditional branches are not silently missed. Comments and string
    literals are ignored because AST nodes represent real import statements
    only.
    """

    try:
        source = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise RuntimeError(f"failed to read {path}: {exc}") from exc
    try:
        tree = ast.parse(source, filename=str(path))
    except SyntaxError as exc:
        raise RuntimeError(f"failed to parse {path} at line {exc.lineno}: {exc.msg}") from exc

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield alias.name, node.lineno
        elif isinstance(node, ast.ImportFrom):
            if node.module is None:
                # ``from . import x`` — relative; only the level matters and
                # the target cannot reach ``src.infrastructure`` etc., so skip.
                continue
            yield node.module, node.lineno


def _is_excluded(imported: str, rule: BoundaryRule) -> bool:
    """Return True if ``imported`` falls under a rule's exclusion list.

    The exclusion list lets a rule carve out shared types — e.g.
    ``src.ports.*`` Protocols are importable from any layer.
    """

    return any(
        imported == prefix or imported.startswith(f"{prefix}.")
        for prefix in rule.excluded_target_subprefixes
    )


@dataclass(frozen=True)
class OrmWriteViolation:
    source_path: str
    method_name: str
    lineno: int
    rule_name: str
    receiver: str
    scope: str

    def fingerprint(self) -> tuple[str, str, str]:
        return self.scope, self.method_name, self.receiver


def _session_type_annotation(node: ast.AST | None, rule: OrmWriteRule) -> bool:
    if isinstance(node, ast.Name):
        return node.id in rule.session_type_names
    if isinstance(node, ast.Attribute):
        return node.attr in rule.session_type_names
    return False


def _declared_session_names(tree: ast.AST, rule: OrmWriteRule) -> set[str]:
    names = set(rule.session_receiver_names)
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            arguments = (
                *node.args.posonlyargs,
                *node.args.args,
                *node.args.kwonlyargs,
            )
            for argument in arguments:
                if _session_type_annotation(argument.annotation, rule):
                    names.add(argument.arg)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            if _session_type_annotation(node.annotation, rule):
                names.add(node.target.id)
    return names


def _is_session_receiver(
    node: ast.AST,
    *,
    rule: OrmWriteRule,
    session_names: set[str],
) -> bool:
    name: str | None = None
    if isinstance(node, ast.Name):
        name = node.id
    elif isinstance(node, ast.Attribute):
        name = node.attr
    elif isinstance(node, ast.Call):
        return _is_session_receiver(node.func, rule=rule, session_names=session_names)

    if name is not None:
        normalized = name.lstrip("_").lower()
        conventional_names = {candidate.lower() for candidate in session_names}
        if normalized in conventional_names or normalized.endswith(("_db", "_session")):
            return True
        if name in rule.session_type_names:
            return True

    if isinstance(node, ast.Attribute):
        return _is_session_receiver(node.value, rule=rule, session_names=session_names)
    return False


class _OrmWriteVisitor(ast.NodeVisitor):
    def __init__(self, *, source_path: str, rule: OrmWriteRule, tree: ast.AST) -> None:
        self.source_path = source_path
        self.rule = rule
        self.session_names = _declared_session_names(tree, rule)
        self.scopes = ["<module>"]
        self.violations: list[OrmWriteViolation] = []

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self.scopes.append(node.name)
        self.generic_visit(node)
        self.scopes.pop()

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self.scopes.append(node.name)
        self.generic_visit(node)
        self.scopes.pop()

    def visit_Call(self, node: ast.Call) -> None:
        function = node.func
        if (
            isinstance(function, ast.Attribute)
            and function.attr in self.rule.session_method_names
            and _is_session_receiver(
                function.value,
                rule=self.rule,
                session_names=self.session_names,
            )
        ):
            self.violations.append(
                OrmWriteViolation(
                    source_path=self.source_path,
                    method_name=function.attr,
                    lineno=node.lineno,
                    rule_name=self.rule.name,
                    receiver=ast.unparse(function.value),
                    scope=".".join(self.scopes),
                )
            )
        self.generic_visit(node)


def _detect_orm_writes_in_source(
    source: str,
    *,
    source_path: str,
    rule: OrmWriteRule,
) -> list[OrmWriteViolation]:
    """Return Session-like query/add/commit/delete calls in one source string."""

    try:
        tree = ast.parse(source, filename=source_path)
    except SyntaxError as exc:
        raise RuntimeError(
            f"failed to parse {source_path} at line {exc.lineno}: {exc.msg}"
        ) from exc
    visitor = _OrmWriteVisitor(source_path=source_path, rule=rule, tree=tree)
    visitor.visit(tree)
    return visitor.violations


def _detect_orm_writes() -> list[OrmWriteViolation]:
    out: list[OrmWriteViolation] = []
    for rule in ORM_WRITE_RULES:
        root = PROJECT_ROOT / rule.source_root
        if not root.exists():
            continue
        for path in _iter_python_files(root):
            module = _path_to_module(path, root=PROJECT_ROOT)
            rel_path = str(path.relative_to(PROJECT_ROOT))
            if any(
                rel_path == excluded or rel_path.startswith(excluded)
                for excluded in rule.excluded_source_subpaths
            ):
                continue
            if not module.startswith(rule.source_module_prefix):
                continue
            try:
                source = path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as exc:
                raise RuntimeError(f"failed to read {path}: {exc}") from exc
            out.extend(_detect_orm_writes_in_source(source, source_path=rel_path, rule=rule))
    out.sort(key=lambda item: (item.source_path, item.lineno, item.method_name))
    return out


def _detect_violations() -> list[tuple[str, str, int, str]]:
    """Return all (source_path, target_module, lineno, owner_todo) tuples.

    The fourth element is the rule's ``owner_todo`` so downstream tests can
    report which Wave 1 task is responsible for clearing the violation.
    """

    out: list[tuple[str, str, int, str]] = []
    for rule in RULES:
        root = PROJECT_ROOT / rule.source_root
        if not root.exists():
            # Future-package declarations become active as soon as their
            # documented Wave 1/2 source root appears.
            continue
        for path in _iter_python_files(root):
            module = _path_to_module(path, root=PROJECT_ROOT)
            rel_path = str(path.relative_to(PROJECT_ROOT))
            if any(
                rel_path == excluded or rel_path.startswith(f"{excluded}/")
                for excluded in rule.excluded_source_subpaths
            ):
                continue
            if not rule.matches_source(module):
                # Defensive: should never trigger because we already rglob
                # from ``rule.source_root``, but keep the guard so the rule
                # stays composable if extended in the future.
                continue
            for imported, lineno in _iter_import_modules(path):
                if not imported.startswith(rule.target_module_prefix):
                    continue
                if _is_excluded(imported, rule):
                    continue
                rel = str(path.relative_to(PROJECT_ROOT))
                out.append((rel, imported, lineno, rule.owner_todo))
    out.sort()
    return out


# ---------------------------------------------------------------------------
# Per-rule structural tests
# ---------------------------------------------------------------------------


def _declared_pairs() -> set[tuple[str, str]]:
    return {(path, module) for path, module, _, _ in KNOWN_VIOLATIONS}


def test_orm_write_detector_fires_on_synthetic_session() -> None:
    rule = ORM_WRITE_RULES[0]
    source = """\
from sqlalchemy.orm import Session


def write_row(db: Session, row: object, seen: set[object]) -> None:
    db.add(row)
    db.commit()
    db.query(object)
    db.delete(row)
    seen.add(row)
"""
    source_path = "<synthetic:src/api/v1/endpoints/_orm_probe.py>"

    hits = _detect_orm_writes_in_source(source, source_path=source_path, rule=rule)

    assert [(hit.method_name, hit.lineno) for hit in hits] == [
        ("add", 5),
        ("commit", 6),
        ("query", 7),
        ("delete", 8),
    ]
    commit = hits[1]
    assert commit.receiver == "db"
    assert commit.scope == "<module>.write_row"
    assert commit.source_path == source_path
    assert rule.excluded_source_subpaths == ("src/api/ops/",)
    print(
        "Synthetic ORM detector hits: "
        + ", ".join(f"{hit.receiver}.{hit.method_name}()@{hit.lineno}" for hit in hits)
    )


def test_orm_write_detector_catches_flush_and_rollback() -> None:
    """Todo 52 extended the verb set: ``db.flush()`` / ``*.rollback()`` count."""

    rule = ORM_WRITE_RULES[0]
    source = """\
def sync_writes(db, user_session, local_db):
    db.flush()
    user_session.rollback()
    local_db.flush()
"""
    hits = _detect_orm_writes_in_source(
        source, source_path="<synthetic:src/api/_flush_probe.py>", rule=rule
    )

    assert [(hit.receiver, hit.method_name, hit.lineno) for hit in hits] == [
        ("db", "flush", 2),
        ("user_session", "rollback", 3),
        ("local_db", "flush", 4),
    ]
    print(
        "Flush/rollback detector hits: "
        + ", ".join(f"{hit.receiver}.{hit.method_name}()@{hit.lineno}" for hit in hits)
    )


def test_orm_write_detector_ignores_transport_and_container_verbs() -> None:
    """Negative coverage for the false-positive classes Wave 4 endpoints use.

    ``@router.delete(...)`` decorators, HTTP-client verbs (``httpx``,
    ``request.delete``), ``response.delete_cookie``, dict ``pop``/``get`` and
    ``set.add`` must never register as Session calls — the receiver gate, not
    just the method name, decides.
    """

    rule = ORM_WRITE_RULES[0]
    source = """\
from fastapi import APIRouter

import httpx

router = APIRouter()


@router.delete("/{item_id}")
async def remove_item(item_id: int, request, response, payload, cache_store):
    upstream = httpx.AsyncClient()
    await upstream.delete(f"/internal/{item_id}")
    await request.delete(f"/internal/{item_id}")
    response.delete_cookie("session_token")
    payload.pop("mcp_token", None)
    payload.get("db")
    cache_store.delete(item_id)
    seen = set()
    seen.add(item_id)
    return {"removed": item_id}


class ScopeGuard:
    def delete(self, key: str) -> None:
        self.guard_delete(key)
"""
    hits = _detect_orm_writes_in_source(
        source, source_path="<synthetic:src/api/_false_positive_probe.py>", rule=rule
    )
    assert hits == [], "Transport/container verbs must not match the ORM detector"


def test_orm_write_rule_declaration_is_final() -> None:
    """Pin the Todo 52 end state of the ``api_no_orm_writes`` declaration.

    Todo 58 may extend this file (counts / docs), but the six persistence
    verbs and the dormant ``src/api/ops/`` exemption (todo 53 kept the probes
    in ``main.py``) must survive.
    """

    rule = ORM_WRITE_RULES[0]
    assert rule.name == "api_no_orm_writes"
    assert rule.source_root == "src/api"
    assert rule.source_module_prefix == "src.api"
    assert set(rule.session_method_names) == {
        "query",
        "add",
        "commit",
        "delete",
        "flush",
        "rollback",
    }
    assert rule.excluded_source_subpaths == ("src/api/ops/",)


def test_api_orm_write_gate_is_whole_tree_zero_hits() -> None:
    """Wave-4 closing gate (Todo 52): fail-closed over the WHOLE ``src/api`` tree.

    The Wave 0 baseline (63 API Session calls) was migrated endpoint by
    endpoint; the last one — the bearer-token user lookup in
    ``src/api/deps.get_current_user`` — now goes through
    :func:`src.orchestration.auth.use_cases.load_admin_user`. Any hit is a
    regression: move persistence into orchestration/services. Do NOT
    re-introduce a grace list, do NOT widen ``excluded_source_subpaths``, and
    do NOT fall back to the diff-only semantics of
    ``test_no_new_orm_writes_introduced`` (kept only as a redundant
    attribution layer).
    """

    violations = _detect_orm_writes()
    assert not violations, (
        "The whole-tree api_no_orm_writes gate found Session calls in "
        "src/api:\n  - "
        + "\n  - ".join(
            f"{v.source_path}:{v.lineno}: {v.scope}: "
            f"{v.receiver}.{v.method_name}() (rule={v.rule_name})"
            for v in violations
        )
    )


def test_known_violations_have_valid_owner_todo() -> None:
    """Every entry must be tagged with one of Todo 5/6/7/8."""

    offenders: list[str] = []
    for path, module, owner, _reason in KNOWN_VIOLATIONS:
        if owner not in VALID_OWNER_TODOS:
            offenders.append(
                f"{path}:{module} -> owner={owner!r} (must be one of {sorted(VALID_OWNER_TODOS)})"
            )
    assert not offenders, (
        "KNOWN_VIOLATIONS contains rows with invalid owner_todo; "
        "fix the test data first:\n  - " + "\n  - ".join(offenders)
    )


def test_known_violations_resolve_to_real_code() -> None:
    """Each declared violation must point to a real (path, module) pair.

    Either:
      * a literal ``from <module> import ...`` line exists in the file at the
        reported import location, OR
      * the rule has a separate verification step (e.g. TYPE_CHECKING) that
        is otherwise exercised at runtime. For this test we only require that
        ``ast.parse`` succeeds on the file and that the module name appears
        somewhere among its import statements — enough to detect typos in the
        table without forcing us to mirror line numbers exactly when code is
        refactored.
    """

    missing: list[str] = []
    for path, module, _owner, _reason in KNOWN_VIOLATIONS:
        full = PROJECT_ROOT / path
        if not full.exists():
            missing.append(f"{path}:{module} -> file not found on disk")
            continue
        try:
            imports = {m for m, _ln in _iter_import_modules(full)}
        except RuntimeError as exc:
            missing.append(f"{path}:{module} -> {exc}")
            continue
        if module not in imports:
            missing.append(
                f"{path}:{module} -> module not imported by file (file imports: {sorted(imports)})"
            )
    assert not missing, (
        "KNOWN_VIOLATIONS references (path, module) pairs that no longer "
        "exist in source. Remove the dead rows or fix the table:\n  - " + "\n  - ".join(missing)
    )


def test_no_undeclared_violations() -> None:
    """Every detected violation must already be in ``KNOWN_VIOLATIONS``.

    This is the load-bearing guard: a new ``from src.infrastructure...`` in
    ``src/api`` (or any other forbidden pair) will fail this test until the
    caller explicitly registers it as a known exception **with** an owner
    Todo. That registration is what makes the table a binding contract for
    Wave 1.
    """

    actual = _detect_violations()
    declared = _declared_pairs()
    new: list[tuple[str, str, int, str]] = []
    for path, module, lineno, owner in actual:
        if (path, module) not in declared:
            new.append((path, module, lineno, owner))
    assert not new, (
        "Found new architecture-boundary violations not registered in "
        "KNOWN_VIOLATIONS. Either remove the offending import or explicitly "
        "register it in KNOWN_VIOLATIONS with an owner Todo (5/6/7/8):\n  - "
        + "\n  - ".join(
            f"{path}:{lineno}: {module} (would belong to {owner})"
            for path, module, lineno, owner in new
        )
    )


def test_known_violations_match_detected_set() -> None:
    """Reverse direction: every declared violation must still be detected.

    Catches the case where someone deletes an offending import line but
    forgets to update ``KNOWN_VIOLATIONS`` (which would mask future
    regressions of the same kind).
    """

    actual_pairs = {(p, m) for p, m, _ln, _o in _detect_violations()}
    declared = _declared_pairs()
    stale = declared - actual_pairs
    assert not stale, (
        "KNOWN_VIOLATIONS contains rows that no longer correspond to a real "
        "import. Remove them so the table stays a true baseline contract:\n  - "
        + "\n  - ".join(f"{p}:{m}" for p, m in sorted(stale))
    )


def test_rules_cover_all_target_layers() -> None:
    """Sanity: every target layer described in the plan has a matching rule."""

    expected_layers = {
        ("src/api", "src.infrastructure", "Todo 6"),
        ("src/api/mcp", "src.infrastructure", "Todo 6"),
        ("src/api/mcp", "src.api", "Todo 6"),
        ("src/tasks", "src.infrastructure", "Todo 7"),
        ("src/services", "src.orchestration", "Todo 5"),
        ("src/services", "src.infrastructure", "Todo 5"),
        ("src/services", "src.tasks", "Todo 5"),
        ("src/core", "src", "Todo 8"),
        ("src/core", "src.db.session", "Todo 8"),
        ("src/db", "src.services", "Todo 8"),
        ("src/models", "src.services", "Todo 5"),
        ("src/schemas", "src.services", "Todo 5"),
        ("src/orchestration", "src.api", "Todo 8"),
        ("src/orchestration", "src.tasks", "Todo 8"),
        ("src/orchestration", "src.infrastructure", "Todo 8"),
        ("src/ports", "src", "Todo 8"),
        ("src/contracts", "src", "Todo 8"),
        ("src/domain", "src", "Todo 8"),
        ("src/infrastructure", "src", "Todo 8"),
        ("src", "tests", "Todo 8"),
    }
    actual_layers = {(r.source_root, r.target_module_prefix, r.owner_todo) for r in RULES}
    missing = expected_layers - actual_layers
    assert not missing, "Boundary rules missing from RULES:\n  - " + "\n  - ".join(
        f"{a}->{b} ({c})" for a, b, c in sorted(missing)
    )


def test_target_matrix_rule_names_and_allowlists() -> None:
    expected = {
        "services_no_orchestration_import": (
            "src/services",
            "src.orchestration",
            (),
        ),
        "core_only_domain_imports": (
            "src/core",
            "src",
            ("src.core", "src.domain"),
        ),
        "mcp_no_api_import": ("src/api/mcp", "src.api", ("src.api.mcp",)),
        "orchestration_no_api_import": ("src/orchestration", "src.api", ()),
        "orchestration_no_tasks_import": ("src/orchestration", "src.tasks", ()),
        "orchestration_no_infrastructure_import": (
            "src/orchestration",
            "src.infrastructure",
            (),
        ),
        "ports_only_contracts_domain_imports": (
            "src/ports",
            "src",
            ("src.ports", "src.contracts", "src.domain"),
        ),
        "contracts_only_domain_imports": (
            "src/contracts",
            "src",
            ("src.contracts", "src.domain"),
        ),
        "domain_no_src_imports": ("src/domain", "src", ()),
        "infrastructure_only_downward_imports": (
            "src/infrastructure",
            "src",
            (
                "src.infrastructure",
                "src.ports",
                "src.contracts",
                "src.domain",
                "src.core",
                "src.models",
                "src.db",
                "src.services",
                "src.providers",
            ),
        ),
    }
    rules_by_name = {rule.name: rule for rule in RULES}
    actual = {
        name: (
            rules_by_name[name].source_root,
            rules_by_name[name].target_module_prefix,
            rules_by_name[name].excluded_target_subprefixes,
        )
        for name in expected
        if name in rules_by_name
    }
    assert actual == expected


def test_rule_names_are_unique() -> None:
    names = [rule.name for rule in (*RULES, *ORM_WRITE_RULES)]
    duplicates = sorted(name for name, count in Counter(names).items() if count > 1)
    assert not duplicates, f"Duplicate architecture rule names: {duplicates}"


def test_no_remaining_violations() -> None:
    """Empty-set invariant: every AST-detected violation must be in ``KNOWN_VIOLATIONS``.

    After Todo 8 the ``KNOWN_VIOLATIONS`` table is the empty tuple, so
    this test asserts that ``_detect_violations()`` returns an empty
    list **and** that the test suite has no declared exceptions left.
    If a future contributor reintroduces a forbidden import without
    registering it, this test (and ``test_no_undeclared_violations``)
    will fail loudly.

    Run a second time across each ``RULES`` entry to make the failure
    message actionable: the report names every owner todo that still
    has work to do.
    """

    actual = _detect_violations()
    declared = _declared_pairs()
    assert not actual, (
        "Architecture boundary violations are present in the working "
        "tree but KNOWN_VIOLATIONS is empty (Todo 8 cleared the "
        "baseline). Reintroducing an exception requires adding it back "
        "to KNOWN_VIOLATIONS with the matching owner todo:\n  - "
        + "\n  - ".join(f"{p}:{ln}: {m} (would belong to {o})" for p, m, ln, o in actual)
    )
    assert not declared, (
        "KNOWN_VIOLATIONS contains rows but the AST detector found no "
        "matching import. Either delete the dead rows or the file at "
        "the listed path re-introduced the import:\n  - "
        + "\n  - ".join(f"{p}: {m}" for p, m in sorted(declared))
    )


# ---------------------------------------------------------------------------
# Production never imports test code (todo 11: fakes moved to tests/fakes)
# ---------------------------------------------------------------------------


def test_src_may_not_import_tests() -> None:
    """``src/**`` must not import ``tests.*`` (fakes / hermetic bootstrap).

    Guards the "test doubles live outside the production package" invariant:
    a stray ``from tests.fakes...`` in ``src`` would drag test code into the
    deployed image and re-invert the layer direction. Uses the same AST scan
    as the other boundary rules (whole-tree, no grep).
    """

    rule = next(r for r in RULES if r.name == "src_no_tests_import")
    offenders: list[str] = []
    for path in _iter_python_files(PROJECT_ROOT / rule.source_root):
        module = _path_to_module(path, root=PROJECT_ROOT)
        if not rule.matches_source(module):
            continue
        rel = str(path.relative_to(PROJECT_ROOT))
        for imported, lineno in _iter_import_modules(path):
            if imported == "tests" or imported.startswith("tests."):
                offenders.append(f"{rel}:{lineno}: {imported}")

    assert not offenders, (
        "Production modules import test code. Fakes and the hermetic test "
        "container belong in tests/fakes and tests/support:\n  - " + "\n  - ".join(offenders)
    )


def test_src_no_tests_rule_targets_tests_prefix() -> None:
    """The rule declares ``target_module_prefix='tests'`` (not a grep)."""

    rule = next(r for r in RULES if r.name == "src_no_tests_import")
    assert rule.source_root == "src"
    assert rule.target_module_prefix == "tests"
    assert rule.matches_source("src.services.analysis.claim")
    assert not rule.matches_source("tests.fakes.bootstrap_fakes")


def _detect_tests_imports_in_source(source: str) -> list[str]:
    import ast as _ast

    tree = _ast.parse(source)
    found: list[str] = []
    for node in _ast.walk(tree):
        if isinstance(node, _ast.Import):
            found.extend(alias.name for alias in node.names)
        elif isinstance(node, _ast.ImportFrom) and node.module is not None:
            found.append(node.module)
    return [m for m in found if m == "tests" or m.startswith("tests.")]


def test_src_no_tests_detector_fires_on_synthetic_import() -> None:
    """A synthetic ``from tests.fakes import ...`` in src code is detected."""

    source = "from tests.fakes.bootstrap_fakes import FakeTaskDispatcher\n"
    assert _detect_tests_imports_in_source(source) == ["tests.fakes.bootstrap_fakes"]


def test_orchestration_bootstrap_does_not_expose_test_seams() -> None:
    """The production composition root has no ``bootstrap_for_tests``.

    The hermetic container lives in :mod:`tests.support.bootstrap`; production
    ``bootstrap.py`` keeps only the real bootstrap surface.
    """

    module = importlib.import_module("src.orchestration.bootstrap")
    assert not hasattr(module, "bootstrap_for_tests")
    assert not hasattr(module, "install_test_locale_provider")
    assert "bootstrap_for_tests" not in getattr(module, "__all__", ())
    assert not importlib.util.find_spec("src.orchestration.bootstrap_fakes")


def test_main_and_every_task_module_import_cleanly() -> None:
    task_modules = [
        _path_to_module(path, root=PROJECT_ROOT)
        for path in _iter_python_files(PROJECT_ROOT / "src" / "tasks")
    ]
    assert task_modules, "Import smoke discovered no modules under src/tasks"

    for module in ("src.main", *task_modules):
        importlib.import_module(module)


def test_exactly_one_declarative_base_subclass() -> None:
    declarative_base_classes: list[tuple[str, str]] = []
    for root_name in ("src", "tests", "alembic", "scripts", "sampler"):
        root = PROJECT_ROOT / root_name
        if not root.exists():
            continue
        for path in _iter_python_files(root):
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if not isinstance(node, ast.ClassDef):
                    continue
                is_declarative_base = any(
                    (isinstance(base, ast.Name) and base.id == "DeclarativeBase")
                    or (isinstance(base, ast.Attribute) and base.attr == "DeclarativeBase")
                    for base in node.bases
                )
                if is_declarative_base:
                    declarative_base_classes.append(
                        (str(path.relative_to(PROJECT_ROOT)), node.name)
                    )

    assert declarative_base_classes == [("src/models/base.py", "Base")]


# ---------------------------------------------------------------------------
# Runtime / fixture-based violation test
# ---------------------------------------------------------------------------


def _inject_temp_violation(path: Path) -> Path:
    """Create a tiny Python file that violates one of the rules.

    Returns the temp path. The caller MUST delete the file in a ``finally``
    block.
    """

    payload = (
        '"""Temporary fixture injected by the architecture-boundary test.\n'
        "Do not commit this file: deleting it is part of the test.\n"
        '"""\n'
        "\n"
        "from src.infrastructure.tasks.celery_dispatcher import (\n"
        "    CeleryTaskDispatcher,\n"
        ")\n"
    )
    path.write_text(payload, encoding="utf-8")
    return path


def test_violation_added_at_runtime_fails() -> None:
    """Injecting ``from src.infrastructure...`` into ``src/api`` must be detected.

    The fixture file is created inside ``src/api/`` (the same package the
    rule scans), the detector is rerun, and the test asserts that the new
    ``(path, module)`` pair appears in the undeclared set. Then the fixture
    is deleted and the detector is rerun to confirm the violation is gone.
    """

    fixture = PROJECT_ROOT / "src" / "api" / "_boundary_test_fixture.py"
    assert not fixture.exists(), (
        "Pre-existing fixture left behind by a previous run; aborting to avoid clobbering."
    )

    try:
        _inject_temp_violation(fixture)

        actual = _detect_violations()
        declared = _declared_pairs()
        undeclared = [(p, m, ln, o) for p, m, ln, o in actual if (p, m) not in declared]

        fixture_rel = str(fixture.relative_to(PROJECT_ROOT))
        matched = [entry for entry in undeclared if entry[0] == fixture_rel]
        assert matched, (
            "Runtime violation fixture was injected but the detector did "
            "not flag it. Detector output:\n  - "
            + "\n  - ".join(f"{p}:{ln}: {m}" for p, m, ln, _ in undeclared)
        )
        # Sanity: the matched entry must reference src.infrastructure
        for _path, module, _ln, _o in matched:
            assert module.startswith("src.infrastructure"), (
                f"Unexpected module in matched runtime violation: {module}"
            )
    finally:
        if fixture.exists():
            fixture.unlink()

    # Post-condition: with the fixture gone, the detector is clean again.
    actual_after = _detect_violations()
    declared_after = _declared_pairs()
    undeclared_after = [
        (p, m, ln, o) for p, m, ln, o in actual_after if (p, m) not in declared_after
    ]
    assert not undeclared_after, (
        "Detector still reports undeclared violations after the runtime "
        "fixture was removed:\n  - "
        + "\n  - ".join(f"{p}:{ln}: {m}" for p, m, ln, _ in undeclared_after)
    )


# ---------------------------------------------------------------------------
# Git-diff guard
# ---------------------------------------------------------------------------


def _git(*args: str, cwd: Path = PROJECT_ROOT) -> str:
    result = subprocess.run(
        ("git", *args),
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise RuntimeError(
            f"git {' '.join(args)} failed (rc={result.returncode}): {result.stderr.strip()}"
        )
    return result.stdout


def _modified_python_paths(ref: str) -> list[Path]:
    out = _git("diff", "--name-only", "--diff-filter=AM", ref)
    return [
        PROJECT_ROOT / line.strip() for line in out.splitlines() if line.strip().endswith(".py")
    ]


def _module_imports_in_file(path: Path) -> set[str]:
    return {m for m, _ln in _iter_import_modules(path)}


def _python_source_at_ref(path: Path, ref: str) -> str | None:
    rel = str(path.relative_to(PROJECT_ROOT))
    blob = subprocess.run(
        ("git", "show", f"{ref}:{rel}"),
        cwd=PROJECT_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    if blob.returncode != 0:
        return None
    return blob.stdout


def _module_imports_at_ref(path: Path, ref: str) -> set[str] | None:
    """Return the set of imported module names in ``path`` at git ``ref``.

    Returns ``None`` if the file did not exist at that ref.
    """

    source = _python_source_at_ref(path, ref)
    if source is None:
        return None
    try:
        tree = ast.parse(source, filename=str(path.relative_to(PROJECT_ROOT)))
    except SyntaxError:
        return set()
    imports: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imports.add(alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module is not None:
            imports.add(node.module)
    return imports


def test_no_new_violations_introduced() -> None:
    """No uncommitted/working-tree change may introduce a new violation.

    For every Python file modified relative to ``HEAD`` that lives under one
    of the scanned source roots, compute the **set difference** of imported
    modules between ``HEAD`` and the working tree. Any module that is a
    new import under a forbidden ``target_module_prefix`` (per the rule
    that owns this file) is a regression.

    The diff is restricted to imports inside tracked source files; the
    fixture file used by ``test_violation_added_at_runtime_fails`` is left
    untouched by this test (and is also cleaned up at the end of its own
    run, so it never appears in ``git status``).
    """

    declared = _declared_pairs()
    scanned_roots = {Path(PROJECT_ROOT / r.source_root) for r in RULES}

    new_offenders: list[tuple[str, str, str]] = []
    for path in _modified_python_paths("HEAD"):
        if not any(_is_under(path, root) for root in scanned_roots):
            continue
        before = _module_imports_at_ref(path, "HEAD")
        if before is None:
            # file added in the working tree; every import is "new".
            before = set()
        after = _module_imports_in_file(path)
        new_imports = after - before
        if not new_imports:
            continue
        rules = _rules_for_source_path(path)
        for rule in rules:
            for module in sorted(new_imports):
                if not module.startswith(rule.target_module_prefix):
                    continue
                if _is_excluded(module, rule):
                    # Imports that fall under the rule's carve-out (e.g.
                    # ``src.ports.*`` Protocols) are not
                    # violations.
                    continue
                if (str(path.relative_to(PROJECT_ROOT)), module) in declared:
                    # New violation in a tracked file, but already declared as
                    # an exception. That is acceptable: it just means the
                    # table was updated first. Anything else is a real
                    # regression.
                    continue
                new_offenders.append((str(path.relative_to(PROJECT_ROOT)), module, rule.name))

    assert not new_offenders, (
        "Working-tree changes introduced new architecture-boundary violations "
        "that are not registered in KNOWN_VIOLATIONS:\n  - "
        + "\n  - ".join(f"{p}: {m} (rule={r})" for p, m, r in new_offenders)
    )


def _orm_rules_for_source_path(path: Path) -> list[OrmWriteRule]:
    rel = str(path.relative_to(PROJECT_ROOT))
    rules: list[OrmWriteRule] = []
    for rule in ORM_WRITE_RULES:
        try:
            path.relative_to(PROJECT_ROOT / rule.source_root)
        except ValueError:
            continue
        if any(
            rel == excluded or rel.startswith(excluded)
            for excluded in rule.excluded_source_subpaths
        ):
            continue
        rules.append(rule)
    return rules


def _orm_fingerprints(
    source: str,
    *,
    path: Path,
    rule: OrmWriteRule,
) -> Counter[tuple[str, str]]:
    """Count ORM calls by ``(method, receiver)`` only.

    The enclosing scope is deliberately EXCLUDED from the delta key. A pure
    rename (``delete_task_log`` -> ``delete_task_run``) changes the scope of
    every call it contains while adding none, and this gate exists to catch
    *added* persistence, not renamed functions. The scope is still reported
    in the failure message below.
    """
    rel = str(path.relative_to(PROJECT_ROOT))
    return Counter(
        (violation.method_name, violation.receiver)
        for violation in _detect_orm_writes_in_source(source, source_path=rel, rule=rule)
    )


def test_no_new_orm_writes_introduced() -> None:
    """Diff-vs-HEAD attribution layer (redundant since the Todo 52 tree gate).

    A clean whole-tree scan makes this check un-triggerable; it is kept
    deliberately because the Counter delta names the changed file with
    method/receiver counts, which is a friendlier message than raw
    path/lineno while ``test_api_orm_write_gate_is_whole_tree_zero_hits``
    stays the authoritative gate. Fix the code on failure; never relax either.
    """

    offenders: list[str] = []
    for path in _modified_python_paths("HEAD"):
        for rule in _orm_rules_for_source_path(path):
            before_source = _python_source_at_ref(path, "HEAD") or ""
            try:
                after_source = path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as exc:
                raise RuntimeError(f"failed to read {path}: {exc}") from exc
            before = _orm_fingerprints(before_source, path=path, rule=rule)
            after = _orm_fingerprints(after_source, path=path, rule=rule)
            for (method, receiver), count in sorted((after - before).items()):
                offenders.append(
                    f"{path.relative_to(PROJECT_ROOT)}: "
                    f"{receiver}.{method}() x{count} (rule={rule.name})"
                )

    assert not offenders, (
        "Working-tree changes introduced new API ORM calls. Move persistence "
        "to orchestration/services; do not register these calls in "
        "KNOWN_VIOLATIONS:\n  - " + "\n  - ".join(offenders)
    )


def _is_under(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
    except ValueError:
        return False
    return True


def _rules_for_source_path(path: Path) -> list[BoundaryRule]:
    rel = path.relative_to(PROJECT_ROOT)
    rules: list[BoundaryRule] = []
    for rule in RULES:
        rule_root = PROJECT_ROOT / rule.source_root
        try:
            rel.relative_to(rule_root)
        except ValueError:
            continue
        if any(
            str(rel) == excluded or str(rel).startswith(f"{excluded}/")
            for excluded in rule.excluded_source_subpaths
        ):
            continue
        rules.append(rule)
    return rules


# ---------------------------------------------------------------------------
# Diagnostic: print current violation summary when run with -s.
#
# Useful during review and as a baseline report; this is not a test of
# behavior but makes the table machine-readable from ``pytest -s`` output.
# ---------------------------------------------------------------------------


def test_report_current_violations() -> None:
    """Emit a human-readable listing of current violations (informational).

    Always passes; exists so ``pytest -s`` produces a clean baseline report
    that reviewers can diff against ``KNOWN_VIOLATIONS`` directly. See
    ``.omo/evidence/architecture-consolidation/02-architecture-boundaries/manifest.md``
    for the captured output.
    """

    actual = _detect_violations()
    orm_writes = _detect_orm_writes()
    print("\nArchitecture dependency boundary — current state")
    print(f"  import rules: {len(RULES)}")
    print(f"  ORM write rules: {len(ORM_WRITE_RULES)}")
    print(f"  total rule declarations: {len(RULES) + len(ORM_WRITE_RULES)}")
    print(f"  declared exceptions: {len(KNOWN_VIOLATIONS)}")
    print(f"  detected import violations: {len(actual)}")
    print(f"  API ORM calls (whole-tree gate, must be 0): {len(orm_writes)}")
    grouped: dict[str, list[tuple[str, str, int]]] = {}
    for path, module, lineno, owner in actual:
        grouped.setdefault(owner, []).append((path, module, lineno))
    for owner in sorted(grouped):
        print(f"\n  [{owner}]")
        for path, module, lineno in sorted(grouped[owner]):
            in_table = (path, module) in _declared_pairs()
            tag = " (declared)" if in_table else " *** UNDECLARED ***"
            print(f"    {path}:{lineno}: {module}{tag}")


def __iter_python_files_for_tests() -> Iterable[Path]:
    """Public re-export kept for clarity in failure messages."""

    return _iter_python_files(PROJECT_ROOT)

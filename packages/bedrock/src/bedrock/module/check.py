"""Static and metadata dependency boundary checks for Bedrock modules."""

from __future__ import annotations

import ast
from collections.abc import Sequence
from dataclasses import dataclass
from importlib.util import find_spec
from pathlib import Path
from typing import Any, Literal

from .entities import ModuleManifest
from .exc import InvalidManifestError
from .manifest import load_manifest, load_models

ViolationRule = Literal[
    "undeclared-import",
    "undeclared-foreign-key",
    "manifest-cycle",
    "manifest-error",
    "syntax-error",
    "model-load-error",
]

_SKIP_DIRS = frozenset({"__pycache__", "migrations"})


@dataclass(frozen=True)
class DependencyViolation:
    """A single dependency boundary violation discovered by :func:`check_dependencies`.

    Attributes:
        rule: Machine-readable rule identifier.
        module: Offending Bedrock module import path.
        target_module: Referenced Bedrock module import path, when applicable.
        location: File path (or ``table.column`` for foreign keys) where the violation occurred.
        line: 1-based source line number for file-based violations, or ``None``.
        detail: Human-readable explanation and suggested fix.
    """

    rule: ViolationRule
    module: str
    target_module: str | None
    location: str
    line: int | None
    detail: str


@dataclass(frozen=True)
class DependencyCheckResult:
    """Result of checking dependency boundaries across a Bedrock module graph.

    Attributes:
        roots: Root module import paths requested by the caller.
        modules: Every discovered Bedrock module import path in traversal order.
        checked_files: Number of Python source files scanned.
        violations: All violations found across imports, manifests, and foreign keys.
    """

    roots: tuple[str, ...]
    modules: tuple[str, ...]
    checked_files: int
    violations: tuple[DependencyViolation, ...]

    @property
    def ok(self) -> bool:
        """Return ``True`` when no violations were found."""
        return not self.violations


@dataclass(frozen=True)
class _ModuleInfo:
    """Resolved manifest and package directory for one discovered Bedrock module."""

    name: str
    manifest: ModuleManifest
    package_dir: Path


def _discover_modules(
    roots: Sequence[str],
) -> tuple[dict[str, _ModuleInfo], list[DependencyViolation]]:
    """Walk manifest ``depends_on`` graphs starting from ``roots`` without executing lifecycle hooks."""
    discovered: dict[str, _ModuleInfo] = {}
    violations: list[DependencyViolation] = []
    visiting: list[str] = []
    seen_cycles: set[tuple[str, ...]] = set()
    failed: set[str] = set()

    def visit(import_path: str) -> None:
        if import_path in visiting:
            cycle_start = visiting.index(import_path)
            cycle = (*visiting[cycle_start:], import_path)
            if cycle not in seen_cycles:
                seen_cycles.add(cycle)
                chain = " -> ".join(cycle)
                violations.append(
                    DependencyViolation(
                        rule="manifest-cycle",
                        module=visiting[-1],
                        target_module=import_path,
                        location="manifest.yaml",
                        line=None,
                        detail=f"Circular manifest dependency detected: {chain}.",
                    )
                )
            return

        if import_path in discovered or import_path in failed:
            return

        try:
            manifest = load_manifest(import_path)
            spec = find_spec(import_path)
        except (InvalidManifestError, ModuleNotFoundError, ImportError, ValueError) as exc:
            failed.add(import_path)
            violations.append(
                DependencyViolation(
                    rule="manifest-error",
                    module=import_path,
                    target_module=None,
                    location="manifest.yaml",
                    line=None,
                    detail=str(exc),
                )
            )
            return

        if spec is None or spec.origin is None:
            failed.add(import_path)
            violations.append(
                DependencyViolation(
                    rule="manifest-error",
                    module=import_path,
                    target_module=None,
                    location="manifest.yaml",
                    line=None,
                    detail=f"Cannot locate package directory for '{import_path}'.",
                )
            )
            return

        info = _ModuleInfo(
            name=import_path,
            manifest=manifest,
            package_dir=Path(spec.origin).parent.resolve(),
        )
        discovered[import_path] = info

        visiting.append(import_path)
        try:
            for dep in manifest.depends_on:
                visit(dep)
        finally:
            visiting.pop()

    for root in roots:
        visit(root)

    return discovered, violations


def _compute_reachable(modules: dict[str, _ModuleInfo]) -> dict[str, set[str]]:
    """Compute transitive ``depends_on`` reachability for every discovered module."""
    reachable: dict[str, set[str]] = {}
    for name in modules:
        visited: set[str] = set()
        stack = list(modules[name].manifest.depends_on)
        while stack:
            dep = stack.pop()
            if dep in visited or dep not in modules:
                continue
            visited.add(dep)
            stack.extend(modules[dep].manifest.depends_on)
        reachable[name] = visited
    return reachable


class _ModuleResolver:
    """Resolve dotted import paths to the longest manifest-backed Bedrock module without importing packages."""

    def __init__(self, known_modules: set[str]) -> None:
        self._known = known_modules
        self._top_locations: dict[str, tuple[Path, ...]] = {}
        self._resolved: dict[str, str | None] = {}

    def _get_top_locations(self, top_name: str) -> tuple[Path, ...]:
        if top_name in self._top_locations:
            return self._top_locations[top_name]
        try:
            spec = find_spec(top_name)
        except (ImportError, ValueError):
            spec = None
        if spec is None or not spec.submodule_search_locations:
            locations: tuple[Path, ...] = ()
        else:
            locations = tuple(Path(loc) for loc in spec.submodule_search_locations)
        self._top_locations[top_name] = locations
        return locations

    def resolve(self, dotted_name: str) -> str | None:
        """Return the longest prefix of ``dotted_name`` that is a known or manifest-backed Bedrock module."""
        if not dotted_name:
            return None
        if dotted_name in self._resolved:
            return self._resolved[dotted_name]

        parts = dotted_name.split(".")
        best: str | None = None
        current_dirs: list[Path] = list(self._get_top_locations(parts[0]))

        for index, part in enumerate(parts):
            prefix = ".".join(parts[: index + 1])
            if prefix in self._known:
                best = prefix

            if index > 0:
                next_dirs: list[Path] = []
                for base_dir in current_dirs:
                    sub_dir = base_dir / part
                    if sub_dir.is_dir():
                        next_dirs.append(sub_dir)
                current_dirs = next_dirs

            for candidate_dir in current_dirs:
                if (candidate_dir / "manifest.yaml").is_file() and (candidate_dir / "__init__.py").is_file():
                    best = prefix
                    break

        self._resolved[dotted_name] = best
        return best


def _target_depends_on(
    target: str,
    src: str,
    modules: dict[str, _ModuleInfo],
    reachable: dict[str, set[str]],
    external_reachable: dict[str, set[str]],
) -> bool:
    """Return whether ``target`` (in-graph or external) transitively depends on ``src``."""
    if target in reachable:
        return src in reachable[target]
    if target not in external_reachable:
        visited: set[str] = set()
        stack: list[str] = [target]
        while stack:
            current = stack.pop()
            if current in visited:
                continue
            visited.add(current)
            if current in modules:
                deps = modules[current].manifest.depends_on
            else:
                try:
                    deps = load_manifest(current).depends_on
                except (InvalidManifestError, ModuleNotFoundError, ImportError, ValueError):
                    deps = []
            stack.extend(deps)
        visited.discard(target)
        external_reachable[target] = visited
    return src in external_reachable[target]


def _file_owner(file_path: Path, dir_index: list[tuple[Path, str]]) -> str | None:
    """Return the owning Bedrock module for ``file_path`` using longest package-dir match."""
    resolved = file_path.resolve()
    for pkg_dir, mod_name in dir_index:
        if resolved.is_relative_to(pkg_dir):
            return mod_name
    return None


def _is_models_file(relative_path: Path) -> bool:
    """Return whether ``relative_path`` inside a module belongs to its models layer."""
    return relative_path.name == "models.py" or "models" in relative_path.parts[:-1]


def _has_nested_bedrock_module(package_dir: Path, file_path: Path) -> bool:
    """Return whether ``file_path`` lies inside a nested manifest-backed Bedrock package."""
    current = file_path.parent
    while current != package_dir and current.is_relative_to(package_dir):
        if (current / "manifest.yaml").is_file() and (current / "__init__.py").is_file():
            return True
        current = current.parent
    return False


def _collect_module_files(
    info: _ModuleInfo,
    dir_index: list[tuple[Path, str]],
    *,
    all_files: bool,
) -> list[Path]:
    """Collect Python files owned by ``info`` that should be scanned for imports."""
    files: list[Path] = []
    for path in sorted(info.package_dir.rglob("*.py")):
        rel = path.relative_to(info.package_dir)
        if any(part in _SKIP_DIRS or part.startswith(".") for part in rel.parts[:-1]):
            continue
        if _file_owner(path, dir_index) != info.name:
            continue
        if _has_nested_bedrock_module(info.package_dir, path):
            continue
        if all_files or _is_models_file(rel):
            files.append(path)
    return files


def _package_for_file(module_name: str, package_dir: Path, file_path: Path) -> str:
    """Return the Python package name used to resolve relative imports inside ``file_path``."""
    parts = file_path.relative_to(package_dir).parts[:-1]
    if not parts:
        return module_name
    return f"{module_name}.{'.'.join(parts)}"


def _resolve_relative_base(current_package: str, level: int, node_module: str | None) -> str | None:
    """Resolve a relative ``from ... import ...`` base module path."""
    parts = current_package.split(".")
    trim = level - 1
    if trim > len(parts):
        return None
    base_parts = parts[: len(parts) - trim]
    if node_module:
        base_parts.extend(node_module.split("."))
    if not base_parts:
        return None
    return ".".join(base_parts)


def _extract_imported_targets(
    tree: ast.AST,
    current_package: str,
    resolver: _ModuleResolver,
) -> list[tuple[int, str, str]]:
    """Extract ``(lineno, target_module, imported_path)`` for every reference to a Bedrock module.

    Identifies both modules in the discovered graph and external manifest-backed Bedrock modules.
    Walks the entire AST, including function bodies and ``if TYPE_CHECKING:`` blocks.
    """
    hits: list[tuple[int, str, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                target = resolver.resolve(alias.name)
                if target is not None:
                    hits.append((node.lineno, target, alias.name))
        elif isinstance(node, ast.ImportFrom):
            if node.level > 0:
                base = _resolve_relative_base(current_package, node.level, node.module)
            else:
                base = node.module

            for alias in node.names:
                if base and alias.name != "*":
                    combined = f"{base}.{alias.name}"
                    target = resolver.resolve(combined)
                    if target is not None:
                        hits.append((node.lineno, target, combined))
                        continue
                if base:
                    target = resolver.resolve(base)
                    if target is not None:
                        hits.append((node.lineno, target, base))
    return hits


def _format_violation_detail(
    *,
    src: str,
    target: str,
    imported_or_fk: str,
    is_models: bool,
    is_reverse: bool,
    is_fk: bool = False,
) -> str:
    """Format an actionable explanation distinguishing reverse dependencies from missing declarations."""
    subject = f"{imported_or_fk}" if is_fk else f"'{src}' imports '{imported_or_fk}' (from '{target}')"
    if is_reverse:
        hint = f" Extend the model from '{target}' instead." if is_models else ""
        return f"Reverse dependency: {subject}, but '{target}' already depends on '{src}'.{hint}"
    return f"Undeclared dependency: {subject}, but '{target}' is not in '{src}' manifest depends_on."


def _check_imports(
    modules: dict[str, _ModuleInfo],
    reachable: dict[str, set[str]],
    resolver: _ModuleResolver,
    external_reachable: dict[str, set[str]],
    *,
    all_files: bool,
) -> tuple[int, list[DependencyViolation]]:
    """Scan Python source files of ``modules`` for undeclared or reverse cross-module imports."""
    dir_index = sorted(
        ((info.package_dir, name) for name, info in modules.items()),
        key=lambda item: len(item[0].parts),
        reverse=True,
    )

    checked_files = 0
    violations: list[DependencyViolation] = []
    seen_keys: set[tuple[str, str, str | None, str, int | None]] = set()

    for name, info in modules.items():
        direct_deps = set(info.manifest.depends_on)
        for file_path in _collect_module_files(info, dir_index, all_files=all_files):
            checked_files += 1
            rel = file_path.relative_to(info.package_dir)
            location = str(file_path)
            try:
                source = file_path.read_text(encoding="utf-8")
                tree = ast.parse(source, filename=location)
            except (OSError, SyntaxError) as exc:
                line = exc.lineno if isinstance(exc, SyntaxError) else None
                violations.append(
                    DependencyViolation(
                        rule="syntax-error",
                        module=name,
                        target_module=None,
                        location=location,
                        line=line,
                        detail=f"Failed to parse '{location}': {exc}",
                    )
                )
                continue

            current_pkg = _package_for_file(name, info.package_dir, file_path)
            is_models = _is_models_file(rel)
            for lineno, target, imported_path in _extract_imported_targets(tree, current_pkg, resolver):
                if target == name or target in direct_deps:
                    continue
                dedupe_key = ("undeclared-import", name, target, location, lineno)
                if dedupe_key in seen_keys:
                    continue
                seen_keys.add(dedupe_key)
                violations.append(
                    DependencyViolation(
                        rule="undeclared-import",
                        module=name,
                        target_module=target,
                        location=location,
                        line=lineno,
                        detail=_format_violation_detail(
                            src=name,
                            target=target,
                            imported_or_fk=imported_path,
                            is_models=is_models,
                            is_reverse=_target_depends_on(target, name, modules, reachable, external_reachable),
                        ),
                    )
                )

    return checked_files, violations


def _resolve_fk_target_table_key(fk: Any, metadata: Any) -> str:
    """Resolve a foreign key's target table key in ``metadata.tables``, accounting for default schemas."""
    from sqlalchemy.exc import NoReferencedColumnError, NoReferencedTableError

    try:
        return str(fk.column.table.key)
    except (NoReferencedTableError, NoReferencedColumnError):
        table_part = fk.target_fullname.rpartition(".")[0]
        if metadata.schema and "." not in table_part:
            qualified = f"{metadata.schema}.{table_part}"
            if qualified in metadata.tables:
                return qualified
        return table_part


def _check_foreign_keys(
    modules: dict[str, _ModuleInfo],
    reachable: dict[str, set[str]],
    resolver: _ModuleResolver,
    external_reachable: dict[str, set[str]],
) -> list[DependencyViolation]:
    """Import each module's ``models`` submodule and verify cross-module SQLAlchemy foreign keys."""
    from sqlalchemy import Table

    from ..database.base import BedrockModel

    violations: list[DependencyViolation] = []

    for name in modules:
        try:
            load_models(name)
        except Exception as exc:
            violations.append(
                DependencyViolation(
                    rule="model-load-error",
                    module=name,
                    target_module=None,
                    location=f"{name}.models",
                    line=None,
                    detail=f"Failed to import '{name}.models': {exc}",
                )
            )

    table_owners: dict[str, str] = {}
    for mapper in BedrockModel.registry.mappers:
        table = mapper.local_table
        if not isinstance(table, Table) or BedrockModel.metadata.tables.get(table.key) is not table:
            continue
        owner = resolver.resolve(mapper.class_.__module__)
        if owner is not None:
            table_owners[table.key] = owner

    for key, table in sorted(BedrockModel.metadata.tables.items()):
        declared = table.info.get("bedrock_module")
        if isinstance(declared, str) and resolver.resolve(declared) == declared:
            table_owners[key] = declared

    seen_keys: set[tuple[str, str, str, str, str]] = set()
    for table_key, owner in sorted(table_owners.items()):
        if owner not in modules:
            continue
        table = BedrockModel.metadata.tables.get(table_key)
        if table is None:
            continue
        direct_deps = set(modules[owner].manifest.depends_on)
        for fk in sorted(table.foreign_keys, key=lambda item: (item.parent.name, item.target_fullname)):
            target_table_key = _resolve_fk_target_table_key(fk, BedrockModel.metadata)
            target_owner = table_owners.get(target_table_key)
            if target_owner is None or target_owner == owner or target_owner in direct_deps:
                continue
            location = f"{table_key}.{fk.parent.name} -> {fk.target_fullname}"
            dedupe_key = (owner, target_owner, table_key, fk.parent.name, target_table_key)
            if dedupe_key in seen_keys:
                continue
            seen_keys.add(dedupe_key)
            violations.append(
                DependencyViolation(
                    rule="undeclared-foreign-key",
                    module=owner,
                    target_module=target_owner,
                    location=location,
                    line=None,
                    detail=_format_violation_detail(
                        src=owner,
                        target=target_owner,
                        imported_or_fk=f"Table '{table_key}' (column '{fk.parent.name}') references table '{target_table_key}' (owned by '{target_owner}')",
                        is_models=True,
                        is_reverse=_target_depends_on(target_owner, owner, modules, reachable, external_reachable),
                        is_fk=True,
                    ),
                )
            )

    return violations


def check_dependencies(
    roots: Sequence[str],
    *,
    all_files: bool = False,
    check_foreign_keys: bool = True,
) -> DependencyCheckResult:
    """Check that cross-module imports and SQLAlchemy foreign keys respect manifest ``depends_on``.

    By default, scans each discovered module's models layer (``models.py`` and ``models/``
    packages) plus SQLAlchemy cross-module foreign keys. Pass ``all_files=True`` to scan
    every Python file in each module. Direct ``depends_on`` declarations are required for
    every cross-module reference; ``if TYPE_CHECKING:`` blocks are checked on the same terms.

    Args:
        roots: One or more root Bedrock module import paths to traverse.
        all_files: If ``True``, check every ``.py`` file owned by each discovered module
            instead of only models files.
        check_foreign_keys: If ``True``, import each module's ``models`` submodule (without
            running lifecycle hooks) and verify that cross-module SQLAlchemy foreign keys
            point only to direct ``depends_on`` modules.

    Returns:
        A :class:`DependencyCheckResult` listing every discovered module and any violations.
    """
    modules, violations = _discover_modules(roots)
    reachable = _compute_reachable(modules)
    resolver = _ModuleResolver(set(modules))
    external_reachable: dict[str, set[str]] = {}

    checked_files, import_violations = _check_imports(
        modules,
        reachable,
        resolver,
        external_reachable,
        all_files=all_files,
    )
    violations.extend(import_violations)

    if check_foreign_keys and modules:
        violations.extend(_check_foreign_keys(modules, reachable, resolver, external_reachable))

    return DependencyCheckResult(
        roots=tuple(roots),
        modules=tuple(modules),
        checked_files=checked_files,
        violations=tuple(violations),
    )


__all__ = [
    "DependencyCheckResult",
    "DependencyViolation",
    "ViolationRule",
    "check_dependencies",
]

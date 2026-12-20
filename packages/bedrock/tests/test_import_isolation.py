"""Regression tests ensuring runtime imports stay free of CLI and migration tooling."""

import subprocess
import sys

import pytest

_CLI_AND_MIGRATION_ROOTS = ("alembic", "mako", "pygments", "typer", "click", "rich")


def _loaded_roots(import_stmt: str) -> set[str]:
    """Run *import_stmt* in a fresh interpreter and return imported top-level package names."""
    code = f"{import_stmt}\nimport json, sys\nprint(json.dumps(sorted(sys.modules.keys())))\n"
    output = subprocess.check_output([sys.executable, "-c", code], text=True)
    import json

    modules: list[str] = json.loads(output)
    return set(modules)


def _assert_not_loaded(modules: set[str], forbidden: tuple[str, ...]) -> None:
    leaked = sorted(m for m in modules if any(m == pkg or m.startswith(f"{pkg}.") for pkg in forbidden))
    assert leaked == [], f"Unexpected eagerly imported modules: {leaked}"


def test_import_bedrock_skips_cli_migration_and_database() -> None:
    """Importing ``bedrock`` must not pull in CLI tooling, Alembic, or SQLAlchemy."""
    modules = _loaded_roots("import bedrock")
    _assert_not_loaded(modules, (*_CLI_AND_MIGRATION_ROOTS, "sqlalchemy", "bedrock.database"))


def test_import_bedrock_database_skips_alembic_and_cli() -> None:
    """Importing ``bedrock.database`` for runtime DB access must not pull in Alembic, Mako, Pygments, or Typer."""
    modules = _loaded_roots("from bedrock.database import BedrockModel, db")
    _assert_not_loaded(modules, (*_CLI_AND_MIGRATION_ROOTS, "bedrock.database.migration"))


def test_import_migration_error_skips_alembic() -> None:
    """Importing ``MigrationError`` from ``bedrock.database`` or ``bedrock.database.migration`` skips Alembic."""
    modules = _loaded_roots("from bedrock.database import MigrationError")
    _assert_not_loaded(modules, _CLI_AND_MIGRATION_ROOTS)


def test_database_lazy_migration_exports_and_unknown_attr() -> None:
    """Lazy exports resolve to the real migration types and reject unknown attributes."""
    import bedrock.database as db_pkg
    import bedrock.database.migration as mig_pkg
    from bedrock.database import BranchRevisionStatus, MigrationError, MigrationsManager
    from bedrock.database.migration.graph import MigrationError as GraphMigrationError
    from bedrock.database.migration.manager import (
        BranchRevisionStatus as ManagerBranchStatus,
    )
    from bedrock.database.migration.manager import (
        MigrationsManager as RealMigrationsManager,
    )
    from bedrock.database.migration.manager import (
        RevisionHistoryEntry,
    )

    assert MigrationError is GraphMigrationError
    assert BranchRevisionStatus is ManagerBranchStatus
    assert MigrationsManager is RealMigrationsManager
    assert mig_pkg.RevisionHistoryEntry is RevisionHistoryEntry

    with pytest.raises(AttributeError):
        _ = db_pkg.nonexistent_symbol
    with pytest.raises(AttributeError):
        _ = mig_pkg.nonexistent_symbol


def test_app_config_commands_skips_typer_when_undeclared() -> None:
    """Calling ``AppConfig.commands()`` when no commands are declared must not import Typer."""
    code = (
        "from pathlib import Path\n"
        "import types\n"
        "from bedrock.module.entities import AppConfig, ModuleManifest\n"
        "cfg = AppConfig(\n"
        "    name='dummy',\n"
        "    manifest=ModuleManifest(title='Dummy'),\n"
        "    package_module=types.ModuleType('dummy'),\n"
        "    package_dir=Path('.'),\n"
        ")\n"
        "assert cfg.commands() is None\n"
    )
    modules = _loaded_roots(code)
    _assert_not_loaded(modules, ("typer", "click", "rich"))

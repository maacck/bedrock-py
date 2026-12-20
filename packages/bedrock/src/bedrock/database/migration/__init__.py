"""Public interface for module-scoped migrations."""

from typing import TYPE_CHECKING, Any

from .graph import MigrationError

if TYPE_CHECKING:
    from .manager import BranchRevisionStatus, MigrationsManager, RevisionHistoryEntry

_MANAGER_EXPORTS = frozenset({"BranchRevisionStatus", "MigrationsManager", "RevisionHistoryEntry"})


def __getattr__(name: str) -> Any:
    """Lazily expose manager symbols so importing ``MigrationError`` does not pull in Alembic."""
    if name in _MANAGER_EXPORTS:
        from . import manager

        value = getattr(manager, name)
        globals()[name] = value
        return value
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = ["BranchRevisionStatus", "MigrationError", "MigrationsManager", "RevisionHistoryEntry"]

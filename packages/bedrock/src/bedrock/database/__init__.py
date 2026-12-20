from typing import TYPE_CHECKING, Any

from .base import BedrockModel
from .config import DatabaseConfigurationError, DbSettings
from .manager import DatabaseManager, DatabaseNotConfiguredError, db
from .query import (
    BasePageInfo,
    BasePager,
    CursorPageInfo,
    CursorPager,
    CursorParams,
    FieldPolicy,
    FilterNode,
    LimitOffsetPageInfo,
    LimitOffsetPager,
    LimitOffsetParams,
    PageInfo,
    PagePager,
    PageResult,
    PaginationContext,
    PaginationParams,
    PaginationSpec,
    QueryInput,
    QueryPolicy,
    QuerySchema,
    QuerySpec,
    SortSpec,
    apaginate_fields,
    apaginate_models,
    apaginate_select,
    asearch_fields,
    asearch_models,
    asearch_select,
    compile_query_schema,
    paginate_fields,
    paginate_models,
    paginate_select,
    search_fields,
    search_models,
    search_select,
)
from .session_factory import AsyncSessionFactory, SessionAlreadyBoundError, SessionFactory, SessionNotBoundError

if TYPE_CHECKING:
    from .migration import BranchRevisionStatus, MigrationError, MigrationsManager

_MIGRATION_EXPORTS = frozenset({"BranchRevisionStatus", "MigrationError", "MigrationsManager"})


def __getattr__(name: str) -> Any:
    """Lazily expose migration symbols so runtime database imports do not pull in Alembic."""
    if name in _MIGRATION_EXPORTS:
        from . import migration

        value = getattr(migration, name)
        globals()[name] = value
        return value
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = [
    "AsyncSessionFactory",
    "BasePageInfo",
    "BasePager",
    "BedrockModel",
    "BranchRevisionStatus",
    "CursorPageInfo",
    "CursorPager",
    "CursorParams",
    "DatabaseConfigurationError",
    "DatabaseManager",
    "DatabaseNotConfiguredError",
    "DbSettings",
    "FieldPolicy",
    "FilterNode",
    "LimitOffsetPageInfo",
    "LimitOffsetPager",
    "LimitOffsetParams",
    "MigrationError",
    "MigrationsManager",
    "PageInfo",
    "PagePager",
    "PageResult",
    "PaginationContext",
    "PaginationParams",
    "PaginationSpec",
    "QueryInput",
    "QueryPolicy",
    "QuerySchema",
    "QuerySpec",
    "SessionAlreadyBoundError",
    "SessionFactory",
    "SessionNotBoundError",
    "SortSpec",
    "apaginate_fields",
    "apaginate_models",
    "apaginate_select",
    "asearch_fields",
    "asearch_models",
    "asearch_select",
    "compile_query_schema",
    "db",
    "paginate_fields",
    "paginate_models",
    "paginate_select",
    "search_fields",
    "search_models",
    "search_select",
]

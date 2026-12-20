"""Behavior of the bedrock-fastapi middleware and exception handler inside a FastAPI app."""

import json
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import asynccontextmanager
from pathlib import Path

import anyio
import pytest
from bedrock.database import DbSettings, db
from bedrock.database.session_factory import SessionFactory
from bedrock.di import Lifetime, container
from bedrock.exc import BedrockExc, ImproperlyConfigured
from bedrock_fastapi import (
    AsyncDbSessionMiddleware,
    DbSessionMiddleware,
    RequestScopeMiddleware,
    bedrock_exception_handler,
)
from fastapi import Depends, FastAPI, WebSocket
from fastapi.testclient import TestClient
from sqlalchemy import String, create_engine, event, select, text
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, sessionmaker
from sqlalchemy.pool import QueuePool


class Base(DeclarativeBase):
    """Declarative base for the integration tests."""


class Item(Base):
    """Row written by request handlers."""

    __tablename__ = "fastapi_items"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(50))


def _init_db(tmp_path: Path) -> None:
    db.init(
        settings=DbSettings(TYPE="sqlite", DRIVER="pysqlite", ASYNC_DRIVER="aiosqlite", SCHEMA=str(tmp_path / "a.db"))
    )
    Base.metadata.create_all(db.engine)


def _app(tmp_path: Path) -> FastAPI:
    """Build an app whose lifespan owns the database, as a host application would."""

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        _init_db(tmp_path)
        try:
            yield
        finally:
            await db.aclose()
            db.close()

    return FastAPI(lifespan=lifespan)


def _stored_ids() -> list[int]:
    with db.independent_session() as session:
        return sorted(session.scalars(select(Item.id)))


class Tracker:
    """SCOPED service that records its instances and whether the scope closed them."""

    instances: list["Tracker"] = []

    def __init__(self) -> None:
        self.closed = False
        Tracker.instances.append(self)

    def close(self) -> None:
        self.closed = True


@pytest.fixture
def scoped_tracker() -> Iterator[None]:
    Tracker.instances.clear()
    container.register(Tracker, factory=Tracker, lifetime=Lifetime.SCOPED)
    yield
    container.reset()


def test_request_scope_is_shared_per_request_and_closed(tmp_path: Path, scoped_tracker: None) -> None:
    """Sync dependencies run in worker threads; they still join the request scope, and it closes cleanly."""

    app = _app(tmp_path)
    app.add_middleware(RequestScopeMiddleware)

    def resolve_tracker() -> Tracker:
        return container.resolve(Tracker)

    @app.get("/sync")
    def sync_endpoint(dep: Tracker = Depends(resolve_tracker)) -> dict[str, bool]:
        return {"same": dep is container.resolve(Tracker)}

    @app.get("/async")
    async def async_endpoint(dep: Tracker = Depends(resolve_tracker)) -> dict[str, bool]:
        return {"same": dep is container.resolve(Tracker)}

    with TestClient(app) as client:
        assert client.get("/sync").json() == {"same": True}
        assert client.get("/async").json() == {"same": True}

    assert len(Tracker.instances) == 2
    assert all(tracker.closed for tracker in Tracker.instances)


def test_db_session_middleware_keeps_only_what_the_handler_commits(tmp_path: Path) -> None:
    """Both middleware together: one session per request; uncommitted work is rolled back at request end."""

    app = _app(tmp_path)
    app.add_middleware(DbSessionMiddleware)
    app.add_middleware(AsyncDbSessionMiddleware)
    sessions: list = []

    @app.post("/sync/{item_id}")
    def create_sync(item_id: int, commit: bool = False) -> None:
        sessions.append(db.session)
        db.session.add(Item(id=item_id, name="sync"))
        if commit:
            db.session.commit()

    @app.post("/async/{item_id}")
    async def create_async(item_id: int, commit: bool = False) -> None:
        sessions.append(db.asession)
        db.asession.add(Item(id=item_id, name="async"))
        if commit:
            await db.asession.commit()

    paths = (
        "/sync/1?commit=true",
        "/sync/2",
        "/async/3?commit=true",
        "/async/4",
        "/sync/1?commit=true",
        "/async/3?commit=true",
    )
    with TestClient(app, raise_server_exceptions=False) as client:
        statuses = [client.post(path).status_code for path in paths]
        assert _stored_ids() == [1, 3]

    # A duplicate key fails the handler's commit, so the client gets an error instead of a success.
    assert statuses == [200, 200, 200, 200, 500, 500]
    assert len({id(session) for session in sessions}) == 6
    assert not any(session.in_transaction() for session in sessions)


def test_db_session_middleware_rolls_back_cleanly_when_the_request_is_cancelled(tmp_path: Path) -> None:
    """A cancelled request, such as one hitting a timeout, still rolls back instead of discarding the connection."""

    invalidations: list[BaseException | None] = []

    async def run() -> None:
        _init_db(tmp_path)
        event.listen(db.aengine.sync_engine, "invalidate", lambda conn, record, exc: invalidations.append(exc))
        try:
            with anyio.CancelScope() as request_scope:

                async def handler(scope: dict, receive: object, send: object) -> None:
                    db.session.execute(select(Item))
                    await db.asession.execute(select(Item))
                    request_scope.cancel()
                    await anyio.sleep(0)

                await DbSessionMiddleware(AsyncDbSessionMiddleware(handler))({"type": "http"}, None, None)
        finally:
            await db.aclose()
            db.close()

    anyio.run(run)
    assert invalidations == []


def test_db_session_middleware_does_not_deadlock_threadpool_against_queue_pool(tmp_path: Path) -> None:
    """Concurrent sync requests exceeding AnyIO's threadpool must not deadlock on middleware cleanup."""

    pool_timeout = 2.0
    engine = create_engine(
        f"sqlite:///{tmp_path / 'pool.db'}",
        poolclass=QueuePool,
        pool_size=2,
        max_overflow=0,
        pool_timeout=pool_timeout,
        connect_args={"check_same_thread": False},
    )
    app = FastAPI()
    app.add_middleware(DbSessionMiddleware)

    # Untyped route isolates DbSessionMiddleware cleanup from FastAPI's serialize_response threadpool hop.
    @app.get("/sync")
    def sync_route():  # type: ignore[no-untyped-def]
        db.session.execute(text("SELECT 1")).scalar_one()
        time.sleep(0.05)
        return {"ok": True}

    async def call_sync(results: list[tuple[int | None, BaseException | None]]) -> None:
        status: int | None = None
        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": "/sync",
            "raw_path": b"/sync",
            "query_string": b"",
            "headers": [],
            "client": ("127.0.0.1", 12345),
            "server": ("testserver", 80),
        }

        async def receive() -> dict[str, object]:
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message: dict[str, object]) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]  # type: ignore[assignment]

        try:
            await app(scope, receive, send)
        except Exception as exc:
            results.append((status, exc))
        else:
            results.append((status, None))

    async def run() -> tuple[float, list[tuple[int | None, BaseException | None]]]:
        limiter = anyio.to_thread.current_default_thread_limiter()
        original_tokens = limiter.total_tokens
        limiter.total_tokens = 4
        db._engine = engine
        db._session_factory = SessionFactory(sessionmaker(bind=engine, autoflush=False, autocommit=False))
        results: list[tuple[int | None, BaseException | None]] = []
        started = time.monotonic()
        try:
            async with anyio.create_task_group() as tg:
                for _ in range(10):
                    tg.start_soon(call_sync, results)
            return time.monotonic() - started, results
        finally:
            limiter.total_tokens = original_tokens
            db.close()

    elapsed, results = anyio.run(run)
    assert all(status == 200 and exc is None for status, exc in results)
    assert len(results) == 10
    assert elapsed < pool_timeout


def test_db_session_middleware_closes_session_off_event_loop_when_rollback_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If rollback raises, cleanup still closes the session in a worker thread rather than on the event loop."""

    loop_thread_id: int | None = None
    rollback_thread_ids: list[int] = []
    close_thread_ids: list[int] = []
    captured_session: list[object] = []

    async def run() -> None:
        nonlocal loop_thread_id
        loop_thread_id = threading.get_ident()
        _init_db(tmp_path)
        try:

            async def handler(scope: dict, receive: object, send: object) -> None:
                session = db.session
                captured_session.append(session)
                session.execute(select(Item))

                original_close = session.close

                def failing_rollback() -> None:
                    rollback_thread_ids.append(threading.get_ident())
                    raise RuntimeError("simulated rollback failure")

                def tracked_close() -> None:
                    close_thread_ids.append(threading.get_ident())
                    original_close()

                monkeypatch.setattr(session, "rollback", failing_rollback)
                monkeypatch.setattr(session, "close", tracked_close)

            with pytest.raises(RuntimeError, match="simulated rollback failure"):
                await DbSessionMiddleware(handler)({"type": "http"}, None, None)
        finally:
            db.close()

    anyio.run(run)
    assert loop_thread_id is not None
    assert rollback_thread_ids[0] != loop_thread_id
    assert close_thread_ids[0] != loop_thread_id
    assert not captured_session[0].in_transaction()  # type: ignore[union-attr]


class InventoryError(BedrockExc):
    detail = "Inventory failed."


class ItemNotFound(InventoryError):
    detail = "Item not found."


class ItemLocked(InventoryError):
    detail = "Item is locked."


def test_exception_handler_maps_by_mro_and_hides_unmapped(tmp_path: Path) -> None:
    app = _app(tmp_path)
    app.add_exception_handler(BedrockExc, bedrock_exception_handler({InventoryError: 400, ItemNotFound: 404}))

    @app.get("/missing")
    async def missing() -> None:
        raise ItemNotFound("Item 7 not found.")

    @app.get("/locked")
    async def locked() -> None:
        raise ItemLocked()

    @app.get("/misconfigured")
    async def misconfigured() -> None:
        raise ImproperlyConfigured("dsn=postgres://secret")

    with TestClient(app, raise_server_exceptions=False) as client:
        missing_response = client.get("/missing")
        locked_response = client.get("/locked")
        misconfigured_response = client.get("/misconfigured")

    assert (missing_response.status_code, missing_response.json()) == (404, {"detail": "Item 7 not found."})
    assert (locked_response.status_code, locked_response.json()) == (400, {"detail": "Item is locked."})
    assert misconfigured_response.status_code == 500
    assert "secret" not in misconfigured_response.text


def test_exception_handler_leaves_websocket_errors_unanswered(tmp_path: Path) -> None:
    """After accept() an HTTP response is impossible, so a mapped exception still propagates."""

    app = _app(tmp_path)
    app.add_exception_handler(BedrockExc, bedrock_exception_handler({ItemNotFound: 404}))

    @app.websocket("/ws")
    async def ws(websocket: WebSocket) -> None:
        await websocket.accept()
        raise ItemNotFound()

    with TestClient(app) as client, pytest.raises(ItemNotFound):
        with client.websocket_connect("/ws") as connection:
            connection.receive()


def test_import_bedrock_fastapi_skips_cli_migration_and_database() -> None:
    """Importing ``bedrock_fastapi`` must not eagerly pull in CLI tools, Alembic, Pygments, or SQLAlchemy."""
    code = "import json, sys\nimport bedrock_fastapi\nprint(json.dumps(sorted(sys.modules.keys())))\n"
    output = subprocess.check_output([sys.executable, "-c", code], text=True)
    modules: list[str] = json.loads(output)
    forbidden = ("alembic", "mako", "pygments", "typer", "click", "rich", "sqlalchemy", "bedrock.database")
    leaked = [m for m in modules if any(m == pkg or m.startswith(f"{pkg}.") for pkg in forbidden)]
    assert leaked == [], f"Unexpected eagerly imported modules: {leaked}"

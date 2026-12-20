"""Pure ASGI middleware that give each request its own Bedrock DI scope and database sessions.

The middleware enter and leave request state in the request's own context. FastAPI runs sync (``def``)
dependencies and endpoints in worker threads with copied contexts, so state entered there cannot be reset
or cleaned up reliably at the end of the request.
"""

from typing import TYPE_CHECKING

from anyio import CancelScope, CapacityLimiter, to_thread
from anyio.lowlevel import RunVar
from bedrock.di import container
from starlette.types import ASGIApp, Receive, Scope, Send

if TYPE_CHECKING:
    from bedrock.database import DatabaseManager
    from sqlalchemy.orm import Session


def _get_db() -> "DatabaseManager":
    """Import and return Bedrock's process-wide database manager on first use."""
    from bedrock.database import db

    return db


_REQUEST_TYPES = frozenset({"http", "websocket"})
_CLEANUP_THREAD_TOKENS = 40
_cleanup_limiter: RunVar[CapacityLimiter] = RunVar("_bedrock_fastapi_db_cleanup_limiter")


def _get_cleanup_limiter() -> CapacityLimiter:
    """Return the per-event-loop limiter dedicated to sync database session cleanup.

    Keeping cleanup off AnyIO's default thread limiter prevents deadlocks when sync endpoints
    fill the default worker pool while waiting on SQLAlchemy's ``QueuePool``.
    """
    try:
        return _cleanup_limiter.get()
    except LookupError:
        limiter = CapacityLimiter(_CLEANUP_THREAD_TOKENS)
        _cleanup_limiter.set(limiter)
        return limiter


def _cleanup_session(session: "Session") -> None:
    """Roll back uncommitted work and close the session in a worker thread.

    Closing in the worker thread ensures exiting ``db.session_scope()`` on the event loop does
    not perform blocking driver I/O even if ``rollback()`` raises.
    """
    try:
        session.rollback()
    finally:
        session.close()


class RequestScopeMiddleware:
    """Run each HTTP or WebSocket connection inside ``container.scope("request")``.

    ``SCOPED`` services resolved while the connection is handled share one instance, and their ``close()``
    runs when it ends. Lifespan events pass through.
    """

    def __init__(self, app: ASGIApp) -> None:
        """Wrap the downstream application.

        Args:
            app: The downstream ASGI application.
        """
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Handle one ASGI connection.

        Args:
            scope: The ASGI connection scope.
            receive: The ASGI receive channel.
            send: The ASGI send channel.
        """
        if scope["type"] not in _REQUEST_TYPES:
            await self.app(scope, receive, send)
            return
        with container.scope("request"):
            await self.app(scope, receive, send)


class DbSessionMiddleware:
    """Run each HTTP request inside ``db.session_scope()`` without committing on its behalf.

    Services work in ``db.session`` and commit, as they do outside HTTP. Whatever is still uncommitted when the
    request ends, including work done by background tasks, is rolled back, so a write nobody commits is lost
    while the response may still be a success.

    Because a session is already bound, ``db.session_scope()`` raises ``SessionAlreadyBoundError`` inside a request; use
    ``db.independent_session()`` for side transactions. WebSocket and lifespan events pass through.
    """

    def __init__(self, app: ASGIApp) -> None:
        """Wrap the downstream application.

        Args:
            app: The downstream ASGI application.
        """
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Handle one ASGI connection.

        Args:
            scope: The ASGI connection scope.
            receive: The ASGI receive channel.
            send: The ASGI send channel.

        Raises:
            DatabaseNotConfiguredError: When ``db.init()`` has not been called.
        """
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        with _get_db().session_scope() as session:
            try:
                await self.app(scope, receive, send)
            finally:
                if session.in_transaction():
                    # Discard uncommitted work and release the pooled connection on a dedicated limiter so
                    # cleanup never queues behind sync endpoints waiting on QueuePool, and shield it so a
                    # cancelled request still returns its connection cleanly.
                    with CancelScope(shield=True):
                        await to_thread.run_sync(_cleanup_session, session, limiter=_get_cleanup_limiter())
                else:
                    session.close()


class AsyncDbSessionMiddleware:
    """Run each HTTP request inside ``db.asession_scope()`` without committing on its behalf.

    Same contract as :class:`DbSessionMiddleware`: services commit with ``await db.asession.commit()``,
    uncommitted work is rolled back when the request ends, and ``db.asession_scope()`` raises ``SessionAlreadyBoundError``
    inside a request (use ``db.aindependent_session()``). The sync and async sessions use separate context
    variables, so both middleware can be installed together; each has its own transaction.
    """

    def __init__(self, app: ASGIApp) -> None:
        """Wrap the downstream application.

        Args:
            app: The downstream ASGI application.
        """
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Handle one ASGI connection.

        Args:
            scope: The ASGI connection scope.
            receive: The ASGI receive channel.
            send: The ASGI send channel.

        Raises:
            DatabaseNotConfiguredError: When ``db.init()`` has not been called.
        """
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        async with _get_db().asession_scope() as session:
            try:
                await self.app(scope, receive, send)
            finally:
                with CancelScope(shield=True):
                    await session.rollback()

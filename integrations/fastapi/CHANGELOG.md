# Changelog

All notable changes to `bedrock-fastapi` will be documented in this file. Bedrock core changes are in the
repository's root `CHANGELOG.md`.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.1.2] - 2026-12-20

### Changed

- **Runtime import footprint**: `bedrock_fastapi.middleware` now imports `bedrock.database.db` lazily when `DbSessionMiddleware` or `AsyncDbSessionMiddleware` runs, so importing `bedrock_fastapi` no longer eagerly loads `bedrock.database`, `sqlalchemy`, or migration tooling.

## [0.1.1] - 2026-12-09

### Fixed

- `DbSessionMiddleware` now rolls back and closes active sessions using a dedicated per-event-loop AnyIO
  `CapacityLimiter` instead of Starlette's default threadpool, preventing worker deadlocks against
  SQLAlchemy's `QueuePool` under high sync concurrency and avoiding blocking driver I/O on the event loop
  when exiting `db.session_scope()`.

### Changed

- With `bedrock-core` 0.3.3+, `db.session` / `db.asession` no longer create a session on first access.
  Without `DbSessionMiddleware` / `AsyncDbSessionMiddleware`, reading them in a dependency or endpoint
  raises `SessionNotBoundError` instead of creating a session that nothing closes.

## [0.1.0] - 2026-11-08

### Added

- `RequestScopeMiddleware`: each HTTP request and WebSocket connection runs inside one Bedrock DI scope.
- `DbSessionMiddleware` / `AsyncDbSessionMiddleware`: each HTTP request runs inside `db.session_scope()` /
  `db.asession_scope()`. The middleware never commits: services work in `db.session` / `db.asession` and
  commit as they do outside HTTP, and anything uncommitted when the request ends is rolled back.
- `bedrock_exception_handler(status_codes)`: answers mapped `BedrockExc` subclasses with `{"detail": ...}`.
  Unmapped Bedrock exceptions are re-raised for a generic 500 response; WebSocket errors are always re-raised.

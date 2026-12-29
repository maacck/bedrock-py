"""Storage backend contract (sync-only in v1)."""

from collections.abc import Iterable
from pathlib import Path
from typing import BinaryIO, Protocol, runtime_checkable

from pydantic_settings import BaseSettings

from .entities import StorageListResult, StorageObject, StoragePresignedUrl, StorageUploadResult


@runtime_checkable
class StorageBackend(Protocol):
    """Contract every storage backend must implement.

    Backends registered with :func:`~bedrock.contrib.storage.register_backend` or
    :func:`~bedrock.contrib.storage.register_backend_lazy` may subclass this class or implement it
    structurally; :meth:`~bedrock.contrib.storage.StorageService.configure` checks that every member exists.

    Backends receive already-normalized ``storage_key`` values; the service
    performs validation and normalization before delegation.
    """

    @property
    def settings(self) -> BaseSettings: ...

    def upload(
        self,
        storage_key: str,
        data: bytes | Path | BinaryIO,
        mime_type: str | None = None,
        provider_metadata: dict[str, str] | None = None,
        acl: str | None = None,
    ) -> StorageUploadResult:
        """Store ``data`` (bytes, path, or file-like) at ``storage_key``.

        ``mime_type`` is the MIME type; ``provider_metadata`` is an opaque
        backend-specific string dict. ``acl`` carries AWS canned ACLs on S3;
        backends without ACL support ignore it.
        """
        ...

    def download(self, storage_key: str) -> bytes:
        """Return the full object content as bytes."""
        ...

    def stream(self, storage_key: str, chunk_size: int = 1_048_576) -> Iterable[bytes]:
        """Yield the object content in chunks."""
        ...

    def move(self, storage_key: str, dest_storage_key: str) -> None:
        """Move an object to a new key within the same backend."""
        ...

    def copy(self, storage_key: str, dest_storage_key: str) -> None:
        """Copy an object to a new key within the same backend."""
        ...

    def list(
        self,
        prefix: str | None = None,
        limit: int | None = None,
        continuation_token: str | None = None,
    ) -> StorageListResult:
        """List objects under an optional prefix, cursor-paginated."""
        ...

    def head(self, storage_key: str) -> StorageObject | None:
        """Return object metadata, or ``None`` when the object does not exist."""
        ...

    def exists(self, storage_key: str) -> bool:
        """Return ``True`` when the object exists (``head() is not None``)."""
        ...

    def delete(self, storage_key: str) -> bool:
        """Delete an object; return ``True`` when it existed."""
        ...

    def resolve_key(self, storage_key: str) -> str:
        """Return the backend's physical object key for a normalized ``storage_key``.

        For backends with a configured key prefix (such as S3 ``path_prefix``),
        this includes the prefix. For backends without prefix mapping, this
        returns ``storage_key`` after any backend-level containment checks.
        """
        ...

    def generate_presigned_url(
        self,
        storage_key: str,
        method: str = "GET",
        expires_in: int = 3600,
        *,
        mime_type: str | None = None,
        content_length: int | None = None,
        checksum_sha256: str | None = None,
        provider_headers: dict[str, str] | None = None,
    ) -> StoragePresignedUrl:
        """Return a presigned request for ``method`` (``GET``/``PUT``).

        The service validates every argument before delegation: ``method`` is
        uppercase; upload conditions (``mime_type``, ``content_length``,
        ``checksum_sha256``) only arrive with ``PUT``; ``checksum_sha256`` is
        the base64 of a 32-byte digest; ``provider_headers`` names are
        lowercase HTTP tokens that never collide with ``content-type`` /
        ``content-length``. Backends map the conditions to their wire header
        names, sign them together with ``provider_headers``, and return the
        unencoded query parameters plus every signed header except ``host``.
        Backends must reject ``provider_headers`` that collide with mapped or
        signer-owned headers, and must raise rather than silently drop a
        condition they cannot sign. Backends without URL support raise
        StorageUrlUnsupportedError.
        """
        ...

    def get_access_url(self, storage_key: str, acl: str | None = None, expires_in: int = 3600) -> str:
        """Return a direct access (download) URL.

        Public ACLs (``public-read`` / ``public-read-write``) return an
        unsigned public URL when the backend has a public base URL (or an
        explicit unsigned-endpoint fallback) configured, and fall back to a
        signed URL otherwise. Non-public or unset ACLs always return a signed
        URL.
        """
        ...

    def get_preview_url(self, storage_key: str, acl: str | None = None, expires_in: int = 3600) -> str:
        """Return an inline preview URL.

        Returns a signed URL with ``ResponseContentDisposition=inline`` unless
        the resolved ACL is public (``public-read`` / ``public-read-write``)
        and an unsigned public URL is configured.
        """
        ...

    def close(self) -> None:
        """Release backend resources."""
        ...

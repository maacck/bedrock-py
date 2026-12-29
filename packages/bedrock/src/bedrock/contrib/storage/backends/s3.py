"""S3-compatible storage backend."""

import mimetypes
from collections.abc import Iterable
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO, Literal
from urllib.parse import parse_qsl, quote, urlparse

from pydantic_settings import BaseSettings, SettingsConfigDict

from ..base import StorageBackend
from ..entities import StorageListEntry, StorageListResult, StorageObject, StoragePresignedUrl, StorageUploadResult
from ..exc import (
    StorageConnectionError,
    StorageDownloadError,
    StorageError,
    StorageObjectNotFoundError,
    StoragePermissionError,
    StorageUploadError,
)

_S3_CANNED_ACLS = frozenset(
    {
        "private",
        "public-read",
        "public-read-write",
        "authenticated-read",
        "aws-exec-read",
        "bucket-owner-read",
        "bucket-owner-full-control",
    }
)

#: ACLs whose objects are anonymously readable — the only ones that yield unsigned URLs.
_PUBLIC_ACLS = frozenset({"public-read", "public-read-write"})

_METHOD_TO_CLIENT = {"GET": "get_object", "PUT": "put_object"}

#: S3 wire header for ``generate_presigned_url(checksum_sha256=...)``.
_CHECKSUM_SHA256_HEADER = "x-amz-checksum-sha256"

#: Headers the SigV4 signer or boto3 owns; ``provider_headers`` must not override them.
_SIGNER_OWNED_HEADERS = frozenset(
    {"host", "authorization", "x-amz-date", "x-amz-content-sha256", "x-amz-security-token", "x-amz-algorithm"}
)


@dataclass(frozen=True, slots=True)
class _PresignContext:
    """Per-call presign state: headers to inject before signing and the headers seen by the signer."""

    inject: dict[str, str]
    captured: dict[str, str]


#: Scopes header injection to the current ``generate_presigned_url`` call (thread- and task-safe).
_PRESIGN_CONTEXT: ContextVar[_PresignContext | None] = ContextVar("bedrock_storage_s3_presign", default=None)


def _inject_presign_headers(request: Any, **_: Any) -> None:
    """``before-sign`` handler: add ``provider_headers`` and record the headers about to be signed."""
    context = _PRESIGN_CONTEXT.get()
    if context is None:
        return
    for name, value in context.inject.items():
        request.headers[name] = value
    context.captured.update({name.lower(): str(value) for name, value in request.headers.items()})


class S3StorageSettings(BaseSettings):
    """Settings for the S3 backend (works with any S3-compatible endpoint)."""

    model_config = SettingsConfigDict(env_prefix="STORAGE_S3_", extra="ignore")

    bucket_name: str = ""
    region_name: str = "us-east-1"
    access_key_id: str | None = None
    secret_access_key: str | None = None
    session_token: str | None = None
    #: S3 API endpoint used for boto3 API calls and SigV4 presigned URLs
    #: (and unsigned endpoint URLs only when ``allow_unsigned_endpoint_url`` is True).
    endpoint_url: str | None = None
    default_acl: str | None = None
    #: Public origin (e.g. "https://assets.example.com") for unsigned URLs of
    #: public-read / public-read-write objects. Never used for API calls or
    #: presigned URLs.
    public_base_url: str | None = None
    #: Allow unsigned URLs built directly from ``endpoint_url`` when a public
    #: ACL is requested and ``public_base_url`` is unset (legacy AWS/COS buckets).
    #: Disabled by default so unconfigured public domains safely fall back to
    #: SigV4 presigned GET URLs.
    allow_unsigned_endpoint_url: bool = False
    #: Key prefix every object lives under (e.g. "media/prod"); keys seen by callers exclude it.
    path_prefix: str = ""
    #: ``virtual`` needs a DNS-compatible bucket name; ``auto`` lets boto3 choose.
    addressing_style: Literal["auto", "path", "virtual"] = "auto"
    #: ``s3v4`` for AWS and most compatible endpoints; ``s3`` (SigV2) only for legacy ones.
    signature_version: Literal["s3v4", "s3"] = "s3v4"


class S3Backend(StorageBackend):
    """Store objects in an S3-compatible bucket using boto3."""

    def __init__(self, settings: S3StorageSettings | None = None) -> None:
        self._settings = settings or S3StorageSettings()
        if not self._settings.bucket_name:
            raise StorageConnectionError(
                msg="S3 backend requires bucket_name (set STORAGE_S3_BUCKET_NAME or pass S3StorageSettings)."
            )
        if self._settings.default_acl is not None and self._settings.default_acl not in _S3_CANNED_ACLS:
            allowed = ", ".join(sorted(_S3_CANNED_ACLS))
            raise StorageConnectionError(
                msg=f"Invalid default_acl '{self._settings.default_acl}'. Supported canned ACLs: {allowed}."
            )
        raw_public_base = (self._settings.public_base_url or "").strip().rstrip("/")
        if raw_public_base:
            parsed_public = urlparse(raw_public_base)
            if (
                parsed_public.scheme not in ("http", "https")
                or not parsed_public.netloc
                or parsed_public.params
                or parsed_public.query
                or parsed_public.fragment
                or "?" in raw_public_base
                or "#" in raw_public_base
                or ";" in raw_public_base
            ):
                raise StorageConnectionError(
                    msg=(
                        f"Invalid public_base_url '{self._settings.public_base_url}'. "
                        "Expected an http(s) origin without query or fragment (e.g. 'https://assets.example.com')."
                    )
                )
            self._public_base_url: str | None = raw_public_base
        else:
            self._public_base_url = None
        import boto3  # deferred import: boto3 is an optional dependency
        from botocore.config import Config

        self._client = boto3.client(
            "s3",
            region_name=self._settings.region_name,
            aws_access_key_id=self._settings.access_key_id,
            aws_secret_access_key=self._settings.secret_access_key,
            aws_session_token=self._settings.session_token,
            endpoint_url=self._settings.endpoint_url,
            # SigV4 by default keeps presigned URLs deterministic (X-Amz-Expires=...) and
            # is required by most S3-compatible endpoints (MinIO, etc.).
            config=Config(
                signature_version=self._settings.signature_version,
                s3={"addressing_style": self._settings.addressing_style},
            ),
        )
        self._client.meta.events.register("before-sign.s3", _inject_presign_headers)
        self._bucket = self._settings.bucket_name
        stripped = self._settings.path_prefix.strip("/")
        self._prefix = f"{stripped}/" if stripped else ""

    @property
    def settings(self) -> S3StorageSettings:
        """Return the settings used to configure this backend."""
        return self._settings

    def resolve_key(self, storage_key: str) -> str:
        """Map a caller-visible normalized key to the physical S3 object key (including ``path_prefix``)."""
        return f"{self._prefix}{storage_key}"

    @staticmethod
    def _is_not_found(exc: Exception) -> bool:
        """Return True when the ClientError means the key does not exist."""
        status = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
        code = exc.response.get("Error", {}).get("Code", "")
        return status == 404 or code in ("NoSuchKey", "NotFound")

    @staticmethod
    def _validate_acl(acl: str) -> None:
        """Raise StorageError when an explicit ACL is not a canned ACL."""
        if acl not in _S3_CANNED_ACLS:
            allowed = ", ".join(sorted(_S3_CANNED_ACLS))
            raise StorageError(msg=f"Invalid ACL '{acl}'. Supported canned ACLs: {allowed}.")

    def _resolve_acl(self, acl: str | None) -> str | None:
        """Explicit ``acl`` wins over the bucket-level ``default_acl`` from settings."""
        return acl if acl is not None else self._settings.default_acl

    def upload(
        self,
        storage_key: str,
        data: bytes | Path | BinaryIO,
        mime_type: str | None = None,
        provider_metadata: dict[str, str] | None = None,
        acl: str | None = None,
    ) -> StorageUploadResult:
        """Upload ``data`` (bytes, path, or file-like) to ``storage_key``.

        ``acl`` must be an AWS canned ACL; when ``None`` it falls back to the
        bucket-level ``default_acl`` from settings. ``mime_type`` defaults to a
        guess from the key (``mimetypes``), mirroring the local backend.
        """
        resolved_acl = self._resolve_acl(acl)
        if resolved_acl is not None:
            self._validate_acl(resolved_acl)
        kwargs: dict = {}
        content_type = mime_type or mimetypes.guess_type(storage_key)[0]
        if content_type:
            kwargs["ContentType"] = content_type
        if provider_metadata:
            kwargs["Metadata"] = provider_metadata
        if resolved_acl:
            kwargs["ACL"] = resolved_acl
        try:
            if isinstance(data, bytes):
                response = self._client.put_object(
                    Bucket=self._bucket, Key=self.resolve_key(storage_key), Body=data, **kwargs
                )
            elif isinstance(data, Path):
                with data.open("rb") as fh:
                    response = self._client.put_object(
                        Bucket=self._bucket, Key=self.resolve_key(storage_key), Body=fh, **kwargs
                    )
            else:
                response = self._client.put_object(
                    Bucket=self._bucket, Key=self.resolve_key(storage_key), Body=data, **kwargs
                )
        except self._client.exceptions.ClientError as exc:
            raise StorageUploadError(msg=f"Failed to upload '{storage_key}': {exc}") from exc
        obj = self.head(storage_key)
        return StorageUploadResult(
            storage_key=storage_key,
            size=obj.size if obj is not None else 0,
            etag=response.get("ETag"),
        )

    def download(self, storage_key: str) -> bytes:
        try:
            response = self._client.get_object(Bucket=self._bucket, Key=self.resolve_key(storage_key))
        except self._client.exceptions.ClientError as exc:
            if self._is_not_found(exc):
                raise StorageObjectNotFoundError(msg=f"Object '{storage_key}' does not exist.") from exc
            raise StorageDownloadError(msg=f"Failed to download '{storage_key}': {exc}") from exc
        return response["Body"].read()

    def stream(self, storage_key: str, chunk_size: int = 1_048_576) -> Iterable[bytes]:
        try:
            response = self._client.get_object(Bucket=self._bucket, Key=self.resolve_key(storage_key))
        except self._client.exceptions.ClientError as exc:
            if self._is_not_found(exc):
                raise StorageObjectNotFoundError(msg=f"Object '{storage_key}' does not exist.") from exc
            raise StorageDownloadError(msg=f"Failed to stream '{storage_key}': {exc}") from exc
        yield from response["Body"].iter_chunks(chunk_size)

    def move(self, storage_key: str, dest_storage_key: str) -> None:
        self.copy(storage_key, dest_storage_key)
        self.delete(storage_key)

    def copy(self, storage_key: str, dest_storage_key: str) -> None:
        try:
            self._client.copy_object(
                Bucket=self._bucket,
                Key=self.resolve_key(dest_storage_key),
                CopySource={"Bucket": self._bucket, "Key": self.resolve_key(storage_key)},
            )
        except self._client.exceptions.ClientError as exc:
            if self._is_not_found(exc):
                raise StorageObjectNotFoundError(msg=f"Object '{storage_key}' does not exist.") from exc
            raise StorageUploadError(msg=f"Failed to copy '{storage_key}': {exc}") from exc

    def list(
        self,
        prefix: str | None = None,
        limit: int | None = None,
        continuation_token: str | None = None,
    ) -> StorageListResult:
        """Return the immediate children of ``prefix`` (top level when ``None``).

        Uses ``Delimiter="/"`` so ``Contents`` yields object entries and
        ``CommonPrefixes`` yields directory entries (trailing-slash key,
        ``is_dir=True``, no size/last_modified). Object and directory entries
        are merged and sorted by ``storage_key``, mirroring the local backend
        and S3's own interleaved lexicographic ordering.
        """
        kwargs: dict = {"Bucket": self._bucket, "Delimiter": "/"}
        full_prefix = f"{self._prefix}{prefix or ''}"
        if full_prefix:
            kwargs["Prefix"] = full_prefix
        if limit is not None:
            kwargs["MaxKeys"] = limit
        if continuation_token:
            kwargs["ContinuationToken"] = continuation_token
        try:
            response = self._client.list_objects_v2(**kwargs)
        except self._client.exceptions.ClientError as exc:
            raise StoragePermissionError(msg=f"Failed to list objects: {exc}") from exc
        entries = [
            StorageListEntry(
                storage_key=entry["Key"][len(self._prefix) :],
                size=entry.get("Size"),
                last_modified=entry.get("LastModified"),
            )
            for entry in response.get("Contents", [])
        ]
        entries.extend(
            StorageListEntry(storage_key=prefix_entry["Prefix"][len(self._prefix) :], is_dir=True)
            for prefix_entry in response.get("CommonPrefixes", [])
        )
        entries.sort(key=lambda entry: entry.storage_key)
        return StorageListResult(
            items=entries,
            continuation_token=response.get("NextContinuationToken"),
            truncated=response.get("IsTruncated", False),
        )

    def head(self, storage_key: str) -> StorageObject | None:
        try:
            response = self._client.head_object(Bucket=self._bucket, Key=self.resolve_key(storage_key))
        except self._client.exceptions.ClientError as exc:
            if self._is_not_found(exc):
                return None
            raise StoragePermissionError(msg=f"Failed to head '{storage_key}': {exc}") from exc
        return StorageObject(
            storage_key=storage_key,
            size=response.get("ContentLength", 0),
            etag=response.get("ETag"),
            last_modified=response.get("LastModified"),
            mime_type=response.get("ContentType"),
            provider_metadata=response.get("Metadata", {}),
        )

    def exists(self, storage_key: str) -> bool:
        """Return ``True`` when the object exists."""
        return self.head(storage_key) is not None

    def delete(self, storage_key: str) -> bool:
        exists = self.head(storage_key) is not None
        if not exists:
            return False
        self._client.delete_object(Bucket=self._bucket, Key=self.resolve_key(storage_key))
        return True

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
        """Return a SigV4 query-presigned request for ``method`` (``GET`` or ``PUT``).

        Typed conditions map to ``PutObject`` parameters (``content-type``,
        ``content-length``, ``x-amz-checksum-sha256``). ``provider_headers``
        (e.g. ``x-amz-checksum-type``) are injected into the request right
        before signing, so headers boto3 has no parameter for are signed too.
        The returned ``headers`` are read back from ``X-Amz-SignedHeaders``.

        Presigned POST uploads are unsupported: they use the multipart form
        protocol (``generate_presigned_post`` returns ``{url, fields}``).
        """
        client_method = _METHOD_TO_CLIENT.get(method)
        if client_method is None:
            raise StorageError(msg=f"Unsupported presigned URL method '{method}'. Supported: GET, PUT.")
        params: dict = {"Bucket": self._bucket, "Key": self.resolve_key(storage_key)}
        if mime_type is not None:
            params["ContentType"] = mime_type
        if content_length is not None:
            params["ContentLength"] = content_length
        if checksum_sha256 is not None:
            params["ChecksumSHA256"] = checksum_sha256
        extra_headers = provider_headers or {}
        for name in extra_headers:
            if name in _SIGNER_OWNED_HEADERS or name.startswith("x-amz-signature"):
                raise StorageError(msg=f"Provider header '{name}' is set by the S3 signer and cannot be overridden.")
            if name == _CHECKSUM_SHA256_HEADER and checksum_sha256 is not None:
                raise StorageError(msg=f"Provider header '{name}' conflicts with checksum_sha256; pass only one.")
        captured: dict[str, str] = {}
        token = _PRESIGN_CONTEXT.set(_PresignContext(inject=extra_headers, captured=captured))
        try:
            url = self._client.generate_presigned_url(client_method, Params=params, ExpiresIn=expires_in)
        except Exception as exc:  # noqa: BLE001 - surface boto3 validation/client errors as StorageError
            raise StorageError(msg=f"Failed to presign '{method}' for '{storage_key}': {exc}") from exc
        finally:
            _PRESIGN_CONTEXT.reset(token)
        endpoint, _, query = url.partition("?")
        query_params = dict(parse_qsl(query, keep_blank_values=True))
        signed = [name for name in query_params.get("X-Amz-SignedHeaders", "").split(";") if name and name != "host"]
        missing = [name for name in signed if name not in captured]
        if missing:
            raise StorageError(msg=f"Presigned request for '{storage_key}' signed unknown headers: {missing}.")
        return StoragePresignedUrl(
            method=method,
            endpoint=endpoint,
            query_params=query_params,
            headers={name: captured[name] for name in signed},
        )

    def _resolve_public_url(self, storage_key: str) -> str | None:
        """Return an unsigned public URL when configured, or ``None`` to fall back to presigning."""
        if self._public_base_url is not None:
            encoded_key = quote(self.resolve_key(storage_key), safe="/-_.~")
            return f"{self._public_base_url}/{encoded_key}"
        if self._settings.allow_unsigned_endpoint_url:
            return self._plain_url(storage_key)
        return None

    def get_access_url(self, storage_key: str, acl: str | None = None, expires_in: int = 3600) -> str:
        """Return a direct access URL: unsigned for public ACLs when configured, signed otherwise."""
        resolved_acl = self._resolve_acl(acl)
        if resolved_acl is not None:
            self._validate_acl(resolved_acl)
        if resolved_acl in _PUBLIC_ACLS:
            public_url = self._resolve_public_url(storage_key)
            if public_url is not None:
                return public_url
        return self._client.generate_presigned_url(
            "get_object",
            Params={"Bucket": self._bucket, "Key": self.resolve_key(storage_key)},
            ExpiresIn=expires_in,
        )

    def get_preview_url(self, storage_key: str, acl: str | None = None, expires_in: int = 3600) -> str:
        """Return an inline preview URL.

        Returns an unsigned public URL when the resolved ACL is public and
        ``public_base_url`` (or ``allow_unsigned_endpoint_url``) is configured;
        otherwise returns a SigV4 presigned GET URL with
        ``ResponseContentDisposition=inline``.
        """
        resolved_acl = self._resolve_acl(acl)
        if resolved_acl is not None:
            self._validate_acl(resolved_acl)
        if resolved_acl in _PUBLIC_ACLS:
            public_url = self._resolve_public_url(storage_key)
            if public_url is not None:
                return public_url
        return self._client.generate_presigned_url(
            "get_object",
            Params={
                "Bucket": self._bucket,
                "Key": self.resolve_key(storage_key),
                "ResponseContentDisposition": "inline",
            },
            ExpiresIn=expires_in,
        )

    def _plain_url(self, storage_key: str) -> str:
        """Unsigned URL against the configured endpoint, honoring ``addressing_style``."""
        endpoint = self._client.meta.endpoint_url.rstrip("/")
        key = quote(self.resolve_key(storage_key), safe="/-_.~")
        if self._settings.addressing_style == "virtual":
            scheme, _, host = endpoint.partition("://")
            return f"{scheme}://{self._bucket}.{host}/{key}"
        return f"{endpoint}/{self._bucket}/{key}"

    def close(self) -> None:
        """Close the underlying boto3 client."""
        self._client.close()

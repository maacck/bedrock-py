"""Tests for the S3-compatible backend against a real local moto server.

moto's ``mock_aws`` only intercepts boto3 calls: presigned URLs point at real
AWS hosts and plain ``requests`` cannot reach the mock. Per amendment A14 the
fixtures below run a real ``moto.server`` on a local port and point
``S3StorageSettings.endpoint_url`` at it, so every generated URL executes over
actual HTTP against the mock.
"""

import base64
import hashlib
import io
import socket
import subprocess
import sys
import time
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Any

import pytest
import requests
from bedrock.contrib.storage import (
    S3StorageSettings,
    StorageConnectionError,
    StorageError,
    StorageListEntry,
    StorageObjectNotFoundError,
    StoragePresignedUrl,
)
from bedrock.contrib.storage.service import StorageService

_BUCKET = "test-bucket"
_REGION = "us-east-1"
#: Test-only dummy credentials: boto3 needs signing credentials even against moto,
#: and ambient AWS credential sources are disabled in CI. Non-secret; used only
#: by the fixtures in this module.
_AWS_ACCESS_KEY_ID = "test-access-key"
_AWS_SECRET_ACCESS_KEY = "test-secret-key"


@pytest.fixture(scope="session")
def moto_server() -> Iterator[str]:
    """Run a real moto S3 server so generated URLs can be executed over real HTTP (A14)."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    endpoint = f"http://127.0.0.1:{port}"
    proc = subprocess.Popen(
        [sys.executable, "-m", "moto.server", "-p", str(port)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            try:
                requests.get(endpoint, timeout=0.5)
                break
            except requests.RequestException:
                time.sleep(0.05)
        else:
            raise RuntimeError(f"moto server did not become ready on {endpoint}")
        yield endpoint
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=10)


def _reset_bucket(endpoint_url: str) -> None:
    """Delete every object and then the bucket so each test starts from an empty bucket."""
    import boto3

    client = boto3.client(
        "s3",
        region_name=_REGION,
        endpoint_url=endpoint_url,
        aws_access_key_id=_AWS_ACCESS_KEY_ID,
        aws_secret_access_key=_AWS_SECRET_ACCESS_KEY,
    )
    try:
        contents = client.list_objects_v2(Bucket=_BUCKET).get("Contents", [])
        if contents:
            client.delete_objects(Bucket=_BUCKET, Delete={"Objects": [{"Key": o["Key"]} for o in contents]})
        client.delete_bucket(Bucket=_BUCKET)
    except client.exceptions.ClientError:
        pass


def _create_bucket(endpoint_url: str) -> None:
    import boto3

    boto3.client(
        "s3",
        region_name=_REGION,
        endpoint_url=endpoint_url,
        aws_access_key_id=_AWS_ACCESS_KEY_ID,
        aws_secret_access_key=_AWS_SECRET_ACCESS_KEY,
    ).create_bucket(Bucket=_BUCKET)


def _configured_service(
    endpoint_url: str,
    *,
    default_acl: str | None = None,
    public_base_url: str | None = None,
    allow_unsigned_endpoint_url: bool = False,
    **overrides: Any,
) -> StorageService:
    """Build a fresh service + bucket against the moto server."""
    _reset_bucket(endpoint_url)
    _create_bucket(endpoint_url)
    service = StorageService()
    service.configure(
        "s3",
        settings=S3StorageSettings(
            bucket_name=_BUCKET,
            region_name=_REGION,
            endpoint_url=endpoint_url,
            access_key_id=_AWS_ACCESS_KEY_ID,
            secret_access_key=_AWS_SECRET_ACCESS_KEY,
            default_acl=default_acl,
            public_base_url=public_base_url,
            allow_unsigned_endpoint_url=allow_unsigned_endpoint_url,
            **overrides,
        ),
    )
    return service


@pytest.fixture
def svc(moto_server: str) -> Iterable[StorageService]:
    """Configure an S3 backend against a mocked S3 endpoint (real local moto server)."""
    service = _configured_service(moto_server)
    try:
        yield service
    finally:
        service.close()
        _reset_bucket(moto_server)


def test_upload_download_roundtrip(svc: StorageService) -> None:
    """Bytes upload is retrievable via download with accurate size."""
    result = svc.upload("a/b.txt", b"hello s3")
    assert result.storage_key == "a/b.txt"
    assert result.size == 8
    assert svc.download("a/b.txt") == b"hello s3"


def test_upload_path_and_file_like(svc: StorageService, tmp_path: Path) -> None:
    """Path and file-like sources upload correctly."""
    source = tmp_path / "f.bin"
    source.write_bytes(b"\xde\xad\xbe\xef")
    svc.upload("f.bin", source)
    assert svc.download("f.bin") == b"\xde\xad\xbe\xef"

    svc.upload("g.bin", io.BytesIO(b"streamed"))
    assert svc.download("g.bin") == b"streamed"


def test_stream_chunks(svc: StorageService) -> None:
    """stream() yields content chunks in order."""
    svc.upload("big.bin", b"y" * 64)
    assert b"".join(svc.stream("big.bin", chunk_size=16)) == b"y" * 64


def test_download_missing_raises(svc: StorageService) -> None:
    """download() on a missing object raises StorageObjectNotFoundError."""
    with pytest.raises(StorageObjectNotFoundError):
        svc.download("nope.txt")


def test_head_metadata_and_missing(svc: StorageService) -> None:
    """head() returns metadata for existing objects and None for missing."""
    svc.upload("h.txt", b"data", mime_type="text/plain", provider_metadata={"owner": "alice"})
    obj = svc.head("h.txt")
    assert obj is not None
    assert obj.size == 4
    assert obj.mime_type == "text/plain"
    assert obj.provider_metadata == {"owner": "alice"}
    assert obj.last_modified is not None
    assert svc.head("missing.txt") is None


def test_head_infers_mime_type(svc: StorageService) -> None:
    """Without an explicit mime_type, S3 upload guesses from the key (A8)."""
    svc.upload("note.md", b"# title")
    obj = svc.head("note.md")
    assert obj is not None
    assert obj.mime_type == "text/markdown"


def test_move_and_copy(svc: StorageService) -> None:
    """move() relocates; copy() duplicates."""
    svc.upload("m.txt", b"payload")
    svc.move("m.txt", "n.txt")
    assert svc.head("m.txt") is None
    assert svc.download("n.txt") == b"payload"
    svc.copy("n.txt", "o.txt")
    assert svc.download("o.txt") == b"payload"


def test_move_missing_raises(svc: StorageService) -> None:
    """move() on a missing source raises StorageObjectNotFoundError."""
    with pytest.raises(StorageObjectNotFoundError):
        svc.move("missing.txt", "dest.txt")


def test_list_with_prefix_and_pagination(svc: StorageService) -> None:
    """list() returns immediate children with directory entries and cursor pagination (A3)."""
    for key in ("a/1.txt", "a/2.txt", "b/3.txt"):
        svc.upload(key, b"x")

    top = svc.list()
    assert top.items == [
        StorageListEntry(storage_key="a/", is_dir=True),
        StorageListEntry(storage_key="b/", is_dir=True),
    ]
    assert top.truncated is False
    assert top.continuation_token is None

    page_a = svc.list(prefix="a")
    assert [item.storage_key for item in page_a.items] == ["a/1.txt", "a/2.txt"]
    assert [item.size for item in page_a.items] == [1, 1]
    assert all(not item.is_dir for item in page_a.items)

    first = svc.list(limit=1)
    assert [item.storage_key for item in first.items] == ["a/"]
    assert first.truncated is True
    assert first.continuation_token is not None
    second = svc.list(limit=1, continuation_token=first.continuation_token)
    assert [item.storage_key for item in second.items] == ["b/"]
    assert second.truncated is False
    assert second.continuation_token is None


def test_list_interleaves_objects_and_directories(svc: StorageService) -> None:
    """list() keeps S3's lexicographic interleaving of objects and directories (A3).

    Regression: directory prefixes and objects are paginated together in key
    order — a top-level object ``b.txt`` and a directory ``a/`` must return
    ``[a/ (dir), b.txt]``, not ``[b.txt, a/]``.
    """
    svc.upload("a/1.txt", b"x")
    svc.upload("b.txt", b"x")

    top = svc.list()
    assert [item.storage_key for item in top.items] == ["a/", "b.txt"]
    assert top.items[0].is_dir is True
    assert top.items[1].is_dir is False
    assert top.truncated is False


def test_delete_existence_semantics(svc: StorageService) -> None:
    """delete() returns True when the object existed, False otherwise."""
    svc.upload("d.txt", b"x")
    assert svc.delete("d.txt") is True
    assert svc.delete("d.txt") is False


def _send(presigned: StoragePresignedUrl, data: bytes | None = None, **header_overrides: str) -> requests.Response:
    """Replay a presigned request exactly as a browser client would."""
    headers = {**presigned.headers, **header_overrides}
    return requests.request(
        presigned.method, presigned.endpoint, params=presigned.query_params, headers=headers, data=data, timeout=10
    )


def test_generate_presigned_url_get_and_put(svc: StorageService, moto_server: str) -> None:
    """Unconditioned GET/PUT presign and execute over real HTTP; other methods are rejected."""
    svc.upload("s.txt", b"x")

    get = svc.generate_presigned_url("s.txt", method="GET", expires_in=300)
    assert get.endpoint == f"{moto_server}/{_BUCKET}/s.txt"
    assert get.query_params["X-Amz-Expires"] == "300"
    assert get.headers == {}
    assert _send(get).content == b"x"

    put = svc.generate_presigned_url("s.txt", method="PUT", expires_in=300)
    assert _send(put, b"updated via presigned PUT").status_code == 200
    assert svc.download("s.txt") == b"updated via presigned PUT"

    # Presigned POST is form-based (see test_presigned_post_form_executes) and unsupported here.
    with pytest.raises(StorageError, match="Unsupported presigned URL method 'POST'"):
        svc.generate_presigned_url("s.txt", method="POST")


def test_generate_presigned_url_signs_upload_conditions(svc: StorageService) -> None:
    """Typed conditions map to S3 wire headers, provider headers are signed verbatim, and all are returned."""
    body = b"stage upload"
    checksum = base64.b64encode(hashlib.sha256(body).digest()).decode()
    presigned = svc.generate_presigned_url(
        "up/a.txt",
        method="PUT",
        mime_type="text/plain",
        content_length=len(body),
        checksum_sha256=checksum,
        provider_headers={"X-Amz-Checksum-Type": "FULL_OBJECT"},
    )
    assert presigned.headers == {
        "content-length": str(len(body)),
        "content-type": "text/plain",
        "x-amz-checksum-sha256": checksum,
        "x-amz-checksum-type": "FULL_OBJECT",
    }
    assert presigned.query_params["X-Amz-SignedHeaders"] == (
        "content-length;content-type;host;x-amz-checksum-sha256;x-amz-checksum-type"
    )
    assert _send(presigned, body).status_code == 200
    assert svc.download("up/a.txt") == body


@pytest.mark.parametrize(
    ("provider_headers", "match"),
    [
        ({"authorization": "x"}, "set by the S3 signer"),
        ({"x-amz-date": "x"}, "set by the S3 signer"),
        ({"x-amz-checksum-sha256": "x"}, "conflicts with checksum_sha256"),
    ],
)
def test_generate_presigned_url_rejects_reserved_provider_headers(
    svc: StorageService, provider_headers: dict[str, str], match: str
) -> None:
    """Provider headers must not override signer-owned or typed-condition headers."""
    checksum = base64.b64encode(hashlib.sha256(b"x").digest()).decode()
    with pytest.raises(StorageError, match=match):
        svc.generate_presigned_url("k.txt", method="PUT", checksum_sha256=checksum, provider_headers=provider_headers)


def test_presigned_post_form_executes(svc: StorageService, moto_server: str) -> None:
    """A real presigned POST upload executes over HTTP via the form protocol (A14 evidence).

    boto3's presigned POST is form-based (``generate_presigned_post`` returns
    ``{url, fields}``), which a single-URL API cannot express; moto serves the
    real form POST (204) and the object becomes downloadable through the service.
    """
    import boto3

    client = boto3.client(
        "s3",
        region_name=_REGION,
        endpoint_url=moto_server,
        aws_access_key_id=_AWS_ACCESS_KEY_ID,
        aws_secret_access_key=_AWS_SECRET_ACCESS_KEY,
    )
    post = client.generate_presigned_post(_BUCKET, "posted.txt", ExpiresIn=300)
    response = requests.post(
        post["url"],
        data=post["fields"],
        files={"file": ("posted.txt", b"posted via presigned POST", "application/octet-stream")},
        timeout=10,
    )
    assert response.status_code == 204
    assert svc.download("posted.txt") == b"posted via presigned POST"


def test_exists(svc: StorageService) -> None:
    """exists() reflects object presence."""
    svc.upload("e.txt", b"x")
    assert svc.exists("e.txt") is True
    assert svc.exists("missing.txt") is False


def test_upload_acl(svc: StorageService) -> None:
    """A valid canned ACL is applied; content round-trips."""
    svc.upload("a.txt", b"x", acl="public-read")
    assert svc.download("a.txt") == b"x"


def test_upload_invalid_acl_raises(svc: StorageService) -> None:
    """An invalid canned ACL raises StorageError before any API call."""
    with pytest.raises(StorageError):
        svc.upload("bad.txt", b"x", acl="not-an-acl")


def test_get_access_url(svc: StorageService, moto_server: str) -> None:
    """Without public_base_url, get_access_url() returns a SigV4 presigned GET even for public ACLs."""
    svc.upload("a.txt", b"x")
    signed = svc.get_access_url("a.txt", expires_in=300)
    assert signed.startswith(moto_server)
    assert "X-Amz-Expires=300" in signed
    assert requests.get(signed, timeout=10).content == b"x"

    for public_acl in ("public-read", "public-read-write"):
        fallback = svc.get_access_url("a.txt", acl=public_acl, expires_in=300)
        assert fallback.startswith(moto_server)
        assert "X-Amz-Expires=300" in fallback
        assert requests.get(fallback, timeout=10).content == b"x"


def test_get_preview_url(svc: StorageService, moto_server: str) -> None:
    """get_preview_url() signs with inline disposition unless public_base_url serves an unsigned public ACL."""
    svc.upload("p.png", b"\x89PNG")
    signed = svc.get_preview_url("p.png", expires_in=300)
    assert signed.startswith(moto_server)
    assert "response-content-disposition=inline" in signed
    assert "X-Amz-Expires=300" in signed

    fallback = svc.get_preview_url("p.png", acl="public-read", expires_in=300)
    assert fallback.startswith(moto_server)
    assert "X-Amz-Expires=300" in fallback
    assert "response-content-disposition=inline" in fallback

    service = _configured_service(moto_server, public_base_url="https://assets.admonix.cloud")
    try:
        public = service.get_preview_url("p.png", acl="public-read", expires_in=300)
        assert public == "https://assets.admonix.cloud/p.png"
        assert "X-Amz-Expires" not in public
        assert _BUCKET not in public
        assert "response-content-disposition" not in public
    finally:
        service.close()
        _reset_bucket(moto_server)


@pytest.mark.parametrize("addressing_style", ["auto", "path", "virtual"])
@pytest.mark.parametrize("public_acl", ["public-read", "public-read-write"])
def test_public_base_url_for_public_acls(moto_server: str, addressing_style: str, public_acl: str) -> None:
    """Public ACLs use public_base_url + resolved key with no bucket segment regardless of addressing_style."""
    service = _configured_service(
        moto_server,
        public_base_url="https://assets.admonix.cloud/",
        path_prefix="/media/prod/",
        addressing_style=addressing_style,
    )
    try:
        assert service.get_access_url("c.txt", acl=public_acl) == "https://assets.admonix.cloud/media/prod/c.txt"
        assert service.get_preview_url("c.txt", acl=public_acl) == "https://assets.admonix.cloud/media/prod/c.txt"
    finally:
        service.close()
        _reset_bucket(moto_server)


def test_public_base_url_subpath_encoding_and_private_isolation(moto_server: str) -> None:
    """public_base_url keeps subpaths and encodes keys; private/presigned URLs always stay on endpoint_url."""
    service = _configured_service(
        moto_server,
        public_base_url="https://assets.admonix.cloud/cdn/",
        path_prefix="/media/prod/",
    )
    try:
        service.upload("dir/hello world.txt", b"secret")
        assert service.resolve_key("dir/hello world.txt") == "media/prod/dir/hello world.txt"
        assert (
            service.get_access_url("dir/hello world.txt", acl="public-read")
            == "https://assets.admonix.cloud/cdn/media/prod/dir/hello%20world.txt"
        )

        for non_public_acl in (None, "private", "authenticated-read"):
            signed = service.get_access_url("dir/hello world.txt", acl=non_public_acl, expires_in=300)
            assert signed.startswith(moto_server)
            assert "assets.admonix.cloud" not in signed
            assert "X-Amz-Expires=300" in signed
            assert requests.get(signed, timeout=10).content == b"secret"

        for method in ("GET", "PUT"):
            presigned = service.generate_presigned_url("dir/hello world.txt", method=method)
            assert presigned.endpoint.startswith(moto_server)
            assert "assets.admonix.cloud" not in presigned.endpoint
    finally:
        service.close()
        _reset_bucket(moto_server)


def test_default_acl_drives_upload_and_urls(moto_server: str) -> None:
    """Bucket-level default_acl applies when no explicit acl is passed."""
    service = _configured_service(
        moto_server,
        default_acl="public-read",
        public_base_url="https://assets.admonix.cloud",
    )
    try:
        service.upload("d.txt", b"x")  # no explicit acl -> default applies
        assert service.download("d.txt") == b"x"
        assert service.get_access_url("d.txt") == "https://assets.admonix.cloud/d.txt"
        explicit = service.get_access_url("d.txt", acl="private")  # explicit wins -> signed on endpoint
        assert explicit.startswith(moto_server)
        assert "X-Amz-Expires" in explicit
    finally:
        service.close()
        _reset_bucket(moto_server)

    fallback_service = _configured_service(moto_server, default_acl="public-read")
    try:
        fallback_service.upload("d.txt", b"x")
        fallback = fallback_service.get_access_url("d.txt")
        assert fallback.startswith(moto_server)
        assert "X-Amz-Expires" in fallback
    finally:
        fallback_service.close()
        _reset_bucket(moto_server)


def test_invalid_default_acl_raises_at_configure() -> None:
    """An invalid settings default_acl fails fast at configure() time (A6)."""
    with pytest.raises(StorageError):
        StorageService().configure(
            "s3", settings=S3StorageSettings(bucket_name="test-bucket", default_acl="not-an-acl")
        )


def test_path_prefix_scopes_every_operation(moto_server: str) -> None:
    """Objects live under path_prefix; callers never see it, and other prefixes stay invisible."""
    import boto3

    service = _configured_service(moto_server, path_prefix="/media/prod/")
    try:
        raw = boto3.client(
            "s3",
            region_name=_REGION,
            endpoint_url=moto_server,
            aws_access_key_id=_AWS_ACCESS_KEY_ID,
            aws_secret_access_key=_AWS_SECRET_ACCESS_KEY,
        )
        raw.put_object(Bucket=_BUCKET, Key="other/x.txt", Body=b"x")

        service.upload("a/b.txt", b"hi")
        assert raw.get_object(Bucket=_BUCKET, Key="media/prod/a/b.txt")["Body"].read() == b"hi"
        assert service.download("a/b.txt") == b"hi"
        assert service.exists("a/b.txt")

        assert [e.storage_key for e in service.list().items] == ["a/"]
        assert [e.storage_key for e in service.list(prefix="a/").items] == ["a/b.txt"]

        service.copy("a/b.txt", "a/c.txt")
        service.move("a/c.txt", "a/d.txt")
        assert raw.get_object(Bucket=_BUCKET, Key="media/prod/a/d.txt")["Body"].read() == b"hi"
        assert not service.exists("a/c.txt")

        presigned = service.generate_presigned_url("a/b.txt")
        assert "/media/prod/a/b.txt" in presigned.endpoint
        assert requests.get(presigned.endpoint, params=presigned.query_params, timeout=10).content == b"hi"

        assert service.delete("a/b.txt")
        assert raw.get_object(Bucket=_BUCKET, Key="other/x.txt")["Body"].read() == b"x"
    finally:
        service.close()
        _reset_bucket(moto_server)


def test_allow_unsigned_endpoint_url_fallback(moto_server: str) -> None:
    """allow_unsigned_endpoint_url enables bare endpoint URLs for public ACLs only when public_base_url is unset."""
    service = _configured_service(
        moto_server,
        allow_unsigned_endpoint_url=True,
        path_prefix="media",
    )
    try:
        service.upload("p.txt", b"x")
        assert service.get_access_url("p.txt", acl="public-read") == f"{moto_server}/{_BUCKET}/media/p.txt"
        assert service.get_preview_url("p.txt", acl="public-read") == f"{moto_server}/{_BUCKET}/media/p.txt"
        for acl in (None, "private"):
            signed = service.get_access_url("p.txt", acl=acl)
            assert signed.startswith(moto_server)
            assert "X-Amz-Expires" in signed
    finally:
        service.close()
        _reset_bucket(moto_server)

    preferred = _configured_service(
        moto_server,
        allow_unsigned_endpoint_url=True,
        public_base_url="https://assets.admonix.cloud",
        path_prefix="media",
    )
    try:
        assert preferred.get_access_url("p.txt", acl="public-read") == "https://assets.admonix.cloud/media/p.txt"
    finally:
        preferred.close()
        _reset_bucket(moto_server)


def test_public_base_url_validation_and_env_vars(monkeypatch: pytest.MonkeyPatch) -> None:
    """public_base_url is validated at configure() and env vars bind to S3StorageSettings."""
    empty = StorageService()
    backend = empty.configure(
        "s3",
        settings=S3StorageSettings(
            bucket_name=_BUCKET,
            access_key_id=_AWS_ACCESS_KEY_ID,
            secret_access_key=_AWS_SECRET_ACCESS_KEY,
            public_base_url="   ",
        ),
    )
    try:
        assert backend._public_base_url is None  # type: ignore[attr-defined]
    finally:
        empty.close()

    for bad_url in (
        "assets.admonix.cloud",
        "ftp://assets.admonix.cloud",
        "https://x.com?a=1",
        "https://x.com#frag",
        "https://x.com?",
        "https://x.com#",
        "https://x.com;p=1",
    ):
        with pytest.raises(StorageConnectionError, match="public_base_url"):
            StorageService().configure("s3", settings=S3StorageSettings(bucket_name=_BUCKET, public_base_url=bad_url))

    monkeypatch.setenv("STORAGE_S3_BUCKET_NAME", _BUCKET)
    monkeypatch.setenv("STORAGE_S3_PUBLIC_BASE_URL", "https://assets.admonix.cloud")
    monkeypatch.setenv("STORAGE_S3_ALLOW_UNSIGNED_ENDPOINT_URL", "true")
    settings = S3StorageSettings()
    assert settings.public_base_url == "https://assets.admonix.cloud"
    assert settings.allow_unsigned_endpoint_url is True


def test_resolve_key_with_and_without_path_prefix(moto_server: str) -> None:
    """resolve_key() normalizes and prepends path_prefix when configured."""
    plain = _configured_service(moto_server)
    try:
        assert plain.resolve_key("/a//b.txt") == "a/b.txt"
    finally:
        plain.close()
        _reset_bucket(moto_server)

    prefixed = _configured_service(moto_server, path_prefix="/media/prod/")
    try:
        assert prefixed.resolve_key("/a//b.txt") == "media/prod/a/b.txt"
    finally:
        prefixed.close()
        _reset_bucket(moto_server)


def test_addressing_style_and_signature_version_reach_client() -> None:
    """Settings are forwarded to botocore; virtual style puts the bucket in the unsigned endpoint URL host."""
    from bedrock.contrib.storage.backends.s3 import S3Backend

    backend = S3Backend(
        S3StorageSettings(
            bucket_name=_BUCKET,
            endpoint_url="https://s3.example.com",
            access_key_id=_AWS_ACCESS_KEY_ID,
            secret_access_key=_AWS_SECRET_ACCESS_KEY,
            addressing_style="virtual",
            signature_version="s3",
            allow_unsigned_endpoint_url=True,
        )
    )
    try:
        config = backend._client.meta.config
        assert config.s3["addressing_style"] == "virtual"
        assert config.signature_version == "s3"
        assert backend.get_access_url("k.txt", acl="public-read") == f"https://{_BUCKET}.s3.example.com/k.txt"
    finally:
        backend.close()

    with_public = S3Backend(
        S3StorageSettings(
            bucket_name=_BUCKET,
            endpoint_url="https://s3.example.com",
            access_key_id=_AWS_ACCESS_KEY_ID,
            secret_access_key=_AWS_SECRET_ACCESS_KEY,
            addressing_style="virtual",
            public_base_url="https://assets.admonix.cloud",
        )
    )
    try:
        assert with_public.get_access_url("k.txt", acl="public-read") == "https://assets.admonix.cloud/k.txt"
    finally:
        with_public.close()


def test_invalid_addressing_style_rejected() -> None:
    """Unknown addressing styles fail at settings validation."""
    with pytest.raises(ValueError):
        S3StorageSettings(bucket_name=_BUCKET, addressing_style="bogus")  # type: ignore[arg-type]

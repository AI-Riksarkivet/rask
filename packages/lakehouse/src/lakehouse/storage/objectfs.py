"""Builds Lance storage options, and reaches a root through pyarrow's filesystem.

Build the options here and nowhere else. object_store ignores an option it does not know, so a misspelled key raises nothing.
"""

from functools import partial
from typing import TYPE_CHECKING, Final

import pyarrow.fs as pafs
from pydantic import BaseModel, Field

from lakehouse.lancekit.base_refs import decoded_path
from lakehouse.process.health import Dependency
from lakehouse.storage.credential import S3KeyPair
from lakehouse.storage.options import REGION, VIRTUAL_HOSTED, StorageOptions, on_s3, s3_filesystem
from lakehouse.storage.uri import split_s3_uri


if TYPE_CHECKING:
    from collections.abc import Callable

    from lakehouse.process.own_threads import ThreadSet


def lance_storage_options(
    endpoint: str,
    key_pair: S3KeyPair | None,
    region: str,
    *,
    virtual_hosted: bool = False,
    server_side_encryption: str | None = None,
    sse_kms_key_id: str | None = None,
    sse_bucket_key_enabled: bool | None = None,
) -> StorageOptions:
    """The storage options a dataset is opened with, signed by `key_pair`.

    Plain HTTP is allowed only when `endpoint` names it. An ambient `AWS_ALLOW_HTTP` overrides that option (pylance 13.0.0),
    but not the scheme of a named endpoint.

    Args:
        endpoint: The store's address; empty for AWS's own.
        key_pair: The key pair, with its session token when it is a temporary one. `None` names the store and signs nothing.
        region: The region requests are signed for.
        virtual_hosted: Whether the bucket goes in the host name, which RustFS refuses.
        server_side_encryption: The encryption at rest to ask for.
        sse_kms_key_id: The KMS key to encrypt with.
        sse_bucket_key_enabled: Whether to use an S3 bucket key.

    Raises:
        ValueError: The encryption settings name an unknown algorithm, or a KMS key without a KMS algorithm.
    """
    options = {
        REGION: region,
        # `with_endpoint` sets it again from the endpoint's scheme.
        "allow_http": "false",
        VIRTUAL_HOSTED: str(virtual_hosted).lower(),
        **_encryption_options(server_side_encryption, sse_kms_key_id, bucket_key_enabled=sse_bucket_key_enabled),
    }
    at_aws = StorageOptions(key_pair=key_pair, options=options)
    return at_aws.with_endpoint(endpoint) if endpoint else at_aws


class StoreTimeouts(BaseModel):
    """How long one object-store request may take, and how often it is retried.

    One call takes a multiple of this, because Lance retries above the client: opening a dataset on a store that does not
    answer lists its versions six times (pylance 12.0.0), so it takes about six times `(max_retries + 1) * request_s`.
    """

    model_config = {"frozen": True}

    connect_s: float = Field(gt=0)
    request_s: float = Field(gt=0)
    max_retries: int = Field(ge=0)
    retry_window_s: int = Field(ge=0)

    def storage_options(self) -> dict[str, str]:
        """These limits as storage options, for `StorageOptions.with_options`."""
        return {
            "connect_timeout": f"{round(self.connect_s * 1000)}ms",
            "timeout": f"{round(self.request_s * 1000)}ms",  # `request_timeout` would be ignored
            "client_max_retries": str(self.max_retries),
            "client_retry_timeout": str(self.retry_window_s),
        }


#: The algorithms a warehouse may require. Lance also takes `sse-c`, which is left out because its key would travel in
#: clear in every vended credential.
_SSE_ALGORITHMS: Final = ("AES256", "aws:kms", "aws:kms:dsse")
#: The ones that take a customer key.
SSE_KMS_ALGORITHMS: Final = ("aws:kms", "aws:kms:dsse")


def _encryption_options(algorithm: str | None, kms_key_id: str | None, *, bucket_key_enabled: bool | None) -> dict[str, str]:
    """The encryption options, checked here because a wrong one would leave the data without the encryption asked for.

    Raises:
        ValueError: The algorithm is unknown, or a KMS key is named without a KMS algorithm.
    """
    if kms_key_id and algorithm not in SSE_KMS_ALGORITHMS:
        raise ValueError(
            f"aws_sse_kms_key_id requires aws_server_side_encryption to be one of {SSE_KMS_ALGORITHMS} (got {algorithm!r}) — "
            "the store would ignore the key id and encrypt with its default, so the key would appear configured and never be used"
        )
    if algorithm is not None and algorithm not in _SSE_ALGORITHMS:
        raise ValueError(
            f"aws_server_side_encryption must be one of {_SSE_ALGORITHMS} (got {algorithm!r}) — any other value is dropped and the data lands unencrypted"
        )
    options: dict[str, str] = {}
    if algorithm:
        options["aws_server_side_encryption"] = algorithm
    if kms_key_id:
        options["aws_sse_kms_key_id"] = kms_key_id
    if bucket_key_enabled is not None:
        options["aws_sse_bucket_key_enabled"] = str(bucket_key_enabled).lower()
    return options


def fs_and_base(root_uri: str, storage_options: StorageOptions) -> tuple[pafs.FileSystem, str]:
    """The filesystem that reaches `root_uri`, and its path there, with no scheme and no trailing slash.

    pyarrow's own `from_uri` is not used for S3: it would sign with the ambient credentials and follow `AWS_ENDPOINT_URL`.

    Raises:
        MissingStoreCredentialError: `root_uri` is on S3 and the options carry no whole key pair.
    """
    if on_s3(root_uri):
        fs = s3_filesystem(storage_options)
        return fs, "/".join(part for part in split_s3_uri(root_uri) if part)
    resolved, path = pafs.FileSystem.from_uri(root_uri)
    return resolved, path.rstrip("/")


def is_lance_dataset_root(uri: str, storage_options: StorageOptions) -> bool:
    """Whether a Lance dataset is at `uri`, which is to say it has a `_versions/` directory.

    Do not read this off a manifest: `BasePath.is_dataset_root` is only what the base's writer declared. A store that does not
    answer raises its error, so a caller never reads an outage as "no dataset".
    """
    fs, base = fs_and_base(uri, storage_options)
    return bool(fs.get_file_info(f"{base}/_versions").type == pafs.FileType.Directory)


def same_store_uri(reference_uri: str, stated_path: str) -> str:
    """`stated_path`, as a manifest states it, spelled as a URI in the store of `reference_uri`.

    A path with no scheme takes the reference's. Left as it is, it would be read as a local path, where no dataset is found.

    Raises:
        ValueError: `stated_path` names another scheme than the reference's.
    """
    scheme, sep, _ = reference_uri.partition("://")
    stated_scheme, stated_sep, _ = stated_path.partition("://")
    if not sep:
        if stated_sep:
            raise ValueError(f"base {stated_path!r} names a store the dataset at {reference_uri!r} does not live in")
        return stated_path
    if not stated_sep:
        return f"{scheme}://{stated_path.lstrip('/')}"
    if stated_scheme != scheme:
        raise ValueError(f"base {stated_path!r} names a store the dataset at {reference_uri!r} does not live in")
    return stated_path


def dataset_root_probe(dataset_uri: str, storage_options: StorageOptions) -> Callable[[str], bool]:
    """A check of whether a base path from the manifest of `dataset_uri` is itself a dataset.

    The check raises what `same_store_uri` and `is_lance_dataset_root` raise.
    """

    def probe(stated_path: str) -> bool:
        base = same_store_uri(dataset_uri, stated_path)
        return any(is_lance_dataset_root(spelling, storage_options) for spelling in _where_a_root_may_be(base))

    return probe


def _where_a_root_may_be(uri: str) -> list[str]:
    """`uri`, and for `s3://` also the location it percent-decodes to, which is the one pylance opens."""
    if not on_s3(uri):
        return [uri]
    opened = f"s3://{decoded_path(uri)}"
    return [uri] if opened == uri.rstrip("/") else [uri, opened]


def store_dependency(root_uri: str, options: Callable[[], StorageOptions], *, required: bool, threads: ThreadSet) -> Dependency:
    """The object store as a readiness dependency, read by looking up `root_uri` under the options in force at each read.

    The read runs on `threads`, so it does not wait behind requests that hold every thread of their pool.
    """
    return Dependency(name="store", read=partial(threads.run, _list_the_root, root_uri, options), required=required)


def _list_the_root(root_uri: str, options: Callable[[], StorageOptions]) -> None:
    """Look up `root_uri` once; blocking."""
    fs, base = fs_and_base(root_uri, options())
    fs.get_file_info(base)


__all__ = [
    "SSE_KMS_ALGORITHMS",
    "StoreTimeouts",
    "dataset_root_probe",
    "fs_and_base",
    "is_lance_dataset_root",
    "lance_storage_options",
    "same_store_uri",
    "store_dependency",
]

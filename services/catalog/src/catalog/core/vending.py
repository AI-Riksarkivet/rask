"""Short-lived S3 credentials with which a client reads or writes one table directly in the object store (ADR 0170).

The catalog exchanges its own ServiceAccount token at the store's STS, with a session policy for the one table. The
store lets the session do only what both that policy and the catalog's own allow. The catalog therefore keeps no store
key, and the caller's token is never sent to the store. In the mode `mode_b` no credential is given out, and clients
use the catalog's data endpoints.

`build_session_policy` decides what each kind of credential may do. The locations of a table's bases come from its
manifest, which a writer of the table controls, so treat them as untrusted.
"""

import hashlib
import json
import logging
import re
from collections.abc import Callable, Generator, Mapping, Sequence
from contextlib import contextmanager
from typing import TYPE_CHECKING, Final, Literal, Protocol, assert_never, cast, runtime_checkable
from urllib.parse import urlsplit

from botocore.exceptions import BotoCoreError, ClientError  # noqa: TID251 — an exchange with STS, which is no store call
from lance_namespace import InternalError, InvalidInputError, ServiceUnavailableError, TableBranchNotFoundError
from pydantic import BaseModel, ConfigDict, Field

from catalog.core.base_judge import BaseJudge, require_sanctioned_bases
from catalog.core.namespace import open_location
from catalog.core.table_objects import holds_a_version
from lakehouse.governed.machine_identity import IdentityTokenUnavailableError
from lakehouse.lancekit.base_refs import decoded_path, location_within, names_a_location, normalise
from lakehouse.lancekit.branch_layout import BRANCH_CONTAINER, BRANCH_FILE_DIRS
from lakehouse.lancekit.features import CREATE_FORMAT, BasePathRef, TableFileFormat, manifest_base_path_refs, table_file_format
from lakehouse.lancekit.table_layout import BRANCH_STAGING_GLOB, FINAL_MANIFEST_GLOB, REFS_GLOB, WRITER_PUT_GLOBS
from lakehouse.naming import PLATFORM_PREFIX
from lakehouse.problems.ns_errors import ProblemExtensions
from lakehouse.problems.outage import store_refusal
from lakehouse.records.base_registry import BaseJudgement, BaseRole, BaseStanding
from lakehouse.storage import store_session
from lakehouse.storage.credential import S3KeyPair
from lakehouse.storage.errors import StoreUnansweredError
from lakehouse.storage.objectfs import lance_storage_options, same_store_uri
from lakehouse.storage.options import StorageOptions
from lakehouse.storage.outage import reads_as_store_outage
from lakehouse.storage.store_session import IssuedSession, WebIdentity


if TYPE_CHECKING:
    import lance

log = logging.getLogger(__name__)


class _SchemaField(Protocol):
    """A `LanceField` with its `metadata`, which pylance's stub leaves out."""

    @property
    def metadata(self) -> Mapping[str, str] | None: ...

    def name(self) -> str: ...

    def id(self) -> int: ...

    def children(self) -> Sequence[_SchemaField]: ...


_VENDED_NOTHING: Final = "no credential was vended"
#: What stands in for the classified columns of a table whose refs cannot be read, so that it is held back as one with some.
_REFS_UNREADABLE: Final = ("<refs unreadable>",)

#: What a request can ask for. `build_session_policy` says what each allows.
Tier = Literal["read", "write", "maintain"]
#: A tier, or `probe`, with which the catalog tests a warehouse's bucket. No request can ask for a probe.
SessionTier = Tier | Literal["probe"]


def requested_tier(query: Mapping[str, str]) -> Tier | None:
    """The tier in a request's query, `read` where it has none, or `None` where the value is not a tier."""
    match query.get("tier", "read"):
        case "read":
            return "read"
        case "write":
            return "write"
        case "maintain":
            return "maintain"
        case _:
            return None


VendingMode = Literal["mode_b", "web_identity"]


class EncryptionAtRest(BaseModel):
    """The server-side encryption that a client must ask for in its writes. Empty means the bucket's own default.

    It is part of the client's storage options, because the catalog does not see a direct write.
    """

    algorithm: str | None = None
    kms_key_id: str | None = None
    bucket_key_enabled: bool | None = None


class VendedSession(BaseModel):
    """A credential for one table, with what a client needs to use it."""

    model_config = ConfigDict(frozen=True)

    key_pair: S3KeyPair
    #: The store's address, or `None` for AWS.
    endpoint: str | None
    region: str
    encryption: EncryptionAtRest = Field(default_factory=EncryptionAtRest)
    #: When the credential stops working, in milliseconds since the epoch.
    expires_at_millis: int

    def as_storage_options(self) -> StorageOptions:
        """The storage options for Lance, with the secrets still masked until `StorageOptions.in_clear`.

        Raises:
            ValueError: The store would ignore this combination of encryption settings.
        """
        return _client_options(self.endpoint, self.region, self.encryption, key_pair=self.key_pair)


def _client_options(endpoint: str | None, region: str, encryption: EncryptionAtRest, *, key_pair: S3KeyPair | None) -> StorageOptions:
    """The storage options that a client reaches the store with, signed by `key_pair` if there is one.

    Raises:
        ValueError: The store would ignore this combination of encryption settings.
    """
    return lance_storage_options(
        endpoint or "",
        key_pair,
        region,
        server_side_encryption=encryption.algorithm,
        sse_kms_key_id=encryption.kms_key_id,
        sse_bucket_key_enabled=encryption.bucket_key_enabled,
    )


def _policy_path(uri: str, what: str) -> str:
    """The decoded `<bucket>/<key>` of an S3 location, for use in a policy.

    Raises:
        ValueError: It is not an S3 location, or its key has IAM policy syntax in it.
    """
    bucket, key = split_s3_location(uri)
    _reject_iam_policy_syntax(what, key)
    key = key.strip("/")
    return f"{bucket}/{key}" if key else bucket


class ReclaimScope(BaseModel):
    """The places that the purge of one dropped table may list and delete in.

    The caller must have checked that the table's deadline has passed and that no live table is there
    (`catalog.services.trash_reclaim`).
    """

    model_config = ConfigDict(frozen=True)

    location: str
    #: The table's own data directories outside its location.
    data_directories: tuple[str, ...] = ()

    def policy(self) -> dict[str, object]:
        """The session policy for the purge. It covers each place both as written and decoded.

        Raises:
            ValueError: A place is not an S3 location, is a whole bucket, or has IAM policy syntax in it.
        """
        places = [self.location, *self.data_directories]
        paths = sorted({path for place in places for path in (_policy_path(place, "location"), normalise(place).rstrip("/"))})
        listings: dict[str, list[str]] = {}
        for path in paths:
            bucket, _, key = path.partition("/")
            if not key:
                raise ValueError(f"the place {path!r} names a whole bucket, so a reclaim session would delete every table in it")
            listings.setdefault(bucket, []).extend([f"{key}/", f"{key}/*"])
        statements: list[dict[str, object]] = [
            {
                "Sid": f"ListPlaces{n}",
                "Effect": "Allow",
                "Action": ["s3:ListBucket"],
                "Resource": f"arn:aws:s3:::{bucket}",
                "Condition": {"StringLike": {"s3:prefix": prefixes}},
            }
            for n, (bucket, prefixes) in enumerate(sorted(listings.items()))
        ]
        statements.append({"Sid": "DeletePlaces", "Effect": "Allow", "Action": ["s3:DeleteObject"], "Resource": [f"arn:aws:s3:::{path}/*" for path in paths]})
        return {"Version": "2012-10-17", "Statement": statements}


@runtime_checkable
class CredentialVendor(Protocol):
    """Gives out credentials for one table at a time."""

    def vend(
        self,
        *,
        table_location: str,
        tier: SessionTier,
        session_name: str,
        bases: Sequence[str] = (),
        data_directories: Sequence[str] = (),
        branch: str = "",
    ) -> VendedSession | None:
        """Return a credential for a table, or `None` where clients have to use the catalog's data endpoints.

        Args:
            table_location: The table's location.
            tier: What the credential may do.
            session_name: The name of the session in the store's own log (`role_session_name`).
            bases: The table's bases outside its location that the credential may read (`require_vendable_bases`).
            data_directories: Those of the bases that belong to the table alone.
            branch: The only branch that the credential may write, or empty for the whole table.
        """
        ...

    def vend_reclaim(self, scope: ReclaimScope, *, session_name: str) -> VendedSession | None:
        """Return a credential that can delete what `scope` names, or `None` where no credentials are given out."""
        ...

    def policy_characters(self, *, table_location: str, tier: SessionTier, bases: Sequence[str] = (), data_directories: Sequence[str] = ()) -> int | None:
        """How long the policy is that `vend` would send for a whole table, or `None` where no credentials are given out.

        `vend` refuses a policy of more than `SESSION_POLICY_LIMIT` characters. Nothing is asked of the store here.
        """
        ...

    def store_options(self) -> StorageOptions | None:
        """How a client reaches the store, without a key, or `None` where no credentials are given out."""
        ...


def split_s3_location(location: str) -> tuple[str, str]:
    """Split an S3 location into its bucket and its decoded key.

    A location can be percent-encoded, while the store's keys are not. A policy with the encoded key matches nothing.

    Raises:
        ValueError: The location has no bucket.
    """
    if not urlsplit(location).netloc:
        raise ValueError(f"location has no bucket: {location!r}")
    bucket, _, prefix = decoded_path(location).partition("/")
    return bucket, prefix


_READ_ACTIONS = ("s3:GetObject",)
_APPEND_ACTIONS = ("s3:PutObject", "s3:AbortMultipartUpload")
_MAINTAIN_ACTIONS = ("s3:GetObject", "s3:DeleteObject")
_PROBE_ACTIONS = ("s3:GetObject", "s3:PutObject", "s3:DeleteObject", "s3:AbortMultipartUpload")
#: What a credential for a whole table may do with every object under its location. `_tier_statements` adds the rest.
_TABLE_OBJECT_ACTIONS: Final[frozendict[SessionTier, tuple[str, ...]]] = frozendict(
    {
        "read": _READ_ACTIONS,
        "write": _READ_ACTIONS,
        "maintain": _MAINTAIN_ACTIONS,
        "probe": _PROBE_ACTIONS,
    }
)
#: S3 needs `kms:Decrypt` to read an encrypted object, and both actions to write one with a multipart upload.
_KMS_READ_ACTIONS = ("kms:Decrypt",)
_KMS_WRITE_ACTIONS = ("kms:Decrypt", "kms:GenerateDataKey")
#: The tiers that may write objects.
_PUTTING_TIERS: Final = frozenset({"write", "probe"})

#: The longest session policy that STS takes: 2,048 characters on AWS, and 2,048 bytes on RustFS.
SESSION_POLICY_LIMIT: Final = 2048


class SessionPolicyTooLongError(ProblemExtensions, InternalError):
    """STS would refuse the session policy, because the table's location, bases or KMS key are too long.

    The caller learns the cause from the class name and the extensions, since the detail of a 5xx is not sent.
    """

    def __init__(self, message: str, *, characters: int) -> None:
        super().__init__(message)
        self.extensions = {"session_policy_characters": characters, "session_policy_limit": SESSION_POLICY_LIMIT}


#: The characters that AWS refuses in a session's name.
_SESSION_NAME_UNSAFE: Final = re.compile(r"[^A-Za-z0-9_+=,.@-]")
_SESSION_NAME_MAX: Final = 64


#: How many characters of the subject's SHA-256 a session's name ends with.
_SESSION_NAME_DIGEST: Final = 8


def role_session_name(subject: str) -> str:
    """The name that the store's own log has for a session, from the subject it was given to.

    It is the subject with unsafe characters replaced and cut to length, and a digest that tells apart the subjects
    that are the same after that.
    """
    readable = _SESSION_NAME_UNSAFE.sub("-", subject)[: _SESSION_NAME_MAX - _SESSION_NAME_DIGEST - 1]
    return f"{readable}-{hashlib.sha256(subject.encode()).hexdigest()[:_SESSION_NAME_DIGEST]}"


#: What IAM does not take literally in a policy's resources and conditions. `*` and `?` match other names, so a table at
#: `foo*` would open `foobar` too, and `${` begins a variable. No value with one of these may get into a policy.
IAM_POLICY_SYNTAX: Final = ("*", "?", "${")


def held_iam_policy_syntax(value: str) -> list[str]:
    """The parts of `IAM_POLICY_SYNTAX` that are in a value."""
    return [token for token in IAM_POLICY_SYNTAX if token in value]


def _reject_iam_policy_syntax(what: str, value: str) -> None:
    """Raise `ValueError` for a value with IAM policy syntax in it. For a table's location that is a fault of ours."""
    if held := held_iam_policy_syntax(value):
        raise ValueError(f"{what} {value!r} holds IAM policy syntax {held}; it would widen or redirect the vended policy")


def _reject_a_base_that_is_not_a_location(base: str, base_prefix: str) -> None:
    """Raise `ValueError` for a base that is a whole bucket, or whose path has a `..` or an empty segment.

    A writer of the table chooses its bases. A bucket would open every table in it, and `<table>/../other` begins like
    the table's own location without being inside it.
    """
    if not base_prefix:
        raise ValueError(
            f"base path {base!r} names a bucket root, so granting it would widen this credential to the whole bucket; "
            f"a base points at a dataset root or a file directory, never at a bucket"
        )
    if not names_a_location(base):
        raise ValueError(f"base path {base!r} names no location (a '..' or empty segment); no location the catalog vends is spelled so")


def _location_within(outer: tuple[str, str], inner: tuple[str, str]) -> bool:
    """Whether a location is another one or beneath it. Both are a bucket and a key.

    The comparison ends at a `/`, so that a writer cannot pass off `t-other` as part of `t`.
    """
    outer_bucket, outer_prefix = outer
    inner_bucket, inner_prefix = inner
    if inner_bucket != outer_bucket:
        return False
    stem = outer_prefix.rstrip("/")
    if not stem:
        return True
    return inner_prefix == stem or inner_prefix.startswith(f"{stem}/")


def _base_is_sanctioned(base: tuple[str, str], table: tuple[str, str], sanctioned_bases: Sequence[str]) -> bool:
    """Whether a credential for the table may read this base.

    It may where the base is inside the table's own location, or beneath a place that the operator allows
    (`LANCE_MULTIBASE_DATA_BASES`).
    """
    if _location_within(table, base):
        return True
    return any(_location_strictly_within(split_s3_location(entry), base) for entry in sanctioned_bases)


def _location_strictly_within(outer: tuple[str, str], inner: tuple[str, str]) -> bool:
    """Whether a location is beneath another one. An allowed place itself holds the files of many tables."""
    return _location_within(outer, inner) and inner[1].rstrip("/") != outer[1].rstrip("/")


def unsanctioned_bases(table_location: str, bases: Sequence[str], sanctioned_bases: Sequence[str] = ()) -> tuple[str, ...]:
    """The bases of a table that a credential for it could not read.

    Where there is one, give out no credential: the client could not read all of the table with it. The answer has to
    match what `build_session_policy` allows.
    """
    return tuple(base for base in bases if not _covered(table_location, base, sanctioned_bases))


def _covered(table_location: str, base: str, sanctioned_bases: Sequence[str]) -> bool:
    """Whether a credential for the table could read this base. One inside the table's location is always readable."""
    if location_within(table_location, base):
        return True
    if held_iam_policy_syntax(base) or not names_a_location(base):
        return False
    try:
        return _base_is_sanctioned(split_s3_location(base), split_s3_location(table_location), sanctioned_bases)
    except ValueError:
        return False


#: The key in a Lance field's metadata that marks the column as classified. No credential is given out for a table that
#: has such a column.
CLASSIFICATION_KEY: Final = "rask.classification"


def labelled_fields(dataset: lance.LanceDataset) -> dict[int, tuple[str, dict[str, str]]]:
    """The path and the `rask.*` metadata of each field that has any, by its Lance field id, nested fields included.

    A rename keeps a field's id and metadata. A change of its type gives it a new id and no metadata (pylance 13.0.0).

    Raises:
        OSError: The dataset's schema could not be read.
    """
    found: dict[int, tuple[str, dict[str, str]]] = {}

    def walk(field: _SchemaField, prefix: str) -> None:
        path = f"{prefix}{field.name()}"
        governed = {str(key): str(value) for key, value in (field.metadata or {}).items() if str(key).startswith(PLATFORM_PREFIX)}
        if governed:
            found[int(field.id())] = (path, governed)
        for child in field.children():
            walk(child, f"{path}.")

    for field in cast("Sequence[_SchemaField]", dataset.lance_schema.fields()):  # the stub's field has no `metadata`
        walk(field, "")
    return found


def classified_columns(dataset: lance.LanceDataset) -> tuple[str, ...]:
    """The paths of the classified columns at this version of the dataset, nested ones included.

    Raises:
        OSError: The schema could not be read. Do not take that to mean that nothing is classified.
    """
    return tuple(sorted(path for path, governed in labelled_fields(dataset).values() if CLASSIFICATION_KEY in governed))


def classified_in_any_ref(main: lance.LanceDataset, branches: Sequence[str], *, opened: Mapping[str, lance.LanceDataset]) -> tuple[str, ...]:
    """The classified columns on main and on every branch, the latter as `<branch>:<path>`.

    All of them count, because a credential for one branch can read the files of all. A branch that cannot be read is
    returned as `<branch>:<unreadable>`, and main as `<main schema unreadable>` alone, so that it holds a credential back too.

    Args:
        main: The table, opened on main.
        branches: Every branch the table has.
        opened: The branches among them that are open already.
    """
    try:
        found = set(classified_columns(main))
    except AttributeError, ValueError, OSError, RuntimeError:
        log.warning("vend_main_schema_unreadable", exc_info=True)
        return ("<main schema unreadable>",)
    for name in branches:
        try:
            ref = opened[name] if name in opened else main.checkout_version((name, None))
            found.update(f"{name}:{path}" for path in classified_columns(ref))
        except AttributeError, ValueError, OSError:
            log.warning("vend_branch_schema_unreadable", extra={"branch": name}, exc_info=True)
            found.add(f"{name}:<unreadable>")
    return tuple(sorted(found))


class VendFacts(BaseModel):
    """What has to be known about a table, or one branch of it, before a credential is given out."""

    #: The version that a writer appends to. It is 0 for a table with no version yet.
    read_version: int = 0
    #: The bases as the manifest spells them.
    bases: list[BasePathRef] = Field(default_factory=list)
    #: The same bases, in the same order, as URIs.
    base_uris: tuple[str, ...] = ()
    #: The classified columns on any branch.
    classified: tuple[str, ...] = ()
    #: The format that a writer's files must have.
    file_format: TableFileFormat = CREATE_FORMAT


def dataset_facts(location: str, storage_options: StorageOptions, *, branch: str = "") -> VendFacts:
    """Read what a credential for a table, or for one of its branches, depends on.

    Name the branch that the credential is for, since a branch has bases of its own. A table with no version yet gets
    the defaults.

    Raises:
        TableBranchNotFoundError: The table has no such branch, or no version yet.
        ServiceUnavailableError: The object store did not answer, or the table's bases could not be read.
        InternalError: The table has a version that cannot be opened, or the branches cannot be read to find the one named.
    """
    main = _open_vended_main(location, storage_options)
    if main is None:
        if branch:
            raise _no_such_branch(branch)
        return VendFacts()
    try:
        branches = list(main.branches.list())
    except (AttributeError, ValueError, OSError, RuntimeError) as exc:
        # pylance 13.0.0 raises RuntimeError for a branch file that it cannot parse.
        log.warning("vend_refs_unreadable", extra={"location": location, "branch": branch}, exc_info=True)
        if branch:
            raise store_refusal(exc, reading="listing the table's branches", so=_VENDED_NOTHING) from exc
        branches = None
    if branch and branch not in (branches or ()):
        raise _no_such_branch(branch)
    ds = _open_vended_branch(main, branch, location=location) if branch else main
    try:
        refs = manifest_base_path_refs(ds)
        uris = tuple(same_store_uri(location, ref.path) for ref in refs)
    except Exception as exc:
        log.warning("vend_base_paths_unreadable", extra={"location": location, "branch": branch}, exc_info=True)
        raise ServiceUnavailableError("the table's declared bases could not be read, so no credential was vended for it") from exc
    return VendFacts(
        read_version=int(ds.version),
        bases=refs,
        base_uris=uris,
        classified=_REFS_UNREADABLE if branches is None else classified_in_any_ref(main, branches, opened={branch: ds}),
        file_format=table_file_format(ds),
    )


def _no_such_branch(branch: str) -> TableBranchNotFoundError:
    return TableBranchNotFoundError(f"branch {branch!r} not found on this table")


def _open_vended_main(location: str, storage_options: StorageOptions) -> lance.LanceDataset | None:
    """Open the table on main. `None` where it has no version yet, which only the storage can tell.

    A failed open alone must not count as that, or a table with classified columns could look like an empty one.

    Raises:
        ServiceUnavailableError: The object store did not answer.
        InternalError: The table has a version that cannot be opened.
    """
    try:
        return open_location(location, storage_options)
    except (ValueError, OSError) as exc:
        failed = exc
    if reads_as_store_outage(failed):
        raise store_refusal(failed, reading="opening the table", so=_VENDED_NOTHING) from failed
    try:
        declared = not holds_a_version(location, storage_options)
    except (ValueError, OSError) as exc:
        raise store_refusal(exc, reading="listing the table's committed versions", so=_VENDED_NOTHING) from exc
    if declared:
        return None
    log.warning("vend_open_failed", extra={"location": location, "error": str(failed)[:300]})
    raise store_refusal(failed, reading="opening the table's committed version", so=_VENDED_NOTHING) from failed


def _open_vended_branch(main: lance.LanceDataset, branch: str, *, location: str) -> lance.LanceDataset:
    """Open a branch that the table lists.

    Raises:
        ServiceUnavailableError: The object store did not answer.
        InternalError: The branch cannot be opened.
    """
    try:
        return main.checkout_version((branch, None))
    except (ValueError, OSError) as exc:
        log.warning("vend_open_failed", extra={"location": location, "branch": branch, "error": str(exc)[:300]})
        raise store_refusal(exc, reading="opening the branch", so=_VENDED_NOTHING) from exc


class VendableBases(BaseModel):
    """The bases that a credential for a table may read."""

    model_config = ConfigDict(frozen=True)

    bases: tuple[str, ...] = ()
    #: Those that belong to this table alone, so that maintenance may delete in them.
    data_directories: tuple[str, ...] = ()


def require_vendable_bases(location: str, facts: VendFacts, judge: BaseJudge) -> VendableBases:
    """Return the bases that a credential may read, and refuse a table with one that the catalog has not recorded.

    A writer who adds another table's location as a base would otherwise get a credential for that table's files.

    A base for external blobs is allowed on the table but left out here. It can hold the objects of other tenants, and a
    credential would open all of them. Clients read those blobs through the catalog.

    Raises:
        InvalidTableStateError: The table has a base that is not in its record.
        ServiceUnavailableError: The table's record could not be read.
    """
    judged = list(zip(facts.base_uris, require_sanctioned_bases(location, facts.bases, judge=judge), strict=True))
    return VendableBases(
        bases=tuple(uri for uri, judgement in judged if not _is_pointer_base(judgement)),
        data_directories=tuple(uri for uri, judgement in judged if _is_own_data_directory(judgement)),
    )


def _is_own_data_directory(judgement: BaseJudgement) -> bool:
    return (
        judgement.standing is BaseStanding.RECORDED
        and judgement.entry is not None
        and judgement.entry.role is BaseRole.DATA
        and not judgement.entry.is_dataset_root
    )


def _is_pointer_base(judgement: BaseJudgement) -> bool:
    if judgement.standing is BaseStanding.CONFIGURED:
        return True
    return judgement.entry is not None and judgement.entry.role is BaseRole.EXTERNAL_BLOB


def build_session_policy(
    bucket: str,
    prefix: str,
    tier: SessionTier,
    *,
    bases: Sequence[str] = (),
    sanctioned_bases: Sequence[str] = (),
    data_directories: Sequence[str] = (),
    branch: str = "",
    kms_key: str | None = None,
) -> dict[str, object]:
    """Write the session policy for a credential on one table.

    Every tier can list and read the whole table. Beyond that:

    * `write` can put what a commit is made of: data, transaction, deletion and index files, and a staged manifest. It
      can never put a final manifest or anything under `_refs/`, because it could then commit, or move a tag or a
      branch, without the catalog. For the whole table it can do the same on every branch, since a stock client opens a
      branch with the table's own credential.
    * `maintain` can delete, but not put, and never deletes under `_refs/`, because a tag there may keep a version.
    * `probe` can read, put and delete everything under the prefix, where there must be no table.

    With a branch named, `write` and `maintain` change only that branch's own directories. The rest stays readable,
    because a branch uses files of its parent.

    A policy cannot refuse a put over an existing object, so a writer can overwrite a committed data file.

    Args:
        bucket: The table's bucket.
        prefix: The table's decoded key.
        tier: What the credential may do.
        bases: The table's bases outside its location, which every tier may read. One that is not allowed is left out
            with a warning, so that a writer cannot make the table unusable with it.
        sanctioned_bases: The places that the operator allows bases beneath. Without any, only bases inside the table's
            location are allowed.
        data_directories: Those of the bases in which `maintain` for the whole table may delete too. Lance's cleanup does
            not reach them.
        branch: The branch to limit the credential to.
        kms_key: The ARN of the key that objects are encrypted with. It can be used only through S3.

    Raises:
        InvalidInputError: The branch's name has IAM policy syntax or a `..` segment in it.
        ValueError: The prefix has IAM policy syntax in it, or a base is a whole bucket or no proper location.
    """
    _reject_iam_policy_syntax("prefix", prefix)
    prefix = prefix.rstrip("/")
    branch = branch.strip("/")
    _refuse_an_unnameable_branch(branch)
    root = f"{bucket}/{prefix}" if prefix else bucket
    obj_actions = list(_READ_ACTIONS if branch else _TABLE_OBJECT_ACTIONS[tier])
    list_prefixes = [f"{prefix}/*"] if prefix else ["*"]
    obj_resource = f"arn:aws:s3:::{root}/*"
    statements: list[dict[str, object]] = [
        {
            "Sid": "ListTablePrefix",
            "Effect": "Allow",
            "Action": ["s3:ListBucket"],
            "Resource": f"arn:aws:s3:::{bucket}",
            "Condition": {"StringLike": {"s3:prefix": list_prefixes}},
        },
        {
            "Sid": "TableObjects",
            "Effect": "Allow",
            "Action": obj_actions,
            "Resource": obj_resource,
        },
    ]
    # Never allow writes to `tree/<branch>/*` as a whole: the files of branch `a/b` are in there for branch `a`.
    ref_root = f"{root}/{BRANCH_CONTAINER}/{branch}" if branch else root
    scope = _Scope(bucket=bucket, prefix=prefix, root=root, ref_root=ref_root, tier=tier, branch=branch)
    statements.extend(_tier_statements(scope))
    if kms_key:
        statements.append(
            {
                "Sid": "KmsAccess",
                "Effect": "Allow",
                "Action": list(_KMS_WRITE_ACTIONS if tier in _PUTTING_TIERS else _KMS_READ_ACTIONS),
                "Resource": kms_key,
                # Whoever has the credential cannot use the key by calling KMS directly.
                "Condition": {"StringLike": {"kms:ViaService": "s3.*"}},
            }
        )
    statements.extend(_base_statements(bases, scope=scope, data_directories=data_directories, sanctioned_bases=sanctioned_bases))
    return {"Version": "2012-10-17", "Statement": statements}


def _refuse_an_unnameable_branch(branch: str) -> None:
    """Raise `InvalidInputError` for a branch name that would open anything outside the branch."""
    if not branch:
        return
    if held := held_iam_policy_syntax(branch):
        raise InvalidInputError(f"branch {branch!r} holds IAM policy syntax {held}, which a vended policy cannot name")
    if ".." in branch.split("/"):
        raise InvalidInputError(f"branch {branch!r} may not traverse out of the table's prefix")


class _Scope(BaseModel):
    """What a session policy is written for."""

    model_config = ConfigDict(frozen=True)

    bucket: str
    prefix: str
    #: The table's bucket and key.
    root: str
    #: The same for the branch, or the table's own without one.
    ref_root: str
    tier: SessionTier
    branch: str


def _tier_statements(scope: _Scope) -> list[dict[str, object]]:
    """The statements that a tier has beyond the ones for the table's own objects."""
    tier, root, ref_root, branch = scope.tier, scope.root, scope.ref_root, scope.branch
    statements: list[dict[str, object]] = []
    if tier == "write":
        # The Deny is needed: the pattern for staged manifests also matches `<n>.manifest-<uuid>.manifest`, which Lance
        # reads as a final one.
        staged = [f"arn:aws:s3:::{ref_root}/{glob}" for glob in WRITER_PUT_GLOBS]
        statements.append(
            {
                "Sid": "StagedCommit",
                "Effect": "Allow",
                "Action": list(_APPEND_ACTIONS),
                "Resource": staged if branch else [*staged, f"arn:aws:s3:::{root}/{BRANCH_STAGING_GLOB}"],
            }
        )
        statements.append(
            {"Sid": "NeverAFinalManifest", "Effect": "Deny", "Action": ["s3:PutObject"], "Resource": f"arn:aws:s3:::{ref_root}/{FINAL_MANIFEST_GLOB}"}
        )
    elif tier == "maintain" and branch:
        statements.append(
            {
                "Sid": "BranchObjects",
                "Effect": "Allow",
                "Action": list(_MAINTAIN_ACTIONS),
                "Resource": [f"arn:aws:s3:::{ref_root}/{directory}/*" for directory in BRANCH_FILE_DIRS],
            }
        )
    elif tier == "maintain":
        statements.append({"Sid": "NeverARef", "Effect": "Deny", "Action": ["s3:DeleteObject"], "Resource": f"arn:aws:s3:::{root}/{REFS_GLOB}"})
    return statements


def _base_statements(bases: Sequence[str], *, scope: _Scope, data_directories: Sequence[str], sanctioned_bases: Sequence[str]) -> list[dict[str, object]]:
    """The statements for the bases that are allowed, two for each. The others are logged and left out."""
    bucket, prefix, tier, branch = scope.bucket, scope.prefix, scope.tier, scope.branch
    statements: list[dict[str, object]] = []
    n = 0
    for base in bases:
        if held_iam_policy_syntax(base):
            log.warning("vend_base_path_iam_policy_syntax", extra={"base": base, "table_bucket": bucket, "table_prefix": prefix})
            continue
        base_bucket, base_prefix = split_s3_location(base)
        base_prefix = base_prefix.rstrip("/")
        _reject_a_base_that_is_not_a_location(base, base_prefix)
        if not _base_is_sanctioned((base_bucket, base_prefix), (bucket, prefix), sanctioned_bases):
            # The client will only see the store refuse a read, so the warning is where the cause can be found.
            log.warning(
                "vend_base_path_unsanctioned",
                extra={"base": base, "table_bucket": bucket, "table_prefix": prefix, "sanctioned_count": len(sanctioned_bases)},
            )
            continue
        statements.append(
            {
                "Sid": f"ListBase{n}",
                "Effect": "Allow",
                "Action": ["s3:ListBucket"],
                "Resource": f"arn:aws:s3:::{base_bucket}",
                "Condition": {"StringLike": {"s3:prefix": [f"{base_prefix}/*"] if base_prefix else ["*"]}},
            }
        )
        reclaimed_here = tier == "maintain" and not branch and base in data_directories
        statements.append(
            {
                "Sid": f"BaseObjects{n}",
                "Effect": "Allow",
                "Action": list(_MAINTAIN_ACTIONS if reclaimed_here else _READ_ACTIONS),
                "Resource": f"arn:aws:s3:::{base_bucket}/{base_prefix}/*" if base_prefix else f"arn:aws:s3:::{base_bucket}/*",
            }
        )
        n += 1
    return statements


def vend_or_refuse(
    vendor: CredentialVendor,
    *,
    table_location: str,
    tier: Tier,
    session_name: str,
    bases: Sequence[str],
    data_directories: Sequence[str] = (),
    branch: str = "",
) -> VendedSession | None:
    """Call `CredentialVendor.vend` and raise its failures as errors that a client understands.

    Raises:
        ServiceUnavailableError: The catalog's token could not be read, or the store refused the exchange or could not
            be reached.
        SessionPolicyTooLongError: The table's location, bases or KMS key are too long.
    """
    with _exchange_failures_as_unavailable(table_location):
        return vendor.vend(table_location=table_location, tier=tier, session_name=session_name, bases=bases, data_directories=data_directories, branch=branch)


def reclaim_or_refuse(vendor: CredentialVendor, scope: ReclaimScope, *, session_name: str) -> VendedSession | None:
    """Call `CredentialVendor.vend_reclaim` and raise its failures as `vend_or_refuse` does.

    Raises:
        ServiceUnavailableError: The catalog's token could not be read, or the store refused the exchange or could not
            be reached.
        SessionPolicyTooLongError: The table's location or data directories are too long.
    """
    with _exchange_failures_as_unavailable(scope.location):
        return vendor.vend_reclaim(scope, session_name=session_name)


@contextmanager
def _exchange_failures_as_unavailable(vended_for: str) -> Generator[None]:
    """Raise a failed exchange as a 503. The token is the catalog's, so a 401 would send the caller to log in for nothing."""
    try:
        yield
    except IdentityTokenUnavailableError as exc:
        raise ServiceUnavailableError("the catalog's projected token could not be read, so no credential was vended") from exc
    except ClientError as exc:
        log.warning("vend_exchange_refused", extra={"code": exc.response.get("Error", {}).get("Code"), "location": vended_for})
        raise ServiceUnavailableError("the object store refused the catalog's credential exchange") from exc
    except (BotoCoreError, StoreUnansweredError) as exc:
        raise ServiceUnavailableError("credential vending backend unavailable") from exc


class ModeBVendor:
    """Gives out no credentials. Maintenance then cannot delete the bytes of dropped tables."""

    def vend_reclaim(self, scope: ReclaimScope, *, session_name: str) -> VendedSession | None:  # noqa: ARG002
        """Return `None`."""
        return None

    def policy_characters(
        self,
        *,
        table_location: str,  # noqa: ARG002
        tier: SessionTier,  # noqa: ARG002
        bases: Sequence[str] = (),  # noqa: ARG002
        data_directories: Sequence[str] = (),  # noqa: ARG002
    ) -> int | None:
        """Return `None`."""
        return None

    def vend(
        self,
        *,
        table_location: str,  # noqa: ARG002
        tier: SessionTier,  # noqa: ARG002
        session_name: str,  # noqa: ARG002
        bases: Sequence[str] = (),  # noqa: ARG002
        data_directories: Sequence[str] = (),  # noqa: ARG002
        branch: str = "",  # noqa: ARG002
    ) -> VendedSession | None:
        return None

    def store_options(self) -> StorageOptions | None:
        """Return `None`: the catalog's own address for the store may be one that no client can reach."""
        return None


def _as_sent(policy: dict[str, object]) -> str:
    """The policy as text without padding, which would count towards `SESSION_POLICY_LIMIT`."""
    return json.dumps(policy, separators=(",", ":"))


class WebIdentityVendor:
    """Exchanges the catalog's own token at the store's STS (`AssumeRoleWithWebIdentity`), once for each credential."""

    def __init__(
        self,
        *,
        identity: WebIdentity,
        store_endpoint: str | None = None,
        ttl_seconds: int = 900,
        encryption: EncryptionAtRest | None = None,
        sanctioned_bases: Sequence[str] = (),
        exchange: Callable[..., IssuedSession] = store_session.exchange,
    ) -> None:
        self._encryption = encryption or EncryptionAtRest()
        self._sanctioned_bases = tuple(sanctioned_bases)
        self._identity = identity
        # Clients outside the cluster may need another address than the one the catalog reaches STS at.
        self._store_endpoint = identity.endpoint if store_endpoint is None else store_endpoint
        # Built here so that encryption settings the store would ignore fail the start instead of every describe.
        self._store_options = _client_options(self._store_endpoint, identity.region, self._encryption, key_pair=None)
        self._ttl = ttl_seconds
        self._exchange = exchange

    def vend(
        self,
        *,
        table_location: str,
        tier: SessionTier,
        session_name: str,
        bases: Sequence[str] = (),
        data_directories: Sequence[str] = (),
        branch: str = "",
    ) -> VendedSession | None:
        policy = self._table_policy(table_location, tier, bases=bases, data_directories=data_directories, branch=branch)
        return self._session(policy, session_name=session_name, policy_of=f"the {tier} session policy for {table_location}")

    def vend_reclaim(self, scope: ReclaimScope, *, session_name: str) -> VendedSession | None:
        """Return a credential that can delete what `scope` names.

        Raises:
            SessionPolicyTooLongError: STS would refuse the policy.
            IdentityTokenUnavailableError: The catalog's token could not be read.
            botocore.exceptions.ClientError: The store refused the exchange.
            StoreUnansweredError: The store's answer holds no session that can be read.
        """
        return self._session(scope.policy(), session_name=session_name, policy_of=f"the reclaim session policy for {scope.location}")

    def policy_characters(self, *, table_location: str, tier: SessionTier, bases: Sequence[str] = (), data_directories: Sequence[str] = ()) -> int | None:
        """Return the length of the policy that `vend` would send for the whole table."""
        return len(_as_sent(self._table_policy(table_location, tier, bases=bases, data_directories=data_directories)))

    def store_options(self) -> StorageOptions | None:
        """Return the options of every credential given out here, without the key."""
        return self._store_options

    def _table_policy(
        self, table_location: str, tier: SessionTier, *, bases: Sequence[str], data_directories: Sequence[str], branch: str = ""
    ) -> dict[str, object]:
        bucket, prefix = split_s3_location(table_location)
        return build_session_policy(
            bucket,
            prefix,
            tier,
            bases=bases,
            sanctioned_bases=self._sanctioned_bases,
            data_directories=data_directories,
            branch=branch,
            kms_key=self._encryption.kms_key_id,
        )

    def _session(self, policy: dict[str, object], *, session_name: str, policy_of: str) -> VendedSession:
        """Exchange the token under a policy."""
        text = _as_sent(policy)
        if len(text) > SESSION_POLICY_LIMIT:
            # The store's own refusal would look like an outage to the caller, who would retry for nothing.
            raise SessionPolicyTooLongError(
                f"{policy_of} is {len(text)} characters, past the {SESSION_POLICY_LIMIT:,} STS accepts: "
                "the locations, bases or KMS key it names are too long for a direct credential",
                characters=len(text),
            )
        issued = self._exchange(self._identity, session_name=session_name, duration_seconds=self._ttl, policy=text)
        return VendedSession(
            key_pair=issued.key_pair,
            endpoint=self._store_endpoint or None,
            region=self._identity.region,
            encryption=self._encryption,
            expires_at_millis=int(issued.expiration.timestamp() * 1000),
        )


def make_vendor(
    mode: VendingMode,
    *,
    identity: WebIdentity | None = None,
    store_endpoint: str | None = None,
    ttl_seconds: int = 900,
    encryption: EncryptionAtRest | None = None,
    sanctioned_bases: Sequence[str] = (),
) -> CredentialVendor:
    """Build the vendor for a mode.

    Raises:
        ValueError: The mode is `web_identity` and there is no identity, or the store would ignore the encryption settings.
    """
    if mode == "mode_b":
        return ModeBVendor()
    if mode == "web_identity":
        if identity is None:
            raise ValueError("web_identity vending exchanges the catalog's own token, and this catalog holds none")
        return WebIdentityVendor(
            identity=identity, store_endpoint=store_endpoint, ttl_seconds=ttl_seconds, encryption=encryption, sanctioned_bases=sanctioned_bases
        )
    assert_never(mode)

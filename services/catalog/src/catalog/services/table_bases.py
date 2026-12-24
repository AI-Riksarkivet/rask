"""Which bases a created or registered table may declare, and where a table may be registered.

No table's location may equal, contain or lie in another table's, the namespace root or a control prefix. A write
credential covers the table's whole prefix, so a table registered at `.` would be given the bucket, and the `dir` backend
accepts such a location (pylance 12.0.0).
"""

import json
import logging
import math
from collections.abc import Callable, Sequence
from functools import partial
from typing import Final, cast
from uuid import UUID

import pyarrow as pa
from lance_namespace import (
    ConcurrentModificationError,
    DescribeTableRequest,
    DescribeTableResponse,
    InternalError,
    InvalidInputError,
    LanceNamespace,
    LanceNamespaceError,
    PermissionDeniedError,
    ServiceUnavailableError,
    UnsupportedOperationError,
)
from pydantic import BaseModel, ConfigDict, Field, SkipValidation

from catalog.core import blobs, formats, native, vending
from catalog.core.base_judge import BaseJudge, GovernedStorage
from catalog.core.identifiers import is_spelled_as_a_uuid
from catalog.core.namespace import RegisteredDataset, registered_dataset_facts
from catalog.core.vending import IAM_POLICY_SYNTAX, CredentialVendor
from catalog.services import clone_ending_records, provenance
from catalog.services import table_rows as catalog_rows
from lakehouse.database import Database
from lakehouse.governed import fga_ids
from lakehouse.lancekit.base_refs import decoded_path, decoded_segments, location_in_store, location_within, names_a_location, normalise, store_of
from lakehouse.lancekit.features import FLAG_MIXED_DATA_FILE_VERSIONS, BasePathRef
from lakehouse.problems.ns_errors import TransactionRolledBackError
from lakehouse.problems.outage import store_refusal
from lakehouse.records import base_registry, clone_sources, table_rows
from lakehouse.records.control_root import ControlRoot
from lakehouse.records.history_holds import HistoryFencedError
from lakehouse.storage.objectfs import same_store_uri
from lakehouse.storage.options import StorageOptions


log = logging.getLogger(__name__)

#: The longest object key S3 takes, in bytes of UTF-8 (https://docs.aws.amazon.com/AmazonS3/latest/userguide/object-keys.html).
_MAX_S3_KEY_BYTES: Final = 1024


def create_entries(external_blob_bases: Sequence[str], data_bases: Sequence[tuple[str, str]]) -> list[base_registry.RecordedBase]:
    """The entries a create records, one for each base it registers.

    `data_bases` pairs each approved data base with the name the manifest registers it under.
    """
    blobs = [
        base_registry.RecordedBase(path=base, role=base_registry.BaseRole.EXTERNAL_BLOB, origin=base_registry.BaseOrigin.CREATE) for base in external_blob_bases
    ]
    data = [
        base_registry.RecordedBase(path=base, role=base_registry.BaseRole.DATA, name=name, origin=base_registry.BaseOrigin.CREATE) for base, name in data_bases
    ]
    return [*blobs, *data]


def requested_external_blob_base(
    requested: str | None,
    schema: pa.Schema,
    *,
    approved: Sequence[str],
    warehouse: str,
    governed: GovernedStorage,
) -> str | None:
    """The external blob base a create registers, or `None` when it asks for none.

    `approved` are the configured external blob bases of `warehouse`, the table's own. They are never registered
    unasked, since the table could then point at every object under them. An approved base is still refused where it
    overlaps storage the catalog governs: a pointer may name any object under its base, so it could reach another
    table's bytes.

    Raises:
        InvalidInputError: The schema has no blob column, or the base does not name one location, is inside no approved
            base, or overlaps governed storage.
    """
    if not requested:
        return None
    base = requested.strip()
    if not blobs.schema_has_blob(schema):
        raise InvalidInputError(f"the create names external blob base {base!r} and the table has no blob column to point through it")
    if not names_a_location(base) or not any(location_in_store(entry, base) for entry in approved):
        raise InvalidInputError(
            f"external blob base {base!r} is not inside an external blob base approved for warehouse {warehouse!r} (LANCE_EXTERNAL_BLOB_BASES)"
        )
    if governed.covers(base):
        raise InvalidInputError(
            f"external blob base {base!r} overlaps storage the catalog governs, so a pointer through it could name another table's, model's or tenant's bytes"
        )
    return base


def require_registrable_location(location: str | None, *, root: str, control_root: str, configured: Sequence[str]) -> str:
    """The location a register names, relative to the namespace `root`, refused when its path alone breaks a rule.

    Each segment is judged percent-decoded once, so an escape hides nothing:

    - No segment is empty, `.` or `..`, or holds a control character, a `?` or an escaped separator. pylance drops a
      control character inside `..` and resolves the rest, so such a path could open another table (12.0.0).
    - The whole is at most an S3 key long.
    - No segment holds `*` or `${`, which would widen every credential vended for the table.
    - No segment begins with `_`, as every control prefix does.
    - The first segment is not a uuid, since the catalog lays out the tables it makes in such directories.
    - It neither equals nor contains `control_root`. It may lie under it, as every table does where the two roots are one.
    - It overlaps no `configured` base. A table containing one could write the bytes its pointers name, and a table
      beneath one could be read through every table that registers the base.

    Raises:
        InvalidInputError: The location breaks a rule; the message says which.
    """
    stated = (location or "").strip()
    if "://" in stated or stated.startswith("/"):
        raise InvalidInputError(f"register location {stated!r} must be relative to the namespace root")
    relative = stated.strip("/")
    decoded = decoded_segments(relative)
    if decoded is None:
        raise InvalidInputError(
            f"register location {stated!r} must name one directory beneath the namespace root: no segment may decode to nothing, '.' "
            "or '..', or hold a control character, a '?' or a separator its escapes add, because such a spelling does not name the location "
            "the store would open"
        )
    if (size := len("/".join(decoded).encode())) > _MAX_S3_KEY_BYTES:
        raise InvalidInputError(f"register location is {size} bytes of UTF-8, and an S3 key holds at most {_MAX_S3_KEY_BYTES}")
    if held := [token for token in IAM_POLICY_SYNTAX if any(token in segment for segment in decoded)]:
        raise InvalidInputError(
            f"register location {stated!r} holds IAM policy syntax {held}: every credential vended for the table names its location, "
            "where IAM reads '*' and '?' as wildcards that widen the credential to sibling objects and '${' as a policy variable"
        )
    if any(segment.startswith("_") for segment in decoded):
        raise InvalidInputError(f"register location {stated!r} has a segment beginning with '_', which is reserved for the catalog's own records")
    if is_spelled_as_a_uuid(decoded[0]):
        raise InvalidInputError(
            f"register location {stated!r} is in a uuid directory directly under the namespace root, where the catalog lays out the tables it makes"
        )
    absolute = f"{root.rstrip('/')}/{relative}"
    if location_within(absolute, control_root):
        raise InvalidInputError(f"register location {stated!r} contains the catalog's control root")
    for base in configured:
        if location_within(absolute, base) or location_within(base, absolute):
            raise InvalidInputError(f"register location {stated!r} overlaps a configured base, which every vended credential may read")
    return relative


#: The tier whose policy names a whole table's location most often, so a location that fits it fits every tier.
_LONGEST_TIER: Final = "write"


def _require_a_location_a_credential_can_name(location: str, bases: Sequence[BasePathRef], context: RegistrationContext) -> None:
    """Refuse a location too long for the policy of a write credential, which names the dataset's data directories too.

    A table registered there could be read, and every write credential for it would fail.

    Raises:
        InvalidInputError: The location is too long; the message says how long it may be.
    """
    alone = context.vendor.policy_characters(table_location=location, tier=_LONGEST_TIER)
    if alone is None:
        return
    inside = [same_store_uri(location, ref.path) for ref in bases if base_registry.is_own(location, ref)]
    directories = [same_store_uri(location, ref.path) for ref in bases if _is_a_data_directory(ref, context.data_allowlist)]
    characters = context.vendor.policy_characters(table_location=location, tier=_LONGEST_TIER, bases=[*inside, *directories], data_directories=directories)
    one_longer = context.vendor.policy_characters(table_location=f"{location}x", tier=_LONGEST_TIER)
    if characters is None or one_longer is None or characters <= vending.SESSION_POLICY_LIMIT:
        return
    relative = location.removeprefix(f"{context.root.rstrip('/')}/")
    # A policy is JSON, which escapes a character outside ASCII, so the location is measured escaped.
    taken = len(json.dumps(decoded_path(relative))) - len('""')
    too_many = math.ceil((characters - vending.SESSION_POLICY_LIMIT) / (one_longer - alone))
    noun = "directory" if len(directories) == 1 else "directories"
    beside = f" beside the {len(directories)} data {noun} the dataset declares" if directories else ""
    log.warning("register_refused_long_location", extra={"location": location, "session_policy_characters": characters})
    raise InvalidInputError(
        f"register location {relative!r} is too long for a write credential to name: at most {max(taken - too_many, 0)} characters fit here{beside}, "
        "and a character outside ASCII takes the room of six or more. Move the dataset to a shorter path beneath the namespace root, then register that"
    )


def occupied_location_refusal(relative: str) -> InvalidInputError:
    """The refusal of a register at a location that overlaps another table's.

    It does not name that table, since the caller may hold no grant on it.
    """
    return InvalidInputError(f"register location {relative!r} equals, contains or sits under another table's location")


class CloneAdmission(BaseModel):
    """The sources of a registered shallow clone, and the entries its record gets for them."""

    #: Every table the clone reads through, with the version to tag. A clone of a clone also reads its source's sources.
    sources: list[clone_sources.CloneSource] = Field(default_factory=list)
    #: One entry for each dataset root the clone declares through `sources`.
    entries: list[base_registry.RecordedBase] = Field(default_factory=list)
    #: The first source root the catalog does not govern, as the clone's manifest spells it.
    ungoverned: str | None = None

    def admits(self, ref: BasePathRef) -> base_registry.RecordedBase | None:
        """The entry for the declared base `ref`, or `None` when it is no source of the clone."""
        key = (normalise(ref.path), store_of(ref.path), ref.is_dataset_root)
        return next((entry for entry in self.entries if (entry.path, entry.store, entry.is_dataset_root) == key), None)


#: The relations a caller registering a shallow clone needs on each source, in the order asked. The clone reads the source's
#: rows and its registration writes a tag there, and neither relation implies the other.
CLONE_RELATIONS = ("can_read_data", "can_create_tag")


class _Pin(BaseModel):
    """A dataset root a clone reads through, with the version and branch it reads there."""

    model_config = ConfigDict(frozen=True)

    ref: BasePathRef
    version: int
    branch: str | None = None


def judge_before_registering(location: str, so: StorageOptions, context: RegistrationContext) -> CloneAdmission | None:
    """What the dataset at `location` reads through as a shallow clone, or `None` when no dataset is there.

    It is read before the dataset is registered, so that the caller's grants on each source can be checked first. A
    source the catalog does not govern is named in `ungoverned`; the caller of this function refuses it.

    Raises:
        InvalidInputError: The location is too long for a write credential.
        ServiceUnavailableError: The store or the catalog's database did not answer.
        InternalError: The dataset exists and could not be read.
        UnsupportedOperationError: pylance cannot open the dataset because of a feature flag.
    """
    try:
        facts = registered_dataset_facts(location, so)
    except UnsupportedOperationError:
        raise
    except Exception as exc:
        log.warning("register_clone_unreadable", extra={"location": location, "error": str(exc)[:300]})
        raise store_refusal(exc, reading="opening the dataset at the registered location", so="what it clones was not read") from exc
    _require_a_location_a_credential_can_name(location, [] if facts is None else facts.bases, context)
    return None if facts is None else clone_of(facts.clone, facts.bases, location=location, context=context)


def _same_place(left: str, right: str) -> bool:
    return location_in_store(left, right) and location_in_store(right, left)


def _pins(reference: clone_sources.CloneReference | None, foreign: Sequence[BasePathRef], *, location: str, judge: BaseJudge) -> list[_Pin]:
    """Each source table the clone reads, starting with the one its first transaction names.

    A clone of a clone inherits its source's bases, so the source's record names the rest. `cleanup_old_versions` can
    remove the clone's first transaction (pylance 13.0.0); its own record, from an earlier registration, is read then.
    """
    if reference is None:
        return _recorded_pins(judge.read_record(location), foreign)
    direct = next((ref for ref in foreign if _same_place(ref.path, reference.root)), None)
    if direct is None:
        return []
    beyond = [ref for ref in foreign if ref is not direct and not location_in_store(direct.path, ref.path)]
    inherited = _recorded_pins(judge.read_record(direct.path), beyond) if beyond else []
    return [_Pin(ref=direct, version=reference.version, branch=reference.branch), *inherited]


def _recorded_pins(record: base_registry.BaseRecord | None, refs: Sequence[BasePathRef]) -> list[_Pin]:
    """Those of `refs` that `record` holds as a source table's root at a pinned version."""
    pins: list[_Pin] = []
    for ref in refs:
        key = (normalise(ref.path), store_of(ref.path))
        entry = next((held for held in (record.entries if record is not None else []) if _pins_a_table(held) and (held.path, held.store) == key), None)
        if entry is not None and entry.version is not None:
            pins.append(_Pin(ref=ref, version=entry.version, branch=entry.branch))
    return pins


def _pins_a_table(entry: base_registry.RecordedBase) -> bool:
    """Whether `entry` is a source table's root at a pinned version; a branch's directory inside one is not."""
    return entry.role is base_registry.BaseRole.DERIVED_FROM and entry.version is not None and entry.source_table in (None, entry.path)


def _governed_source(pin: _Pin, context: RegistrationContext) -> clone_sources.CloneSource | None:
    """The governed table at the source root `pin` names, or `None` when there is none."""
    held = context.database.read_blocking(partial(table_rows.at_path, location=pin.ref.path))
    if held is None:
        return None
    return clone_sources.CloneSource(
        location=pin.ref.path, table_uuid=held.uuid, table=held.name, segments=held.segments, version=pin.version, branch=pin.branch
    )


def refused_clone(path: str) -> PermissionDeniedError:
    """The refusal of a clone whose source at `path` the caller may not read.

    It is the same when no governed table is there, so it does not tell the caller whether one is.
    """
    return PermissionDeniedError(f"{CLONE_RELATIONS[0]} required on {path}")


def clone_of(reference: clone_sources.CloneReference | None, bases: Sequence[BasePathRef], *, location: str, context: RegistrationContext) -> CloneAdmission:
    """What a dataset declaring `bases` reads through as a shallow clone; empty for a dataset that is none.

    It stops at the first source the catalog does not govern and keeps the sources before it. The caller must be checked
    on those first, or the refusal would name what lies behind a table they may not read.

    Raises:
        ServiceUnavailableError: The catalog's database did not answer.
    """
    foreign = [ref for ref in bases if ref.is_dataset_root and not base_registry.is_own(location, ref)]
    if not foreign:
        return CloneAdmission()
    judge = BaseJudge(database=context.database, configured=list(context.configured), governed=context.governed)
    pins = _pins(reference, foreign, location=location, judge=judge)
    sources: list[clone_sources.CloneSource] = []
    for pin in pins:
        if (source := _governed_source(pin, context)) is None:
            return CloneAdmission(sources=sources, ungoverned=pin.ref.path)
        sources.append(source)
    entries = [_derived_from(ref, pin) for pin in pins for ref in foreign if location_in_store(pin.ref.path, ref.path)]
    return CloneAdmission(sources=sources, entries=entries)


def admit_clone(reference: clone_sources.CloneReference | None, bases: Sequence[BasePathRef], *, location: str, context: RegistrationContext) -> CloneAdmission:
    """The sources of a dataset registered as a shallow clone, each of which must be a governed table.

    A dataset root outside the clone's own counts as a source only when the clone's first transaction names it or a
    record the catalog wrote pins it. `add_bases` can write the same base, so the manifest alone proves nothing. A base
    that is no source here is left for `entries_for_registration` to judge.

    Raises:
        PermissionDeniedError: The catalog does not govern a source.
        ServiceUnavailableError: The catalog's database did not answer.
    """
    admission = clone_of(reference, bases, location=location, context=context)
    if admission.ungoverned is not None:
        log.warning("register_refused_ungoverned_clone_source", extra={"location": location, "source": admission.ungoverned})
        raise refused_clone(admission.ungoverned)
    return admission


def _derived_from(ref: BasePathRef, pin: _Pin) -> base_registry.RecordedBase:
    """The record entry of the declared root `ref`, read through the source table `pin` names."""
    return base_registry.RecordedBase(
        path=ref.path,
        role=base_registry.BaseRole.DERIVED_FROM,
        is_dataset_root=True,
        name=ref.name,
        origin=base_registry.BaseOrigin.REGISTER,
        source_table=pin.ref.path,
        version=pin.version,
        branch=pin.branch,
    )


def _read_through_with_no_tag_to_take(judgement: base_registry.BaseJudgement) -> bool:
    """Whether the record holds the base as another table's root, which here means a source that cannot be tagged.

    A clone admitted without a tag would break at its source's next cleanup.
    """
    entry = judgement.entry
    return judgement.standing is base_registry.BaseStanding.RECORDED and entry is not None and entry.role is base_registry.BaseRole.DERIVED_FROM


def entries_for_registration(
    location: str,
    bases: Sequence[BasePathRef],
    *,
    database: Database,
    configured: Sequence[str],
    data_allowlist: Sequence[str],
    governed: GovernedStorage | None = None,
    clone: CloneAdmission | None = None,
) -> list[base_registry.RecordedBase]:
    """The entries a registered dataset's record gets for the bases it declares.

    A base is admitted when it is one of these:

    - inside the table's own location, or already in its record; neither adds an entry
    - inside a `configured` external blob base and outside `governed` storage
    - a source root `clone` admits
    - one directory beneath a `data_allowlist` base, while the table has no record yet. Any holder of the table's write
      credential can add a base to the manifest later, so from then on only the record counts.

    Raises:
        InvalidInputError: A declared base is none of those, or is a clone source that cannot be tagged.
        ServiceUnavailableError: The catalog's database did not answer.
    """
    state: dict[str, base_registry.BaseRecord | None] = {}
    judge = BaseJudge(database=database, configured=list(configured), governed=governed)

    def _load() -> base_registry.BaseRecord | None:
        state["record"] = judge.read_record(location)
        return state["record"]

    judged = judge.judge(location, bases)
    entries: list[base_registry.RecordedBase] = []
    refused: list[str] = []
    untagged: list[str] = []
    for judgement in judged:
        ref = judgement.ref
        if clone is not None and (derived := clone.admits(ref)) is not None:
            entries.append(derived)
        elif judgement.standing is base_registry.BaseStanding.CONFIGURED:
            entries.append(
                base_registry.RecordedBase(path=ref.path, role=base_registry.BaseRole.EXTERNAL_BLOB, name=ref.name, origin=base_registry.BaseOrigin.REGISTER)
            )
        elif _read_through_with_no_tag_to_take(judgement):
            untagged.append(ref.path)
        elif judgement.standing is base_registry.BaseStanding.UNRECORDED:
            first_record = (state["record"] if "record" in state else _load()) is None
            if first_record and _is_a_data_directory(ref, data_allowlist):
                entries.append(
                    base_registry.RecordedBase(path=ref.path, role=base_registry.BaseRole.DATA, name=ref.name, origin=base_registry.BaseOrigin.REGISTER)
                )
            else:
                refused.append(ref.path)
    if untagged:
        log.warning("register_refused_untaggable_sources", extra={"location": normalise(location), "bases": untagged[:10]})
        raise InvalidInputError(
            f"the dataset reads through {untagged[:10]}, which the catalog's record for it holds as another table's root, and this "
            "registration can keep no version of it: the record pins none, or no table the catalog governs is there any more. "
            "Clone a version of a governed table again and register that."
        )
    if refused:
        log.warning("register_refused_unrecorded_bases", extra={"location": normalise(location), "bases": refused[:10]})
        raise InvalidInputError(
            f"the dataset declares base(s) {refused[:10]} that are not inside the table's own location, not a configured external "
            "blob base, not an approved data base and not in the catalog's record for it. A manifest's base list can be written by "
            "any holder of the table's write credential, so the catalog does not take it on the manifest's word. Recreate the "
            "dataset without the base, or register a location whose bases the operator has approved."
        )
    return entries


def _is_a_data_directory(ref: BasePathRef, data_allowlist: Sequence[str]) -> bool:
    """Whether a registration takes the declared base `ref` as a data directory of the table's own."""
    return not ref.is_dataset_root and names_a_location(ref.path) and _beneath_an_approved_base(ref.path, data_allowlist)


def _beneath_an_approved_base(path: str, data_allowlist: Sequence[str]) -> bool:
    """Whether `path` is exactly one directory beneath an approved data base.

    A table declaring the base itself could read every other table's files under it.
    """
    inner = decoded_segments(path)
    for base in data_allowlist:
        outer = decoded_segments(base)
        if outer is not None and inner is not None and location_in_store(base, path) and len(inner) == len(outer) + 1:
            return True
    return False


class RegistrationContext(BaseModel):
    """What a registration is judged against, resolved once per request."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    #: The namespace root the relative location is resolved against.
    root: str
    control: ControlRoot
    #: The external blob bases approved for the table's warehouse.
    configured: list[str]
    #: The approved data bases, which count only while the table has no record.
    data_allowlist: list[str]
    #: Storage no external blob base may overlap; `None` skips that check.
    governed: GovernedStorage | None = None
    #: The registering table's canonical id.
    holder: str
    database: SkipValidation[Database]
    vendor: SkipValidation[CredentialVendor]


class RegistrationVerdict(BaseModel):
    """A judged registration, which `admit_registered_table` then writes."""

    #: The location the backend resolved.
    location: str
    #: The entries for the table's base record.
    entries: list[base_registry.RecordedBase] = Field(default_factory=list)
    #: The sources to tag when the dataset is a shallow clone.
    sources: list[clone_sources.CloneSource] = Field(default_factory=list)
    #: Whether a dataset is at the location. Without one the table gets no base record.
    holds_dataset: bool = False


class Admitted(BaseModel):
    """What `admit_registered_table` wrote, for `release_admitted` to undo."""

    #: The registered table's uuid.
    uuid: str
    #: `None` when no dataset was at the location.
    claim: base_registry.BaseClaim | None = None
    #: The data directories claimed for the table.
    directories: list[str] = Field(default_factory=list)
    #: The locations of the sources tagged for the clone.
    tagged: list[str] = Field(default_factory=list)
    #: The clone's ending record. It outlives a registration that stops part-way, and names the tags to release then.
    ending: clone_ending_records.FiledEnding | None = None


def judge_registered_table(ns: LanceNamespace, so: StorageOptions, segments: list[str], *, context: RegistrationContext) -> RegistrationVerdict:
    """Judge the dataset the backend has just registered at `segments`, writing nothing.

    A location that holds no dataset passes. Only the main branch is judged: a branch with mixed file versions or foreign
    bases is not refused. The dataset is opened with `so`, so where the table's warehouse has an endpoint of its own, a
    dataset there can read as absent and pass unjudged.

    Raises:
        InvalidInputError: The dataset mixes data file versions, has no stable row ids, has overlapping index segments,
            carries config the catalog refuses, or declares a base that is not admitted.
        PermissionDeniedError: It is a shallow clone of a table the catalog does not govern.
        UnsupportedOperationError: It holds a MemWAL, or pylance cannot open it because of a feature flag.
        ServiceUnavailableError: The store or the catalog's database did not answer.
        InternalError: The dataset exists and could not be read, or the backend describes no location for the table.
    """
    table = fga_ids.canonical_object_id(segments)
    location = _registered_location(ns, segments, table=table)
    try:
        facts = registered_dataset_facts(location, so)
    except UnsupportedOperationError:
        raise
    except Exception as exc:
        log.warning("register_flags_unreadable", extra={"table": table, "error": str(exc)[:300]})
        raise store_refusal(exc, reading=f"opening the dataset registered at {table}", so="its feature flags were not read") from exc
    if facts is None:
        return RegistrationVerdict(location=location)
    _refuse_an_unservable_dataset(facts, table=table, location=location)
    clone = admit_clone(facts.clone, facts.bases, location=location, context=context)
    entries = entries_for_registration(
        location,
        facts.bases,
        database=context.database,
        configured=context.configured,
        data_allowlist=context.data_allowlist,
        governed=context.governed,
        clone=clone,
    )
    return RegistrationVerdict(location=location, entries=entries, sources=clone.sources, holds_dataset=True)


def _registered_location(ns: LanceNamespace, segments: list[str], *, table: str) -> str:
    """The location the backend resolved for the table it just registered at `segments`."""
    try:
        described = cast("DescribeTableResponse", native.call(ns, "describe_table", DescribeTableRequest(id=segments)))  # typed by the method's name
    except LanceNamespaceError:
        raise
    except Exception as exc:
        log.warning("register_location_unreadable", extra={"table": table, "error": str(exc)[:300]})
        raise store_refusal(exc, reading=f"describing the table registered at {table}", so="its dataset was not judged") from exc
    if not described.location:
        raise InternalError(f"the table registered at {table} describes no location, so its dataset was not judged")
    return described.location


def _refuse_an_unservable_dataset(facts: RegisteredDataset, *, table: str, location: str) -> None:
    """Refuse a dataset whose `facts` show one the catalog cannot serve."""
    if facts.mixed:
        log.warning("register_refused_mixed_file_versions", extra={"table": table, "location": location})
        raise InvalidInputError(
            f"the dataset at {location!r} carries reader flag {FLAG_MIXED_DATA_FILE_VERSIONS} (mixed data file versions): its "
            "data files sit at more than one Lance file version, and no operation removes the flag. Maintenance refuses such a table, "
            "and pylance 11 and lancedb 0.34 cannot open it. Recreate it into a new dataset written at one data_storage_version, then "
            "register that."
        )
    if not facts.stable_row_ids:
        log.warning("register_refused_unstable_row_ids", extra={"table": table, "location": location})
        raise InvalidInputError(
            f"the dataset at {location!r} was created without stable row ids: its `_rowid` is a physical address that compaction "
            "rewrites, Lance tracks no row versions for it, and its change feed would answer empty windows. Stable row ids are "
            "create-time-only through pylance (lance_docs/lance/format/table/row_id_lineage.md:73-83; the format's migration is Rust-only); "
            "recreate it with enable_stable_row_ids=True, then register that."
        )
    if facts.compaction_config:
        log.warning("register_refused_compaction_config", extra={"table": table, "location": location, "keys": facts.compaction_config})
        raise InvalidInputError(
            f"the dataset at {location!r} carries {facts.compaction_config} in its manifest config, which Lance would plan a compaction "
            "from in place of the table's maintenance policy. Delete those keys (delete_config_keys), then register it."
        )
    if facts.flag_locking:
        log.warning("register_refused_flag_locking_keys", extra={"table": table, "location": location, "keys": facts.flag_locking})
        formats.refuse_flag_locking_keys(facts.flag_locking, door=f"the dataset at {location!r} cannot be registered")
    if facts.mem_wal:
        log.warning("register_refused_mem_wal", extra={"table": table, "location": location})
        raise UnsupportedOperationError(f"the dataset at {location!r} cannot be registered: {formats.MEM_WAL_NOT_SERVED}")
    # After the checks above, whose refusals name what set a flag.
    if facts.unmaintained is not None:
        log.warning("register_refused_unmaintained_flags", extra={"table": table, "location": location, "reason": facts.unmaintained})
        raise UnsupportedOperationError(
            f"the dataset at {location!r} cannot be registered: {facts.unmaintained}. The catalog's maintenance refuses such a table, so its "
            "old versions would never be removed. Copy its rows to a new dataset without the feature, then register that."
        )
    if facts.index_overlap is not None:
        log.warning("register_refused_overlapping_index_segments", extra={"table": table, "location": location, "index": facts.index_overlap.index})
        raise InvalidInputError(f"the dataset at {location!r} cannot be registered: {facts.index_overlap.describe()}")


def admit_registered_table(so: StorageOptions, *, verdict: RegistrationVerdict, clone_uuid: str, context: RegistrationContext) -> Admitted:
    """Tag a judged clone's sources, claim the data directories, write the base record, and link a clone to its sources.

    Call it on a worker thread. The order matters:

    - The clone's ending is filed before the first tag, so a process that dies part-way leaves a record of the tags to
      release. The caller removes it with `settle_admitted` once the registration is complete.
    - The tags come before the record, so the record never names a source version that a cleanup could remove.
    - The links to the sources (ADR 0231) are written before this returns, since an erasure in a source must find every
      clone. They are never deleted: a link to a table that was not registered in the end does no harm.

    When a step fails, the earlier ones are undone and that failure is raised. The ending remains if the undo fails too.

    Raises:
        InvalidInputError: A source no longer holds the version the clone reads, or another table holds one of the data
            directories.
        ConcurrentModificationError: A reclaim holds a source's history.
        ServiceUnavailableError: The store or the catalog's database did not answer.
    """
    admitted = Admitted(uuid=clone_uuid)
    if verdict.sources:
        admitted.ending = _file_registration(verdict, clone_uuid=clone_uuid, context=context)
    try:
        for source in verdict.sources:
            _tag(source, clone_location=verdict.location, so=so, context=context)
            admitted.tagged.append(source.location)
        admitted.directories = claim_registered_directories(context, verdict.entries, table_uuid=clone_uuid)
        admitted.claim = base_registry.claim_bases(context.database, verdict.location, verdict.entries) if verdict.holds_dataset else None
        if verdict.sources:
            clone = provenance.SeenTable(uuid=UUID(clone_uuid), name=context.holder, location=verdict.location)
            sources = [provenance.SeenTable(uuid=UUID(source.table_uuid), name=source.table, location=source.location) for source in verdict.sources]
            provenance.link_clone_from_thread(context.database, clone=clone, sources=sources)
    except Exception:
        try:
            release_admitted(admitted, clone_location=verdict.location, so=so, context=context)
        except Exception as undo:
            log.error(
                "register_admission_undo_incomplete",
                extra={"table": context.holder, "location": verdict.location, "error": f"{type(undo).__name__}: {undo}"[:300]},
                exc_info=undo,
            )
        raise
    return admitted


def _file_registration(verdict: RegistrationVerdict, *, clone_uuid: str, context: RegistrationContext) -> clone_ending_records.FiledEnding:
    """File and commit the ending that names the sources about to be tagged."""
    intent = clone_ending_records.EndingIntent(
        location=verdict.location,
        table=context.holder,
        uuid=clone_uuid,
        sources=[source.location for source in verdict.sources],
        forget_record=False,
        door=clone_ending_records.REGISTRATION,
    )
    return context.database.write_blocking(partial(clone_ending_records.file, intent=intent, filing=UUID(clone_uuid).hex))


def settle_admitted(admitted: Admitted, *, context: RegistrationContext) -> None:
    """Remove the ending of a registration that is complete or fully undone.

    A failure is logged and not raised: the job that finishes clone endings removes the record later.
    """
    if admitted.ending is None:
        return
    try:
        context.database.write_blocking(partial(clone_ending_records.remove, ending=admitted.ending))
    except (ServiceUnavailableError, InternalError, TransactionRolledBackError) as exc:
        log.warning("clone_ending_left_standing", extra={"location": admitted.ending.location, "error": f"{type(exc).__name__}: {exc}"[:300]})


def _tag(source: clone_sources.CloneSource, *, clone_location: str, so: StorageOptions, context: RegistrationContext) -> None:
    try:
        clone_sources.take(source, clone_location=clone_location, database=context.database, storage_options=so)
    except clone_sources.CloneSourceGoneError as exc:
        raise InvalidInputError(
            f"the clone reads version {source.version} of {source.table}, which the source no longer keeps; clone a version it still holds, "
            "or tag it before cloning"
        ) from exc
    except HistoryFencedError as exc:
        raise ConcurrentModificationError(f"a reclaim holds the history of {source.table}; retry the register") from exc


def release_admitted(admitted: Admitted, *, clone_location: str, so: StorageOptions, context: RegistrationContext) -> None:
    """Undo `admit_registered_table`: the record, the directories, each source's tag, then the clone's ending.

    Every step is tried even when an earlier one fails.

    Raises:
        Exception: The first failure, after every step was tried. The ending then remains, to be finished later.
    """
    failures: list[Exception] = []

    def _attempt(step: Callable[[], object]) -> None:
        try:
            step()
        except Exception as exc:  # noqa: BLE001 — every step is tried, and the first failure is raised below
            failures.append(exc)

    if admitted.claim is not None:
        claim = admitted.claim
        _attempt(lambda: base_registry.release_claim(context.database, claim))
    _attempt(lambda: context.database.write_blocking(partial(catalog_rows.remove_directories, table_uuid=admitted.uuid, directories=admitted.directories)))
    for source in admitted.tagged:
        _attempt(lambda source=source: clone_sources.release(source, clone_location=clone_location, storage_options=so))
    if failures:
        raise failures[0]
    settle_admitted(admitted, context=context)


def claim_registered_directories(context: RegistrationContext, entries: Sequence[base_registry.RecordedBase], *, table_uuid: str) -> list[str]:
    """Claim each data directory in `entries` for the table `table_uuid`, and return the directories claimed.

    Raises:
        InvalidInputError: Another table, a trashed one included, holds a location that equals, contains or lies in one of
            them. The registered table could otherwise read that table's files.
        ServiceUnavailableError: The catalog's database did not answer.
    """
    directories = [entry.path for entry in entries if entry.role is base_registry.BaseRole.DATA]
    try:
        context.database.write_blocking(partial(catalog_rows.add_directories, table_uuid=table_uuid, directories=directories))
    except catalog_rows.LocationHeldError as held:
        log.warning("register_refused_held_data_directory", extra={"table": context.holder, "directory": held.path, "holder": held.holder})
        raise InvalidInputError(
            f"the dataset declares the data directory {held.path!r}, which another table holds; a table's data "
            "directory is its own, so the catalog does not admit a second table reading through it"
        ) from None
    return directories

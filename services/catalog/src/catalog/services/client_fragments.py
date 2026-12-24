"""The checks on each data file that a client's commit adds to a table.

The client describes its own files, and Lance commits that description unread. A false row count, column list or file size
makes later reads fail, drop rows or swap columns, and a false path or blob pointer reaches objects outside the table. So
the description is only a claim: it is compared with the file's own footer and with the objects in the store.
"""

import re
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING, Final, Protocol, cast

import pyarrow as pa
from lance.file import LanceFileReader
from lance.fragment import DataFile, FragmentMetadata
from lance_namespace import InvalidInputError, ServiceUnavailableError
from pydantic import BaseModel, ConfigDict, InstanceOf, ValidationError

from catalog.core import blobs, encoding
from catalog.core.scan_bounds import row_width, rows_a_batch
from lakehouse.lancekit.base_refs import normalise, store_of
from lakehouse.lancekit.features import describe_foreign_data_file_versions
from lakehouse.records import base_registry
from lakehouse.storage.options import StorageOptions


if TYPE_CHECKING:
    import lance
    from lance.fragment import LanceFragment


#: A data file's path as Lance writes it, a bare name under `data/`. A `..`, a `/` or a percent escape could name a
#: file elsewhere, and Lance would commit it.
_BARE_DATA_FILE: Final = re.compile(r"[A-Za-z0-9_-]+\.lance")


#: The blob kinds stored in a `.blob` file beside the data file: packed with others, and one to a file.
_SIDECAR_KINDS: Final = (1, 2)

#: The blob kind stored outside the table. Lance reads whatever object such a blob names, with the reader's own
#: credentials.
_EXTERNAL_KIND: Final = 3

#: Inline (0), the sidecar kinds and external. Kinds 4 and 5 are managed blobs, whose feature flag the catalog refuses.
_SERVED_KINDS: Final = (0, *_SIDECAR_KINDS, _EXTERNAL_KIND)

#: An external blob's path relative to its base: no scheme, leading `/`, `.` or `..` segment, percent escape or backslash.
_RELATIVE_BLOB_URI: Final = re.compile(r"(?!.*(?:^|/)\.{1,2}(?:/|$))[A-Za-z0-9._~@=+,!-]+(?:/[A-Za-z0-9._~@=+,!-]+)*")

#: The children of a blob field as a data file stores it: one packed struct, which is one column of the file. The format
#: fixes their names, order and types, but not whether they are nullable (`lance_docs/lance/format/table/blob.md`
#: § Data File Schema).
_BLOB_DESCRIPTOR_CHILDREN: Final = (
    ("kind", pa.uint8()),
    ("position", pa.uint64()),
    ("size", pa.uint64()),
    ("blob_id", pa.uint32()),
    ("blob_uri", pa.string()),
)

#: What Lance's message holds when the file itself is unreadable: garbage or cut short, and written in format V1
#: (pylance 12.0.0). Any other failure to read is the store's.
_UNREADABLE_FILE_MARKERS: Final = ("invalid user input", "version conflict error")


class _FooterMetadata(Protocol):
    """A footer as pylance answers it. pylance's own stub leaves out the two version numbers."""

    @property
    def major_version(self) -> int: ...

    @property
    def minor_version(self) -> int: ...

    @property
    def num_rows(self) -> int: ...

    @property
    def schema(self) -> pa.Schema: ...

    @property
    def columns(self) -> Sequence[object]: ...


class _FooterVersion(BaseModel):
    """A footer's format version, under the names `describe_foreign_data_file_versions` reads."""

    model_config = ConfigDict(frozen=True)

    file_major_version: int
    file_minor_version: int


def _refuse(index: int, path: str | None, reason: str) -> InvalidInputError:
    where = f"fragment {index}" + (f", data file {path!r}" if path else "")
    return InvalidInputError(f"commit refused: {where}: {reason}. Nothing was committed")


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _names(exc: BaseException, markers: tuple[str, ...]) -> bool:
    message = str(exc).lower()
    return any(marker in message for marker in markers)


def refuse_a_malformed_data_file(index: int, data_file: DataFile) -> None:
    """Refuse a data file whose description is malformed, without reading the file.

    Raises:
        InvalidInputError: The path is not a bare file name, or a field id, column index, version or size is not valid.
    """
    path = data_file.path
    if not isinstance(path, str) or not _BARE_DATA_FILE.fullmatch(path):
        raise _refuse(index, None, f"data file path {path!r} is not a bare file name under the table's data/ directory")
    fields, columns = data_file.fields, data_file.column_indices
    if not isinstance(fields, list) or not fields or not all(_is_int(field) and field >= 0 for field in fields):
        raise _refuse(index, path, f"fields must be a non-empty list of field ids, got {fields!r}")
    if not isinstance(columns, list) or not all(_is_int(column) for column in columns):
        raise _refuse(index, path, f"column_indices must be a list of integers, got {columns!r}")
    if not (_is_int(data_file.file_major_version) and _is_int(data_file.file_minor_version)):
        raise _refuse(index, path, f"the file format version must be integers, got {data_file.file_major_version!r}.{data_file.file_minor_version!r}")
    size = data_file.file_size_bytes
    if size is not None and (not _is_int(size) or size <= 0):
        raise _refuse(index, path, f"file_size_bytes must be a positive integer or absent, got {size!r}")


def _declares_v2(data_file: DataFile) -> bool:
    return data_file.file_major_version >= 2 or (data_file.file_major_version, data_file.file_minor_version) == (0, 3)


def verify_against_footers(
    location: str,
    so: StorageOptions,
    added: Sequence[tuple[FragmentMetadata, DataFile]],
    *,
    table: lance.LanceDataset,
    earlier: Iterable[lance.LanceDataset] = (),
) -> None:
    """Refuse a data file that does not hold what its fragment declares.

    Each file's footer must agree on the row count, the format version and the columns, in order. Lance reads a column as
    whichever field the fragment declares for it, and never looks at the file's own schema.

    Give it only files the commit adds. The footer of a file the table already holds names the columns as they were when it
    was written, and a column may have been dropped, renamed or replaced since.

    A commit that mixes formats V1 and V2 is not checked here, because Lance refuses it. One in V1 alone is refused, since
    Lance's file reader cannot read a V1 footer.

    Args:
        location: The root of the table's branch, which holds `data/`.
        so: The options to read the files with.
        added: The data files the commit adds, each with its fragment.
        table: The version that the files are added to.
        earlier: Older versions of the table, one of which a late writer may have written its files under. Only read when
            the columns of `table` are not those the footers name.

    Raises:
        InvalidInputError: A footer contradicts its fragment, or a file is not a readable Lance file.
        ServiceUnavailableError: The store did not answer for a footer.
    """
    table_is_v2 = table.data_storage_version.split(".", 1)[0] not in ("0", "1")
    declared = {_declares_v2(data_file) for _, data_file in added}
    if declared != {table_is_v2}:
        return
    if not table_is_v2:
        raise InvalidInputError(
            f"commit refused: the table's data_storage_version is {table.data_storage_version}, whose V1 data files Lance's current-format reader "
            "cannot read, so their row counts, columns and versions cannot be verified. Append through /insert"
        )
    footers = _read_footers(location, so, [data_file.path for _, data_file in added])
    written = [
        _Written(fragment=fragment, data_file=data_file, footer=_judged_footer(fragment, data_file, footer, table=table).schema)
        for (fragment, data_file), footer in zip(added, footers, strict=True)
    ]
    now = field_shapes(table)
    _refuse_other_columns(written, now, table=table, earlier=earlier)
    for file in written:
        _refuse_a_part_left_out(file, now)


class _Written(BaseModel):
    """A data file the commit adds, with the columns its footer names."""

    fragment: InstanceOf[FragmentMetadata]
    data_file: InstanceOf[DataFile]
    footer: InstanceOf[pa.Schema]


def _refuse_other_columns(
    written: Sequence[_Written], now: Mapping[int, FieldShape], *, table: lance.LanceDataset, earlier: Iterable[lance.LanceDataset]
) -> None:
    """Refuse files that declare other field ids than their footers' columns have, in `table` or in one of `earlier`.

    A writer names the columns as they were at the version it opened, and another commit may have renamed or dropped one
    since. The version is the client's word, so an id the table still has must stand for what it stood for there. Lance
    reads a file by its ids and skips one the table no longer has.
    """
    late: list[_Written] = []
    refusal: InvalidInputError | None = None
    for file in written:
        try:
            _refuse_other_field_ids(file, table=table)
        except InvalidInputError as exc:
            late.append(file)
            refusal = refusal or exc
    if refusal is None:
        return
    declared = {field_id for file in late for field_id in file.data_file.fields}
    for version in earlier:
        try:
            for file in late:
                _refuse_other_field_ids(file, table=version)
        except InvalidInputError:
            continue
        if _stand_for_the_same(declared, field_shapes(version), now):
            return
    raise refusal


def _stand_for_the_same(field_ids: set[int], then: Mapping[int, FieldShape], now: Mapping[int, FieldShape]) -> bool:
    """Whether each of `field_ids` that `now` has is what it was `then`, with every field it lies in."""
    for field_id in field_ids & now.keys():
        at: int | None = field_id
        while at is not None:
            was, is_now = then.get(at), now[at]
            if was is None or (was.type, was.parent) != (is_now.type, is_now.parent) or (was.nullable and not is_now.nullable):
                return False
            at = is_now.parent
    return True


def _refuse_a_part_left_out(file: _Written, now: Mapping[int, FieldShape]) -> None:
    """A file that holds a part of a struct leaves out only what is nullable or in another file of the fragment.

    Two files that each hold a part of a list's items may disagree on its lengths, so that part is refused.
    """
    held = {field_id for field_id in file.data_file.fields if field_id in now}
    if not held:
        return
    within = {ancestor for field_id in held for ancestor in _ancestors(field_id, now)}
    elsewhere = {field_id for other in file.fragment.files if other.path != file.data_file.path for field_id in other.fields if field_id in now}
    reached, elsewhere_reached = held | within, elsewhere | {ancestor for field_id in elsewhere for ancestor in _ancestors(field_id, now)}
    for field_id, shape in now.items():
        if shape.parent not in within or field_id in reached:
            continue
        if now[shape.parent].sql is None and field_id in elsewhere_reached:
            raise _refuse(
                file.fragment.id,
                file.data_file.path,
                f"it holds a part of a list's items, and another file of the fragment holds {shape.path!r}; write the whole list in one file",
            )
        if not shape.nullable and field_id not in elsewhere_reached:
            raise _refuse(
                file.fragment.id, file.data_file.path, f"it leaves out {shape.path!r}, which is not nullable, and no other file of the fragment holds it"
            )


def _ancestors(field_id: int, shapes: Mapping[int, FieldShape]) -> Iterator[int]:
    """The fields that `field_id` lies in, innermost first."""
    while (parent := shapes[field_id].parent) is not None:
        yield parent
        field_id = parent


def _format_version(version: str) -> tuple[int, int]:
    major, _, minor = version.partition(".")
    return int(major), int(minor)


def _read_footers(location: str, so: StorageOptions, paths: Sequence[str]) -> list[_FooterMetadata | Exception]:
    """Read each file's footer, eight at a time, and answer the exception of one that could not be read."""
    root = location.rstrip("/") + "/data/"
    options = so.in_clear() or None

    def _read(path: str) -> _FooterMetadata | Exception:
        # pylance 14.0.3 raises `ValueError` for an absent file, and `OSError` for an unreadable one or a silent store.
        try:
            return cast(_FooterMetadata, LanceFileReader(root + path, storage_options=options).metadata())
        except (OSError, ValueError) as exc:
            return exc

    with ThreadPoolExecutor(max_workers=min(8, len(paths))) as pool:
        return list(pool.map(_read, paths))


def _judged_footer(fragment: FragmentMetadata, data_file: DataFile, footer: _FooterMetadata | Exception, *, table: lance.LanceDataset) -> _FooterMetadata:
    """The footer, once it agrees with its fragment on all but which fields its columns are."""
    index, path, physical_rows = fragment.id, data_file.path, fragment.physical_rows
    if isinstance(footer, Exception):
        if _names(footer, _UNREADABLE_FILE_MARKERS):
            raise _refuse(index, path, "the file is not a readable Lance file") from footer
        raise ServiceUnavailableError(f"cannot read the footer of data file {path!r} to verify the fragment, so nothing was committed: {footer}") from footer
    if footer.num_rows != physical_rows:
        raise _refuse(index, path, f"its footer holds {footer.num_rows} rows and the fragment declares physical_rows={physical_rows}")
    written = _FooterVersion(file_major_version=footer.major_version, file_minor_version=footer.minor_version)
    if describe_foreign_data_file_versions(table.data_storage_version, [written]) is not None:
        declared = f"{data_file.file_major_version}.{data_file.file_minor_version}"
        raise _refuse(
            index,
            path,
            f"its footer is file format {footer.major_version}.{footer.minor_version} while it declares {declared} and the table's "
            f"data_storage_version is {table.data_storage_version}",
        )
    count = len(footer.columns)
    if data_file.column_indices != list(range(count)) or len(data_file.fields) != count:
        raise _refuse(
            index,
            path,
            f"its footer has {count} columns, so it declares {count} fields with column_indices {list(range(count))}; "
            f"it declares fields {data_file.fields} with column_indices {data_file.column_indices}",
        )
    return footer


def _is_blob_descriptor(field: pa.Field) -> bool:
    metadata = field.metadata or {}
    if metadata.get(b"lance-encoding:blob") != b"true" or metadata.get(b"lance-encoding:packed") != b"true" or not pa.types.is_struct(field.type):
        return False
    children = tuple((child.name, child.type) for child in field.type.fields)
    return children == _BLOB_DESCRIPTOR_CHILDREN


def _is_json(declared: pa.Field) -> bool:
    return isinstance(declared.type, pa.JsonType)


def _is_stored_json(column: pa.Field) -> bool:
    """Whether a footer's column holds JSON as Lance encodes it: `large_binary` marked `lance.json` (pylance 15.0.0).

    Without the mark the bytes are a caller's own, which Lance would decode as its encoding.
    """
    return bool(pa.types.is_large_binary(column.type) and (column.metadata or {}).get(b"ARROW:extension:name") == b"lance.json")


def _ids_held(column: pa.Field, field: _LanceField, declared: pa.Field, *, rule: _ColumnRule, whole: bool = False) -> list[int] | None:
    """The field ids a file lists, in order, for a footer's `column` as the table's field `declared`; `None` when it is not that field.

    A file may hold only some children of a struct, in any order: an append may leave out a nullable one, and an update of
    one child writes that child alone (pylance 15.0.0). `whole` asks for every child: in a packed struct, which is one
    column, and in a map's entries.
    """
    if blobs.is_blob_field(declared):
        return [field.id()] if _is_blob_descriptor(column) else None
    if _is_json(declared):
        return [field.id()] if _is_stored_json(column) else None
    if not field.children():
        return [field.id()] if column.type.equals(declared.type) else None
    if column.type.id != declared.type.id or (pa.types.is_fixed_size_list(declared.type) and column.type.list_size != declared.type.list_size):
        return None
    packed = rule.packs(declared)
    whole = whole or packed or bool(pa.types.is_map(declared.type))
    pairs = _paired_children(column.type, field, declared, whole=whole)
    if pairs is None:
        return None
    ids = [field.id()] if rule.at_2_0 else []
    for stored, child, wanted in pairs:
        beneath = None if stored.nullable and not wanted.nullable else _ids_held(stored, child, wanted, rule=rule, whole=whole)
        if beneath is None:
            return None
        ids.extend(beneath)
    return [field.id()] if packed else ids


def _paired_children(stored: pa.DataType, field: _LanceField, declared: pa.Field, *, whole: bool) -> list[tuple[pa.Field, _LanceField, pa.Field]] | None:
    """Each child the file holds, in its order, with the child of `declared` it is.

    `None` when the file holds a child the table does not have, one child twice, no child, or not every child where `whole`
    asks for it.
    """
    wanted = [(child, declared.type.field(i)) for i, child in enumerate(field.children())]
    found = [stored.field(i) for i in range(stored.num_fields)]
    if not pa.types.is_struct(declared.type):
        return [(child, *pair) for child, pair in zip(found, wanted, strict=True)] if len(found) == len(wanted) else None
    by_name = {arrow.name: (child, arrow) for child, arrow in wanted}
    names = [child.name for child in found]
    if not names or len(set(names)) < len(names) or not by_name.keys() >= set(names) or (whole and len(names) < len(wanted)):
        return None
    return [(child, *by_name[child.name]) for child in found]


def _refuse_other_field_ids(file: _Written, *, table: lance.LanceDataset) -> None:
    """The file declares the ids its footer's columns have in `table`, which has each of them as the same type."""
    index, path = file.fragment.id, file.data_file.path
    rule = _COLUMN_RULES.get(_format_version(table.data_storage_version), _LEAVES_ONLY)
    by_name = {field.name(): field for field in table.lance_schema.fields()}
    ids: list[int] = []
    for column in file.footer:
        if (field := by_name.get(column.name)) is None:
            raise _refuse(index, path, f"its footer holds a column {column.name!r} the table does not have")
        declared = table.schema.field(column.name)
        held = _ids_held(column, field, declared, rule=rule)
        if held is None:
            raise _refuse(index, path, _mismatch(column, declared))
        ids.extend(held)
    if file.data_file.fields != ids:
        raise _refuse(index, path, f"its columns are the table's field ids {ids} in that order, and it declares {file.data_file.fields}")


def _mismatch(column: pa.Field, declared: pa.Field) -> str:
    """Why a footer's column is not the table's field `declared`."""
    if blobs.is_blob_field(declared):
        return f"the table's blob column {column.name!r} is not a blob descriptor in the file"
    if blobs.holds_blob(declared):
        return (
            f"its column {column.name!r} is {column.type}, and the table's {declared.type} is stored with each blob field as its "
            "descriptor, a packed struct carrying lance-encoding:blob, and every other field as the table types it"
        )
    if _is_json(declared):
        return f"its column {column.name!r} is {column.type}, and the table's JSON is stored as Lance writes it, large_binary marked lance.json"
    return f"its column {column.name!r} is {column.type} and the table's is {declared.type}"


class _LanceField(Protocol):
    def id(self) -> int: ...

    def name(self) -> str: ...

    def children(self) -> Sequence[_LanceField]: ...


class _ColumnRule(BaseModel):
    """Which field ids a data file of one format version lists.

    A 2.0 file lists every field, parents first. A later one lists only the leaves, where a packed struct counts as a leaf
    (`lance_docs/lance/format/table/index.md` § Data Files).
    """

    model_config = ConfigDict(frozen=True)

    at_2_0: bool

    def packs(self, declared: pa.Field) -> bool:
        """Whether the file holds the struct `declared` as one column. A 2.0 file does for any `packed` value (13.0.0)."""
        return encoding.packs_at_2_0(declared) if self.at_2_0 else encoding.packs(declared)


_LEAVES_ONLY: Final = _ColumnRule(at_2_0=False)
_COLUMN_RULES: Final = frozendict({(2, 0): _ColumnRule(at_2_0=True)})


class FieldShape(BaseModel):
    """What fixes how Lance reads a stored column as a field, by field id."""

    model_config = ConfigDict(frozen=True)

    path: str
    parent: int | None
    #: For a field with children, their kind of nesting, with the length of a fixed-size list.
    type: str
    nullable: bool
    #: The field as a Lance filter names it. `None` inside a list or a map, which a filter does not reach.
    sql: str | None


def field_shapes(table: lance.LanceDataset) -> dict[int, FieldShape]:
    """The shape of each of the table's fields by its id, nested ones included. A blob field's own children are left out."""
    found: dict[int, FieldShape] = {}

    def walk(field: _LanceField, declared: pa.Field, *, parent: int | None, prefix: str, within: str | None) -> None:
        path, children = f"{prefix}{field.name()}", field.children()
        sql = None if within is None else f"{within}`{field.name().replace('`', '``')}`"
        nested = bool(children) and not blobs.is_blob_field(declared)
        length = f"[{declared.type.list_size}]" if pa.types.is_fixed_size_list(declared.type) else ""
        kind = f"nested {declared.type.id}{length}{' packed' if encoding.packs(declared) else ''}" if nested else str(declared.type)
        found[field.id()] = FieldShape(path=path, parent=parent, type=kind, nullable=declared.nullable, sql=sql)
        if nested:
            beneath = f"{sql}." if sql is not None and pa.types.is_struct(declared.type) else None
            for i, child in enumerate(children):
                walk(child, declared.type.field(i), parent=field.id(), prefix=f"{path}.", within=beneath)

    schema = table.schema
    for field in table.lance_schema.fields():
        walk(field, schema.field(field.name()), parent=None, prefix="", within="")
    return found


def blob_columns(table: lance.LanceDataset) -> list[str]:
    """The names of the table's columns that are, or hold, a blob field."""
    return [field.name for field in table.schema if blobs.holds_blob(field)]


class _Descriptor(BaseModel):
    """One non-null blob descriptor."""

    model_config = ConfigDict(frozen=True)

    #: The row and column it was read from, for an error message.
    where: str
    fragment_id: int
    field_id: int
    kind: int
    position: int
    size: int
    blob_id: int
    blob_uri: str


def verify_blob_sidecars(
    detached: lance.LanceDataset,
    added_files: Sequence[tuple[FragmentMetadata, DataFile]],
    columns: Sequence[str],
    *,
    external_bases: Sequence[base_registry.RecordedBase],
    object_sizes: Callable[[Sequence[str]], list[int | None]],
    sidecar_sizes: Callable[[Sequence[str]], list[int | None]],
) -> None:
    """Refuse a version whose new data files hold a blob whose bytes are missing, too short or outside the table.

    An external blob is read with the credentials of whoever reads the table, so one that names a foreign object would leak
    it. It must lie under one of `external_bases`.

    Args:
        detached: A detached commit of the version. Lance reads blob descriptors only through a dataset.
        added_files: Every data file the version adds, with its fragment. A `Merge` or a `DataReplacement` can add one to
            a fragment the table already holds, and it needs the check as much as a new fragment's file.
        columns: The columns that hold blobs.
        external_bases: The bases the catalog recorded for this table. Never take them from the manifest, which anyone with
            the table's write credential can change, nor from the configured prefixes, which other tenants share.
        object_sizes: Answers the size of each object by its URI, `None` for one that is absent.
        sidecar_sizes: Answers the size of each `.blob` file by its path under `data/`, `None` for one that is absent.

    Raises:
        InvalidInputError: A blob's bytes are missing or too short, or an external blob is outside `external_bases`.
        ServiceUnavailableError: The store did not answer for the descriptors or a sidecar's size.
    """
    added = {data_file.path for _, data_file in added_files}
    holding = {metadata.id for metadata, _ in added_files}
    fragments = [fragment for fragment in detached.get_fragments() if fragment.fragment_id in holding]
    files = {fragment.fragment_id: fragment.metadata.files for fragment in fragments}
    bases = _external_bases(detached, external_bases)
    # One batch at a time, because each descriptor takes over a kilobyte as a model and a commit may hold any number.
    furthest: dict[str, tuple[int, _Descriptor]] = {}
    for scanned in _scanned_descriptors(detached, fragments, columns):
        descriptors = [blob for blob in _descriptors(scanned, detached, columns) if (owner := _stored_by(blob, files)) is None or owner.path in added]
        _verify_external_blobs(descriptors, bases, object_sizes)
        _reach_sidecars(furthest, descriptors, files)
    _verify_sidecars(furthest, sidecar_sizes)


def _scanned_descriptors(detached: lance.LanceDataset, fragments: Sequence[LanceFragment], columns: Sequence[str]) -> Iterator[pa.RecordBatch]:
    """The descriptors in the blob `columns` of `fragments`, with each row's address, a batch at a time."""
    try:
        batch_rows = rows_a_batch(row_width(detached, columns).plain)
        yield from detached.scanner(columns=list(columns), fragments=list(fragments), with_row_address=True, batch_size=batch_rows).to_batches()
    except OSError as exc:
        if _names(exc, _UNREADABLE_FILE_MARKERS):
            raise InvalidInputError("commit refused: the appended fragments' blob descriptors are unreadable. Nothing was committed") from exc
        raise ServiceUnavailableError(
            f"cannot read the appended fragments' blob descriptors to verify their sidecars, so nothing was committed: {exc}"
        ) from exc


def _stored_by(blob: _Descriptor, files: Mapping[int, Sequence[DataFile]]) -> DataFile | None:
    """The data file that holds the descriptor, or `None` when no file of its fragment holds the field."""
    return next((data_file for data_file in files[blob.fragment_id] if blob.field_id in data_file.fields), None)


def _descriptors(scanned: pa.RecordBatch, table: lance.LanceDataset, columns: Sequence[str]) -> Iterator[_Descriptor]:
    ids = dict(_field_ids(table.lance_schema.fields(), ()))
    for column in columns:
        declared = table.schema.field(column)
        for value, address in zip(scanned.column(column).to_pylist(), scanned.column("_rowaddr").to_pylist(), strict=True):
            fragment, row = int(address) >> 32, int(address) & 0xFFFFFFFF
            yield from _value_descriptors(value, declared, fragment=fragment, row=row, ids=ids)


def _value_descriptors(value: object, declared: pa.Field, *, fragment: int, row: int, ids: dict[tuple[str, ...], int]) -> Iterator[_Descriptor]:
    """The blob descriptors in one value of the column `declared`; refuses a kind outside `_SERVED_KINDS`."""
    for path, names, blob in blobs.blob_descriptors(value, declared):
        where = f"fragment {fragment} row {row} of blob column {path!r}"
        if blob.get("kind") not in _SERVED_KINDS:
            raise InvalidInputError(
                f"commit refused: {where} is a blob of kind {blob.get('kind')}, and this catalog judges kinds {list(_SERVED_KINDS)}. Nothing was committed"
            )
        try:
            yield _Descriptor.model_validate({**blob, "where": where, "fragment_id": fragment, "field_id": ids[names]})
        except ValidationError as exc:
            raise InvalidInputError(
                f"commit refused: {where} is a blob of kind {blob.get('kind')} without a value its kind needs: {blob}. Nothing was committed"
            ) from exc


def _field_ids(fields: Sequence[_LanceField], parent: tuple[str, ...]) -> Iterator[tuple[tuple[str, ...], int]]:
    """Every field at any depth, as its names from the column down and its id."""
    for field in fields:
        names = (*parent, field.name())
        yield names, field.id()
        yield from _field_ids(field.children(), names)


def _external_bases(table: lance.LanceDataset, recorded: Sequence[base_registry.RecordedBase]) -> dict[int, str]:
    """The table's bases that `recorded` also holds as external blob bases, as base id to URI."""
    allowed = {(entry.path, entry.store) for entry in recorded if entry.role is base_registry.BaseRole.EXTERNAL_BLOB and not entry.is_dataset_root}
    declared = table.base_paths()
    return {base_id: base.path for base_id, base in declared.items() if not base.is_dataset_root and (normalise(base.path), store_of(base.path)) in allowed}


def _verify_external_blobs(descriptors: Sequence[_Descriptor], bases: dict[int, str], object_sizes: Callable[[Sequence[str]], list[int | None]]) -> None:
    pointers: list[tuple[str, _Descriptor]] = []
    for blob in descriptors:
        if blob.kind != _EXTERNAL_KIND:
            continue
        if not bases:
            raise InvalidInputError(
                f"commit refused: {blob.where} points at {blob.blob_uri!r} as an external blob, and the table has no external blob base. Nothing was committed"
            )
        base = bases.get(blob.blob_id)
        if base is None or not _RELATIVE_BLOB_URI.fullmatch(blob.blob_uri):
            raise InvalidInputError(
                f"commit refused: {blob.where} points at {blob.blob_uri!r} through base id {blob.blob_id}; an external blob is a path relative to one of the "
                f"table's external blob bases {sorted(bases.values())}. Nothing was committed"
            )
        pointers.append((f"{base.rstrip('/')}/{blob.blob_uri}", blob))
    if not pointers:
        return
    for (uri, blob), stored in zip(pointers, object_sizes([uri for uri, _ in pointers]), strict=True):
        if stored is None or blob.position + blob.size > stored:
            found = "does not exist" if stored is None else f"holds {stored} bytes"
            raise InvalidInputError(
                f"commit refused: {blob.where} names bytes {blob.position}..{blob.position + blob.size} of {uri}, which {found}. Nothing was committed"
            )


def _reach_sidecars(furthest: dict[str, tuple[int, _Descriptor]], descriptors: Sequence[_Descriptor], files: Mapping[int, Sequence[DataFile]]) -> None:
    """Record in `furthest` the end of the last byte `descriptors` name in each sidecar, with the descriptor that names it."""
    for blob in descriptors:
        if blob.kind not in _SIDECAR_KINDS or not blob.size:
            continue
        owner = _stored_by(blob, files)
        if owner is None:
            raise InvalidInputError(f"commit refused: {blob.where} is stored by no data file of its fragment. Nothing was committed")
        sidecar, end = f"{owner.path.removesuffix('.lance')}/{format(blob.blob_id, '032b')[::-1]}.blob", blob.position + blob.size
        if sidecar not in furthest or end > furthest[sidecar][0]:
            furthest[sidecar] = (end, blob)


def _verify_sidecars(furthest: Mapping[str, tuple[int, _Descriptor]], sidecar_sizes: Callable[[Sequence[str]], list[int | None]]) -> None:
    """Refuse a sidecar that is missing or ends before the last byte that a descriptor names in it."""
    if not furthest:
        return
    try:
        stored = sidecar_sizes(list(furthest))
    except OSError as exc:
        raise ServiceUnavailableError(f"cannot read the size of the appended fragments' blob sidecars to verify them, so nothing was committed: {exc}") from exc
    for (sidecar, (end, blob)), size in zip(furthest.items(), stored, strict=True):
        if size is None or size < end:
            found = "is missing" if size is None else f"holds {size} bytes"
            raise InvalidInputError(
                f"commit refused: {blob.where} points into a blob sidecar that is missing or shorter than it says: it names bytes up to {end} of "
                f"data/{sidecar}, which {found}. Nothing was committed"
            )

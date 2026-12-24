"""A create's `lance-encoding:*` settings are checked, and set on each field they act on.

The table keeps them and every later write encodes under them. Lance checks none of them at the create (pylance 13), so
a bad value would make every later append fail or panic.
"""

import json
from typing import TYPE_CHECKING
from urllib.parse import quote

import httpx2
import lance
import pyarrow as pa
import pytest
from lance import blob_field

from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE, encode_arrow_stream


if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator

    from fastapi.testclient import TestClient

ARROW_STREAM = {"content-type": ARROW_STREAM_MEDIA_TYPE}
INVALID_INPUT = 13
TABLE = "/v1/table/lance_catalog$db$t"
PREFIX = b"lance-encoding:"

#: One field of each shape the settings treat differently. Lance applies none of them to a fixed-size list's item.
SCHEMA = pa.schema(
    [
        pa.field("id", pa.int64()),
        pa.field("score", pa.float64()),
        pa.field("half", pa.float16()),
        pa.field("flag", pa.bool_()),
        pa.field("name", pa.string()),
        pa.field("tags", pa.list_(pa.string())),
        pa.field("point", pa.struct([pa.field("x", pa.float32()), pa.field("label", pa.string())])),
        pa.field("vec", pa.list_(pa.float32(), 2)),
    ]
)
LEAVES = {"id", "score", "half", "flag", "name", "tags.item", "point.x", "point.label"}


def _create(client: TestClient, properties: dict[str, str], schema: pa.Schema = SCHEMA) -> httpx2.Response:
    query = f"?properties={quote(json.dumps(properties))}" if properties else ""
    return client.post(f"{TABLE}/create{query}", content=encode_arrow_stream(schema.empty_table()), headers=ARROW_STREAM)


def _fields(fields: Iterable[pa.Field], prefix: str = "") -> Iterator[tuple[str, dict[bytes, bytes]]]:
    for field in fields:
        path = f"{prefix}{field.name}"
        yield path, dict(field.metadata or {})
        yield from _fields((field.type.field(i) for i in range(field.type.num_fields)), f"{path}.")


def _encoding_on_each_field(client: TestClient) -> dict[str, dict[str, str]]:
    described = client.post(f"{TABLE}/describe", json={})
    assert described.status_code == 200, described.text
    stamped = {
        path: {k.decode(): v.decode() for k, v in meta.items() if k.startswith(PREFIX)}
        for path, meta in _fields(lance.dataset(described.json()["table_uri"]).schema)
    }
    return {path: knobs for path, knobs in stamped.items() if knobs}


def _with_blob_threshold(value: str) -> pa.Schema:
    """A schema with a blob column whose inline threshold is `value`."""
    payload = blob_field("payload")
    return pa.schema(
        [pa.field("id", pa.int64()), payload.with_metadata({**(payload.metadata or {}), b"lance-encoding:blob-inline-size-threshold": value.encode()})]
    )


def _with_item_metadata(metadata: dict[str, str]) -> pa.Schema:
    """`SCHEMA` with `metadata` on the list's item, which a check of top-level fields only would miss."""
    tags = pa.field("tags", pa.list_(pa.field("item", pa.string(), metadata=metadata)))
    return SCHEMA.set(SCHEMA.get_field_index("tags"), tags)


@pytest.fixture
def client(real_ns_client: TestClient) -> TestClient:
    assert real_ns_client.post("/v1/namespace/lance_catalog$db/create", json={}).status_code == 200
    return real_ns_client


@pytest.mark.parametrize(
    ("properties", "schema", "detail"),
    [
        pytest.param(
            {"lance-encoding:compression": "bogus"},
            SCHEMA,
            "lance-encoding:compression='bogus' is not accepted: Lance takes one of ['fsst', 'lz4', 'none', 'zstd']",
            id="a-scheme-lance-does-not-know",
        ),
        pytest.param(
            {"lance-encoding:rle-threshold": "1.5"},
            SCHEMA,
            "lance-encoding:rle-threshold='1.5' is not accepted: Lance takes a decimal from 0 to 1",
            id="a-ratio-past-one",
        ),
        pytest.param(
            {"lance-encoding:dict-size-ratio": "0"},
            SCHEMA,
            "lance-encoding:dict-size-ratio='0' is not accepted: Lance takes a decimal above 0 and at most 1",
            id="a-ratio-of-zero-where-lance-panics",
        ),
        pytest.param(
            {"lance-encoding:dict-divisor": "1"},
            SCHEMA,
            "lance-encoding:dict-divisor='1' is not accepted: Lance takes an integer greater than 1",
            id="a-divisor-of-one",
        ),
        pytest.param(
            {"lance-encoding:compression": "lz4", "lance-encoding:compression-level": "9"},
            SCHEMA,
            "lance-encoding:compression-level is accepted only beside lance-encoding:compression=zstd: no other scheme takes a level",
            id="a-level-beside-lz4",
        ),
        pytest.param(
            {"lance-encoding:compression": "zstd", "lance-encoding:compression-level": "23"},
            SCHEMA,
            "lance-encoding:compression-level='23' is not accepted: zstd takes a level from 0 to 22",
            id="a-zstd-level-past-22",
        ),
        pytest.param(
            {"lance-encoding:compression": "zstd", "lance-encoding:compression-level": "1" * 5000},
            SCHEMA,
            f"lance-encoding:compression-level={'1' * 5000!r} is not accepted: Lance takes an integer of at most 19 digits",
            id="a-level-of-more-digits-than-python-converts",
        ),
        pytest.param(
            {"lance-encoding:structural-encoding": "fullzip"},
            SCHEMA,
            "lance-encoding:structural-encoding is not accepted: a forced layout overrides Lance's own choice on every later write to the table",
            id="a-forced-structural-encoding",
        ),
        pytest.param(
            {"lance-encoding:compresion": "zstd"},
            SCHEMA,
            "lance-encoding:compresion is not an encoding knob Lance defines; the knobs are ['lance-encoding:bss', 'lance-encoding:compression', "
            "'lance-encoding:compression-level', 'lance-encoding:dict-divisor', 'lance-encoding:dict-size-ratio', "
            "'lance-encoding:dict-values-compression', 'lance-encoding:dict-values-compression-level', 'lance-encoding:general', "
            "'lance-encoding:minichunk-size', 'lance-encoding:packed', 'lance-encoding:rle-threshold']",
            id="a-knob-lance-does-not-define",
        ),
        pytest.param(
            {"lance-encoding:minichunk-size": "0"},
            SCHEMA,
            "lance-encoding:minichunk-size='0' is not accepted: Lance takes a number of bytes from 1 to 9223372036854775807",
            id="a-chunk-of-no-bytes",
        ),
        pytest.param(
            {"lance-encoding:minichunk-size": str(2**63)},
            SCHEMA,
            "lance-encoding:minichunk-size='9223372036854775808' is not accepted: Lance takes a number of bytes from 1 to 9223372036854775807",
            id="a-chunk-size-lance-skips",
        ),
        pytest.param(
            {},
            _with_item_metadata({"lance-encoding:dict-size-ratio": "7"}),
            "lance-encoding:dict-size-ratio='7' is not accepted: Lance takes a decimal above 0 and at most 1",
            id="a-bad-value-on-a-payload-fields-own-metadata",
        ),
        pytest.param(
            {},
            _with_blob_threshold("abc"),
            "lance-encoding:blob-inline-size-threshold='abc' is not accepted: Lance takes a non-negative integer",
            id="a-blob-threshold-that-is-no-integer",
        ),
    ],
)
def test_an_encoding_value_lance_cannot_honour_is_refused_at_create(client: TestClient, properties: dict[str, str], schema: pa.Schema, detail: str) -> None:
    refused = _create(client, properties, schema)

    assert (refused.status_code, refused.headers["content-type"]) == (400, "application/problem+json"), refused.text
    assert (refused.json()["code"], refused.json()["detail"]) == (INVALID_INPUT, detail)
    assert client.post(f"{TABLE}/describe", json={}).status_code == 404, "a refused create left a table behind"


@pytest.mark.parametrize(
    ("properties", "lands_on"),
    [
        pytest.param({"lance-encoding:compression": "zstd"}, LEAVES, id="general-compression-on-every-leaf"),
        pytest.param({"lance-encoding:rle-threshold": "0.2"}, LEAVES - {"flag"}, id="rle-on-every-leaf-but-boolean"),
        pytest.param({"lance-encoding:bss": "on"}, {"id", "score", "point.x"}, id="bss-on-the-32-and-64-bit-numeric-leaves"),
        pytest.param({"lance-encoding:packed": "true"}, {"point"}, id="packing-on-the-struct"),
        pytest.param({"lance-encoding:minichunk-size": "4096"}, {"name", "tags.item", "point.label"}, id="chunk-size-on-the-leaves-of-varying-length"),
    ],
)
def test_each_encoding_knob_lands_on_the_fields_it_acts_on(client: TestClient, properties: dict[str, str], lands_on: set[str]) -> None:
    created = _create(client, properties)
    assert created.status_code == 200, created.text

    assert _encoding_on_each_field(client) == dict.fromkeys(lands_on, properties)


def _table_uri(client: TestClient) -> str:
    return str(client.post(f"{TABLE}/describe", json={}).json()["table_uri"])


def _knob_set_outside_the_catalog(client: TestClient) -> None:
    """Set on a field, through pylance, a setting Lance accepts and the create door refuses."""
    lance.dataset(_table_uri(client)).update_field_metadata({"name": {"lance-encoding:structural-encoding": "miniblock"}})


@pytest.mark.parametrize(
    ("arrange", "door", "body", "status", "after"),
    [
        pytest.param(
            None,
            "update_field_metadata",
            {"updates": [{"path": "name", "metadata": {"lance-encoding:compression": "bogus"}}]},
            400,
            {},
            id="update-field-metadata-refuses-a-scheme-lance-does-not-know",
        ),
        pytest.param(
            _knob_set_outside_the_catalog,
            "alter_columns",
            {"alterations": [{"path": "name", "rename": "label"}]},
            200,
            {"label": {"lance-encoding:structural-encoding": "miniblock"}},
            id="a-rename-keeps-a-knob-the-field-already-held",
        ),
    ],
)
def test_a_door_that_changes_field_metadata_judges_only_the_knobs_it_adds(
    client: TestClient, arrange: Callable[[TestClient], None] | None, door: str, body: dict[str, object], status: int, after: dict[str, dict[str, str]]
) -> None:
    assert _create(client, {}).status_code == 200
    if arrange is not None:
        arrange(client)

    answer = client.post(f"{TABLE}/{door}", json=body)

    assert answer.status_code == status, answer.text
    assert _encoding_on_each_field(client) == after


_POINTS = pa.table({"point": pa.array([{"x": 1.0, "label": "a"}], SCHEMA.field("point").type), "raw": pa.array([b"r"], pa.large_binary())})


@pytest.mark.parametrize(
    ("outside", "path", "metadata", "status"),
    [
        pytest.param({}, "point", {"lance-encoding:packed": "true"}, 400, id="a-packing-the-files-do-not-have"),
        pytest.param({"lance-encoding:packed": "1"}, "point", {"lance-encoding:packed": None}, 200, id="a-packing-set-outside-the-catalog-is-taken-away"),
        pytest.param({}, "raw", {"ARROW:extension:name": "lance.blob.v2"}, 400, id="a-type-the-files-do-not-hold"),
        pytest.param({}, "raw", {"ARROW:extension:name": "acme.photo"}, 200, id="an-extension-name-lance-does-not-read"),
    ],
)
def test_a_setting_lance_reads_written_rows_by_is_not_given_to_them(
    client: TestClient, outside: dict[str, str | None], path: str, metadata: dict[str, str | None], status: int
) -> None:
    """Lance takes the change and then answers null for the rows it wrote before, or fails to read them (pylance 15.0.0)."""
    created = client.post(f"{TABLE}/create", content=encode_arrow_stream(_POINTS), headers=ARROW_STREAM)
    assert created.status_code == 200, created.text
    lance.dataset(_table_uri(client)).update_field_metadata({path: outside})

    answer = client.post(f"{TABLE}/update_field_metadata", json={"updates": [{"path": path, "metadata": metadata}]})

    assert answer.status_code == status, answer.text
    assert status == 200 or f"cannot change on column {path!r} once the table holds rows" in answer.json()["detail"]
    assert lance.dataset(_table_uri(client)).to_table()["point"].to_pylist() == [{"x": 1.0, "label": "a"}]


def test_an_overwrite_may_change_how_the_rows_are_laid_out(client: TestClient) -> None:
    assert client.post(f"{TABLE}/create", content=encode_arrow_stream(_POINTS), headers=ARROW_STREAM).status_code == 200
    packed = _POINTS.schema.field("point").with_metadata({"lance-encoding:packed": "true"})
    rows = _POINTS.cast(_POINTS.schema.set(0, packed))

    overwritten = client.post(f"{TABLE}/create?mode=Overwrite", content=encode_arrow_stream(rows), headers=ARROW_STREAM)

    assert overwritten.status_code == 200, overwritten.text
    assert lance.dataset(_table_uri(client)).to_table()["point"].to_pylist() == [{"x": 1.0, "label": "a"}]

"""A classified column is never vended raw, however a writer reshapes the table.

Lance stores columns written together in one data file, so a label on any field keeps the whole table from a direct
credential. A credential for any ref reads every ref's files, so a label on any ref does too.

A writer could otherwise shed the label: in pylance a same-type `alter_columns` drops the field's metadata, `add_columns`
copies the values unlabelled, and `drop_columns` leaves earlier versions readable from the same file.
"""

import logging
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import lance
import pyarrow as pa
import pytest

from catalog.api.dependencies import get_vendor
from catalog.services.tables import commits
from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE, encode_arrow_stream
from tests.vendor_double import RecordingVendor


#: The Lance Namespace spec's error codes a stock client reads (`spec.yaml`).
INVALID_INPUT, PERMISSION_DENIED, INTERNAL = 13, 15, 18
TABLE = "/v1/table/lance_catalog$db$t"
PII = {"rask.classification": "pii"}


@pytest.fixture
def table(governed_catalog: Any) -> Iterator[tuple[Any, RecordingVendor]]:  # noqa: ANN401 — the conftest's GovernedCatalog
    """alice's table, bob a writer on its namespace, and a vendor that records every call: a credential minted and discarded is a grant."""
    catalog = governed_catalog
    vendor = RecordingVendor()
    catalog.client.app.dependency_overrides[get_vendor] = lambda: vendor
    catalog.store.write((catalog.person("alice"), "apply", "classification:pii"))
    alice = catalog.bearer("alice")
    assert catalog.create_in_the_estate("alice", "db").status_code == 200
    rows = pa.table(
        {
            "id": pa.array([1, 2], pa.int64()),
            "secret": pa.array(["a", "b"]),
            "payload": pa.array([{"ssn": "x"}, {"ssn": "y"}]),
            "contacts": pa.array([[("phone", "1")], [("phone", "2")]], pa.map_(pa.string(), pa.string())),
        }
    )
    created = catalog.client.post(f"{TABLE}/create", content=encode_arrow_stream(rows), headers={**alice, "Content-Type": ARROW_STREAM_MEDIA_TYPE})
    assert created.status_code == 200, created.text
    granted = catalog.client.post("/management/v1/namespace/lance_catalog$db/access/grant", json={"user": "dex~bob", "relation": "writer"}, headers=alice)
    assert granted.status_code == 200, granted.text
    yield catalog, vendor
    catalog.client.app.dependency_overrides.pop(get_vendor, None)


def _label(catalog: Any, path: str, *, branch: str | None = None) -> None:  # noqa: ANN401
    body: dict[str, Any] = {"updates": [{"path": path, "metadata": PII}], **({"branch": branch} if branch else {})}
    labelled = catalog.client.post(f"{TABLE}/update_field_metadata", json=body, headers=catalog.bearer("alice"))
    assert labelled.status_code == 200, labelled.text


def _bob(catalog: Any, door: str, body: dict[str, Any]) -> tuple[int, int | None]:  # noqa: ANN401
    answered = catalog.client.post(f"{TABLE}/{door}", json=body, headers=catalog.bearer("bob"))
    return answered.status_code, answered.json().get("code") if answered.status_code != 200 else None


def _vended(catalog: Any) -> tuple[str | None, dict[str, str] | None]:  # noqa: ANN401
    """What bob is given for the table: the credentials door's mode, and the storage options of describe."""
    door = catalog.client.post("/management/v1/table/lance_catalog$db$t/credentials", headers=catalog.bearer("bob"))
    assert door.status_code == 200, door.text
    described = catalog.client.post(f"{TABLE}/describe", json={"vend_credentials": True}, headers=catalog.bearer("bob"))
    assert described.status_code == 200, described.text
    return door.json().get("mode"), described.json().get("storage_options")


@pytest.mark.parametrize(
    ("label", "branch", "laundering", "refused"),
    [
        pytest.param("secret", None, [("drop_columns", {"columns": ["secret"]})], [(400, INVALID_INPUT)], id="a-writer-drops-the-labelled-column"),
        pytest.param(
            "secret",
            None,
            [("alter_columns", {"alterations": [{"path": "secret", "data_type": {"type": "utf8"}}]})],
            [(400, INVALID_INPUT)],
            id="a-writer-recasts-it-to-the-same-type",
        ),
        pytest.param(
            "secret",
            None,
            [("add_columns", {"new_columns": [{"name": "leak", "expression": "secret"}]}), ("drop_columns", {"columns": ["secret"]})],
            [(403, PERMISSION_DENIED), (400, INVALID_INPUT)],
            id="a-writer-copies-it-then-drops-it",
        ),
        pytest.param("secret", None, [("update", {"updates": [["id", "length(secret)"]]})], [(403, PERMISSION_DENIED)], id="an-update-reads-it"),
        pytest.param(
            "contacts",
            None,
            [("update", {"updates": [["secret", "contacts['phone']"]]})],
            [(403, PERMISSION_DENIED)],
            id="an-update-looks-up-a-key-in-it",
        ),
        pytest.param(
            "secret",
            None,
            [("update", {"updates": [["id", "7"]]}), ("update", {"updates": [["id", "id + 1"]]})],
            [(200, None), (200, None)],
            id="an-update-reads-no-labelled-column",
        ),
        pytest.param(
            "secret",
            None,
            [
                ("add_columns", {"new_columns": [{"name": "a'b", "expression": "id"}]}),
                ("add_columns", {"new_columns": [{"name": "leak", "expression": "concat(`a'b`, secret, 'x')"}]}),
            ],
            [(200, None), (403, PERMISSION_DENIED)],
            id="a-copy-hides-behind-a-quote-in-a-column-name",
        ),
        pytest.param(
            "secret",
            None,
            [
                ("alter_columns", {"alterations": [{"path": "secret", "rename": "Secret"}]}),
                ("add_columns", {"new_columns": [{"name": "SECRET", "expression": "'x'"}]}),
                ("add_columns", {"new_columns": [{"name": "leak", "expression": "Secret"}]}),
            ],
            [(200, None), (200, None), (403, PERMISSION_DENIED)],
            id="a-copy-hides-behind-a-column-whose-name-differs-in-case",
        ),
        pytest.param(
            "secret",
            None,
            [
                ("alter_columns", {"alterations": [{"path": "secret", "rename": "current_date"}]}),
                ("add_columns", {"new_columns": [{"name": "leak", "expression": "current_date"}]}),
            ],
            [(200, None), (403, PERMISSION_DENIED)],
            id="a-copy-hides-behind-a-column-name-that-is-sql",
        ),
        pytest.param(
            "secret", None, [("alter_columns", {"alterations": [{"path": "secret", "rename": "taxpayer_id"}]})], [(200, None)], id="a-writer-renames-it"
        ),
        pytest.param("payload.ssn", None, [], [], id="the-label-is-on-a-nested-field"),
        pytest.param("secret", "work", [], [], id="the-label-is-on-a-branch"),
    ],
)
def test_a_classified_table_stays_unvendable_raw_whatever_a_writer_does(
    table: tuple[Any, RecordingVendor],
    label: str,
    branch: str | None,
    laundering: list[tuple[str, dict[str, Any]]],
    refused: list[tuple[int, int]],  # noqa: ANN401
) -> None:
    catalog, vendor = table
    if branch:
        made = catalog.client.post(f"{TABLE}/branches/create", json={"name": branch}, headers=catalog.bearer("alice"))
        assert made.status_code == 200, made.text
    _label(catalog, label, branch=branch)

    answers = [_bob(catalog, door, body) for door, body in laundering]

    store = {"aws_region": "us-east-1", "allow_http": "false", "aws_virtual_hosted_style_request": "false"}
    assert (answers, _vended(catalog), vendor.calls) == (refused, ("server_mediated", store), [])


@pytest.mark.parametrize(
    ("door", "body", "expression"),
    [
        pytest.param("update", {"updates": [["id", "length(secret)"]]}, "'length(secret)'", id="update"),
        pytest.param("add_columns", {"new_columns": [{"name": "leak", "expression": "secret"}]}, "'secret'", id="add-columns"),
    ],
)
def test_a_column_labelled_while_a_write_is_served_is_not_copied(
    table: tuple[Any, RecordingVendor],
    door: str,
    body: dict[str, Any],
    expression: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The label and a new row land between the write's first check and its commit, so the write plans again on them."""
    catalog, _ = table
    check = commits.expressions_that_may_read_a_label
    before: list[lance.LanceDataset] = []

    def alice_labels_after_the_first_check(dataset: lance.LanceDataset, expressions: list[str]) -> list[str]:
        monkeypatch.setattr(commits, "expressions_that_may_read_a_label", check)
        read = check(dataset, expressions)
        _label(catalog, "secret")
        contacts = pa.array([[("phone", "3")]], pa.map_(pa.string(), pa.string()))
        row = encode_arrow_stream(pa.table({"id": pa.array([3], pa.int64()), "secret": ["a new secret"], "payload": [{"ssn": "z"}], "contacts": contacts}))
        inserted = catalog.client.post(f"{TABLE}/insert", content=row, headers={**catalog.bearer("alice"), "Content-Type": ARROW_STREAM_MEDIA_TYPE})
        assert inserted.status_code == 200, inserted.text
        before.append(lance.dataset(dataset.uri))
        return read

    monkeypatch.setattr(commits, "expressions_that_may_read_a_label", alice_labels_after_the_first_check)

    answered = catalog.client.post(f"{TABLE}/{door}", json=body, headers=catalog.bearer("bob"))

    after = lance.dataset(before[0].uri)
    assert (answered.status_code, answered.json()["code"], after.to_table().to_pydict(), after.version) == (
        403,
        PERMISSION_DENIED,
        before[0].to_table().to_pydict(),
        before[0].version,
    )
    assert answered.json()["detail"] == (
        f"can_classify required on lance_catalog$db$t: the expression {expression} reads a classified column, or Lance cannot plan it "
        "without the classified columns, so check its spelling"
    )


@pytest.mark.parametrize(
    ("door", "body"),
    [
        pytest.param("/management/v1/table/lance_catalog$db$t/credentials", None, id="the-credentials-door"),
        pytest.param("/management/v1/table/lance_catalog$db$t/credentials?branch=work", None, id="the-credentials-door-for-a-branch"),
        pytest.param(f"{TABLE}/describe", {"vend_credentials": True}, id="describe"),
    ],
)
def test_a_classified_table_whose_open_fails_is_vended_to_no_one(
    table: tuple[Any, RecordingVendor], door: str, body: dict[str, Any] | None, caplog: pytest.LogCaptureFixture
) -> None:
    """The labels are read off the table's open, so an open that fails says nothing about them. A 500's body is redacted, so
    only the log line tells the vend's own refusal from a crash."""
    catalog, vendor = table
    _label(catalog, "secret")
    location = catalog.client.post(f"{TABLE}/describe", json={}, headers=catalog.bearer("alice")).json()["location"]
    for manifest in (Path(location.removeprefix("file://")) / "_versions").glob("*.manifest"):
        manifest.write_bytes(b"not a manifest")

    with caplog.at_level(logging.WARNING, logger="catalog.core.vending"):
        answered = catalog.client.post(door, json=body, headers=catalog.bearer("bob"))

    assert (answered.status_code, answered.headers["content-type"], answered.json().get("code")) == (500, "application/problem+json", INTERNAL)
    assert [record.getMessage() for record in caplog.records if record.name == "catalog.core.vending"] == ["vend_open_failed"]
    assert vendor.calls == []


@pytest.mark.parametrize(
    ("door", "answered_as"),
    [
        pytest.param("/management/v1/table/lance_catalog$db$t/credentials", (200, "server_mediated", None), id="main-is-served-through-the-catalog"),
        pytest.param("/management/v1/table/lance_catalog$db$t/credentials?branch=work", (500, None, INTERNAL), id="a-branch-is-refused"),
    ],
)
def test_a_table_whose_branches_cannot_be_listed_is_vended_no_credential(
    table: tuple[Any, RecordingVendor], door: str, answered_as: tuple[int, str | None, int | None]
) -> None:
    """An unlisted branch may hold a label, so main is served through the catalog, and a vend for a branch, which cannot be
    told to exist, is refused. The branch file is one Lance cannot parse, which fails the listing with a `RuntimeError`."""
    catalog, vendor = table
    made = catalog.client.post(f"{TABLE}/branches/create", json={"name": "work"}, headers=catalog.bearer("alice"))
    assert made.status_code == 200, made.text
    location = catalog.client.post(f"{TABLE}/describe", json={"vend_credentials": False}, headers=catalog.bearer("alice")).json()["location"]
    (Path(location.removeprefix("file://")) / "_refs" / "branches" / "work.json").write_text("not json")

    answered = catalog.client.post(door, headers=catalog.bearer("bob"))

    assert (answered.status_code, answered.json().get("mode"), answered.json().get("code")) == answered_as, answered.text
    assert vendor.calls == []


def test_the_maintenance_identity_is_vended_the_maintain_tier_of_a_classified_table(table: tuple[Any, RecordingVendor]) -> None:
    """Maintenance's own session already reads every byte, and it signs a cleanup with this vend or not at all: answered
    server-mediated, a classified table would never have a version reclaimed."""
    catalog, vendor = table
    _label(catalog, "secret")
    catalog.store.write((catalog.person("sweep"), "maintenance", "warehouse:lance_catalog"))

    vended = catalog.client.post("/management/v1/table/lance_catalog$db$t/credentials", params={"tier": "maintain"}, headers=catalog.bearer("sweep"))

    assert (vended.status_code, vended.json().get("mode")) == (200, "direct"), vended.text
    assert [call["tier"] for call in vendor.calls] == ["maintain"]


def test_a_writer_cannot_create_a_table_carrying_a_label(table: tuple[Any, RecordingVendor]) -> None:
    # Setting a label at create asks what setting one later asks.
    catalog, _ = table
    field = pa.field("secret", pa.string(), metadata={b"rask.classification": b"pii"})
    rows = encode_arrow_stream(pa.table({"secret": pa.array(["a"])}, schema=pa.schema([field])))

    created = catalog.client.post(
        "/v1/table/lance_catalog$db$u/create", content=rows, headers={**catalog.bearer("bob"), "Content-Type": ARROW_STREAM_MEDIA_TYPE}
    )

    assert (created.status_code, created.json().get("code")) == (403, PERMISSION_DENIED), created.text


def test_a_label_openfga_cannot_name_is_refused_as_bad_input_at_create(table: tuple[Any, RecordingVendor]) -> None:
    # `classification:a#b` is no OpenFGA object, which the gate would read as an outage: 503 for a caller's bad input.
    catalog, _ = table
    field = pa.field("secret", pa.string(), metadata={b"rask.classification": b"a#b"})
    rows = encode_arrow_stream(pa.table({"secret": pa.array(["a"])}, schema=pa.schema([field])))

    created = catalog.client.post(
        "/v1/table/lance_catalog$db$u/create", content=rows, headers={**catalog.bearer("alice"), "Content-Type": ARROW_STREAM_MEDIA_TYPE}
    )

    assert (created.status_code, created.json().get("code")) == (400, INVALID_INPUT), created.text

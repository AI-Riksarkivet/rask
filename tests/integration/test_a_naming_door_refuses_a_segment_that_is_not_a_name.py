"""Every door that names a new table or namespace refuses a segment that is not a name.

A name is 1 to 255 characters of NFC text without `$`, `+`, `/`, control or invisible characters, and without whitespace
at its ends. A whole identifier is at most 2,048 bytes, which its database index can hold. Each case pairs one door with
one shape.
"""

from pathlib import Path
from typing import Any
from urllib.parse import quote
from uuid import uuid4

import lance_namespace
import pyarrow as pa
import pytest
from fastapi.testclient import TestClient
from lance_namespace import CreateNamespaceRequest

from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE, encode_arrow_stream
from lakehouse.naming import UUID_PROPERTY


INVALID_INPUT = 13
ARROW = {"content-type": ARROW_STREAM_MEDIA_TYPE}
ROWS = encode_arrow_stream(pa.table({"id": pa.array([1], pa.int64())}))
#: A name of the longest length, three bytes a character. Four of them pass the 2,048 bytes of an identifier.
CJK = "\u6f22" * 255


@pytest.fixture
def wc(real_ns_client: TestClient) -> TestClient:
    """The catalog with namespace `wc`, which holds the one table `wc$src`."""
    assert real_ns_client.post("/v1/namespace/lance_catalog$wc/create", json={}).status_code == 200
    created = real_ns_client.post("/v1/table/lance_catalog$wc$src/create", content=ROWS, headers=ARROW)
    assert created.status_code == 200, created.text
    return real_ns_client


def _send(client: TestClient, door: str, body: dict[str, Any] | None) -> Any:  # noqa: ANN401 — an httpx Response
    """POST rows to a table's create door, and `body` as JSON to any other."""
    if door.startswith("/v1/table/") and door.endswith("/create"):
        return client.post(door, content=ROWS, headers=ARROW)
    return client.post(door, json=body or {})


@pytest.mark.parametrize(
    ("door", "body", "named"),
    [
        pytest.param("/v1/table/lance_catalog$wc$e%CC%81/create", None, "Unicode NFC", id="create-a-name-not-in-nfc"),
        pytest.param("/v1/table/lance_catalog$wc$t%01/declare", None, "control character", id="declare-a-control-character"),
        pytest.param("/v1/table/lance_catalog$wc$t%E2%80%AEx/create", None, "bidirectional", id="create-a-name-that-reorders-its-line"),
        pytest.param("/v1/namespace/lance_catalog$wc$t%E2%80%8Bx/create", None, "invisible", id="namespace-create-a-zero-width-space"),
        pytest.param("/v1/table/lance_catalog$wc$src/rename", {"new_table_name": "t\u2060x"}, "invisible", id="rename-to-a-word-joiner"),
        pytest.param("/v1/table/lance_catalog$wc$$t/register", {"location": "elsewhere"}, "at least one character", id="register-an-empty-segment"),
        pytest.param(f"/v1/namespace/lance_catalog$wc${'n' * 256}/create", None, "at most 255 characters", id="namespace-create-256-characters"),
        pytest.param("/v1/namespace/lance_catalog$wc$a%2Bb/create", None, "'+'", id="namespace-create-a-literal-plus"),
        pytest.param("/v1/materialized_view/wc$mv%20/create", None, "whitespace", id="view-create-trailing-whitespace"),
        pytest.param("/v1/table/lance_catalog$wc$a%2Fb/create", None, "'/'", id="create-an-encoded-slash"),
        pytest.param("/v1/table/lance_catalog$wc$src/rename", {"new_table_name": "a$b"}, "'$'", id="rename-the-delimiter-in-the-name"),
        pytest.param("/v1/table/lance_catalog$wc$src/rename", {"new_table_name": "a/b"}, "'/'", id="rename-a-slash-in-the-name"),
        pytest.param(
            "/v1/table/lance_catalog$wc$src/rename",
            {"new_namespace_id": ["lance_catalog", " wc"], "new_table_name": "b"},
            "whitespace",
            id="rename-into-a-namespace-that-is-not-a-name",
        ),
        pytest.param(f"/v1/table/lance_catalog${CJK}${CJK}${CJK}${CJK}/register", {"location": "elsewhere"}, "2048 bytes", id="register-past-the-byte-bound"),
        pytest.param(
            "/v1/table/lance_catalog$wc$src/rename",
            {"new_namespace_id": ["lance_catalog", CJK, CJK, CJK], "new_table_name": CJK},
            "2048 bytes",
            id="rename-into-a-destination-past-the-byte-bound",
        ),
        pytest.param(
            "/v1/table/batch-commit",
            {"operations": [{"declare_table": {"id": ["lance_catalog", "wc", ""]}}]},
            "at least one character",
            id="batch-commit-an-empty-id",
        ),
        pytest.param(
            "/v1/table/version/batch-create", {"entries": [{"id": ["lance_catalog", "wc", "t\u0085"]}]}, "control character", id="batch-create-a-c1-control"
        ),
    ],
)
def test_a_naming_door_refuses_a_segment_that_is_not_a_name(wc: TestClient, door: str, body: dict[str, Any] | None, named: str) -> None:
    refused = _send(wc, door, body)

    assert (refused.status_code, refused.headers["content-type"]) == (400, "application/problem+json"), refused.text
    assert refused.json()["code"] == INVALID_INPUT, refused.text
    assert named in refused.json()["detail"], refused.text
    assert wc.get("/v1/namespace/lance_catalog$wc/table/list").json()["tables"] == ["src"], "a refused request made or moved a table"
    assert wc.get("/v1/namespace/lance_catalog$wc/list").json()["namespaces"] == [], "a refused request made a namespace"


def test_a_name_that_stands_is_reached_whatever_it_holds(wc: TestClient, tmp_path: Path) -> None:
    """Only a new name is refused. A namespace that already has a zero-width space in its name can be described, filled
    and dropped."""
    held = "t\u200bx"
    lance_namespace.connect("dir", {"root": str(tmp_path)}).create_namespace(
        CreateNamespaceRequest(id=["lance_catalog", "wc", held], properties={UUID_PROPERTY: str(uuid4())})
    )
    namespace = f"lance_catalog$wc${quote(held)}"

    answers = [
        wc.post(f"/v1/namespace/{namespace}/describe", json={}),
        wc.post(f"/v1/table/{namespace}$t/create", content=ROWS, headers=ARROW),
        wc.post(f"/v1/table/{namespace}$t/describe", json={}),
        wc.post(f"/v1/table/{namespace}$t/drop", json={}),
        wc.post(f"/v1/namespace/{namespace}/drop", json={}),
    ]

    assert [answer.status_code for answer in answers] == [200] * 5, [answer.text for answer in answers]


def test_an_identifier_at_the_byte_bound_is_kept(wc: TestClient) -> None:
    """A table whose whole identifier is exactly 2,048 bytes is made and listed."""
    outer, inner = f"lance_catalog${CJK}", f"lance_catalog${CJK}${CJK}"
    table = f"{inner}${CJK[:166]}xxxx"
    assert len(table.encode()) == 2048
    for namespace in (outer, inner):
        assert wc.post(f"/v1/namespace/{namespace}/create", json={}).status_code == 200

    declared = wc.post(f"/v1/table/{table}/declare", json={})

    assert declared.status_code == 200, declared.text
    assert wc.get(f"/v1/namespace/{inner}/table/list", params={"include_declared": "true"}).json()["tables"] == [table.rsplit("$", 1)[1]]


@pytest.mark.parametrize(
    "name",
    [
        pytest.param("a*b?c", id="iam-wildcards"),
        pytest.param("sp ace", id="a-space-between-characters"),
        pytest.param("x" * 255, id="255-characters"),
        pytest.param("نامه\u200cها", id="the-joiner-persian-spells-with"),
    ],
)
def test_a_name_holds_any_other_character(wc: TestClient, name: str) -> None:
    """`*` and `?` are safe: they would widen a storage policy, but a table's files lie under its uuid."""
    path = f"/v1/table/lance_catalog$wc${name.replace(' ', '%20').replace('?', '%3F')}"

    declared = wc.post(f"{path}/declare", json={})

    assert declared.status_code == 200, declared.text
    assert name in wc.get("/v1/namespace/lance_catalog$wc/table/list", params={"include_declared": "true"}).json()["tables"]

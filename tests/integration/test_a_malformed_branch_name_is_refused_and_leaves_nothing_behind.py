"""A malformed branch name is refused before anything is written.

A refusal that came after a write would leave files that make a retry, or a create of the nearest valid name, fail. The
cases are one name per rule of Lance's branch grammar, and names the grammar allows and the store cannot hold: a `.`
segment, and a name whose URL-encoded reference file is longer than 255 bytes.
"""

from pathlib import Path
from urllib.parse import urlsplit

import pyarrow as pa
import pytest
from fastapi.testclient import TestClient

from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE, encode_arrow_stream


ARROW = {"content-type": ARROW_STREAM_MEDIA_TYPE}
TABLE = "lance_catalog$b1$t"


def _create(client: TestClient, name: str) -> tuple[int, int | None]:
    response = client.post(f"/v1/table/{TABLE}/branches/create", json={"name": name})
    return response.status_code, response.json().get("code")


def _branch_objects(table_dir: Path) -> list[str]:
    """Everything under the table's branch directories (`tree/`) and its refs (`_refs/`)."""
    return sorted(str(path.relative_to(table_dir)) for directory in ("tree", "_refs") for path in (table_dir / directory).rglob("*"))


@pytest.mark.parametrize(
    ("name", "collapses_to"),
    [
        pytest.param("", "a", id="empty"),
        pytest.param("/a", "a", id="leading-slash"),
        # This names `tree/` itself.
        pytest.param("/", "a", id="only-a-slash"),
        pytest.param("a//b", "a/b", id="consecutive-slashes"),
        pytest.param("a..b", "a", id="double-dot"),
        pytest.param("a\\b", "a/b", id="backslash"),
        pytest.param("a b", "a", id="invalid-character"),
        pytest.param("a.lock", "a", id="lock-suffix"),
        pytest.param(".", "a", id="dot"),
        pytest.param("a/./b", "a/b", id="dot-segment"),
        pytest.param("a" * 251, "a", id="ref-file-of-256-bytes"),
        pytest.param("ä" * 85, "a", id="non-ascii-ref-file-of-515-bytes"),
        pytest.param("a/" * 84 + "a", "a", id="nested-ref-file-of-342-bytes"),
    ],
)
def test_a_malformed_branch_name_is_refused_on_every_try_and_leaves_nothing_behind(real_ns_client: TestClient, name: str, collapses_to: str) -> None:
    rows = pa.table({"id": pa.array(range(3), pa.int64())})
    assert real_ns_client.post("/v1/namespace/lance_catalog$b1/create", json={}).status_code == 200
    assert real_ns_client.post(f"/v1/table/{TABLE}/create", content=encode_arrow_stream(rows), headers=ARROW).status_code == 200
    table_dir = Path(urlsplit(real_ns_client.post(f"/v1/table/{TABLE}/describe", json={}).json()["table_uri"]).path)
    client = TestClient(real_ns_client.app, raise_server_exceptions=False)

    answers = [_create(client, name), _create(client, name)]
    left = _branch_objects(table_dir)
    answers.append(_create(client, collapses_to))

    assert (answers, left) == ([(400, 13), (400, 13), (200, None)], [])

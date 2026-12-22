"""A branch named inside another branch's directory is refused at create, and one a table already has survives.

Lance stores branch `a/_versions` at `tree/a/_versions/`, which is also where `a` keeps its own manifests, so reclaiming
or deleting `a` can destroy it. pylance 15 creates no such pair, but it reads one, and a registered table may hold one.
"""

import shutil
import subprocess
import sys
import time
from datetime import timedelta
from pathlib import Path
from urllib.parse import quote, urlsplit

import lance
import pyarrow as pa
import pytest
from fastapi.testclient import TestClient

from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE, encode_arrow_stream
from maintenance.services.expiry import ExpiryPolicy, ExpiryTarget, expire_versions


ARROW = {"content-type": ARROW_STREAM_MEDIA_TYPE}
TABLE = "lance_catalog$b1$t"


def _rows(n: int) -> pa.Table:
    return pa.table({"id": pa.array(range(n), pa.int64())})


def _plant_branch(location: str, name: str, version: int) -> None:
    """Cut branch `name` from main's `version`, a name pylance 15 refuses.

    It cuts a branch of the same length and replaces the name everywhere pylance wrote it: the ref's file name, the
    directory, the manifest and the transaction.
    """
    stand_in = "z" * len(name)
    lance.dataset(location).create_branch(stand_in, version)
    root = Path(urlsplit(location).path)
    for path in sorted((root / "tree" / stand_in).rglob("*")):
        if path.is_file():
            planted = root / "tree" / name / path.relative_to(root / "tree" / stand_in)
            planted.parent.mkdir(parents=True, exist_ok=True)
            planted.write_bytes(path.read_bytes().replace(stand_in.encode(), name.encode()))
    shutil.rmtree(root / "tree" / stand_in)
    (root / "_refs" / "branches" / f"{stand_in}.json").rename(root / "_refs" / "branches" / f"{quote(name, safe='')}.json")


@pytest.fixture
def legacy(real_ns_client: TestClient) -> tuple[TestClient, str]:
    """A table with branch `a`, and `a/_versions` cut from main's version 1, so its versions are older than `a`'s."""
    assert real_ns_client.post("/v1/namespace/lance_catalog$b1/create", json={}).status_code == 200
    assert real_ns_client.post(f"/v1/table/{TABLE}/create?mode=overwrite", content=encode_arrow_stream(_rows(3)), headers=ARROW).status_code == 200
    location = real_ns_client.post(f"/v1/table/{TABLE}/describe", json={}).json()["table_uri"]
    lance.write_dataset(_rows(3), location, mode="append")
    lance.dataset(location).create_branch("a").insert(_rows(2))
    lance.dataset(location).checkout_version(("a", None)).insert(_rows(2))
    _plant_branch(location, "a/_versions", 1)
    lance.dataset(location).create_branch("p/q")
    return real_ns_client, location


def _cold_rows(location: str, branch: str) -> subprocess.CompletedProcess[str]:
    """Count `branch`'s rows in a new process, since a handle already open still reads deleted manifests."""
    code = f"import lance; print(lance.dataset({location!r}).checkout_version(({branch!r}, None)).count_rows())"
    return subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=False)


@pytest.mark.parametrize(
    ("name", "status", "code"),
    [
        pytest.param("b/_indices", 400, 13, id="reserved-segment"),
        pytest.param("a/b", 409, 19, id="inside-an-existing-branch"),
        pytest.param("p", 409, 19, id="around-an-existing-branch"),
    ],
)
def test_a_name_whose_directory_would_share_files_is_refused_at_create(legacy: tuple[TestClient, str], name: str, status: int, code: int) -> None:
    client, location = legacy

    response = client.post(f"/v1/table/{TABLE}/branches/create", json={"name": name})

    assert (response.status_code, response.json().get("code")) == (status, code), response.text
    assert name not in lance.dataset(location).branches.list()


def _sweep(client: TestClient, location: str) -> None:
    del client
    # Long enough that every planted version is older than the 1 ms threshold.
    time.sleep(0.05)
    expire_versions(ExpiryTarget(uri=f"{location}/tree/a", storage_options={}), ExpiryPolicy(older_than=timedelta(milliseconds=1)))


def _gc_door(client: TestClient, location: str) -> None:
    del location
    response = client.post(f"/management/v1/table/{TABLE}/maintenance/run?branch=a", json={"retain_versions": 1})
    assert (response.status_code, response.json().get("code")) == (409, 19), response.text


def _version_delete(client: TestClient, location: str) -> None:
    del location
    response = client.post(f"/v1/table/{TABLE}/version/delete", json={"branch": "a", "ranges": [{"start_version": 1, "end_version": 2}]})
    assert (response.status_code, response.json().get("code")) == (409, 19), response.text


@pytest.mark.parametrize(
    "reclaim", [pytest.param(_sweep, id="sweep"), pytest.param(_gc_door, id="maintenance-run"), pytest.param(_version_delete, id="version-delete")]
)
def test_a_reclaim_of_a_branch_leaves_the_branch_inside_it_readable(legacy: tuple[TestClient, str], reclaim) -> None:  # noqa: ANN001
    client, location = legacy

    reclaim(client, location)

    cold = _cold_rows(location, "a/_versions")
    assert (cold.returncode, cold.stdout.strip()) == (0, "3"), cold.stderr[-300:]


@pytest.mark.parametrize(
    ("fork", "status", "left"),
    [
        pytest.param(False, (200, None), ["p/q"], id="nested-branches-go-with-it"),
        # pylance refuses to delete a branch another was cut from, but only after `a/_versions` is gone, so the door must
        # refuse first.
        pytest.param(True, (409, 19), ["a", "a/_versions", "c", "p/q"], id="a-fork-refuses-the-whole-delete"),
    ],
)
def test_deleting_a_branch_leaves_nothing_under_its_directory(
    legacy: tuple[TestClient, str], fork: bool, status: tuple[int, int | None], left: list[str]
) -> None:
    client, location = legacy
    if fork:
        lance.dataset(location).create_branch("c", ("a", None))

    response = client.post(f"/v1/table/{TABLE}/branches/delete", json={"name": "a"})

    answer = (response.status_code, response.json().get("code"))
    assert (answer, sorted(lance.dataset(location).branches.list())) == (status, left), response.text
    tree_a = Path(urlsplit(location).path) / "tree" / "a"
    assert tree_a.exists() is fork, sorted(str(p) for p in tree_a.rglob("*"))


def test_two_creates_of_nesting_names_on_one_table_never_both_land(legacy: tuple[TestClient, str], monkeypatch: pytest.MonkeyPatch) -> None:
    """`n/m` is asked for while `n`'s create is inside pylance. The two names are two ref files, so no conditional write
    makes the creates collide."""
    client, location = legacy
    create_branch = lance.LanceDataset.create_branch
    rival: list[tuple[int, int | None]] = []
    # Set before the rival is sent, so a rival that reaches pylance does not send another.
    raced: list[bool] = []

    def _create_then_race(
        self: lance.LanceDataset,
        branch: str,
        reference: int | str | tuple[str | None, int | None] | None = None,
        storage_options: dict[str, str] | None = None,
    ) -> lance.LanceDataset:
        if not raced:
            raced.append(True)
            answered = client.post(f"/v1/table/{TABLE}/branches/create", json={"name": "n/m"})
            rival.append((answered.status_code, answered.json().get("code")))
        return create_branch(self, branch, reference, storage_options)

    monkeypatch.setattr(lance.LanceDataset, "create_branch", _create_then_race)

    answer = client.post(f"/v1/table/{TABLE}/branches/create", json={"name": "n"})

    assert answer.status_code == 200, answer.text
    assert rival == [(409, 14)], f"a create of a name nesting with one being created was not refused: {rival}"
    assert sorted(name for name in lance.dataset(location).branches.list() if name.startswith("n")) == ["n"]

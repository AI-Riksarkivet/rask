"""A request sent again under the same `Idempotency-Key` gets the first answer and changes nothing more.

Without a key a repeated Overwrite writes the table again, and a repeat of a create, drop or rename that succeeded is
answered as a failure. The key is optional, because the Lance Namespace spec has no such header and a stock client must
work without it.
"""

import logging
from typing import TYPE_CHECKING, Any, NamedTuple

import pyarrow as pa
import pyarrow.ipc as ipc
import pytest

from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE, encode_arrow_stream
from lakehouse.governed.audit import AUDIT_LOGGER
from tests.callers import person


if TYPE_CHECKING:
    from fastapi.testclient import TestClient

ARROW_STREAM = {"content-type": ARROW_STREAM_MEDIA_TYPE}


def _rows(n: int = 3) -> bytes:
    return encode_arrow_stream(pa.table({"id": pa.array(range(n), pa.int64())}))


def _versions(client: TestClient, tid: str) -> Any:
    return client.post(f"/v1/table/{tid}/describe", json={}).json()


def _version(client: TestClient, tid: str) -> int:
    return int(client.post(f"/v1/table/{tid}/describe", json={"load_detailed_metadata": True}).json()["version"])


def _keyed_doors(app: Any) -> tuple[set[str], set[str]]:
    """The doors that declare `Idempotency-Key` and the doors that require it, each as `METHOD path`.

    Read from the OpenAPI document, since `app.routes` holds the mounted routers as wrappers and shows almost no door.
    """
    spec = app.openapi()
    declared: set[str] = set()
    required: set[str] = set()
    for path, ops in spec.get("paths", {}).items():
        for method in ("post", "delete"):
            for param in (ops.get(method) or {}).get("parameters", []):
                if param.get("in") == "header" and param.get("name") == "Idempotency-Key":
                    declared.add(f"{method.upper()} {path}")
                    if param.get("required"):
                        required.add(f"{method.upper()} {path}")
    return declared, required


class TestAReplayIsAnsweredNotReExecuted:
    def test_the_same_key_returns_the_first_answer_and_leaves_the_table_alone(self, real_ns_client: TestClient) -> None:
        assert real_ns_client.post("/v1/namespace/lance_catalog$db/create", json={}).status_code == 200
        headers = {**ARROW_STREAM, "Idempotency-Key": "6a1c9d5e-0f3b-4c2a-8e7d-1b2c3d4e5f60"}

        first = real_ns_client.post("/v1/table/lance_catalog$db$keyed/create", content=_rows(3), headers=headers)
        assert first.status_code == 200, first.text
        after_first = _versions(real_ns_client, "lance_catalog$db$keyed")
        second = real_ns_client.post("/v1/table/lance_catalog$db$keyed/create", content=_rows(3), headers=headers)

        assert second.status_code == 200, second.text
        assert second.json() == first.json(), "a replay must answer with the first attempt's response"
        assert _versions(real_ns_client, "lance_catalog$db$keyed") == after_first, "the replay re-executed the create"

        # The same key with other rows. The first create's answer would tell the caller that these rows are stored.
        other = real_ns_client.post("/v1/table/lance_catalog$db$keyed/create?mode=Overwrite", content=_rows(99), headers=headers)

        assert (other.status_code, other.json().get("code")) == (400, 13), other.text
        assert _versions(real_ns_client, "lance_catalog$db$keyed") == after_first, "the refused replay re-executed the create"

    def test_a_different_key_is_a_different_request(self, real_ns_client: TestClient) -> None:
        assert real_ns_client.post("/v1/namespace/lance_catalog$db/create", json={}).status_code == 200
        first = real_ns_client.post(
            "/v1/table/lance_catalog$db$two/create", content=_rows(), headers={**ARROW_STREAM, "Idempotency-Key": "6a1c9d5e-0f3b-4c2a-8e7d-1b2c3d4e5f61"}
        )
        assert first.status_code == 200, first.text
        after_first = _version(real_ns_client, "lance_catalog$db$two")

        second = real_ns_client.post(
            "/v1/table/lance_catalog$db$two/create?mode=Overwrite",
            content=_rows(5),
            headers={**ARROW_STREAM, "Idempotency-Key": "6a1c9d5e-0f3b-4c2a-8e7d-1b2c3d4e5f62"},
        )

        assert second.status_code == 200, second.text
        assert _version(real_ns_client, "lance_catalog$db$two") == after_first + 1, "a request under its own key was answered from another's"


class TestTheHeaderIsConstrainedAtTheDoor:
    @pytest.mark.parametrize("bad", ["..", "retry-1"])
    def test_a_key_that_is_not_a_uuid_is_refused(self, real_ns_client: TestClient, bad: str) -> None:
        """Answered 400, since the Lance Namespace spec has no 422."""
        response = real_ns_client.post("/v1/table/lance_catalog$db$y/create", content=_rows(), headers={**ARROW_STREAM, "Idempotency-Key": bad})

        assert (response.status_code, response.json().get("code")) == (400, 13), response.text


class TestTheDestructiveDoorsConvergeToo:
    """Run again, a drop or a rename finds nothing under the name and reports its own success as a failure."""

    def test_a_replayed_drop_answers_once_and_the_second_call_does_not_re_enter(self, real_ns_client: TestClient) -> None:
        assert real_ns_client.post("/v1/namespace/lance_catalog$db/create", json={}).status_code == 200
        assert real_ns_client.post("/v1/table/lance_catalog$db$doomed/create", content=_rows(), headers=ARROW_STREAM).status_code == 200
        headers = {"Idempotency-Key": "6a1c9d5e-0f3b-4c2a-8e7d-1b2c3d4e5f63"}

        first = real_ns_client.post("/v1/table/lance_catalog$db$doomed/drop", headers=headers)
        assert first.status_code == 200, first.text

        # Run again, the drop would answer that the table was not found.
        second = real_ns_client.post("/v1/table/lance_catalog$db$doomed/drop", headers=headers)

        assert second.status_code == 200, second.text
        assert second.json() == first.json()

    def test_a_replayed_cascade_drop_of_a_namespace_answers_once_and_does_not_re_enter(self, real_ns_client: TestClient) -> None:
        """Run again, the cascade would remove everything in a namespace created under the name since."""
        assert real_ns_client.post("/v1/namespace/lance_catalog$doomed/create", json={}).status_code == 200
        assert real_ns_client.post("/v1/table/lance_catalog$doomed$t/create", content=_rows(), headers=ARROW_STREAM).status_code == 200
        headers = {"Idempotency-Key": "6a1c9d5e-0f3b-4c2a-8e7d-1b2c3d4e5f6b"}

        first = real_ns_client.post("/v1/namespace/lance_catalog$doomed/drop", json={"behavior": "Cascade"}, headers=headers)
        assert first.status_code == 200, first.text
        assert real_ns_client.post("/v1/namespace/lance_catalog$doomed/create", json={}).status_code == 200
        second = real_ns_client.post("/v1/namespace/lance_catalog$doomed/drop", json={"behavior": "Cascade"}, headers=headers)

        assert (second.status_code, second.json()) == (200, first.json()), second.text
        assert real_ns_client.post("/v1/namespace/lance_catalog$doomed/describe", json={}).status_code == 200, "the replay dropped the namespace created since"

    def test_a_replayed_rename_does_not_report_the_success_as_a_missing_source(self, real_ns_client: TestClient) -> None:
        assert real_ns_client.post("/v1/namespace/lance_catalog$db/create", json={}).status_code == 200
        assert real_ns_client.post("/v1/table/lance_catalog$db$before/create", content=_rows(), headers=ARROW_STREAM).status_code == 200
        headers = {"Idempotency-Key": "6a1c9d5e-0f3b-4c2a-8e7d-1b2c3d4e5f64"}
        body = {"id": ["lance_catalog", "db", "before"], "new_table_name": "after"}

        first = real_ns_client.post("/v1/table/lance_catalog$db$before/rename", json=body, headers=headers)
        assert first.status_code == 200, first.text

        second = real_ns_client.post("/v1/table/lance_catalog$db$before/rename", json=body, headers=headers)

        assert second.status_code == 200, second.text
        assert real_ns_client.post("/v1/table/lance_catalog$db$after/describe", json={}).status_code == 200, "the destination must still be there"

    def test_each_door_owns_its_key_namespace(self, real_ns_client: TestClient) -> None:
        """A drop and a deregister send the same empty request on the same name. Under one key the deregister must not be
        answered with the drop's success."""
        table, keyed = "/v1/table/lance_catalog$db$shared", {"Idempotency-Key": "6a1c9d5e-0f3b-4c2a-8e7d-1b2c3d4e5f65"}
        assert real_ns_client.post("/v1/namespace/lance_catalog$db/create", json={}).status_code == 200
        assert real_ns_client.post(f"{table}/create", content=_rows(), headers=ARROW_STREAM).status_code == 200
        assert real_ns_client.post(f"{table}/drop", headers=keyed).status_code == 200
        assert real_ns_client.post(f"{table}/create", content=_rows(), headers=ARROW_STREAM).status_code == 200

        crossed = real_ns_client.post(f"{table}/deregister", headers=keyed)

        assert (crossed.status_code, crossed.json().get("code")) == (400, 13), crossed.text
        assert real_ns_client.post(f"{table}/describe", json={}).status_code == 200, "the refused deregister must leave the table"

    def test_a_key_reused_on_another_table_is_refused_and_the_table_is_left(self, real_ns_client: TestClient) -> None:
        """Answered with the first table's drop, the caller would believe the second table is gone."""
        assert real_ns_client.post("/v1/namespace/lance_catalog$db/create", json={}).status_code == 200
        for table in ("lance_catalog$db$one", "lance_catalog$db$other"):
            assert real_ns_client.post(f"/v1/table/{table}/create", content=_rows(), headers=ARROW_STREAM).status_code == 200
        keyed = {"Idempotency-Key": "6a1c9d5e-0f3b-4c2a-8e7d-1b2c3d4e5f66"}
        assert real_ns_client.post("/v1/table/lance_catalog$db$one/drop", headers=keyed).status_code == 200

        reused = real_ns_client.post("/v1/table/lance_catalog$db$other/drop", headers=keyed)

        assert (reused.status_code, reused.headers["content-type"], reused.json().get("code")) == (400, "application/problem+json", 13), reused.text
        assert real_ns_client.post("/v1/table/lance_catalog$db$other/describe", json={}).status_code == 200, "the refused drop must leave the table"


def _frame(ids: list[int], xs: list[int]) -> bytes:
    return encode_arrow_stream(pa.table({"id": pa.array(ids, pa.int64()), "x": pa.array(xs, pa.int64())}))


def _table_rows(client: TestClient, tid: str) -> dict[str, list[int]]:
    """The table's rows, by column, ordered by `id`."""
    response = client.post(f"/v1/table/{tid}/query", json={"k": 100, "vector": {}})
    assert response.status_code == 200, response.text
    return dict(ipc.open_file(pa.py_buffer(response.content)).read_all().sort_by("id").to_pydict())


class _TableWrite(NamedTuple):
    """A write a retry would apply twice: the request, one with other bytes, one with other parameters, and the answer."""

    path: str
    json: dict[str, Any] | None
    content: bytes | None
    other: dict[str, Any] | bytes
    #: Path, headers and JSON bytes. An update and a delete have all their parameters in the body, so theirs is the same
    #: document with other spacing, which also counts as another request.
    reworded: tuple[str, dict[str, str], bytes | None]
    answer: dict[str, int]

    def send(self, client: TestClient, tid: str, headers: dict[str, str], *, other: bool = False) -> Any:
        if self.content is not None:
            content = self.other if other else self.content
            assert isinstance(content, bytes), "an Arrow door's other request is bytes"
            return client.post(f"/v1/table/{tid}/{self.path}", content=content, headers={**ARROW_STREAM, **headers})
        return client.post(f"/v1/table/{tid}/{self.path}", json=self.other if other else self.json, headers=headers)

    def send_reworded(self, client: TestClient, tid: str, headers: dict[str, str]) -> Any:
        path, extra, document = self.reworded
        if self.content is not None:
            return client.post(f"/v1/table/{tid}/{path}", content=self.content, headers={**ARROW_STREAM, **extra, **headers})
        return client.post(f"/v1/table/{tid}/{path}", content=document, headers={"content-type": "application/json", **extra, **headers})


#: The run an insert is made in. The same rows under another run are another request.
_RUN = {"x-rask-run-id": "6a1c9d5e-0f3b-4c2a-8e7d-1b2c3d4e5f70", "x-rask-job-namespace": "pipelines", "x-rask-job": "nightly"}

_MERGE = "merge_insert?on=id&when_matched_update_all=true&when_not_matched_by_source_delete=true"

#: Each write is chosen so that applying it twice, with another writer's row in between, leaves other rows than applying it
#: once: the row is appended again, `x + 1` adds again, and the merge and the delete remove the other writer's row.
_TABLE_WRITES = {
    "insert": _TableWrite(
        "insert?mode=append",
        None,
        _frame([10], [10]),
        _frame([11, 12], [0, 0]),
        ("insert?mode=append", _RUN, None),
        {"num_inserted_rows": 1},
    ),
    "update": _TableWrite(
        "update",
        {"updates": [["x", "x + 1"]]},
        None,
        {"updates": [["x", "x + 5"]]},
        ("update", {}, b'{ "updates": [ ["x", "x + 1"] ] }'),
        {"updated_rows": 3},
    ),
    "merge_insert": _TableWrite(
        _MERGE,
        None,
        _frame([1], [100]),
        _frame([2], [200]),
        (f"{_MERGE}&when_not_matched_insert_all=true", {}, None),
        {"num_updated_rows": 1, "num_inserted_rows": 0, "num_deleted_rows": 2},
    ),
    "delete": _TableWrite("delete", {"predicate": "id >= 2"}, None, {"predicate": "id >= 3"}, ("delete", {}, b'{ "predicate": "id >= 2" }'), {}),
}

#: How the second request is sent: under the first one's key, with no key, or under a fresh key.
_FIRST_KEY = "6a1c9d5e-0f3b-4c2a-8e7d-1b2c3d4e5f67"
_RESENDS: dict[str, str | None] = {
    "same-key": _FIRST_KEY,
    "keyless": None,
    "fresh-key": "6a1c9d5e-0f3b-4c2a-8e7d-1b2c3d4e5f6c",
}


def _seeded(client: TestClient, *names: str) -> None:
    assert client.post("/v1/namespace/lance_catalog$db/create", json={}).status_code == 200
    for name in names:
        assert client.post(f"/v1/table/lance_catalog$db${name}/create", content=_frame([1, 2, 3], [0, 0, 0]), headers=ARROW_STREAM).status_code == 200


@pytest.mark.parametrize("door", list(_TABLE_WRITES))
class TestARetriedTableWriteCommitsOnce:
    """A caller gave up on a slow write, which may have committed, and sends it again. Another writer has committed since."""

    @pytest.mark.parametrize("resend", list(_RESENDS))
    def test_a_resend_under_its_key_answers_the_first_and_commits_nothing(self, real_ns_client: TestClient, door: str, resend: str) -> None:
        write = _TABLE_WRITES[door]
        tid = "lance_catalog$db$t"
        _seeded(real_ns_client, "t")
        before = _version(real_ns_client, tid)
        key = _RESENDS[resend]
        resent_key = {"Idempotency-Key": key} if key is not None else {}
        first_key = {"Idempotency-Key": _FIRST_KEY} if key is not None else {}

        first = write.send(real_ns_client, tid, first_key)
        assert (first.status_code, first.json()) == (200, {**write.answer, "version": before + 1}), first.text
        assert real_ns_client.post(f"/v1/table/{tid}/insert?mode=append", content=_frame([9], [0]), headers=ARROW_STREAM).status_code == 200
        between = (_table_rows(real_ns_client, tid), _version(real_ns_client, tid))
        again = write.send(real_ns_client, tid, resent_key)

        assert again.status_code == 200, again.text
        if resend == "same-key":
            assert again.json() == first.json(), "a resend under its key must answer the first attempt's response"
            assert (_table_rows(real_ns_client, tid), _version(real_ns_client, tid)) == between, f"the resent {door} committed again"
        else:
            assert _version(real_ns_client, tid) == between[1] + 1, "a resend with no key or a fresh one is a new request, applied again"
            assert _table_rows(real_ns_client, tid) != between[0]

    @pytest.mark.parametrize("request_sent", ["other-bytes", "other-parameters"])
    def test_the_key_sent_with_another_request_is_refused_and_commits_nothing(self, real_ns_client: TestClient, door: str, request_sent: str) -> None:
        write = _TABLE_WRITES[door]
        tid = "lance_catalog$db$t"
        _seeded(real_ns_client, "t")
        keyed = {"Idempotency-Key": _FIRST_KEY}
        assert write.send(real_ns_client, tid, keyed).status_code == 200
        assert real_ns_client.post(f"/v1/table/{tid}/insert?mode=append", content=_frame([9], [0]), headers=ARROW_STREAM).status_code == 200
        between = (_table_rows(real_ns_client, tid), _version(real_ns_client, tid))

        if request_sent == "other-bytes":
            refused = write.send(real_ns_client, tid, keyed, other=True)
        else:
            refused = write.send_reworded(real_ns_client, tid, keyed)

        assert (refused.status_code, refused.json().get("code")) == (400, 13), refused.text
        assert "different request" in refused.json()["detail"], refused.text
        assert (_table_rows(real_ns_client, tid), _version(real_ns_client, tid)) == between, f"the refused {door} committed"
        resent = write.send(real_ns_client, tid, keyed)
        assert (resent.status_code, _version(real_ns_client, tid)) == (200, between[1]), "the first request's own resend is still answered"

    def test_the_same_key_on_another_table_is_refused_and_the_table_is_left(self, real_ns_client: TestClient, door: str) -> None:
        write = _TABLE_WRITES[door]
        _seeded(real_ns_client, "t", "other")
        keyed = {"Idempotency-Key": "6a1c9d5e-0f3b-4c2a-8e7d-1b2c3d4e5f68"}
        assert write.send(real_ns_client, "lance_catalog$db$t", keyed).status_code == 200
        untouched = (_table_rows(real_ns_client, "lance_catalog$db$other"), _version(real_ns_client, "lance_catalog$db$other"))

        crossed = write.send(real_ns_client, "lance_catalog$db$other", keyed)

        assert (crossed.status_code, crossed.json().get("code")) == (400, 13), crossed.text
        assert (_table_rows(real_ns_client, "lance_catalog$db$other"), _version(real_ns_client, "lance_catalog$db$other")) == untouched

    @pytest.mark.parametrize("resent", ["same-request", "other-request"])
    def test_a_write_whose_answer_was_lost_is_found_in_its_commit(
        self, real_ns_client: TestClient, door: str, resent: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The write committed and its answer was lost. The commit carries the key and the answer, so the resend is answered
        from it, and another request under the key is still refused.

        Only the resend leaves an audit record of a replay, or the trail would read as a second write."""
        from catalog.api import idempotency as keyed_doors
        from catalog.api.security import authenticate
        from catalog.main import app

        def replays() -> list[tuple[str, str, str, str]]:
            trail = [vars(record) for record in caplog.records if record.name == AUDIT_LOGGER]
            return [
                (record["audit.outcome"], record["audit.subject"], record["audit.resource"], record["audit.table"])
                for record in trail
                if record["audit.action"] == "idempotent_replay"
            ]

        app.dependency_overrides[authenticate] = lambda: person("alice")
        caplog.set_level(logging.INFO, logger=AUDIT_LOGGER)
        write = _TABLE_WRITES[door]
        tid = "lance_catalog$db$lost"
        _seeded(real_ns_client, "lost")
        before = _version(real_ns_client, tid)
        keyed = {"Idempotency-Key": "6a1c9d5e-0f3b-4c2a-8e7d-1b2c3d4e5f69"}

        async def lost(*_args: object, **_kwargs: object) -> None:
            raise RuntimeError("the pod ended before the answer was recorded")

        with monkeypatch.context() as during:
            during.setattr(keyed_doors.Converge, "remember", lost)
            with pytest.raises(RuntimeError, match="the pod ended"):
                write.send(real_ns_client, tid, keyed)
        landed, by_the_write = _table_rows(real_ns_client, tid), replays()
        again = write.send(real_ns_client, tid, keyed, other=resent == "other-request")

        replayed = [] if resent == "other-request" else [("success", "dex~alice", f"table:{tid}", tid)]
        assert (by_the_write, replays()) == ([], replayed)
        if resent == "other-request":
            assert (again.status_code, again.json().get("code")) == (400, 13), again.text
        else:
            assert (again.status_code, again.json()) == (200, {**write.answer, "version": before + 1}), again.text
        assert (_table_rows(real_ns_client, tid), _version(real_ns_client, tid)) == (landed, before + 1), f"the {door} ran again"


class TestEveryDoorARetryWouldApplyAgainConverges:
    """The doors that take the key are those that make or end an object and those that write rows.

    The set is kept by hand: a new door that should take the key and does not fails nothing here. The creates of a project
    and of a warehouse take none, because repeating one finds the record already there.
    """

    def test_the_doors_the_rule_names_and_no_other_declare_the_key(self, real_ns_client: TestClient) -> None:
        want = {
            "POST /v1/table/{id}/create",
            "POST /v1/table/{id}/declare",
            "POST /v1/table/{id}/drop",
            "POST /v1/table/{id}/rename",
            "POST /v1/table/{id}/deregister",
            "POST /v1/table/{id}/register",
            "POST /v1/table/{id}/restore",
            "POST /v1/table/{id}/insert",
            "POST /v1/table/{id}/merge_insert",
            "POST /v1/table/{id}/update",
            "POST /v1/table/{id}/delete",
            "POST /management/v1/table/{id}/undrop",
            "POST /v1/namespace/{id}/create",
            "POST /v1/namespace/{id}/drop",
            "POST /management/v1/namespace/{id}/undrop",
            "DELETE /management/v1/warehouses/{warehouse_id}",
            "DELETE /management/v1/projects/{project_id}",
        }
        keyed, required = _keyed_doors(real_ns_client.app)

        assert required == set(), "a stock client sends no key, so a door that requires one refuses it"
        assert keyed == want, f"take no key: {sorted(want - keyed)}; take a key the rule gives them no reason to: {sorted(keyed - want)}"

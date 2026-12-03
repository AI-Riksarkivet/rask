"""`POST /v1/table/{id}/register` must not bring a dataset carrying reader flag 256 into governance.

Flag 256 (mixed data file versions) is sticky. Measured on pylance 12.0.0: a 2.1 table with stable row
ids that takes one append at ``data_storage_version="2.2"`` carries reader/writer flags (258, 258), and
no operation removes the bit. Maintenance then refuses the table on every tick, and pylance 11 and
lancedb 0.34 (lance core 8) cannot open it. The register door is how a dataset written outside rask
enters governance, so it answers 400 and leaves the namespace exactly as it found it.

The dir backend registers a location without opening it (measured on 12.0.0: a mixed table, an absent
location and a nested path are all accepted), so the door judges the dataset itself, off the location
the backend resolved, and deregisters what it attached when it refuses.

A dataset created without stable row ids is refused the same way: its `_rowid` is an address compaction
rewrites, Lance tracks no row versions for it, and its change feed would answer empty windows.

Only bit 256 is judged among the feature flags. An ingest-style dataset with an external base carries flag 16 and flags
(18, 18); a generic unsupported-features gate would refuse every externally based bronze registration.

The catalog's own re-registers (table undrop, namespace undrop) restore a table rask already governed.
Refusing there would strand it in the trash, so they register it and log a WARN instead.

Driven through the real app over a real ``dir`` namespace. Stubbed only where a test says so: the
pylance-11 open refusal the installed pylance cannot produce, the seed and emit spies that pin ordering,
and the failing deregister that forces the partial-apply path.
"""

import json
import logging
from collections.abc import Awaitable, Callable, Iterator
from pathlib import Path
from typing import Any, Literal

import lance
import pyarrow as pa
import pytest
from fastapi.testclient import TestClient

from lakehouse.lancekit.features import manifest_feature_flags
from tests.app_state import app_of


@pytest.fixture
def root(tmp_path: Path) -> Path:
    path = tmp_path / "lance-catalog"
    path.mkdir()
    return path


@pytest.fixture
def catalog(root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    """The catalog app as it boots, rooted on a local directory, with a recoverable drop configured."""
    from catalog.core.config import get_settings

    for key, value in {
        "LANCE_REST_IMPL": "dir",
        "LANCE_REST_ROOT": f"file://{root}",
        "LANCE_CONTROL_ROOT": f"file://{tmp_path / 'control'}",
        "LANCE_TRASH_GRACE_DAYS": "1",
        "LANCE_CONTROL_EMIT_ENABLED": "false",
        "LANCE_S3_ACCESS_KEY_ID": "x",
        "LANCE_S3_SECRET_ACCESS_KEY": "x",
        "LANCE_S3_ENDPOINT_URL": "http://127.0.0.1:9",
    }.items():
        monkeypatch.setenv(key, value)
    get_settings.cache_clear()

    from catalog.main import app

    with TestClient(app) as client:
        yield client
    # The app is the process's one catalog app: an override a test here sets would answer the next test's requests.
    app.dependency_overrides.clear()
    get_settings.cache_clear()


type _FileVersion = Literal["2.1", "2.2"]


def _write(uri: Path, ids: list[int], *, version: _FileVersion, initial_bases: list[lance.DatasetBasePath] | None = None) -> None:
    lance.write_dataset(
        pa.table({"id": pa.array(ids, pa.int64())}),
        str(uri),
        data_storage_version=version,
        enable_stable_row_ids=True,
        initial_bases=initial_bases,
    )


def _mix(uri: Path) -> None:
    """Append at 2.2 onto a 2.1 table — the one commit pylance 12 accepts and stamps with flag 256."""
    lance.write_dataset(pa.table({"id": pa.array([99], pa.int64())}), str(uri), mode="append", data_storage_version="2.2")
    assert manifest_feature_flags(lance.dataset(str(uri))) == (258, 258), "precondition: the append must have mixed the table"


def _create_namespace(client: TestClient, name: str) -> None:
    resp = client.post(f"/v1/namespace/{name}/create", json={})
    assert resp.status_code == 200, resp.text


def _is_registered(client: TestClient, table: str) -> bool:
    return client.post(f"/v1/table/{table}/exists").status_code == 200


def _mixed_warnings(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.levelno == logging.WARNING and "mixed_file_versions" in r.getMessage()]


def _mixed(uri: Path) -> None:
    _write(uri, [1, 2], version="2.1")
    _mix(uri)


def _opted_into_managed_blobs(uri: Path) -> None:
    """Schema metadata that activates Managed Blobs, a flag no commit clears."""
    schema = pa.schema([pa.field("id", pa.int64())], metadata={"lance.blob.managed": "true"})
    lance.write_dataset(pa.table({"id": pa.array([1, 2], pa.int64())}, schema=schema), str(uri), data_storage_version="2.2", enable_stable_row_ids=True)


def _carrying_a_mem_wal(uri: Path) -> None:
    """A MemWAL initialised: its shards would write under a MemWAL directory (`_<dir id>_mem_wal/` on pylance 15.0.0),
    which no credential the catalog vends may write."""
    _write(uri, [1, 2], version="2.2")
    lance.dataset(str(uri)).initialize_mem_wal(unsharded=True)


def _indexed_twice_on_one_fragment(uri: Path) -> None:
    """Two segments of one index covering fragment 0, which Lance commits (measured on pylance 13.0.0), though each
    segment covers a disjoint subset of fragments (`lance_docs/lance/format/index/index.md:54`)."""
    _write(uri, [1, 2], version="2.2")
    dataset = lance.dataset(str(uri))
    overlapping = [dataset.create_index_uncommitted("id", index_type="BTREE", name="id_idx", fragment_ids=[0]) for _ in range(2)]
    lance.LanceDataset.commit(str(uri), lance.LanceOperation.CreateIndex(new_indices=overlapping, removed_indices=[]), read_version=dataset.version)


class TestThePublicDoor:
    @pytest.mark.parametrize(
        ("written", "status", "code", "named"),
        [
            # The spec's InvalidInput code, naming the flag and the only measured remedy.
            pytest.param(_mixed, 400, 13, ("256", "recreate"), id="mixed-file-versions"),
            # The spec's Unsupported code: a feature the catalog does not serve.
            pytest.param(_carrying_a_mem_wal, 406, 0, ("MemWAL", "MemWAL directory"), id="a-mem-wal"),
            pytest.param(_opted_into_managed_blobs, 400, 13, ("lance.blob.managed", "no later commit"), id="a-flag-locking-key"),
            pytest.param(_indexed_twice_on_one_fragment, 400, 13, ("'id_idx'", "more than one of its segments"), id="overlapping-index-segments"),
        ],
    )
    def test_a_refused_table_is_refused_and_the_namespace_is_unchanged(
        self, catalog: TestClient, root: Path, written: Callable[[Path], None], status: int, code: int, named: tuple[str, ...]
    ) -> None:
        _create_namespace(catalog, "lance_catalog$db")
        written(root / "refused")

        resp = catalog.post("/v1/table/lance_catalog$db$t/register", json={"location": "refused"})

        assert (resp.status_code, resp.headers["content-type"], resp.json()["code"]) == (status, "application/problem+json", code), resp.text
        assert all(word.lower() in resp.json()["detail"].lower() for word in named), resp.json()["detail"]
        assert not _is_registered(catalog, "lance_catalog$db$t"), "a refused registration must leave nothing attached"
        listed = catalog.get("/v1/namespace/lance_catalog$db/table/list")
        assert listed.status_code == 200, listed.text
        assert listed.json().get("tables", []) == []

    def test_an_older_pylance_that_refuses_the_open_over_flag_256_is_the_same_400(
        self, catalog: TestClient, root: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """pylance 11 cannot open a flag-256 table at all. Its refusal names the flags, and that is the same fact."""
        from catalog.core import namespace as core_namespace

        _create_namespace(catalog, "lance_catalog$db")
        _write(root / "t", [1], version="2.1")

        real = core_namespace.lance.dataset

        def _refuse(uri: str, *a: Any, **k: Any) -> Any:
            # Only the registered dataset is refused; the namespace's own object index still opens.
            if str(uri).rstrip("/").endswith("/t"):
                raise ValueError("Not supported: This dataset cannot be read by this version of Lance. Please upgrade Lance to read this dataset.\n Flags: 258")
            return real(uri, *a, **k)

        monkeypatch.setattr(core_namespace.lance, "dataset", _refuse)

        resp = catalog.post("/v1/table/lance_catalog$db$t/register", json={"location": "t"})

        assert resp.status_code == 400, resp.text
        assert not _is_registered(catalog, "lance_catalog$db$t")

    @pytest.mark.parametrize(("case", "status"), [("mixed", 400), ("unstable", 400), ("compaction-config", 400), ("unreadable", 500), ("clean", 200)])
    def test_a_refused_dataset_keeps_no_owner_and_gains_no_lineage_node_or_event(
        self, catalog: TestClient, root: Path, monkeypatch: pytest.MonkeyPatch, case: str, status: int
    ) -> None:
        """The judgement runs before both emits and the seed written again once the claim holds the uuid, and a refusal
        takes back the seed written before the backend call ([[LH-588]]); the clean case proves the spies are wired.

        ``unstable`` is a dataset created without stable row ids: its `_rowid` is an address compaction
        rewrites and its change feed answers empty windows (`lance_docs/lance/format/table/row_id_lineage.md:73-83`).
        ``compaction-config`` carries a ``lance.compaction.*`` key, which Lance would plan a compaction from in place of the
        table's maintenance policy ([[LH-538]]).
        """
        from catalog.api import announcing
        from catalog.api.authz import object_grants
        from catalog.api.dependencies import get_control_emitter

        called: list[str] = []

        def _spy(name: str) -> Callable[..., Awaitable[None]]:
            async def _record(*_a: object, **_k: object) -> None:
                called.append(name)

            return _record

        class _Control:
            async def named(self, event: object) -> object:
                return event

            def seal(self, _event: object) -> None:
                called.append("control")

            async def send(self, *owed: object) -> None:
                del owed

        _create_namespace(catalog, "lance_catalog$db")
        if case == "unstable":
            lance.write_dataset(pa.table({"id": pa.array([1, 2], pa.int64())}), str(root / "t"), data_storage_version="2.2")
        else:
            _write(root / "t", [1, 2], version="2.1")
        if case == "mixed":
            _mix(root / "t")
        elif case == "compaction-config":
            lance.dataset(str(root / "t")).update_config({"lance.compaction.max_source_fragments": "2"})
        elif case == "unreadable":
            for manifest in (root / "t" / "_versions").iterdir():
                manifest.write_bytes(b"not a manifest")
        monkeypatch.setattr(object_grants, "seed_ownership", _spy("seed"))
        monkeypatch.setattr(object_grants, "take_back_seed", _spy("taken back"))
        monkeypatch.setattr(announcing, "seal_marker", _spy("lineage"))
        app_of(catalog).dependency_overrides[get_control_emitter] = _Control

        resp = catalog.post("/v1/table/lance_catalog$db$t/register", json={"location": "t"})

        assert resp.status_code == status, resp.text
        # A dataset the door cannot read is refused at its clone sources' read, before any seed: its bytes are there and
        # are no dataset, which no retry clears, so the answer is the spec's Internal and not a store that did not answer.
        seeded = {"clean": ["control", "lineage", "seed", "seed"], "unreadable": []}
        assert sorted(called) == seeded.get(case, ["seed", "taken back"]), called
        assert _is_registered(catalog, "lance_catalog$db$t") is (case == "clean"), "a refused registration must leave nothing attached"

    @pytest.mark.parametrize(("mix", "converged"), [(True, False), (False, True)])
    def test_a_re_register_never_converges_a_base_record_onto_a_mixed_dataset(
        self, catalog: TestClient, root: Path, monkeypatch: pytest.MonkeyPatch, mix: bool, converged: bool
    ) -> None:
        """The 409 path is where a retried, un-detached refusal lands: a clean dataset's base record still converges
        there, and a mixed dataset's never does."""
        from lakehouse.records import base_registry

        _create_namespace(catalog, "lance_catalog$db")
        _write(root / "t", [1, 2], version="2.1")
        assert catalog.post("/v1/table/lance_catalog$db$t/register", json={"location": "t"}).status_code == 200
        if mix:
            _mix(root / "t")
        claim_bases, recorded = base_registry.claim_bases, []

        def _recording(*args: Any, **kwargs: Any) -> object:  # noqa: ANN401 — the registry's own arguments, passed on
            recorded.append(True)
            return claim_bases(*args, **kwargs)

        monkeypatch.setattr(base_registry, "claim_bases", _recording)

        resp = catalog.post("/v1/table/lance_catalog$db$t/register", json={"location": "t"})

        assert resp.status_code == 409, resp.text
        assert bool(recorded) is converged

    def test_a_refusal_whose_detach_fails_is_a_503_not_a_clean_400(self, catalog: TestClient, root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """A 400 says nothing was attached; when the detach failed, the dataset IS attached, so the caller must hear it."""
        from catalog.api.v1.endpoints import tables

        _create_namespace(catalog, "lance_catalog$db")
        _write(root / "t", [1, 2], version="2.1")
        _mix(root / "t")
        call = tables.native.call

        def _no_detach(ns: Any, method: str, *args: object) -> Any:
            if method == "deregister_table":
                raise RuntimeError("store unavailable")
            return call(ns, method, *args)

        monkeypatch.setattr(tables.native, "call", _no_detach)

        resp = catalog.post("/v1/table/lance_catalog$db$t/register", json={"location": "t"})

        assert resp.status_code == 503, resp.text
        assert resp.json()["attached"] is True and "deregister" in resp.json()["remedy"]

    def test_a_registered_table_is_announced_at_its_resolved_location(self, catalog: TestClient, root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """The caller sends a relative location; the lineage edge and the control event must carry the absolute one."""
        from catalog.api import announcing
        from catalog.api.dependencies import get_control_emitter
        from lakehouse.events.control_events import CatalogControlEvent

        sent: dict[str, object] = {}

        async def _lineage(_emitter: object, marker: Any) -> None:  # noqa: ANN401 — the LineageMarker the door files
            sent["source_uri"] = marker.source_uri

        class _Control:
            async def named(self, event: CatalogControlEvent) -> CatalogControlEvent:
                return event

            def seal(self, event: CatalogControlEvent) -> None:
                sent["control"] = event.extra.get("location")

            async def send(self, *owed: object) -> None:
                del owed

        _create_namespace(catalog, "lance_catalog$db")
        _write(root / "t", [1], version="2.2")
        monkeypatch.setattr(announcing, "seal_marker", _lineage)
        app_of(catalog).dependency_overrides[get_control_emitter] = _Control

        assert catalog.post("/v1/table/lance_catalog$db$t/register", json={"location": "t"}).status_code == 200

        for key in ("source_uri", "control"):
            assert str(sent[key]).rstrip("/").endswith(str(root / "t")), f"{key} carried {sent[key]!r}, not the resolved location"

    def test_a_table_whose_only_unusual_flag_is_initial_bases_registers(
        self, catalog: TestClient, root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Flag 16 is what ingest's create_empty(external_base=...) writes, and it is not this door's business.

        The base is an APPROVED external base, as ingest's is (`approved_external_base`): a base nothing
        sanctions is refused for its own reason ([[LH-279]]), which is not the flag's.
        """
        from catalog.core.config import get_settings

        external = tmp_path / "source"
        external.mkdir()
        monkeypatch.setenv("LANCE_EXTERNAL_BLOB_BASES", json.dumps({f"file://{external}/": ["lance_catalog"]}))
        get_settings.cache_clear()
        _create_namespace(catalog, "lance_catalog$db")
        _write(root / "t", [1], version="2.2", initial_bases=[lance.DatasetBasePath(str(external), "source")])
        assert manifest_feature_flags(lance.dataset(str(root / "t"))) == (18, 18), "precondition: flag 16 plus stable row ids"

        resp = catalog.post("/v1/table/lance_catalog$db$t/register", json={"location": "t"})

        assert resp.status_code == 200, resp.text

    def test_a_location_holding_no_dataset_still_registers(self, catalog: TestClient) -> None:
        """The backend accepts an absent location, and there are no data files there to judge."""
        _create_namespace(catalog, "lance_catalog$db")

        resp = catalog.post("/v1/table/lance_catalog$db$t/register", json={"location": "nothing-here"})

        assert resp.status_code == 200, resp.text


class TestTheCatalogsOwnReRegisters:
    def test_a_table_undrop_restores_a_mixed_table_and_warns(self, catalog: TestClient, root: Path, caplog: pytest.LogCaptureFixture) -> None:
        _create_namespace(catalog, "lance_catalog$db")
        _write(root / "t", [1, 2], version="2.1")
        assert catalog.post("/v1/table/lance_catalog$db$t/register", json={"location": "t"}).status_code == 200
        assert catalog.post("/v1/table/lance_catalog$db$t/drop").status_code == 200
        assert not _is_registered(catalog, "lance_catalog$db$t"), "precondition: a recoverable drop detaches the table"
        _mix(root / "t")

        with caplog.at_level(logging.WARNING):
            resp = catalog.post("/management/v1/table/lance_catalog$db$t/undrop")

        assert resp.status_code == 200, resp.text
        assert _is_registered(catalog, "lance_catalog$db$t"), "the undrop must restore the table, not strand it in the trash"
        assert _mixed_warnings(caplog), "the restore of a mixed table must be visible to an operator"

    def test_a_namespace_undrop_restores_a_mixed_table_and_warns(self, catalog: TestClient, root: Path, caplog: pytest.LogCaptureFixture) -> None:
        _create_namespace(catalog, "lance_catalog$db")
        _write(root / "t", [1, 2], version="2.1")
        assert catalog.post("/v1/table/lance_catalog$db$t/register", json={"location": "t"}).status_code == 200
        dropped = catalog.post("/v1/namespace/lance_catalog$db/drop", json={"behavior": "Cascade"})
        assert dropped.status_code == 200, dropped.text
        _mix(root / "t")

        with caplog.at_level(logging.WARNING):
            resp = catalog.post("/management/v1/namespace/lance_catalog$db/undrop")

        assert resp.status_code == 200, resp.text
        assert _is_registered(catalog, "lance_catalog$db$t")
        assert _mixed_warnings(caplog)

    def test_a_clean_undrop_does_not_warn(self, catalog: TestClient, root: Path, caplog: pytest.LogCaptureFixture) -> None:
        _create_namespace(catalog, "lance_catalog$db")
        _write(root / "t", [1, 2], version="2.1")
        assert catalog.post("/v1/table/lance_catalog$db$t/register", json={"location": "t"}).status_code == 200
        assert catalog.post("/v1/table/lance_catalog$db$t/drop").status_code == 200

        with caplog.at_level(logging.WARNING):
            resp = catalog.post("/management/v1/table/lance_catalog$db$t/undrop")

        assert resp.status_code == 200, resp.text
        assert _mixed_warnings(caplog) == []

"""The register door refuses a dataset maintenance or readers cannot work with, above all one mixing data file versions.

Lance marks mixed file versions with reader flag 256, which no operation removes and which pylance 11 cannot open. Lance's
`dir` backend registers a location without opening it, so the door judges the dataset and detaches it when it refuses. An
undrop restores such a table all the same, since refusing would strand it in the trash.
"""

import json
from collections.abc import Awaitable, Callable, Iterator
from pathlib import Path
from typing import Any, Literal

import lance
import pyarrow as pa
import pytest
from fastapi.testclient import TestClient

from lakehouse.lancekit import manifest_wire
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
    # The process has one catalog app, so an override set here would answer the next test's requests.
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
    """Append at file version 2.2 onto a 2.1 table, which pylance commits and stamps with flag 256."""
    lance.write_dataset(pa.table({"id": pa.array([99], pa.int64())}), str(uri), mode="append", data_storage_version="2.2")
    assert manifest_feature_flags(lance.dataset(str(uri))) == (258, 258), "precondition: the append must have mixed the table"


def _create_namespace(client: TestClient, name: str) -> None:
    resp = client.post(f"/v1/namespace/{name}/create", json={})
    assert resp.status_code == 200, resp.text


def _is_registered(client: TestClient, table: str) -> bool:
    return client.post(f"/v1/table/{table}/exists").status_code == 200


def _mixed(uri: Path) -> None:
    _write(uri, [1, 2], version="2.1")
    _mix(uri)


def _opted_into_managed_blobs(uri: Path) -> None:
    """Schema metadata that activates Managed Blobs, a flag no commit clears."""
    schema = pa.schema([pa.field("id", pa.int64())], metadata={"lance.blob.managed": "true"})
    lance.write_dataset(pa.table({"id": pa.array([1, 2], pa.int64())}, schema=schema), str(uri), data_storage_version="2.2", enable_stable_row_ids=True)


def _opted_into_inline_deletions(uri: Path) -> None:
    """Config under which the next delete stamps a flag the catalog does not serve."""
    _write(uri, [1, 2], version="2.2")
    lance.dataset(str(uri)).update_config({"lance.deletions.inline_max_bytes": "4096"})


def _carrying_a_mem_wal(uri: Path) -> None:
    """Initialise a MemWAL, whose shards write under a directory no credential the catalog vends may write."""
    _write(uri, [1, 2], version="2.2")
    lance.dataset(str(uri)).initialize_mem_wal(unsharded=True)


def _keeping_its_deletions_in_the_manifest(uri: Path) -> None:
    """Move a deletion file into the manifest. That sets reader flag 524288, which maintenance does not support.

    The flag stays when the setting that led to it is taken away.
    """
    _write(uri, [1, 2], version="2.2")
    lance.dataset(str(uri)).delete("id = 1")
    dataset = lance.dataset(str(uri))
    dataset.update_config({"lance.deletions.inline_max_bytes": "65536"})
    assert dataset.optimize.inline_deletions() == 1, "precondition: the deletion must have moved"
    dataset.update_config({"lance.deletions.inline_max_bytes": None})


def _indexed_twice_on_one_fragment(uri: Path) -> None:
    """Two segments of one index covering fragment 0. Lance commits it, though its format says segments cover disjoint
    fragments.
    """
    _write(uri, [1, 2], version="2.2")
    dataset = lance.dataset(str(uri))
    overlapping = [dataset.create_index_uncommitted("id", index_type="BTREE", name="id_idx", fragment_ids=[0]) for _ in range(2)]
    lance.LanceDataset.commit(str(uri), lance.LanceOperation.CreateIndex(new_indices=overlapping, removed_indices=[]), read_version=dataset.version)


def _carrying_a_flag_lance_does_not_know(uri: Path) -> None:
    """Set bit 30 in the manifest's reader and writer flags, which pylance refuses to open.

    The fields are appended to the message, whose length is in its first four bytes, because a protobuf reader keeps the
    last of a field written twice.
    """
    _write(uri, [1, 2], version="2.2")
    (manifest,) = (uri / "_versions").glob("*.manifest")
    raw = manifest.read_bytes()
    start = int.from_bytes(raw[-16:-8], "little") + 4
    end = start + int.from_bytes(raw[start - 4 : start], "little")
    flags = manifest_wire.encode_varint(2 | 1 << 30)
    flagged = raw[start:end] + bytes([9 << 3]) + flags + bytes([10 << 3]) + flags
    manifest.write_bytes(raw[: start - 4] + len(flagged).to_bytes(4, "little") + flagged + raw[end:])


class TestThePublicDoor:
    @pytest.mark.parametrize(
        ("written", "status", "code", "named"),
        [
            # The spec's InvalidInput code, naming the flag and the remedy.
            pytest.param(_mixed, 400, 13, ("256", "recreate"), id="mixed-file-versions"),
            # The spec's Unsupported code: a feature the catalog does not serve.
            pytest.param(_carrying_a_mem_wal, 406, 0, ("MemWAL", "MemWAL directory"), id="a-mem-wal"),
            pytest.param(_carrying_a_flag_lance_does_not_know, 406, 0, ("1073741824 (unknown)",), id="a-flag-lance-does-not-know"),
            pytest.param(_keeping_its_deletions_in_the_manifest, 406, 0, ("524288 (inline deletions)", "maintenance"), id="a-flag-maintenance-refuses"),
            pytest.param(_opted_into_managed_blobs, 400, 13, ("lance.blob.managed", "without them"), id="a-flag-locking-key"),
            pytest.param(_opted_into_inline_deletions, 400, 13, ("lance.deletions.inline_max_bytes", "without them"), id="a-flag-locking-config-key"),
            pytest.param(_indexed_twice_on_one_fragment, 400, 13, ("'id_idx'", "more than one of its segments"), id="overlapping-index-segments"),
        ],
    )
    def test_a_refused_table_is_refused_and_the_namespace_is_unchanged(
        self, catalog: TestClient, root: Path, written: Callable[[Path], None], status: int, code: int, named: tuple[str, ...]
    ) -> None:
        _create_namespace(catalog, "lance_catalog$db")
        written(root / "refused")

        resp = catalog.post("/v1/table/lance_catalog$db$t/register", json={"location": "refused"})

        assert (resp.status_code, resp.headers["content-type"], resp.json().get("code")) == (status, "application/problem+json", code), resp.text
        assert all(word.lower() in resp.json()["detail"].lower() for word in named), resp.json()["detail"]
        assert not _is_registered(catalog, "lance_catalog$db$t"), "a refused registration must leave nothing attached"
        listed = catalog.get("/v1/namespace/lance_catalog$db/table/list")
        assert listed.status_code == 200, listed.text
        assert listed.json().get("tables", []) == []

    def test_an_older_pylance_that_refuses_the_open_over_flag_256_is_the_same_400(
        self, catalog: TestClient, root: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """pylance 11 cannot open a table with flag 256. Its refusal is stubbed, since the installed one opens it."""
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
        """The owner's grant is written before the backend call, so a refusal has to take it back.

        `unstable` was created without stable row ids, so compaction would change its `_rowid`s and its change feed answers
        empty windows. `compaction-config` carries a `lance.compaction.*` key, which Lance would obey in place of the table's
        maintenance policy.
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
        # A dataset the door cannot read is refused before any grant is written. Its bytes are there and are no dataset,
        # which no retry clears, so the answer is an internal error and no outage.
        seeded = {"clean": ["control", "lineage", "seed"], "unreadable": []}
        assert sorted(called) == seeded.get(case, ["seed", "taken back"]), called
        assert _is_registered(catalog, "lance_catalog$db$t") is (case == "clean"), "a refused registration must leave nothing attached"

    @pytest.mark.parametrize(("mix", "converged"), [(True, False), (False, True)])
    def test_a_re_register_never_converges_a_base_record_onto_a_mixed_dataset(
        self, catalog: TestClient, root: Path, monkeypatch: pytest.MonkeyPatch, mix: bool, converged: bool
    ) -> None:
        """The retry of a refusal that was never detached answers 409, where a clean dataset's base record is written again."""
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
        """A 400 says nothing was attached, and here the dataset still is."""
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
        assert resp.json()["attached"] is True and "the catalog detaches it" in resp.json()["remedy"]

    def test_a_registered_table_is_announced_at_its_resolved_location(self, catalog: TestClient, root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """The caller sends a relative location, which no reader of an event could resolve."""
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
        """Flag 16 marks a table that keeps data under another base. The base here is an approved one, since the door refuses
        any other whatever the flags."""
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
        _create_namespace(catalog, "lance_catalog$db")

        resp = catalog.post("/v1/table/lance_catalog$db$t/register", json={"location": "nothing-here"})

        assert resp.status_code == 200, resp.text


class TestTheCatalogsOwnReRegisters:
    def test_a_table_undrop_restores_a_mixed_table(self, catalog: TestClient, root: Path) -> None:
        _create_namespace(catalog, "lance_catalog$db")
        _write(root / "t", [1, 2], version="2.1")
        assert catalog.post("/v1/table/lance_catalog$db$t/register", json={"location": "t"}).status_code == 200
        assert catalog.post("/v1/table/lance_catalog$db$t/drop").status_code == 200
        assert not _is_registered(catalog, "lance_catalog$db$t"), "precondition: a recoverable drop detaches the table"
        _mix(root / "t")

        resp = catalog.post("/management/v1/table/lance_catalog$db$t/undrop")

        assert resp.status_code == 200, resp.text
        assert _is_registered(catalog, "lance_catalog$db$t"), "the undrop must restore the table, not strand it in the trash"

    def test_a_namespace_undrop_restores_a_mixed_table(self, catalog: TestClient, root: Path) -> None:
        _create_namespace(catalog, "lance_catalog$db")
        _write(root / "t", [1, 2], version="2.1")
        assert catalog.post("/v1/table/lance_catalog$db$t/register", json={"location": "t"}).status_code == 200
        dropped = catalog.post("/v1/namespace/lance_catalog$db/drop", json={"behavior": "Cascade"})
        assert dropped.status_code == 200, dropped.text
        _mix(root / "t")

        resp = catalog.post("/management/v1/namespace/lance_catalog$db/undrop")

        assert resp.status_code == 200, resp.text
        assert _is_registered(catalog, "lance_catalog$db$t")

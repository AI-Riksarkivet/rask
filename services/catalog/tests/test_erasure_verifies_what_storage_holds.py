"""An erasure's verification reports what storage holds.

A version stays listed after the store loses a file it names. A Lance session that read the version before still answers
the subject's row from its cache, so the verification opens a fresh one, and judges a version it cannot read whole
fragment by fragment.
"""

from collections.abc import Callable, Generator
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path
from typing import Any, Literal, cast

import lance
import lance_namespace
import pyarrow as pa
import pytest
from erasure_rig import PREDICATE, SUBJECT, Erase, erasure_doors, rows
from fastapi.testclient import TestClient
from lance.file import LanceFileReader
from lance_namespace import CreateNamespaceRequest, LanceNamespace
from tables_by_name import open_by_name

from catalog.core.config import Settings
from catalog.core.identifiers import with_minted_uuid
from catalog.services.erasure import ErasureReport, ref_heads, verify
from catalog.services.tables.creation import create_table
from catalog.services.tables.writes import read_arrow_body
from lakehouse.arrow_ipc import encode_arrow_stream
from lakehouse.database import Database
from lakehouse.records.control_root import ControlRoot
from lakehouse.storage.options import StorageOptions
from tests.catalog_settings import catalog_settings
from tests.door_tables import BODY_LIMIT, judged


_TABLE_ID = ["db", "subjects"]


def _alone(uri: str) -> None:
    """The subject alone in a fragment at main v2, which `work`, cut from it, keeps listed.

    The tag makes the erasure read main v2 through its own session before it drops the tag.
    """
    lance.write_dataset(rows("bob"), uri)
    lance.write_dataset(rows(SUBJECT), uri, mode="append")
    lance.dataset(uri).tags.create("snap", 2)
    lance.dataset(uri).create_branch("work", 2)


def _beside_a_large_base(uri: str) -> None:
    """The subject beside carol in a small fragment, after a base fragment too large for a compaction to rewrite."""
    lance.write_dataset(pa.table({"pii": pa.array([f"bob-{i}" for i in range(1_100_000)])}), uri)
    lance.write_dataset(rows(SUBJECT, "carol"), uri, mode="append")
    lance.dataset(uri).create_branch("work", 2)
    lance.write_dataset(rows("eve"), lance.dataset(uri).checkout_version(("work", None)), mode="append")


def _verify(
    uri: str,
    *,
    retention: timedelta = timedelta(0),
    reopen: Callable[[], Any] | None = None,
    dataset: Any = None,
    trusted: dict[str, int] | None = None,  # noqa: ANN401 — a lance.LanceDataset
) -> ErasureReport:
    """The verification of an obligation recorded at the heads of `trusted`, by default the table's heads now."""
    return verify(
        dataset if dataset is not None else lance.dataset(uri),
        storage_options=StorageOptions(),
        reopen=reopen or (lambda: lance.dataset(uri)),
        table="t",
        predicate=PREDICATE,
        retention=retention,
        trusted=trusted if trusted is not None else ref_heads(lance.dataset(uri)),
        history=None,
        derived=list,
    )


@pytest.fixture
def erase(erasure_job: Any) -> Erase:  # noqa: ANN401 — conftest.ErasureJob
    """Run the job on every ref, then the verification on main opened through `session`, a fresh one by default.

    With `lose`, storage loses the subject's files that no ref's head names in between.
    """

    def _erase(
        uri: str,
        *,
        retention: timedelta = timedelta(0),
        reopen: Callable[[], Any] | None = None,
        session: lance.Session | None = None,
        lose: bool = False,
    ) -> ErasureReport:
        recorded = ref_heads(lance.dataset(uri))
        erasure_job(uri, PREDICATE).run()
        if lose:
            _lose_the_subjects_files(uri)
        dataset = lance.dataset(uri, session=session) if session is not None else None
        return _verify(uri, retention=retention, reopen=reopen, dataset=dataset, trusted=recorded)

    return _erase


def _lose_the_subjects_files(uri: str) -> None:
    """Remove every data file under the table's root that holds the subject."""
    lost = _holding(uri)
    assert lost, "the subject must be on storage for its loss to be staged"
    for path in lost:
        (Path(uri) / path).unlink()


def _holding(uri: str) -> list[str]:
    return [str(p.relative_to(uri)) for p in Path(uri).rglob("*.lance") if SUBJECT.encode() in p.read_bytes()]


def _dangles(uri: str) -> bool:
    try:
        lance.dataset(uri).checkout_version((None, 2)).count_rows(filter=PREDICATE)
    except OSError:
        return True
    return False


@pytest.mark.parametrize("build", [_alone, _beside_a_large_base], ids=["alone", "large-base"])
def test_a_version_whose_subject_file_is_gone_is_not_a_residual(tmp_path: Path, build: Callable[[str], None], erase: Erase) -> None:
    uri = str(tmp_path / "subjects")
    build(uri)
    shared = lance.Session(metadata_cache_size_bytes=64 << 20, index_cache_size_bytes=64 << 20)
    assert _holding(uri), "the byte oracle must find the subject before the erasure, or finding nothing after it says nothing"
    assert lance.dataset(uri, session=shared).checkout_version((None, 2)).count_rows(filter=PREDICATE) == 1

    report = erase(uri, session=shared, lose=True)

    assert _holding(uri) == [] and _dangles(uri), "main v2 must be listed with the subject's file gone for this to be the right test"
    assert report.residual_versions == [], [(s.surface, s.outcome, s.detail) for s in report.surfaces]
    assert [(s.surface, s.outcome) for s in report.surfaces if s.outcome == "dangling"] == [("dangling:main@2", "dangling")]
    assert report.pinned_by == []
    assert report.complete is True


def _unavailable(*_: object, **__: object) -> None:
    raise RuntimeError("object store unavailable")


def _kept_by_a_tag(uri: str, monkeypatch: pytest.MonkeyPatch, erase: Erase) -> ErasureReport:
    """`work` drops the subject at v3 under a clean tag, then overwrites its head, so only the tag stands on main v2."""
    lance.write_dataset(rows("bob"), uri)
    lance.write_dataset(rows(SUBJECT), uri, mode="append")
    lance.dataset(uri).create_branch("work", 2).delete(PREDICATE)
    lance.dataset(uri).tags.create("kept", ("work", 3))
    lance.write_dataset(rows("zed"), lance.dataset(uri).checkout_version(("work", None)), mode="overwrite")
    return erase(uri, lose=True)


def _inside_the_window(uri: str, monkeypatch: pytest.MonkeyPatch, erase: Erase) -> ErasureReport:
    """Erased once with the subject's file lost, so main v2 dangles, then again under a window that keeps every version."""
    _alone(uri)
    erase(uri, lose=True)
    return erase(uri, retention=timedelta(days=1))


def _not_reclaimed(uri: str, monkeypatch: pytest.MonkeyPatch, erase: Erase) -> ErasureReport:
    """Erased once with the subject's file lost, so main v2 dangles, then again with every ref's cleanup failing."""
    _alone(uri)
    erase(uri, lose=True)
    monkeypatch.setattr(lance.LanceDataset, "cleanup_old_versions", _unavailable)
    return erase(uri)


def _holder_unread(uri: str, monkeypatch: pytest.MonkeyPatch, erase: Erase) -> ErasureReport:
    """The verification cannot list the versions of `work`, so whether one stands on main v2 is unknown."""
    _alone(uri)
    return erase(uri, reopen=lambda: _Failing(lance.dataset(uri), ("work", None), _Unlistable), lose=True)


@pytest.mark.parametrize(
    ("build", "keepers"),
    [
        (_kept_by_a_tag, ["tag:kept"]),
        (_inside_the_window, ["branch:work", "the retention window"]),
        (_not_reclaimed, ["history:main (not reclaimed)"]),
        (_holder_unread, ["a holder this could not read"]),
    ],
    ids=["a-tag", "the-window", "an-unreclaimed-ref", "an-unread-holder"],
)
def test_a_dangling_version_names_every_kind_of_keeper(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, build: Callable[[str, pytest.MonkeyPatch, Erase], ErasureReport], keepers: list[str], erase: Erase
) -> None:
    """What releases a dangling version depends on what keeps it."""
    uri = str(tmp_path / "subjects")

    report = build(uri, monkeypatch, erase)

    detail = next(s.detail for s in report.surfaces if s.surface == "dangling:main@2")
    assert f"until what keeps it lets go: {keepers}" in detail, detail


class _Forwarding:
    """A real Lance object with some members replaced."""

    def __init__(self, inner: Any) -> None:
        self._inner = inner

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


class _UnreadableFragment(_Forwarding):
    def count_rows(self, *args: Any, **kwargs: Any) -> int:
        raise OSError("transient read failure")

    def scanner(self, *args: Any, **kwargs: Any) -> Any:
        raise OSError("transient read failure")


class _UnreadableVersion(_Forwarding):
    """A version whose reads fail as a transient store error would, with every data file still present."""

    def count_rows(self, *args: Any, **kwargs: Any) -> int:
        raise OSError("transient read failure")

    def scanner(self, *args: Any, **kwargs: Any) -> Any:
        raise OSError("transient read failure")

    def get_fragments(self, filter: Any = None) -> list[_UnreadableFragment]:  # noqa: A002 — pylance's own keyword
        return [_UnreadableFragment(fragment) for fragment in self._inner.get_fragments(filter)]


class _Untracked(_UnreadableVersion):
    """An unreadable version whose file listing fails too, so no fragment can be judged."""

    def tracked_files(self, *args: Any, **kwargs: Any) -> Any:
        raise OSError("listing unavailable")


class _Unlistable(_Forwarding):
    def versions(self) -> list[dict[str, Any]]:
        raise OSError("version listing unavailable")


class _Failing(_Forwarding):
    """The verification's root handle, failing one reference the way the test names."""

    def __init__(self, inner: Any, reference: tuple[str | None, int | None], failure: type[_Forwarding]) -> None:
        super().__init__(inner)
        self._reference, self._failure = reference, failure

    def checkout_version(self, reference: Any) -> Any:
        handle = self._inner.checkout_version(reference)
        return self._failure(handle) if tuple(reference) == self._reference else handle


def _clean_v1_then_the_subject(uri: str) -> None:
    lance.write_dataset(rows("bob"), uri)
    lance.write_dataset(rows(SUBJECT), uri, mode="append")


def test_a_version_that_cannot_be_read_is_a_residual_while_its_files_remain(tmp_path: Path, erase: Erase) -> None:
    """Main v1 never held the subject, but a verification that cannot read it has not proved that."""
    uri = str(tmp_path / "subjects")
    _clean_v1_then_the_subject(uri)

    report = erase(uri, reopen=lambda: cast("Any", _Failing(lance.dataset(uri), (None, 1), _UnreadableVersion)), retention=timedelta(days=1))

    assert "main@1" in report.residual_versions
    assert "['main@1'] could not be read" in next(s.detail for s in report.surfaces if s.surface == "verify")
    assert not [s for s in report.surfaces if s.outcome == "dangling"]
    assert report.complete is False


def test_a_ref_whose_versions_cannot_be_listed_is_not_verified_clean(tmp_path: Path, erase: Erase) -> None:
    uri = str(tmp_path / "subjects")
    _clean_v1_then_the_subject(uri)
    lance.dataset(uri).create_branch("work", 1)

    report = erase(uri, reopen=lambda: cast("Any", _Failing(lance.dataset(uri), ("work", None), _Unlistable)), retention=timedelta(0))

    verify = next(s for s in report.surfaces if s.surface == "verify")
    assert (verify.outcome, "['work'] could not be listed" in verify.detail) == ("failed", True), verify.detail
    assert report.complete is False


class _NoBranchList:
    def list(self) -> dict[str, Any]:
        raise OSError("branch store unavailable")


class _BranchesUnlistable(_Forwarding):
    @property
    def branches(self) -> _NoBranchList:
        return _NoBranchList()


def test_a_branch_list_the_verification_cannot_read_again_is_not_verified_clean(tmp_path: Path, erase: Erase) -> None:
    """A branch cut since the first listing is found only by listing the branches again."""
    uri = str(tmp_path / "subjects")
    _clean_v1_then_the_subject(uri)
    lance.dataset(uri).create_branch("work", 1)

    report = erase(uri, reopen=lambda: cast("Any", _BranchesUnlistable(lance.dataset(uri))), retention=timedelta(0))

    verify = next(s for s in report.surfaces if s.surface == "verify")
    assert (verify.outcome, "could not be read again" in verify.detail) == ("failed", True), verify.detail
    assert report.complete is False


def _left_dangling_by_a_lost_file(uri: str) -> None:
    """A main v2 that cannot be read whole while its first fragment still holds the subject.

    The subject is in a fragment of 1,100,001 rows, which no compaction merges and which the head of `work` stands on, so
    main v2 stays listed. Storage then loses main v2's other fragment, carol's.
    """
    lance.write_dataset(pa.table({"pii": pa.array([SUBJECT, *(f"bob-{i}" for i in range(1_100_000))])}), uri)
    lance.write_dataset(rows("carol"), uri, mode="append")
    lance.write_dataset(rows("eve"), lance.dataset(uri).create_branch("work", 2), mode="append")
    lance.write_dataset(rows("dan"), uri, mode="append")
    work = lance.dataset(uri).checkout_version(("work", None))
    work.delete(f"_rowid IN ({', '.join(str(i) for i in work.to_table(columns=[], filter=PREDICATE, with_row_id=True).column('_rowid').to_pylist())})")
    lance.dataset(uri).checkout_version(("work", None)).optimize.compact_files(materialize_deletions_threshold=0.0, excluded_fragment_ids=[0])
    lance.dataset(uri).optimize.compact_files(excluded_fragment_ids=[0])
    lance.dataset(uri).checkout_version(("work", None)).cleanup_old_versions(timedelta(0))
    lance.dataset(uri).cleanup_old_versions(timedelta(0))
    (carol,) = [path for path in Path(uri, "data").glob("*.lance") if b"carol" in path.read_bytes() and b"dan" not in path.read_bytes()]
    carol.unlink()


def test_a_version_unreadable_whole_is_a_residual_while_one_of_its_fragments_answers(tmp_path: Path) -> None:
    uri = str(tmp_path / "subjects")
    _left_dangling_by_a_lost_file(uri)

    report = _verify(uri)

    answering = lance.dataset(uri).checkout_version((None, 2)).get_fragments()[0].count_rows(filter=PREDICATE)
    assert _dangles(uri) and answering == 1, "main v2 must fail a whole read while its first fragment answers for this to be the right test"
    assert "main@2" in report.residual_versions
    assert not [s.surface for s in report.surfaces if s.surface.startswith("dangling:")]
    assert (report.complete, report.settled) == (False, False)


class _CheckoutFails(_Forwarding):
    """The verification's root handle, unable to check out one version."""

    def __init__(self, inner: Any, reference: tuple[str | None, int]) -> None:
        super().__init__(inner)
        self._reference = reference

    def checkout_version(self, reference: Any) -> Any:
        if tuple(reference) == self._reference:
            raise OSError("checkout failed")
        return self._inner.checkout_version(reference)


def test_a_version_that_cannot_be_checked_out_is_a_residual(tmp_path: Path, erase: Erase) -> None:
    uri = str(tmp_path / "subjects")
    _clean_v1_then_the_subject(uri)

    report = erase(uri, reopen=lambda: cast("Any", _CheckoutFails(lance.dataset(uri), (None, 1))), retention=timedelta(days=1))

    assert "main@1" in report.residual_versions
    assert "['main@1'] could not be read" in next(s.detail for s in report.surfaces if s.surface == "verify")
    assert report.complete is False


class _StoreUnlisted(_Failing):
    def all_files(self) -> Any:
        raise OSError("listing unavailable")


@pytest.mark.parametrize(
    "reopen",
    [
        lambda uri: _Failing(lance.dataset(uri), (None, 1), _Untracked),
        lambda uri: _StoreUnlisted(lance.dataset(uri), (None, 1), _UnreadableVersion),
    ],
    ids=["version-files", "store-listing"],
)
def test_a_version_whose_files_cannot_be_listed_is_a_residual(tmp_path: Path, reopen: Callable[[str], Any], erase: Erase) -> None:
    """Judging a version fragment by fragment needs both the store's listing and Lance's."""
    uri = str(tmp_path / "subjects")
    _clean_v1_then_the_subject(uri)

    report = erase(uri, reopen=lambda: reopen(uri), retention=timedelta(days=1))

    assert "['main@1'] could not be read" in next(s.detail for s in report.surfaces if s.surface == "verify")
    assert report.complete is False


def _reader(rows: list[dict[str, Any]], schema: pa.Schema) -> pa.RecordBatchReader:
    return pa.RecordBatchReader.from_batches(schema, pa.Table.from_pylist(rows, schema=schema).to_batches())


class _ListedElsewhere(_Forwarding):
    """The store's listing, spelled under a base that no location Lance tracks lies under."""

    def all_files(self) -> pa.RecordBatchReader:
        listed = self._inner.all_files().read_all()
        return _reader([{**row, "base_uri": "memory:///elsewhere"} for row in listed.to_pylist()], listed.schema)


class _TrackedTwice(_Forwarding):
    """Every data file tracked under a second base inside the table's root as well as its own."""

    def tracked_files(self, *args: Any, **kwargs: Any) -> pa.RecordBatchReader:
        tracked = self._inner.tracked_files(*args, **kwargs).read_all()
        rows = tracked.to_pylist()
        again = [{**row, "base_uri": f"{row['base_uri']}/tree/elsewhere"} for row in rows if row["type"] == "data file"]
        return _reader([*rows, *again], tracked.schema)


class _TrackedNowhere(_Forwarding):
    """No data file of the version is placed by Lance's own listing."""

    def tracked_files(self, *args: Any, **kwargs: Any) -> pa.RecordBatchReader:
        tracked = self._inner.tracked_files(*args, **kwargs).read_all()
        return _reader([row for row in tracked.to_pylist() if row["type"] != "data file"], tracked.schema)


@pytest.mark.parametrize(
    "reopen",
    [
        lambda uri: _ListedElsewhere(lance.dataset(uri)),
        lambda uri: _Failing(lance.dataset(uri), (None, 2), _TrackedTwice),
        lambda uri: _Failing(lance.dataset(uri), (None, 2), _TrackedNowhere),
    ],
    ids=["listing-spelled-elsewhere", "file-under-two-bases", "file-placed-nowhere"],
)
def test_a_lost_file_the_listing_cannot_place_is_not_proved_gone(tmp_path: Path, reopen: Callable[[str], Any], erase: Erase) -> None:
    """Main v2 is dangling here, and each double takes away one piece of the evidence that proves it."""
    uri = str(tmp_path / "subjects")
    _alone(uri)

    report = erase(uri, reopen=lambda: reopen(uri), retention=timedelta(0), lose=True)

    assert _dangles(uri), "main v2 must be listed with a file gone for this to be the right test"
    assert report.residual_versions == ["main@2"], [(s.surface, s.outcome, s.detail) for s in report.surfaces]
    assert not [s.surface for s in report.surfaces if s.surface.startswith("dangling:")]
    assert report.complete is False


@pytest.mark.parametrize(
    "reopen",
    [lambda uri: _CheckoutFails(lance.dataset(uri), (None, 1)), lambda uri: _Failing(lance.dataset(uri), ("work", None), _Unlistable)],
    ids=["its-own-files", "a-branch-cut-from-it"],
)
def test_a_residual_whose_holders_cannot_all_be_read_is_called_unexplained(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reopen: Callable[[str], Any], erase: Erase
) -> None:
    """The tag whose delete failed keeps main v1, but something else unread may keep it too."""
    uri = str(tmp_path / "subjects")
    lance.write_dataset(rows(SUBJECT, "bob"), uri)
    lance.dataset(uri).tags.create("snap", 1)
    lance.dataset(uri).create_branch("work", 1)

    def _boom(self: Any, name: str) -> None:
        raise OSError("tag store unavailable")

    monkeypatch.setattr(type(lance.dataset(uri).tags), "delete", _boom)
    report = erase(uri, reopen=lambda: reopen(uri), retention=timedelta(0))

    assert "main@1" in report.residual_versions
    assert [(pin.ref, pin.holds) for pin in report.pinned_by] == [("tag:snap", "main@1")]
    assert "nothing this could read accounts for ['main@1']" in next(s.detail for s in report.surfaces if s.surface == "verify")


_CLEANUP = lance.LanceDataset.cleanup_old_versions


def _keeps_every_version(
    self: lance.LanceDataset,
    older_than: timedelta | None = None,
    retain_versions: int | None = None,
    *,
    delete_unverified: bool = False,
    error_if_tagged_old_versions: bool = True,
    delete_rate_limit: int | None = None,
    versions: list[int] | None = None,
) -> Any:
    """Lance's own cleanup, told to retain every version: a reason to keep one the erasure cannot read."""
    return _CLEANUP(
        self,
        older_than,
        1 << 20,
        delete_unverified=delete_unverified,
        error_if_tagged_old_versions=error_if_tagged_old_versions,
        delete_rate_limit=delete_rate_limit,
        versions=versions,
    )


def test_a_residual_nothing_keeps_is_called_unexplained(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, erase: Erase) -> None:
    uri = str(tmp_path / "subjects")
    _clean_v1_then_the_subject(uri)
    monkeypatch.setattr(lance.LanceDataset, "cleanup_old_versions", _keeps_every_version)

    report = erase(uri)

    assert (report.residual_versions, report.pinned_by, report.held_by_retention) == (["main@2"], [], [])
    assert "nothing this could read accounts for ['main@2']" in next(s.detail for s in report.surfaces if s.surface == "verify")


class _Undated(_Forwarding):
    """The verification's root handle, whose version listing carries no commit instant."""

    def versions(self) -> list[dict[str, Any]]:
        return [{**entry, "timestamp": None} for entry in self._inner.versions()]


def test_a_residual_whose_commit_instant_cannot_be_read_is_counted_inside_the_window(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, erase: Erase) -> None:
    """Without the instant the report cannot show that the window has passed for main v2."""
    uri = str(tmp_path / "subjects")
    _clean_v1_then_the_subject(uri)
    monkeypatch.setattr(lance.LanceDataset, "cleanup_old_versions", _keeps_every_version)

    report = erase(uri, reopen=lambda: _Undated(lance.dataset(uri)))

    assert (report.residual_versions, report.pinned_by, report.held_by_retention) == (["main@2"], [], ["main@2"])
    assert "accounts for" not in next(s.detail for s in report.surfaces if s.surface == "verify")


def test_a_verification_that_cannot_open_the_table_still_answers_with_the_report(tmp_path: Path, erase: Erase) -> None:
    """By then the pinning tag is dropped and history reclaimed, and the caller must still be told of it."""
    uri = str(tmp_path / "subjects")
    _alone(uri)

    def _unopenable() -> Any:
        raise OSError("SlowDown: please reduce your request rate")

    report = erase(uri, reopen=_unopenable)

    verify = next(s for s in report.surfaces if s.surface == "verify")
    assert verify.outcome == "failed"
    assert "could not open the table" in verify.detail and "nothing was verified" in verify.detail, verify.detail
    assert [(s.surface, s.outcome) for s in report.surfaces if s.surface != "verify"] == [
        ("branch:work", "clean"),
        ("compact:work", "clean"),
        ("index:work", "clean"),
        ("main", "clean"),
        ("compact:main", "clean"),
        ("index:main", "clean"),
        ("tag:snap", "untagged"),
        ("history:work", "reclaimed"),
        ("history:main", "reclaimed"),
    ]
    assert (report.residual_versions, report.pinned_by, report.complete, report.settled) == ([], [], False, False)


def _table(root: Path, first: pa.Table, *more: pa.Table, catalog_pool: Database) -> LanceNamespace:
    """The table `subjects`, made through the catalog's create, with one fragment per batch."""
    ns = lance_namespace.connect("dir", {"root": str(root)})
    ns.create_namespace(CreateNamespaceRequest(id=_TABLE_ID[:-1], properties=with_minted_uuid(None)))
    registry = ControlRoot(control_root=str(_control(root)))
    create_table(
        ns,
        StorageOptions(),
        _TABLE_ID,
        table=first,
        root=str(root),
        mode="create",
        claims=judged(registry, catalog_pool),
        holder="$".join(_TABLE_ID),
    )
    for batch in more:
        open_by_name(ns, StorageOptions(), _TABLE_ID).insert(batch)
    return ns


def _namespace(root: Path, catalog_pool: Database) -> LanceNamespace:
    ns = _table(root, rows("bob"), rows(SUBJECT), catalog_pool=catalog_pool)
    open_by_name(ns, StorageOptions(), _TABLE_ID).tags.create("snap", 2)
    open_by_name(ns, StorageOptions(), _TABLE_ID).create_branch("work", 1)
    return ns


class _ResolvesOnce(_Forwarding):
    """A namespace that answers the first `describe_table` and then fails."""

    def __init__(self, inner: Any) -> None:
        super().__init__(inner)
        self._calls = 0

    def describe_table(self, request: Any) -> Any:
        self._calls += 1
        if self._calls > 1:
            raise OSError("SlowDown: please reduce your request rate")
        return self._inner.describe_table(request)


@contextmanager
def _door(namespace: Any, settings: Settings) -> Generator[TestClient]:
    with TestClient(erasure_doors(namespace, settings), raise_server_exceptions=False) as test_client:
        yield test_client


def _settings(tmp_path: Path) -> Settings:
    return catalog_settings(LANCE_CONTROL_ROOT=str(tmp_path / "control"))


def _recorded(namespace: LanceNamespace, settings: Settings, erasure_job: Any) -> str:  # noqa: ANN401 — conftest.ErasureJob
    """Record an obligation through the door, run the job on its table, and answer the obligation's id."""
    with _door(namespace, settings) as client:
        recorded = client.post("/management/v1/table/db$subjects/erasure", json={"predicate": PREDICATE})
    assert recorded.status_code == 202, recorded.text
    erasure_job(open_by_name(namespace, StorageOptions(), _TABLE_ID).uri, PREDICATE).run()
    return str(recorded.json()["obligation_id"])


def _verified(client: TestClient, obligation_id: str) -> Any:  # noqa: ANN401 — an httpx.Response
    return client.post(f"/management/v1/table/db$subjects/erasure/{obligation_id}/verify", json={"predicate": PREDICATE})


def test_the_door_verifies_the_location_it_resolved_without_resolving_it_again(tmp_path: Path, erasure_job: Any, catalog_pool: Database) -> None:  # noqa: ANN401 — conftest.ErasureJob
    """A namespace that fails later must not turn a finished erasure into a 500."""
    namespace, settings = _namespace(tmp_path / "data", catalog_pool=catalog_pool), _settings(tmp_path)
    obligation = _recorded(namespace, settings, erasure_job)
    with _door(_ResolvesOnce(namespace), settings) as client:
        response = _verified(client, obligation)

    assert response.status_code == 200, response.text
    verification = response.json()
    assert [s["outcome"] for s in verification["report"]["surfaces"] if s["surface"] == "verify"] == ["clean"], verification["report"]["surfaces"]
    assert (verification["report"]["complete"], verification["obligation"]["state"]) == (True, "released")


_IDENTIFIER = "alice-19700101-1234"
_UNDER_THE_THRESHOLD = rows(*(f"person-{i}" for i in range(19)), _IDENTIFIER)


def _indexed(kind: Literal["BTREE", "BITMAP", "ZONEMAP"]) -> Callable[[Path, Database], LanceNamespace]:
    """The subject in a fragment under the rewrite threshold, with `pii` indexed."""

    def build(root: Path, catalog_pool: Database) -> LanceNamespace:
        ns = _table(root, _UNDER_THE_THRESHOLD, catalog_pool=catalog_pool)
        open_by_name(ns, StorageOptions(), _TABLE_ID).create_scalar_index("pii", kind)
        return ns

    return build


def _created(root: Path, table: Callable[[Path], pa.Table], *, external: bool, catalog_pool: Database) -> LanceNamespace:
    """`subjects` made through the catalog's create with one recorded base outside its location.

    The base is for external blobs when `external`, else for data files.
    """
    ns = lance_namespace.connect("dir", {"root": str(root)})
    ns.create_namespace(CreateNamespaceRequest(id=_TABLE_ID[:-1], properties=with_minted_uuid(None)))
    base = root / "bases" / "payloads"
    base.mkdir(parents=True)
    body = table(base)
    payload = read_arrow_body(encode_arrow_stream(body), max_bytes=BODY_LIMIT)
    bases = [str(base)]
    create_table(
        ns,
        StorageOptions(),
        _TABLE_ID,
        table=payload,
        root=str(root),
        mode="create",
        claims=judged(ControlRoot(control_root=str(_control(root))), catalog_pool),
        holder="$".join(_TABLE_ID),
        external_blob_bases=bases if external else None,
        data_bases=None if external else bases,
    )
    return ns


def _control(root: Path) -> Path:
    return root.parent / "control"


def _payloads(base: Path) -> pa.Table:
    names = [*(f"person-{i}" for i in range(19)), _IDENTIFIER]
    for name in names:
        (base / f"{name}.bin").write_bytes(name.encode() * 4)
    return pa.table({"pii": pa.array(names), "scan": lance.blob_array([str(base / f"{name}.bin") for name in names])})


def _external_payloads(root: Path, catalog_pool: Database) -> LanceNamespace:
    """Each row's blob-v2 value names a payload under the table's registered external base."""
    return _created(root, _payloads, external=True, catalog_pool=catalog_pool)


def _external_payloads_in_a_list(root: Path, catalog_pool: Database) -> LanceNamespace:
    """Each row's payload is the one element of a list of blob-v2 values."""

    def table(base: Path) -> pa.Table:
        flat = _payloads(base)
        scans = pa.ListArray.from_arrays(pa.array(range(flat.num_rows + 1), pa.int32()), flat.column("scan").combine_chunks())
        return pa.table({"pii": flat.column("pii"), "scans": scans})

    return _created(root, table, external=True, catalog_pool=catalog_pool)


def _data_base(root: Path, catalog_pool: Database) -> LanceNamespace:
    """The table's data files land under an approved data base."""
    return _created(root, lambda _: _UNDER_THE_THRESHOLD, external=False, catalog_pool=catalog_pool)


def _external_payloads_deleted_first(compacted: bool) -> Callable[[Path, Database], LanceNamespace]:
    """The subject's row was deleted before the erasure, so only a retained version points at its payload."""

    def build(root: Path, catalog_pool: Database) -> LanceNamespace:
        ns = _external_payloads(root, catalog_pool=catalog_pool)
        dataset = open_by_name(ns, StorageOptions(), _TABLE_ID)
        dataset.delete(f"pii = '{_IDENTIFIER}'")
        if compacted:
            dataset.optimize.compact_files(materialize_deletions_threshold=0.0)
        return ns

    return build


def _tagged_before_the_subject_arrived(root: Path, catalog_pool: Database) -> LanceNamespace:
    """A tag names a BTREE-indexed version from before the subject arrived and the index was optimized over it."""
    ns = _table(root, rows(*(f"person-{i}" for i in range(20))), catalog_pool=catalog_pool)
    dataset = open_by_name(ns, StorageOptions(), _TABLE_ID)
    dataset.create_scalar_index("pii", "BTREE")
    dataset.tags.create("trained", dataset.version)
    dataset.insert(rows(_IDENTIFIER))
    dataset.optimize.optimize_indices()
    return ns


def _through_a_mem_wal_shard(root: Path, catalog_pool: Database) -> LanceNamespace:
    """The subject arrives through a MemWAL shard writer, so the base table never holds it."""
    ns = _table(root, rows(*(f"person-{i}" for i in range(19))), catalog_pool=catalog_pool)
    dataset = open_by_name(ns, StorageOptions(), _TABLE_ID)
    dataset.initialize_mem_wal(unsharded=True)
    writer = open_by_name(ns, StorageOptions(), _TABLE_ID).mem_wal_writer("6f1d9a52-3c1e-4c5e-9a43-0b6f3c2d7e10")
    writer.put(rows(_IDENTIFIER))
    writer.close()
    return ns


def _tagged_over_a_stale_index_segment(root: Path, catalog_pool: Database) -> LanceNamespace:
    """The subject's row is gone, but a tagged version's ZONEMAP segment holds its key as the bound of a zone.

    ZONEMAP, because a compaction on pylance 15.0.0 rewrites a BTREE, BITMAP, INVERTED, NGRAM or BLOOMFILTER index
    without the deleted row.
    """
    ns = _indexed("ZONEMAP")(root, catalog_pool)
    dataset = open_by_name(ns, StorageOptions(), _TABLE_ID)
    dataset.delete(f"pii = '{_IDENTIFIER}'")
    dataset.optimize.compact_files(materialize_deletions_threshold=0.0)
    dataset.cleanup_old_versions(timedelta(0))
    dataset.tags.create("trained", dataset.version)
    return ns


def _tagged_after_a_plain_delete(root: Path, catalog_pool: Database) -> LanceNamespace:
    """The subject was deleted at v2, behind a deletion vector, and a tag names v2."""
    ns = _table(root, _UNDER_THE_THRESHOLD, catalog_pool=catalog_pool)
    open_by_name(ns, StorageOptions(), _TABLE_ID).delete(f"pii = '{_IDENTIFIER}'")
    open_by_name(ns, StorageOptions(), _TABLE_ID).tags.create("trained", 2)
    return ns


@pytest.mark.parametrize(
    ("build", "compacts", "expected"),
    [
        pytest.param(
            lambda root, catalog_pool: _table(root, _UNDER_THE_THRESHOLD, catalog_pool=catalog_pool),
            True,
            (True, True, [], []),
            id="under-the-rewrite-threshold",
        ),
        pytest.param(
            lambda root, catalog_pool: _table(root, rows(*(f"person-{i}" for i in range(10))), rows(_IDENTIFIER, _IDENTIFIER), catalog_pool=catalog_pool),
            True,
            (True, True, [], []),
            id="a-whole-fragment",
        ),
        pytest.param(
            lambda root, catalog_pool: _table(root, rows(*(f"x-{i}" for i in range(60_000))), rows(_IDENTIFIER, "carol"), catalog_pool=catalog_pool),
            True,
            (True, True, [], []),
            id="beside-a-large-fragment",
        ),
        pytest.param(
            lambda root, catalog_pool: _table(root, rows(*(f"x-{i}" for i in range(20_000)), _IDENTIFIER), catalog_pool=catalog_pool),
            True,
            (True, True, [], []),
            id="in-a-large-fragment",
        ),
        pytest.param(_indexed("BTREE"), True, (True, True, [], []), id="a-btree-indexed-column"),
        pytest.param(_indexed("BITMAP"), True, (True, True, [], []), id="a-bitmap-indexed-column"),
        pytest.param(_tagged_before_the_subject_arrived, True, (True, True, [], []), id="a-tag-over-an-indexed-version-the-subject-never-touched"),
        pytest.param(_tagged_after_a_plain_delete, True, (False, False, ["pinned_by"], ["verify"]), id="a-tag-over-an-earlier-plain-delete"),
        pytest.param(_tagged_over_a_stale_index_segment, True, (False, False, ["pinned_by"], ["verify"]), id="a-tag-over-a-stale-index-segment"),
        pytest.param(_external_payloads, True, (False, False, ["external_base"], []), id="an-external-payload"),
        pytest.param(_external_payloads_in_a_list, True, (False, False, ["external_base"], []), id="an-external-payload-beneath-a-list"),
        pytest.param(_external_payloads_deleted_first(False), True, (False, False, ["external_base"], []), id="an-external-payload-deleted-first"),
        pytest.param(_external_payloads_deleted_first(True), True, (False, False, ["external_base"], []), id="an-external-payload-deleted-and-compacted-first"),
        pytest.param(
            _data_base,
            False,
            (False, False, ["data_base"], ["compact:main", "history:main", "index:main", "verify"]),
            id="a-data-base-whose-compaction-is-refused",
        ),
        pytest.param(_through_a_mem_wal_shard, True, (False, False, ["mem_wal"], []), id="a-mem-wal-shard"),
    ],
)
def test_no_object_under_the_table_root_holds_the_identifier_or_the_report_names_what_keeps_it(
    tmp_path: Path,
    build: Callable[[Path, Database], LanceNamespace],
    compacts: bool,
    expected: tuple[bool, bool, list[str], list[str]],
    erasure_job: Any,  # noqa: ANN401 — conftest.ErasureJob
    catalog_pool: Database,
) -> None:
    """An identifier can outlast its row in many places, and `complete: true` must mean none of them holds it.

    Lance writes a delete's filter in its transaction and manifest, and leaves a fragment with one deleted row as it was.
    An index segment, an external payload, a data file under a data base, a MemWAL shard and a tagged version can each
    keep the bytes too. The table with a data base is not compacted, since the catalog refuses that compaction.
    """
    root = tmp_path / "data"
    predicate = f"pii = '{_IDENTIFIER}'"
    settings = catalog_settings(LANCE_CONTROL_ROOT=str(_control(root)))
    namespace = build(root, catalog_pool)
    assert _stored_under(root), "the byte oracle must find the identifier before the erasure"
    with _door(namespace, settings) as client:
        recorded = client.post("/management/v1/table/db$subjects/erasure", json={"predicate": predicate})
        assert recorded.status_code == 202, recorded.text
        job = erasure_job(open_by_name(namespace, StorageOptions(), _TABLE_ID).uri, predicate)
        job.delete()
        if compacts:
            job.compact()
        job.drop_indices()
        response = client.post(f"/management/v1/table/db$subjects/erasure/{recorded.json()['obligation_id']}/verify", json={"predicate": predicate})

    assert response.status_code == 200, response.text
    report = response.json()["report"]
    holders = _stored_under(root)
    named = [field for field in ("held_by_retention", "pinned_by") if report[field]]
    named += sorted({s["surface"].split(":", 1)[0] for s in report["surfaces"] if s["outcome"] == "held"})
    unclean = sorted(s["surface"] for s in report["surfaces"] if s["outcome"] in ("failed", "skipped"))
    assert (holders == [], report["complete"], named, unclean) == expected, (holders, report)


def _stored_under(root: Path) -> list[str]:
    """The objects under `root` that hold the identifier.

    Lance compresses a large string page, so every `.lance` file is decoded as well as searched as raw bytes.
    """
    return sorted(str(path.relative_to(root)) for path in root.rglob("*") if path.is_file() and _holds_identifier(path))


def _holds_identifier(path: Path) -> bool:
    if _IDENTIFIER.encode() in path.read_bytes():
        return True
    if path.suffix != ".lance":
        return False
    try:
        decoded = LanceFileReader(str(path)).read_all().to_table()
    except ValueError as refused:
        # Lance's file reader cannot project a file holding a blob-v2 column, so that one is judged on its raw bytes. Any
        # other refusal is raised, since a file that cannot be read may hold the identifier.
        if "projection specified the column index" not in str(refused):
            raise
        return False
    return any(_IDENTIFIER in str(value) for column in decoded.columns for value in column.to_pylist())


def _history(location: str) -> tuple[dict[str, Any], list[int], list[int], int]:
    """What an erasure can destroy: the tags, each ref's versions, and the subject's rows on main."""
    dataset = lance.dataset(location)
    return (
        dict(dataset.tags.list()),
        [entry["version"] for entry in dataset.versions()],
        [entry["version"] for entry in dataset.checkout_version(("work", None)).versions()],
        dataset.count_rows(filter=PREDICATE),
    )


@pytest.mark.parametrize(
    "predicate",
    [
        pytest.param("pii_typo = 'alice'", id="an-unknown-column"),
        pytest.param("CAST(pii AS INT) = 1", id="a-cast-that-fails"),
        pytest.param("count(*) > 0", id="an-aggregate"),
    ],
)
def test_a_predicate_lance_refuses_answers_400_and_records_nothing(tmp_path: Path, predicate: str, catalog_pool: Database) -> None:
    """No job could fulfil such an obligation, and verifying it would drop tags and history it could not probe."""
    ns = _namespace(tmp_path / "data", catalog_pool=catalog_pool)
    location = open_by_name(ns, StorageOptions(), _TABLE_ID).uri
    before = _history(location)
    with _door(ns, _settings(tmp_path)) as client:
        response = client.post("/management/v1/table/db$subjects/erasure", json={"predicate": predicate})
        listed = client.get("/management/v1/erasures").json()["obligations"]

    assert (response.status_code, response.json()["title"]) == (400, "InvalidInputError"), response.text
    assert (_history(location), listed) == (before, [])

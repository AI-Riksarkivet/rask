"""An erasure's verification judges and reclaims every ref's history, and names what keeps the rest.

A branch keeps its own history, which main's cleanup never lists, so a subject written on one would outlive an erasure of
main. Lance refuses to delete a branch another branch is cut from or a tag names, so `pinned_by` puts those first.
"""

from collections.abc import Callable
from datetime import timedelta
from pathlib import Path
from typing import Any, cast

import lance
import pytest
from erasure_rig import PREDICATE, SUBJECT, Erase, rows, verify_heads

from catalog.services.erasure import ErasureReport


def _surviving(uri: str) -> set[str]:
    """Every `<ref>@<version>` that still answers the predicate, read from the table so the report can be held to it."""
    root = lance.dataset(uri)
    found: set[str] = set()
    for ref in [None, *root.branches.list()]:
        handle = root if ref is None else root.checkout_version((ref, None))
        for entry in handle.versions():
            version = int(entry["version"])
            if root.checkout_version((ref, version)).count_rows(filter=PREDICATE):
                found.add(f"{ref or 'main'}@{version}")
    return found


def _follow(uri: str, report: ErasureReport) -> None:
    """Delete every ref `pinned_by` names, in the order it names them."""
    dataset = lance.dataset(uri)
    for pin in report.pinned_by:
        kind, name = pin.ref.split(":", 1)
        (dataset.branches if kind == "branch" else dataset.tags).delete(name)


def _subject_on_a_branch(tmp_path: Path) -> str:
    """A table whose main never held the subject. `work`, cut from main v2, gains it at v3 and dan at v4."""
    uri = str(tmp_path / "subjects")
    lance.write_dataset(rows("bob"), uri)
    lance.write_dataset(rows("carol"), uri, mode="append")
    work = lance.dataset(uri).create_branch("work", 2)
    lance.write_dataset(rows(SUBJECT), work, mode="append")
    lance.write_dataset(rows("dan"), lance.dataset(uri).checkout_version(("work", None)), mode="append")
    assert _surviving(uri) == {"work@3", "work@4"}, "the subject must live in work's own history alone for this to be the right test"
    return uri


def test_no_version_of_any_ref_answers_after_the_erasure(tmp_path: Path, erase: Erase) -> None:
    uri = _subject_on_a_branch(tmp_path)

    report = erase(uri)

    assert _surviving(uri) == set(), [(s.surface, s.outcome) for s in report.surfaces]
    assert (report.complete, report.settled) == (True, True)


def test_the_report_names_exactly_what_survives_on_every_ref(tmp_path: Path, erase: Erase) -> None:
    """The retention window rightly keeps v3 and v4 of `work`, and the report must say so."""
    uri = _subject_on_a_branch(tmp_path)

    report = erase(uri, timedelta(days=1))

    assert _surviving(uri) == {"work@3", "work@4"}, "the window must keep both for this to be the right test"
    assert (set(report.residual_versions), report.complete) == ({"work@3", "work@4"}, False)


def test_a_write_staged_while_the_erasure_runs_still_commits_readable(tmp_path: Path, erase: Erase) -> None:
    """A branch's reclaim leaves another writer's uncommitted files alone.

    With Lance's `delete_unverified=True` the staged file would go, the writer's commit would still succeed, and the
    branch's head would be unreadable.
    """
    uri = _subject_on_a_branch(tmp_path)
    writer = lance.dataset(uri).checkout_version(("work", None))
    staged = lance.fragment.write_fragments(rows("zed"), writer)

    erase(uri)
    lance.LanceDataset.commit(writer, lance.LanceOperation.Append(staged), read_version=writer.version)

    head = lance.dataset(uri).checkout_version(("work", None))
    assert "zed" in head.to_table().column("pii").to_pylist()


def test_the_subjects_bytes_leave_the_branchs_own_data_files(tmp_path: Path, erase: Erase) -> None:
    """A delete leaves the bytes in the branch's live data file, behind a deletion vector, until a compaction rewrites it."""
    uri = str(tmp_path / "bytes")
    lance.write_dataset(rows("bob"), uri)
    work = lance.dataset(uri).create_branch("work", 1)
    lance.write_dataset(rows(SUBJECT, "eve"), work, mode="append")
    branch_data = Path(uri) / "tree" / "work" / "data"

    def holding() -> list[str]:
        return [p.name for p in branch_data.rglob("*.lance") if SUBJECT.encode() in p.read_bytes()]

    assert holding(), "the subject's bytes must sit in a branch-owned data file for this to be the right test"

    erase(uri)

    assert holding() == []


#: A parent and the branch cut from it, in both name orders: a child must come before its parent by depth, and sorting
#: `work` and `deeper` by name happens to give that order too.
_NAMES = pytest.mark.parametrize("names", [("work", "deeper"), ("alpha", "zulu")], ids=["child-sorts-first", "child-sorts-last"])


def _chain(tmp_path: Path, names: tuple[str, str]) -> str:
    """A table whose main v2 holds the subject, a parent branch cut from main v2, and a child cut from the parent's v3."""
    parent, child = names
    uri = str(tmp_path / "chain")
    lance.write_dataset(rows("bob"), uri)
    lance.write_dataset(rows(SUBJECT, "carol"), uri, mode="append")
    lance.write_dataset(rows("eve"), lance.dataset(uri).create_branch(parent, 2), mode="append")
    lance.dataset(uri).create_branch(child, (parent, 3))
    return uri


@_NAMES
def test_a_chain_every_ref_rewrites_is_erased_without_deleting_a_branch(tmp_path: Path, names: tuple[str, str], erase: Erase) -> None:
    """The child must be reclaimed before its parent, and the parent before main.

    A version stays while a branch cut from it still references its files, so the other order keeps the subject.
    """
    uri = _chain(tmp_path, names)

    report = erase(uri)

    assert _surviving(uri) == set(), report.residual_versions
    assert report.complete is True
    assert set(lance.dataset(uri).branches.list()) == set(names)


def _pinned_chain(tmp_path: Path, names: tuple[str, str]) -> str:
    """The chain, plus a clean tag on the child's v4, which stands on the parent's v3 and main v2."""
    uri = _chain(tmp_path, names)
    lance.dataset(uri).checkout_version((names[1], None)).delete(PREDICATE)
    lance.dataset(uri).tags.create("trained", (names[1], 4))
    assert not lance.dataset(uri).checkout_version("trained").count_rows(filter=PREDICATE), "the tag must be clean for this to be the right test"
    return uri


def _tagged_branch(tmp_path: Path, names: tuple[str, str]) -> str:
    """A table whose main v2 holds the subject, and a branch cut from it that drops the subject at v3, under a clean tag."""
    uri = str(tmp_path / "tagged")
    lance.write_dataset(rows("bob"), uri)
    lance.write_dataset(rows(SUBJECT, "carol"), uri, mode="append")
    lance.dataset(uri).create_branch(names[0], 2).delete(PREDICATE)
    lance.dataset(uri).tags.create("trained", (names[0], 3))
    assert not lance.dataset(uri).checkout_version("trained").count_rows(filter=PREDICATE), "the tag must be clean for this to be the right test"
    return uri


def _clean_descendant(tmp_path: Path, names: tuple[str, str]) -> str:
    """`_tagged_branch` plus a child cut from its clean v3, which holds nothing."""
    uri = _tagged_branch(tmp_path, names)
    lance.dataset(uri).create_branch(names[1], (names[0], 3))
    return uri


@_NAMES
def test_a_tag_on_a_descendant_is_named_and_no_branch_is(tmp_path: Path, names: tuple[str, str], erase: Erase) -> None:
    """The tagged child v4 stands on the parent's v3 and main v2, which hold the subject.

    The branches' heads were rewritten and stand on neither, so deleting the tag is enough, and naming a branch would have
    somebody destroy it for nothing.
    """
    uri = _pinned_chain(tmp_path, names)

    report = erase(uri)

    assert "trained" in lance.dataset(uri).tags.list(), "the clean tag must survive the erasure itself"
    assert report.residual_versions == ["main@2", *sorted([f"{names[0]}@3", f"{names[1]}@4"])]
    assert report.model_dump()["pinned_by"] == [{"ref": "tag:trained", "holds": f"{names[1]}@4"}]


@_NAMES
def test_a_descendant_that_holds_nothing_is_not_named(tmp_path: Path, names: tuple[str, str], erase: Erase) -> None:
    uri = _clean_descendant(tmp_path, names)

    report = erase(uri)

    assert report.residual_versions == ["main@2", f"{names[0]}@3"]
    assert report.model_dump()["pinned_by"] == [{"ref": "tag:trained", "holds": f"{names[0]}@3"}]


@pytest.mark.parametrize(
    ("build", "names"),
    [
        pytest.param(_pinned_chain, ("work", "deeper"), id="pinning-descendant-child-sorts-first"),
        pytest.param(_pinned_chain, ("alpha", "zulu"), id="pinning-descendant-child-sorts-last"),
        pytest.param(_clean_descendant, ("work", "deeper"), id="clean-descendant-child-sorts-first"),
    ],
)
def test_following_pinned_by_finishes_the_erasure_and_keeps_every_branch(
    tmp_path: Path, build: Callable[[Path, tuple[str, str]], str], names: tuple[str, str], erase: Erase
) -> None:
    uri = build(tmp_path, names)
    branches = set(lance.dataset(uri).branches.list())

    _follow(uri, erase(uri))
    report = erase(uri)

    assert report.complete is True, [(s.surface, s.outcome, s.detail) for s in report.surfaces]
    assert _surviving(uri) == set()
    assert set(lance.dataset(uri).branches.list()) == branches


@pytest.mark.parametrize("names", [("work", "deeper")], ids=["child-sorts-first"])
def test_inside_the_retention_window_no_ref_is_named(tmp_path: Path, names: tuple[str, str], erase: Erase) -> None:
    """A window of a day keeps every version here, so deleting a branch would free nothing."""
    uri = _chain(tmp_path, names)

    report = erase(uri, timedelta(days=1))

    assert report.residual_versions, "the window must keep a residual for this to be the right test"
    assert (report.pinned_by, report.held_by_retention) == ([], report.residual_versions)
    assert erase(uri).complete is True
    assert set(lance.dataset(uri).branches.list()) == set(names)


def test_a_residual_whose_reclaim_failed_names_no_ref(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, erase: Erase) -> None:
    """The tag `trained` stands on main v2's files, but deleting it cannot finish an erasure whose reclaim did not run."""
    uri = _tagged_branch(tmp_path, ("work", "deeper"))

    def _boom(*_: object, **__: object) -> None:
        raise RuntimeError("object store unavailable")

    monkeypatch.setattr(lance.LanceDataset, "cleanup_old_versions", _boom)
    report = erase(uri)

    verify = next(s.detail for s in report.surfaces if s.surface == "verify")
    assert [s.outcome for s in report.surfaces if s.surface.startswith("history:")] == ["failed", "failed"]
    held = ["main@2", "main@3", "main@4", "work@2", "work@3", "work@4"]
    assert (report.residual_versions, report.pinned_by, report.held_by_retention) == (held, [], [])
    assert f"{held} remain because the reclaim of ['main', 'work'] did not run" in verify
    assert "accounts for" not in verify


def _heads_on_the_subjects_file(tmp_path: Path, names: tuple[str, str]) -> str:
    """A table whose subject is 1 row of a 20,001-row fragment that a parent branch and its child both stand on.

    The child dropped the subject, and a clean tag keeps that version. `<child>-rewrite`, cut from it, overwrote
    everything: it stands on nothing and only blocks deleting the child.
    """
    parent, child = names
    uri = str(tmp_path / "heads")
    lance.write_dataset(rows(SUBJECT, *(f"x-{i}" for i in range(20_000))), uri)
    lance.dataset(uri).create_branch(parent, 1)
    lance.dataset(uri).create_branch(child, (parent, 1)).delete(PREDICATE)
    lance.dataset(uri).tags.create("kept", (child, 2))
    lance.write_dataset(rows("zed"), lance.dataset(uri).create_branch(f"{child}-rewrite", (child, 2)), mode="overwrite")
    return uri


@_NAMES
def test_pinned_by_names_what_stands_on_the_residual(tmp_path: Path, names: tuple[str, str], erase: Erase) -> None:
    """Every head is rewritten off main v1's file, so only the tag on the child's old version still keeps it."""
    _, child = names
    uri = _heads_on_the_subjects_file(tmp_path, names)

    report = erase(uri)

    assert report.residual_versions == ["main@1", f"{child}@2"]
    assert ([(pin.ref, pin.holds) for pin in report.pinned_by], report.settled) == ([("tag:kept", f"{child}@2")], True)
    _follow(uri, report)
    again = erase(uri)
    assert (again.residual_versions, again.complete) == ([], True)
    assert child in lance.dataset(uri).branches.list(), "following pinned_by deletes the tag, never the branch it stands on"


def test_a_branch_whose_fork_point_cannot_be_read_is_still_erased(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, erase: Erase) -> None:
    uri = _subject_on_a_branch(tmp_path)
    monkeypatch.setattr(type(lance.dataset(uri).branches), "list", lambda self: {"work": {}})

    report = erase(uri)

    assert _surviving(uri) == set(), [(s.surface, s.outcome, s.detail) for s in report.surfaces]
    assert report.complete is True


@pytest.mark.parametrize(
    ("refs", "answered", "surface"),
    [
        pytest.param("branches", 0, "branches", id="branches"),
        pytest.param("tags", 0, "tags", id="tags"),
        pytest.param("tags", 1, "verify", id="tags-relisted-for-the-verification"),
    ],
)
def test_an_unlistable_ref_set_is_not_verified_clean(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    erasure_job: Any,  # noqa: ANN401 — conftest.ErasureJob
    refs: str,
    answered: int,
    surface: str,
) -> None:
    """An unread tag or branch may pin a version holding the subject.

    `answered` is how many listings succeed before they fail: tags are listed once to judge them and again to verify.
    """
    uri = str(tmp_path / "unlisted")
    dataset = lance.write_dataset(rows(SUBJECT, "bob"), uri)
    job = erasure_job(uri, PREDICATE)
    job.delete()
    job.compact()
    listed = type(getattr(dataset, refs))
    real_list, calls = listed.list, iter(range(answered))

    def _boom(self: Any) -> Any:  # noqa: ANN401 — the listing pylance answers
        if next(calls, None) is not None:
            return real_list(self)
        raise RuntimeError(f"{refs} store unavailable")

    monkeypatch.setattr(listed, "list", _boom)
    report = verify_heads(uri, PREDICATE)

    assert [s.outcome for s in report.surfaces if s.surface == surface] == ["failed"]
    assert (report.complete, report.settled) == (False, False)


def test_an_unreadable_fork_point_is_named_when_something_survives(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, erase: Erase) -> None:
    """What keeps a residual is found through fork points, so an unreadable one may hide a holder."""
    uri = _tagged_branch(tmp_path, ("work", "deeper"))
    monkeypatch.setattr(type(lance.dataset(uri).branches), "list", lambda self: {"work": {}})

    report = erase(uri)

    assert report.residual_versions == ["main@2", "work@3"], "the tag must keep main v2 for this to be the right test"
    assert "the fork point of ['work'] could not be read" in next(s.detail for s in report.surfaces if s.surface == "verify")


def test_a_branch_cut_while_the_verification_runs_is_verified(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, erase: Erase) -> None:
    """A branch cut from an old version after the first listing holds the subject at its head.

    Another run of the job and a verification clean it, so `pinned_by` does not name it: its owners would lose a working
    branch for nothing.
    """
    uri = str(tmp_path / "late")
    lance.write_dataset(rows("bob"), uri)
    lance.write_dataset(rows(SUBJECT), uri, mode="append")
    lance.dataset(uri).tags.create("snap", 2)
    tags = type(lance.dataset(uri).tags)
    delete = tags.delete

    def _someone_branches_first(self: Any, name: str) -> None:
        lance.dataset(uri).create_branch("late", 2)
        delete(self, name)

    monkeypatch.setattr(tags, "delete", _someone_branches_first)
    report = erase(uri)

    verify = next(s.detail for s in report.surfaces if s.surface == "verify")
    assert report.residual_versions == ["main@2", "late@2"]
    assert "['late'] appeared during the verification: verify again" in verify
    assert "['late@2'] are heads whose rows still answer" in verify
    assert (report.pinned_by, report.complete, report.settled) == ([], False, False)


def test_a_ref_the_job_leaves_keeps_its_tags_and_history_and_names_no_branch(tmp_path: Path, erasure_job: Any) -> None:  # noqa: ANN401 — conftest.ErasureJob
    """The job erases `work` and leaves main, whose head v1 a tag names and `work` is cut from.

    Dropping the tag, reclaiming main's history or deleting `work` would each destroy something while the subject stays.
    """
    uri = str(tmp_path / "head")
    lance.write_dataset(rows(SUBJECT, *(f"x-{i}" for i in range(20_000))), uri)
    lance.dataset(uri).create_branch("work", 1)
    lance.dataset(uri).tags.create("snap", 1)
    job = erasure_job(uri, PREDICATE)
    job.delete("work")
    job.compact("work")

    report = verify_heads(uri, PREDICATE)

    assert report.residual_versions == ["main@1"]
    assert report.pinned_by == []
    assert "['main@1'] are heads whose rows still answer" in next(s.detail for s in report.surfaces if s.surface == "verify")
    kept = {s.surface: s.outcome for s in report.surfaces if s.surface in ("main", "tag:snap", "compact:main", "history:main")}
    expected = {"main": "failed", "tag:snap": "skipped", "compact:main": "skipped", "history:main": "skipped"}
    assert (kept, "snap" in lance.dataset(uri).tags.list()) == (expected, True)


#: Twelve branches, each cut from version 2 of the one before it, the first from main's.
_NESTED: dict[str, tuple[str | None, int]] = {f"b{depth:02}": (f"b{depth - 1:02}" if depth > 1 else None, 2) for depth in range(1, 13)}


@pytest.mark.timeout(10)
@pytest.mark.parametrize(
    ("start", "forks", "branches"),
    [
        pytest.param(("x", 2), {"x": ("y", 2), "y": ("x", 2)}, {"x", "y"}, id="fork-points-that-loop"),
        pytest.param((None, 2), _NESTED, set(_NESTED), id="branches-nested-twelve-deep"),
    ],
)
def test_the_holder_walk_asks_each_version_once(start: tuple[str | None, int], forks: dict[str, tuple[str | None, int]], branches: set[str]) -> None:
    """Fork points that loop in a malformed `_refs` must not recurse without end, after every destructive step has run.

    Asking a version once per path to it would double the store reads with every level of branches.
    """
    import catalog.services.erasure as module

    class _Everywhere:
        """Every version of every ref retained, outside the window, and standing on one shared file."""

        def __init__(self) -> None:
            self.asked: list[tuple[str | None, int]] = []

        def reclaimed(self, ref: str | None) -> bool:
            return True

        def inside_window(self, reference: tuple[str | None, int]) -> bool:
            self.asked.append(reference)
            return False

        def files(self, reference: tuple[str | None, int]) -> frozenset[str]:
            return frozenset({"data/shared.lance"})

        def versions(self, ref: str | None) -> dict[int, None]:
            return {1: None, 2: None, 3: None}

    history = _Everywhere()

    held = module._holders(start, cast("Any", history), forks, tags={})

    assert (held.branches, len(history.asked)) == (branches, len(set(history.asked)))


def test_a_child_sorts_before_a_parent_whose_fork_point_cannot_be_read() -> None:
    """`y` is cut from `x`, whose own fork point is unreadable."""
    import catalog.services.erasure as module

    forks: dict[str, tuple[str | None, int] | None] = {"work": (None, 2), "x": None, "y": ("x", 4)}

    order = sorted(forks, key=lambda name: (-module._depth(name, forks), name))

    assert order.index("y") < order.index("x"), order


@pytest.mark.timeout(10)
def test_the_depth_walk_ends_on_a_cyclic_fork_map() -> None:
    """Lance's fork points form a tree, but a malformed `_refs` that loops must not hang the erasure door."""
    import catalog.services.erasure as module

    assert module._depth("a", {"a": ("b", 1), "b": ("a", 1)}) >= 1

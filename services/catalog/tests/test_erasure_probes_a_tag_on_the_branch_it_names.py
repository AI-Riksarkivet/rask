"""An erasure judges a tag by the version it pins on the branch it names.

Each branch numbers its own versions, and Lance reads a bare version number on the branch of the handle. Judged by main's
version of the same number, a tag on a branch could keep the subject, or be deleted though it never held it.
"""

from datetime import timedelta
from pathlib import Path

import lance
import pytest
from erasure_rig import PREDICATE, SUBJECT, Erase, rows
from lance.dataset import Tags


def _holds_subject(uri: str, reference: str | tuple[str | None, int]) -> bool:
    return bool(lance.dataset(uri).checkout_version(reference).count_rows(filter=PREDICATE))


def test_a_branch_tag_pinning_the_subject_is_not_kept_on_mains_evidence(tmp_path: Path, erase: Erase) -> None:
    """The tag names `work` v3, which holds the subject. Main v3 does not."""
    uri = str(tmp_path / "subjects")
    lance.write_dataset(rows("bob"), uri)
    lance.write_dataset(rows("carol"), uri, mode="append")
    branch = lance.dataset(uri).create_branch("work", 2)
    lance.write_dataset(rows(SUBJECT), branch.uri, mode="append")
    lance.dataset(uri).tags.create("pinned", ("work", 3))
    lance.write_dataset(rows("dan"), uri, mode="append")
    assert _holds_subject(uri, ("work", 3)), "the tagged branch version must hold the subject for this to be the right test"
    assert not _holds_subject(uri, (None, 3)), "main's same-numbered version must be clean for this to be the right test"

    report = erase(uri)

    survivors = lance.dataset(uri).tags.list()
    assert "pinned" not in survivors, f"the tag still pins a version holding the subject: {survivors.get('pinned')}"
    assert any(s.surface == "tag:pinned" and s.outcome == "untagged" for s in report.surfaces), report.surfaces


def _clean_branch_tag_beside_a_pinning_branch(tmp_path: Path) -> str:
    """A table whose tagged `clean` v2 never held the subject, and whose main v2 does.

    `work` is cut from main v2 and drops the subject at v3. A tag keeps that v3, which stands on main v2's files after
    the erasure has rewritten and reclaimed every ref.
    """
    uri = str(tmp_path / "provenance")
    lance.write_dataset(rows("bob"), uri)
    clean = lance.dataset(uri).create_branch("clean", 1)
    lance.write_dataset(rows("eve"), clean.uri, mode="append")
    lance.dataset(uri).tags.create("trained", ("clean", 2))
    lance.write_dataset(rows(SUBJECT, "carol"), uri, mode="append")
    lance.dataset(uri).create_branch("work", 2).delete(PREDICATE)
    lance.dataset(uri).tags.create("kept", ("work", 3))
    assert not _holds_subject(uri, ("clean", 2)), "the tagged branch version must be clean for this to be the right test"
    assert _holds_subject(uri, (None, 2)), "main's same-numbered version must hold the subject for this to be the right test"
    return uri


def test_pinned_by_names_only_the_refs_that_pin_a_residual(tmp_path: Path, erase: Erase) -> None:
    """An operator deletes what `pinned_by` names, so it must not name a ref whose delete frees nothing.

    `kept` keeps work v3, which stands on main v2's files. The tag `trained` names `clean` v2, and the head of `work` was
    rewritten: neither pins anything.
    """
    uri = _clean_branch_tag_beside_a_pinning_branch(tmp_path)

    report = erase(uri)

    assert report.residual_versions == ["main@2", "work@3"], report.residual_versions
    assert [(pin.ref, pin.holds) for pin in report.pinned_by] == [("tag:kept", "work@3")]


@pytest.mark.parametrize("names", [("work", "deeper"), ("alpha", "zulu")], ids=["child-sorts-first", "child-sorts-last"])
def test_pinned_by_does_not_name_a_branch_cut_from_another_branch(tmp_path: Path, names: tuple[str, str], erase: Erase) -> None:
    """The child stands on v3 of its parent branch, so it pins nothing of main, whose v2 and v3 the retention keeps."""
    parent, child = names
    uri = str(tmp_path / "grandchild")
    lance.write_dataset(rows("bob"), uri)
    lance.write_dataset(rows(SUBJECT), uri, mode="append")
    lance.write_dataset(rows("carol"), uri, mode="append")
    lance.write_dataset(rows("eve"), lance.dataset(uri).create_branch(parent, 1), mode="append")
    lance.write_dataset(rows("fred"), lance.dataset(uri).checkout_version((parent, None)), mode="append")
    lance.dataset(uri).create_branch(child, (parent, 3))
    fork = lance.dataset(uri).branches.list()[child]
    assert (fork["parent_branch"], fork["parent_version"]) == (parent, 3), f"the child must stand on the parent's v3 for this to be the right test: {fork}"

    report = erase(uri, timedelta(days=1))

    assert report.residual_versions == ["main@2", "main@3"], "main v2 and v3 must survive holding the subject for this to be the right test"
    assert (report.pinned_by, report.held_by_retention) == ([], ["main@2", "main@3"])


def test_a_tag_whose_delete_failed_is_named_as_the_pin_on_its_own_version(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, erase: Erase) -> None:
    """`kept` names main v2, the one version holding the subject, and only its delete is made to fail."""
    uri = str(tmp_path / "stuck")
    lance.write_dataset(rows("bob"), uri)
    lance.write_dataset(rows(SUBJECT), uri, mode="append")
    lance.write_dataset(rows("carol"), uri, mode="append")
    lance.dataset(uri).tags.create("kept", 2)
    assert _holds_subject(uri, (None, 2)), "the tagged version must hold the subject for this to be the right test"
    delete = Tags.delete

    def _refuse_kept(self: Tags, tag: str) -> None:
        if tag == "kept":
            raise OSError(f"object store refused deleting tag {tag!r}")
        delete(self, tag)

    monkeypatch.setattr(Tags, "delete", _refuse_kept)

    report = erase(uri)

    assert any(s.surface == "tag:kept" and s.outcome == "failed" for s in report.surfaces), report.surfaces
    assert report.residual_versions == ["main@2"], "only the tagged version may survive for this to be the right test"
    assert not report.complete
    assert [(pin.ref, pin.holds) for pin in report.pinned_by] == [("tag:kept", "main@2")], report.pinned_by

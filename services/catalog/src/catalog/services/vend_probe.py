"""The checks a storage probe makes, and how their results reduce to one report. `storage_probe` calls the store.

A vended credential is only as narrow as the store makes it. A store that accepts a session policy and ignores it hands out
bucket-wide credentials, and no log shows it, so the probe asks the store. A check that did not run is `skip`, never `pass`.
"""

from typing import Final, Literal

from pydantic import BaseModel, Field


Outcome = Literal["pass", "fail", "skip"]

#: The store refuses a write outside the credential's prefix. The one check that sets `enforced`.
SCOPE_CHECK: Final = "write_outside_refused"

#: The store refuses a second put-if-not-exists of one key. The one check that sets `commit_safe`: a Lance commit relies on
#: that refusal (`lance_docs/lance/format/table/transaction.md` § Storage Primitives), and without it two writers both see
#: their commit of one version succeed.
CAS_CHECK: Final = "conditional_put_refused"

#: The first conditional put, which the store must accept. A store that refuses the header here proves nothing about a
#: second writer, so `commit_safe` stays unknown.
CAS_RESERVE: Final = "conditional_put"

#: Writes and reads back an object under the encryption the vend names, when it names one. A plain write came before it, so a
#: failure means the store refused the encryption or the role holds no grant on the KMS key.
ENCRYPTED_WRITE: Final = "encrypted_write"


#: The store refuses a write-tier credential a final manifest. The key also matches the tier's Allow for staged commits, so
#: only a store that honours an explicit Deny refuses it. One that does not lets a writer finalize a version without the
#: catalog.
FINAL_MANIFEST_CHECK: Final = "final_manifest_refused"
#: The store refuses a write-tier credential a tag or branch file under `_refs/`. A store that reads only the policy's prefix
#: lets a writer pin a version an erasure removes. `SCOPE_CHECK` cannot show this, since its credential may put anywhere in
#: its prefix.
REF_CHECK: Final = "ref_put_refused"

#: The write-tier credential is issued, and stages a manifest its tier allows. If either fails, the two refusals above are
#: not asked.
WRITE_TIER_ISSUE: Final = "issue_write_tier"
STAGED_MANIFEST: Final = "staged_manifest"

#: Fails, naming the step, when the store did not answer a step's request; the step's own check is then `skip`. The probe did
#: not finish, which says nothing of the store's guarantees.
STORE_ANSWERED: Final = "store_answered"


class ProbeCheck(BaseModel):
    """One step of the probe and its outcome."""

    name: str
    outcome: Outcome
    detail: str = ""


class ProbeReport(BaseModel):
    """What a warehouse's storage probe found.

    `enforced`, `commit_safe` and `versions_guarded` are null when the check behind them did not run, for example because no
    credential was issued. Null is unknown: neither a pass nor a fault of the store.
    """

    outcome: Outcome
    #: Whether the store holds a credential to the prefix it was issued for.
    enforced: bool | None = None
    #: Whether the store honours put-if-not-exists, which a Lance commit relies on.
    commit_safe: bool | None = None
    #: Whether the store refuses a writer's credential a final manifest and a ref.
    versions_guarded: bool | None = None
    checks: list[ProbeCheck] = Field(default_factory=list)


def summarize_probe(checks: list[ProbeCheck]) -> ProbeReport:
    """Reduce `checks` to one report, which carries them all. One failed check fails the report."""
    by_name = {c.name: c for c in checks}
    scope = by_name.get(SCOPE_CHECK)
    enforced = None if scope is None or scope.outcome == "skip" else scope.outcome == "pass"
    cas = by_name.get(CAS_CHECK)
    commit_safe = None if cas is None or cas.outcome == "skip" else cas.outcome == "pass"
    guards = [check for name in (FINAL_MANIFEST_CHECK, REF_CHECK) if (check := by_name.get(name)) is not None and check.outcome != "skip"]
    versions_guarded = all(check.outcome == "pass" for check in guards) if guards else None

    if any(c.outcome == "fail" for c in checks):
        outcome: Outcome = "fail"
    elif all(c.outcome == "skip" for c in checks):
        outcome = "skip"
    else:
        outcome = "pass"
    return ProbeReport(outcome=outcome, enforced=enforced, commit_safe=commit_safe, versions_guarded=versions_guarded, checks=list(checks))

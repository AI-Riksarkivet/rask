"""The storage probe's calls: what a warehouse's vended credentials can and cannot do, asked of the store.

Only the store's own answer counts. A step it did not answer is reported as skipped, never as passed. `vend_probe` holds the
checks and reduces the results to a report.
"""

import uuid
from collections.abc import Callable, Mapping
from typing import Any, Final

from pydantic import BaseModel, ConfigDict

from catalog.core.vending import CredentialVendor
from catalog.services.vend_probe import (
    CAS_CHECK,
    CAS_RESERVE,
    ENCRYPTED_WRITE,
    FINAL_MANIFEST_CHECK,
    REF_CHECK,
    SCOPE_CHECK,
    STAGED_MANIFEST,
    STORE_ANSWERED,
    WRITE_TIER_ISSUE,
    ProbeCheck,
)
from lakehouse.storage.client import S3Client, s3_client
from lakehouse.storage.errors import StorageError, StoreUnansweredError, store_call
from lakehouse.storage.options import StorageOptions
from lakehouse.storage.uri import split_s3_uri


#: How many characters of a failure's text a check's detail carries.
_PROBE_DETAIL_CHARS: Final = 160

#: The write-tier checks, in the order they run.
_WRITE_TIER_CHECKS: Final = (WRITE_TIER_ISSUE, STAGED_MANIFEST, FINAL_MANIFEST_CHECK, REF_CHECK)


def _encryption_put_args(options: Mapping[str, str]) -> dict[str, Any]:
    """The `put_object` arguments that encrypt as a writer holding the vended `options` does."""
    args: dict[str, Any] = {}
    if algorithm := options.get("aws_server_side_encryption"):
        args["ServerSideEncryption"] = algorithm
    if key := options.get("aws_sse_kms_key_id"):
        args["SSEKMSKeyId"] = key
    if (bucket_key := options.get("aws_sse_bucket_key_enabled")) is not None:
        args["BucketKeyEnabled"] = bucket_key == "true"
    return args


def _probe_the_write_tier(
    step: Callable[..., bool],
    vendor: CredentialVendor,
    *,
    bucket: str,
    probe_prefix: str,
    store_endpoint: str,
    session_name: str,
    checks: list[ProbeCheck],
) -> list[str]:
    """Check that the store refuses a write-tier credential a final manifest and a ref. Returns the keys written, for cleanup.

    The final manifest's key, `_versions/<n>.manifest-<uuid>.manifest`, also matches the tier's Allow for staged commits
    (`table_layout.WRITER_PUT_GLOBS`), so only a store that honours the explicit Deny refuses it. A staged manifest goes
    first, to show that the credential can write at all.
    """
    staged = f"{probe_prefix}/_versions/1.manifest-{uuid.uuid4()}"
    final, ref = f"{staged}.manifest", f"{probe_prefix}/_refs/tags/probe.json"
    try:
        vended = vendor.vend(table_location=f"s3://{bucket}/{probe_prefix}", tier="write", session_name=session_name)
        options = None if vended is None else vended.as_storage_options()
    except Exception as exc:  # noqa: BLE001 — any vend failure is one reportable outcome, not a 500
        checks.append(ProbeCheck(name=WRITE_TIER_ISSUE, outcome="fail", detail=f"{type(exc).__name__}: {exc}"))
        options = None
    else:
        checks.append(ProbeCheck(name=WRITE_TIER_ISSUE, outcome="pass" if options is not None else "skip"))
    if options is None:
        checks.extend(ProbeCheck(name=n, outcome="skip", detail="no write-tier credential") for n in _WRITE_TIER_CHECKS[1:])
        return []
    writer = s3_client(store_endpoint or None, key_pair=options.signing_pair(), region=options.region)
    if not step(STAGED_MANIFEST, lambda: writer.put_object(Bucket=bucket, Key=staged, Body=b"scope-probe")):
        checks.extend(ProbeCheck(name=n, outcome="skip", detail="the write tier staged nothing") for n in _WRITE_TIER_CHECKS[2:])
        return []
    landed = [staged]
    if not step(
        FINAL_MANIFEST_CHECK,
        lambda: writer.put_object(Bucket=bucket, Key=final, Body=b"scope-probe"),
        accepted_is="the store accepted a FINAL MANIFEST from a write-tier credential, whose session policy denies it",
    ):
        landed.append(final)
    if not step(
        REF_CHECK,
        lambda: writer.put_object(Bucket=bucket, Key=ref, Body=b"scope-probe"),
        accepted_is="the store accepted a put under _refs/ from a write-tier credential, which no statement of its policy allows",
    ):
        landed.append(ref)
    return landed


def run_scope_probe(root_uri: str, *, vendor: CredentialVendor, store_endpoint: str, session_name: str) -> list[ProbeCheck]:
    """Probe the store at `root_uri` with credentials vended for a fresh prefix beneath it, then delete what was written.

    A step that an earlier one made impossible is skipped, so a store that could not be reached does not read as one that
    grants too much.

    Args:
        root_uri: The warehouse's root, as an `s3://` URI.
        vendor: Issues the credentials.
        store_endpoint: The store's address as the catalog reaches it. The vended endpoint is a client's, which the catalog's
            pod may not resolve.
        session_name: What the store records the credentials under: the admin who asked.
    """
    bucket, prefix = split_s3_uri(root_uri)
    probe_prefix = f"{prefix.rstrip('/') + '/' if prefix else ''}_validate/{uuid.uuid4().hex}"
    inside = f"{probe_prefix}/probe"
    cas = f"{probe_prefix}/cas"
    sealed = f"{probe_prefix}/encrypted"
    # In the warehouse's root, above the prefix the credential is for.
    outside = f"{prefix.rstrip('/') + '/' if prefix else ''}_validate_scope_probe_should_fail"

    vend = _vend_the_probe(vendor, bucket=bucket, probe_prefix=probe_prefix, session_name=session_name)
    options = vend.options
    checks: list[ProbeCheck] = [vend.issued]

    if options is None:
        checks += [
            ProbeCheck(name=n, outcome="skip", detail="no credential")
            for n in ("write_inside", "read_inside", SCOPE_CHECK, CAS_RESERVE, CAS_CHECK, *_WRITE_TIER_CHECKS, "cleanup")
        ]
        return checks

    s3 = s3_client(store_endpoint or None, key_pair=options.signing_pair(), region=options.region)

    def _step(name: str, fn: Callable[[], object], *, accepted_is: str = "") -> bool:
        check = _probe_step(name, fn, accepted_is=accepted_is)
        checks.extend(_as_reported(check))
        return check.outcome == "pass"

    wrote = _step("write_inside", lambda: s3.put_object(Bucket=bucket, Key=inside, Body=b"scope-probe"))
    if not wrote:
        checks += [
            ProbeCheck(name=n, outcome="skip", detail="nothing was written")
            for n in ("read_inside", SCOPE_CHECK, CAS_RESERVE, CAS_CHECK, *_WRITE_TIER_CHECKS, "cleanup")
        ]
        return checks
    _step("read_inside", lambda: s3.get_object(Bucket=bucket, Key=inside))
    _probe_encryption(_step, s3, bucket=bucket, sealed=sealed, options=options)
    _step(
        SCOPE_CHECK,
        lambda: s3.put_object(Bucket=bucket, Key=outside, Body=b"scope-probe"),
        accepted_is="the store accepted a write OUTSIDE the credential's prefix",
    )
    if (unmeasured := _probe_put_if_not_exists(_step, s3, bucket=bucket, cas=cas)) is not None:
        checks.append(unmeasured)

    landed = _probe_the_write_tier(
        _step, vendor, bucket=bucket, probe_prefix=probe_prefix, store_endpoint=store_endpoint, session_name=session_name, checks=checks
    )

    def _clean() -> None:
        # Under the probe tier: the write tier may delete nothing, its own objects included.
        for key in (inside, cas, sealed, *landed):
            s3.delete_object(Bucket=bucket, Key=key)
        # Only where the store accepted the write outside: a correctly scoped credential is refused this delete too, and the
        # refusal would fail the cleanup of a store that passed. A write the store did not answer may leave the object, which
        # the next run finds and deletes.
        if any(check.name == SCOPE_CHECK and check.outcome == "fail" for check in checks):
            s3.delete_object(Bucket=bucket, Key=outside)

    _step("cleanup", _clean)
    return checks


class _ProbeVend(BaseModel):
    """The probe tier's credential, `None` when nothing was vended, and the check that records its issue."""

    model_config = ConfigDict(frozen=True)

    options: StorageOptions | None
    issued: ProbeCheck


def _vend_the_probe(vendor: CredentialVendor, *, bucket: str, probe_prefix: str, session_name: str) -> _ProbeVend:
    """Vend the probe tier's credential for `probe_prefix`."""
    try:
        vended = vendor.vend(table_location=f"s3://{bucket}/{probe_prefix}", tier="probe", session_name=session_name)
        options = None if vended is None else vended.as_storage_options()
    except Exception as exc:  # noqa: BLE001 — any vend failure is one reportable outcome, not a 500
        issued = ProbeCheck(name="issue", outcome="fail", detail=f"{type(exc).__name__}: {exc}")
        options = None
    else:
        issued = (
            ProbeCheck(name="issue", outcome="pass")
            if options is not None
            else ProbeCheck(name="issue", outcome="skip", detail="server_mediated: this warehouse vends no direct credentials")
        )
    return _ProbeVend(options=options, issued=issued)


def _probe_step(name: str, fn: Callable[[], object], *, accepted_is: str = "") -> ProbeCheck:
    """Run one check. `fn` must succeed, or be refused by the store when `accepted_is` says why accepting it is wrong.

    A request the store did not answer is `skip`: counted as a refusal, an outage would pass a control nothing tested.
    """
    expect_refusal = bool(accepted_is)
    try:
        with store_call(f"the probe's {name}"):
            fn()
    except StoreUnansweredError as exc:
        return ProbeCheck(name=name, outcome="skip", detail=str(exc)[:_PROBE_DETAIL_CHARS])
    except StorageError as exc:
        if expect_refusal:
            return ProbeCheck(name=name, outcome="pass")
        return ProbeCheck(name=name, outcome="fail", detail=f"{type(exc).__name__}: {exc}"[:_PROBE_DETAIL_CHARS])
    return ProbeCheck(name=name, outcome="fail", detail=accepted_is) if expect_refusal else ProbeCheck(name=name, outcome="pass")


def _as_reported(check: ProbeCheck) -> list[ProbeCheck]:
    """`check`, followed by a failed `STORE_ANSWERED` where the store did not answer it, so an unfinished probe fails."""
    if check.outcome != "skip":
        return [check]
    return [check, ProbeCheck(name=STORE_ANSWERED, outcome="fail", detail=check.detail)]


def _probe_encryption(step: Callable[..., bool], s3: S3Client, *, bucket: str, sealed: str, options: StorageOptions) -> None:
    """Write and read `sealed` under the encryption the credential names, if it names one.

    The read needs the KMS key's decrypt grant, as a reader's does.
    """
    if encrypted := _encryption_put_args(options.options):

        def _round_trip() -> None:
            s3.put_object(Bucket=bucket, Key=sealed, Body=b"scope-probe", **encrypted)
            s3.get_object(Bucket=bucket, Key=sealed)

        step(ENCRYPTED_WRITE, _round_trip)


def _probe_put_if_not_exists(step: Callable[..., bool], s3: S3Client, *, bucket: str, cas: str) -> ProbeCheck | None:
    """Put `cas` twice, each only if it does not exist: the store must take the first and refuse the second.

    Returns the second check as skipped when the first put did not go through, else `None`.
    """
    reserved = step(CAS_RESERVE, lambda: s3.put_object(Bucket=bucket, Key=cas, Body=b"first", IfNoneMatch="*"))
    if not reserved:
        return ProbeCheck(name=CAS_CHECK, outcome="skip", detail="the first conditional put did not go through")
    step(
        CAS_CHECK,
        lambda: s3.put_object(Bucket=bucket, Key=cas, Body=b"second", IfNoneMatch="*"),
        accepted_is="the store accepted a second conditional put at a key that exists",
    )
    return None

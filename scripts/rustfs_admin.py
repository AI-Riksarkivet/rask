"""Create rask's buckets and store policies on RustFS, as the store's root.

The chart's `object-store-provisioning` hook runs this. Each policy is named after a ServiceAccount, and RustFS grants it
to the token that account projects (ADR 0170), so no user is made. The policies come as arguments, because a mounted
ConfigMap would still hold the previous revision before an upgrade.

A client's bucket carries a tag naming the client. One that already exists without that tag stops the run before any
policy is written, or a client could be handed another's data.

`--prune` removes every user but the root, every undeclared policy of rask's and the tag of every undeclared client
bucket, and keeps the buckets. Run it only after the pods are replaced: an old pod's session ends with its policy.

The root secret is read from a file, since a pod spec or `ps` would show it in the environment or an argument.

    python scripts/rustfs_admin.py --endpoint http://rask-rustfs:9000 --root-access-key rustfsadmin \\
        --root-secret-file /store-root/object-store-secret-key --bucket lance-catalog \\
        --policy 'system:serviceaccount:default:rask-sa-catalog={"Version": "2012-10-17", "Statement": [...]}' --prune
"""

import argparse
import json
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import TYPE_CHECKING

from pydantic import BaseModel, ConfigDict


if TYPE_CHECKING:
    from collections.abc import Sequence

    from lakehouse.storage.client import S3Client


#: Takes plain JSON bodies. The admin API's compatibility alias wants encrypted ones.
ADMIN_PREFIX = "/rustfs/admin/v3"
#: RustFS's default signing region.
REGION = "us-east-1"
ATTEMPTS = 60
DELAY_SECONDS = 2.0
#: RustFS can answer S3 before its IAM store has loaded, and answers admin calls 5xx until then.
ADMIN_ATTEMPTS = 10
#: Names the client a bucket belongs to. A client's identity may not tag a bucket, so only the root writes it.
CLIENT_TAG = "rask.client"
#: A prune removes only policies named so, and leaves RustFS's own and an operator's.
OWNED_POLICY_PREFIXES = ("rask-", "system:serviceaccount:")


class ProvisionError(RuntimeError):
    """The plan is wrong, or the store refused a call or never answered it."""


class AdminObjectAbsentError(ProvisionError):
    """The admin API answered 404."""


class Plan(BaseModel):
    """What one run provisions."""

    model_config = ConfigDict(frozen=True)

    endpoint: str
    root_access_key: str
    root_secret_file: Path
    buckets: tuple[str, ...]
    #: Bucket to client.
    client_buckets: dict[str, str] = {}
    #: Policy name to its JSON text.
    policies: dict[str, str]
    prune: bool = False

    def check(self) -> dict[str, bytes]:
        """The body to send for each policy, all parsed before the first write.

        Raises:
            ProvisionError: The root secret's file is missing, a bucket is named twice, or a policy is malformed.
        """
        if not self.root_secret_file.is_file():
            raise ProvisionError(f"{self.root_secret_file} is not a readable file")
        if shared := sorted(set(self.buckets) & set(self.client_buckets)):
            raise ProvisionError(f"bucket {shared[0]} is named both as the lakehouse's and as a client's")
        documents: dict[str, bytes] = {}
        for name, text in self.policies.items():
            try:
                document = json.loads(text)
            except json.JSONDecodeError as exc:
                raise ProvisionError(f"policy {name} is not a JSON document: {exc}") from exc
            if not isinstance(document, dict) or document.get("Version") != "2012-10-17":
                # RustFS refuses a policy without `Version`.
                raise ProvisionError(f"policy {name} names no Version 2012-10-17")
            documents[name] = json.dumps(document).encode()
        return documents


def _read_secret(path: Path) -> str:
    secret = path.read_text(encoding="utf-8").strip()
    if not secret:
        raise ProvisionError(f"{path} is empty")
    return secret


def _pair(raw: str, flag: str) -> tuple[str, str]:
    name, sep, value = raw.partition("=")
    if not (sep and name and value):
        raise argparse.ArgumentTypeError(f"{flag} takes NAME=VALUE, got {raw!r}")
    return name, value


class AdminClient:
    """RustFS's admin API, signed with the root pair. A 5xx is retried and any other refusal raises `ProvisionError`."""

    def __init__(self, endpoint: str, access_key: str, secret_key: str) -> None:
        from botocore.credentials import Credentials

        self._endpoint = endpoint.rstrip("/")
        self._credentials = Credentials(access_key, secret_key)

    def put(self, operation: str, query: dict[str, str], body: bytes) -> None:
        """PUT one admin operation."""
        self._call("PUT", operation, query, body=body)

    def get(self, operation: str) -> dict[str, object]:
        """GET one listing, keyed by name."""
        listing = json.loads(self._call("GET", operation, {}, body=b""))
        if not isinstance(listing, dict):
            raise ProvisionError(f"{operation} answered {type(listing).__name__}, not an object keyed by name")
        return listing

    def delete(self, operation: str, query: dict[str, str]) -> None:
        """DELETE one object. One already gone is no error."""
        try:
            self._call("DELETE", operation, query, body=b"")
        except AdminObjectAbsentError:
            return

    def _call(self, method: str, operation: str, query: dict[str, str], *, body: bytes) -> bytes:
        from botocore.auth import S3SigV4Auth
        from botocore.awsrequest import AWSRequest

        # RustFS 1.0.3 answers a bare `?` with 400 "failed to decode query".
        url = f"{self._endpoint}{ADMIN_PREFIX}/{operation}" + (f"?{urllib.parse.urlencode(query)}" if query else "")
        for attempt in range(1, ADMIN_ATTEMPTS + 1):
            request = AWSRequest(method=method, url=url, data=body, headers={"Content-Type": "application/json"})
            S3SigV4Auth(self._credentials, "s3", REGION).add_auth(request)
            prepared = urllib.request.Request(url, data=body or None, headers=dict(request.headers.items()), method=method)  # noqa: S310 - the endpoint is the chart's own store
            try:
                with urllib.request.urlopen(prepared, timeout=30) as response:  # noqa: S310 - as above
                    return response.read()
            except urllib.error.HTTPError as exc:
                # Safe to log: the store's error body does not repeat the request's.
                detail = exc.read().decode("utf-8", "replace")[:500]
                if exc.code == 404:
                    raise AdminObjectAbsentError(f"{operation} {query} refused: HTTP {exc.code} {detail}") from exc
                if exc.code < 500 or attempt == ADMIN_ATTEMPTS:
                    raise ProvisionError(f"{operation} {query} refused: HTTP {exc.code} {detail}") from exc
            except urllib.error.URLError as exc:
                if attempt == ADMIN_ATTEMPTS:
                    raise ProvisionError(f"{operation} {query} unreachable: {exc.reason}") from exc
            time.sleep(DELAY_SECONDS)
        raise ProvisionError(f"{operation} {query} was not attempted")


def _s3(plan: Plan, secret: str) -> S3Client:
    from pydantic import SecretStr

    from lakehouse.storage.client import s3_client
    from lakehouse.storage.credential import S3KeyPair

    return s3_client(plan.endpoint, key_pair=S3KeyPair(access_key_id=plan.root_access_key, secret_access_key=SecretStr(secret)), region=REGION)


def _await_store(client: S3Client) -> None:
    """Wait up to two minutes for a store that is unreachable or answers 5xx. A refusal below 500 fails at once."""
    from botocore.exceptions import ClientError, HTTPClientError
    from botocore.exceptions import ConnectionError as StoreUnreachableError

    for attempt in range(1, ATTEMPTS + 1):
        try:
            client.list_buckets()
            return
        except ClientError as exc:
            if exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode", 0) < 500:
                raise ProvisionError(f"the object store refused the root pair: {exc}") from exc
            failure: Exception = exc
        except (StoreUnreachableError, HTTPClientError) as exc:
            failure = exc
        if attempt == ATTEMPTS:
            raise ProvisionError(f"the object store never answered after {ATTEMPTS * DELAY_SECONDS:.0f}s: {failure}") from failure
        time.sleep(DELAY_SECONDS)


def _ensure_buckets(client: S3Client, buckets: Sequence[str]) -> None:
    from botocore.exceptions import ClientError

    for bucket in dict.fromkeys(buckets):
        try:
            client.create_bucket(Bucket=bucket)
            print(f"rustfs_admin: created bucket {bucket}")
        except ClientError as exc:
            code = exc.response.get("Error", {}).get("Code")
            if code not in {"BucketAlreadyOwnedByYou", "BucketAlreadyExists"}:
                raise ProvisionError(f"CreateBucket {bucket} refused: {code}") from exc
            print(f"rustfs_admin: bucket {bucket} already exists")


def _ensure_client_buckets(client: S3Client, owners: dict[str, str]) -> None:
    """Create and mark each client's missing bucket, or refuse one that exists without its client's mark.

    RustFS 1.0.3 answers CreateBucket on an existing bucket with success, so HeadBucket is asked first.
    """
    from botocore.exceptions import ClientError

    for bucket, owner in owners.items():
        try:
            client.head_bucket(Bucket=bucket)
        except ClientError as exc:
            if exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode") != 404:
                raise ProvisionError(f"HeadBucket {bucket} refused: {exc.response.get('Error', {}).get('Code')}") from exc
            _create_marked(client, bucket, owner)
            continue
        try:
            tags = {tag["Key"]: tag["Value"] for tag in client.get_bucket_tagging(Bucket=bucket)["TagSet"]}
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") != "NoSuchTagSet":
                raise ProvisionError(f"GetBucketTagging {bucket} refused: {exc.response.get('Error', {}).get('Code')}") from exc
            tags = {}
        if tags.get(CLIENT_TAG) != owner:
            raise ProvisionError(
                f"bucket {bucket} exists and is not marked as client {owner}'s, so no identity of that client is granted it; "
                f"if it holds no warehouse and is that client's, its operator removes it or tags it {CLIENT_TAG}={owner} as the root"
            )
        print(f"rustfs_admin: bucket {bucket} is client {owner}'s")


def _create_marked(client: S3Client, bucket: str, owner: str) -> None:
    """Create a client's bucket and mark it. It is removed when the mark is refused, or every later run would stop on it."""
    from botocore.exceptions import ClientError

    client.create_bucket(Bucket=bucket)
    try:
        client.put_bucket_tagging(Bucket=bucket, Tagging={"TagSet": [{"Key": CLIENT_TAG, "Value": owner}]})
    except ClientError as exc:
        client.delete_bucket(Bucket=bucket)
        raise ProvisionError(f"PutBucketTagging {bucket} refused: {exc.response.get('Error', {}).get('Code')}") from exc
    print(f"rustfs_admin: created bucket {bucket} for client {owner}")


def _unmark_undeclared(client: S3Client, declared: dict[str, str]) -> None:
    """Take the client mark off every bucket no client declares.

    A warehouse may later be created over such a bucket. A mark left on it would hand the warehouse's data to that client
    if it declared the bucket again.
    """
    from botocore.exceptions import ClientError

    for bucket in sorted({entry["Name"] for entry in client.list_buckets()["Buckets"]} - set(declared)):
        try:
            tags = client.get_bucket_tagging(Bucket=bucket)["TagSet"]
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") != "NoSuchTagSet":
                raise ProvisionError(f"GetBucketTagging {bucket} refused: {exc.response.get('Error', {}).get('Code')}") from exc
            continue
        kept = [tag for tag in tags if tag["Key"] != CLIENT_TAG]
        if len(kept) == len(tags):
            continue
        if kept:
            client.put_bucket_tagging(Bucket=bucket, Tagging={"TagSet": kept})
        else:
            client.delete_bucket_tagging(Bucket=bucket)
        print(f"rustfs_admin: bucket {bucket} is no client's any more; its mark is removed and the bucket kept")


def prune(admin: AdminClient, plan: Plan) -> None:
    """Remove every user but the root, then every policy of rask's that the plan does not name.

    Users go first, because RustFS refuses to remove a policy a user is bound to.
    """
    for access_key in sorted(set(admin.get("list-users")) - {plan.root_access_key}):
        admin.delete("remove-user", {"accessKey": access_key})
        print(f"rustfs_admin: removed user {access_key}, which no workload signs as")
    for name in sorted(set(admin.get("list-canned-policies")) - set(plan.policies)):
        if name.startswith(OWNED_POLICY_PREFIXES):
            admin.delete("remove-canned-policy", {"name": name})
            print(f"rustfs_admin: removed undeclared policy {name}")


def provision(plan: Plan) -> None:
    """Run the plan against the store. Raises `ProvisionError` at the first refusal, and what was done before it stays."""
    documents = plan.check()
    root_secret = _read_secret(plan.root_secret_file)
    s3 = _s3(plan, root_secret)
    _await_store(s3)
    _ensure_buckets(s3, plan.buckets)
    _ensure_client_buckets(s3, plan.client_buckets)

    admin = AdminClient(plan.endpoint, plan.root_access_key, root_secret)
    for name, body in documents.items():
        admin.put("add-canned-policy", {"name": name}, body)
        print(f"rustfs_admin: policy {name} set")
    if plan.prune:
        prune(admin, plan)
        _unmark_undeclared(s3, plan.client_buckets)


def _plan(argv: Sequence[str]) -> Plan:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--endpoint", required=True, help="the store's S3 endpoint, e.g. http://rask-rustfs:9000")
    parser.add_argument("--root-access-key", required=True, help="the root access key ID (an identifier, not a secret)")
    parser.add_argument("--root-secret-file", required=True, type=Path, help="file holding the root secret key")
    parser.add_argument("--bucket", action="append", default=[], help="a bucket to create if absent (repeatable)")
    parser.add_argument(
        "--client-bucket",
        action="append",
        default=[],
        type=lambda raw: _pair(raw, "--client-bucket"),
        help="BUCKET=CLIENT: a client's bucket, made and marked if absent, refused if it stands unmarked (repeatable)",
    )
    parser.add_argument("--policy", action="append", default=[], type=lambda raw: _pair(raw, "--policy"), help="NAME=JSON: a policy, inline (repeatable)")
    parser.add_argument("--prune", action="store_true", help="remove every user but the root, and every rask policy the run does not create")
    args = parser.parse_args(argv)
    return Plan(
        endpoint=args.endpoint,
        root_access_key=args.root_access_key,
        root_secret_file=args.root_secret_file,
        buckets=tuple(args.bucket),
        client_buckets=dict(args.client_bucket),
        policies=dict(args.policy),
        prune=args.prune,
    )


def main(argv: Sequence[str]) -> int:
    try:
        provision(_plan(argv))
    except ProvisionError as exc:
        print(f"!! rustfs_admin: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

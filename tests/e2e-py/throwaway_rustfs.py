"""The throwaway RustFS that `make rustfs-provisioning` starts, and clients on it.

Only that lane sets the `RASK_RUSTFS_PROVISIONING_*` variables. These tests write a store's users and policies, so
nothing else may point them at a store.
"""

import importlib.util
import os
from pathlib import Path
from types import ModuleType

import boto3
from botocore.config import Config
from pydantic import BaseModel, ConfigDict

from tests.chart.chart_render import DEFAULT_ARGS, render


SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "rustfs_admin.py"


class ThrowawayStore(BaseModel):
    """The RustFS the lane binds, and where its root secret is."""

    model_config = ConfigDict(frozen=True)

    endpoint: str
    root_access_key: str
    root_secret_file: Path

    def root_secret(self) -> str:
        return self.root_secret_file.read_text(encoding="utf-8").strip()


def bound_store() -> ThrowawayStore | None:
    """The store the lane bound, or `None` outside the lane."""
    endpoint = os.environ.get("RASK_RUSTFS_PROVISIONING_ENDPOINT")
    if not endpoint:
        return None
    return ThrowawayStore(
        endpoint=endpoint,
        root_access_key=os.environ["RASK_RUSTFS_PROVISIONING_ROOT_ACCESS_KEY"],
        root_secret_file=Path(os.environ["RASK_RUSTFS_PROVISIONING_ROOT_SECRET_FILE"]),
    )


def admin_script() -> ModuleType:
    """The provisioning hook's script, loaded from its file."""
    spec = importlib.util.spec_from_file_location("rustfs_admin", SCRIPT)
    assert spec is not None and spec.loader is not None
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)
    return script


def admin(store: ThrowawayStore):  # noqa: ANN201 — the script's AdminClient, loaded from its file
    """The script's own admin client, signed with the store's root pair."""
    return admin_script().AdminClient(store.endpoint, store.root_access_key, store.root_secret())


def canned_policy(component: str) -> str:
    """The store policy the chart renders for `component`'s ServiceAccount."""
    hook = next(d for d in render(*DEFAULT_ARGS) if d.get("kind") == "Job" and "object-store-provisioning" in d["metadata"]["name"])
    args = hook["spec"]["template"]["spec"]["containers"][0]["args"]
    return next(arg.split("=", 1)[1] for arg in args if arg.startswith("system:serviceaccount:") and arg.split("=", 1)[0].endswith(f"-sa-{component}"))


def s3_client(store: ThrowawayStore, access_key: str, secret_key: str, session_token: str | None = None):  # noqa: ANN201 — boto3's client type is generated at runtime
    """A path-style S3 client on the store, signed with `access_key` (and `session_token` for a session)."""
    return boto3.client(
        "s3",
        endpoint_url=store.endpoint,
        aws_access_key_id=access_key,
        aws_secret_access_key=secret_key,
        aws_session_token=session_token,
        region_name="us-east-1",
        config=Config(s3={"addressing_style": "path"}, retries={"max_attempts": 1}),
    )

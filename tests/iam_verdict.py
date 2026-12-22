"""IAM's verdict on a session policy, from moto's evaluator, because moto's S3 enforces no session policy."""

import json
from typing import Any

from moto.iam.access_control import IAMPolicy, PermissionResult


def permits(policy: dict[str, Any], action: str, bucket: str, key: str) -> bool:
    """Whether `policy` allows `action` on `bucket/key`.

    moto turns a Resource into a regex without escaping it, so the `$` in a table directory would read as an end anchor;
    it is replaced on both sides.
    """
    document = json.dumps(policy).replace("$", "~")
    return IAMPolicy(document).is_action_permitted(action, f"arn:aws:s3:::{bucket}/{key.replace('$', '~')}") == PermissionResult.PERMITTED

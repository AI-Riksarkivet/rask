"""The `ClientError` botocore raises for a store's failed answer, for a client double to raise."""

from typing import Any

from botocore.exceptions import ClientError


__all__ = ["answered"]


def answered(status: int, code: str, *, operation: str = "PutObject") -> ClientError:
    """What the S3 client raises for a store answering `operation` with `status` and the error `code`.

    Every `ResponseMetadata` key botocore fills is present, so a caller may read any of them.
    """
    metadata = {"RequestId": "req-test", "HostId": "host-test", "HTTPStatusCode": status, "HTTPHeaders": {}, "RetryAttempts": 0}
    answer: Any = {"Error": {"Code": code, "Message": code}, "ResponseMetadata": metadata}
    return ClientError(answer, operation)

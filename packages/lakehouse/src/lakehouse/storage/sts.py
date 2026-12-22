"""The STS client that a ServiceAccount token is exchanged through."""

from http import HTTPStatus
from typing import TYPE_CHECKING, Any
from xml.etree import ElementTree as ET

from botocore import UNSIGNED
from botocore.config import Config

from lakehouse.storage.client import S3EnvSettings, aws_session, tls_verification
from lakehouse.storage.errors import StoreUnansweredError


if TYPE_CHECKING:
    from mypy_boto3_sts.client import STSClient


def _withhold_an_unreadable_answer(*, response_dict: dict[str, Any], **_: object) -> None:
    """Keep an answer that is no XML from botocore's parser, and have botocore retry one of 500 or more on its status.

    The parser's error quotes the answer, which may hold the credential, and a trace records that error before any caller
    can catch it.

    Raises:
        StoreUnansweredError: The answer is no XML, under a status below 500.
    """
    try:
        # Parsed as botocore parses it, so that the two never disagree.
        ET.fromstring(response_dict["body"], parser=ET.XMLParser(encoding="utf-8"))  # noqa: S314 — botocore parses the same bytes with this parser next
    except ET.ParseError:
        status = response_dict["status_code"]
        if status < HTTPStatus.INTERNAL_SERVER_ERROR:
            raise StoreUnansweredError(f"STS answered {status} with a body that is no XML") from None
        response_dict["body"] = b""


def sts_client(*, region: str, endpoint: str | None = None) -> STSClient:
    """Build an STS client for `endpoint`, or for AWS's own in `region` when it is `None`.

    It is unsigned, because the token in the request is the credential. A signed client would look for a key in botocore's
    default chain and fail with `NoCredentialsError` where there is none.
    """
    # The timeouts are short because the exchange is one small round trip that a request may wait for.
    cfg = Config(
        connect_timeout=5,
        read_timeout=15,
        retries={"max_attempts": 3, "mode": "standard"},
        signature_version=UNSIGNED,
    )
    client = aws_session().client("sts", region_name=region, endpoint_url=endpoint, config=cfg, verify=tls_verification(S3EnvSettings()))
    client.meta.events.register("before-parse.sts", _withhold_an_unreadable_answer)
    return client


__all__ = ["sts_client"]

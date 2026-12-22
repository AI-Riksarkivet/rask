"""What every refusal by the catalog must hold: the status and the spec's error code, nothing changed, nothing disclosed.

A stock client acts on the code in the problem body. The body names nothing the caller did not send, such as the owner,
where the bytes live, a uuid or another tenant.
"""

import json
from collections.abc import Callable, Iterable, Mapping
from typing import Any

import requests
from lance_namespace import ErrorCode

from lakehouse.naming import UUID_PROPERTY


def body_of(answer: requests.Response) -> str:
    """`answer`'s body read as UTF-8, which `requests` does not assume for `application/problem+json`."""
    return answer.content.decode("utf-8", errors="replace")


def problem_code(text: str) -> int | None:
    """The spec code a problem+json body carries."""
    try:
        body = json.loads(text)
    except ValueError:
        return None
    code = body.get("code") if isinstance(body, dict) else None
    return code if isinstance(code, int) else None


def names_in(text: str, names: Iterable[str]) -> list[str]:
    """The `names` a body carries, found even where JSON escapes them."""
    try:
        read = json.dumps(json.loads(text), ensure_ascii=False)
    except ValueError:
        read = text
    return sorted(name for name in names if name and name in read)


def described(catalog: str, table: str, headers: Mapping[str, str]) -> dict[str, Any]:
    """`table` as its describe answers `headers`' bearer, with no credential vended, since each vend is a new session and
    two readings would differ."""
    answer = requests.post(f"{catalog}/v1/table/{table}/describe", headers=headers, json={"vend_credentials": False}, timeout=30)
    assert answer.status_code == 200, f"describe {table} -> {answer.status_code}: {body_of(answer)[:500]}"
    return answer.json()


def namespace_uuid(catalog: str, namespace: str, headers: Mapping[str, str]) -> str:
    """The uuid the catalog minted for `namespace`, as its describe answers `headers`' bearer."""
    answer = requests.post(f"{catalog}/v1/namespace/{namespace}/describe", headers=headers, json={}, timeout=30)
    assert answer.status_code == 200, f"describe {namespace} -> {answer.status_code}: {body_of(answer)[:500]}"
    return str(answer.json()["properties"][UUID_PROPERTY])


def assert_refused(
    send: Callable[[], requests.Response],
    *,
    status: int,
    code: ErrorCode,
    unchanged: Callable[[], object],
    foreign: Iterable[str],
) -> requests.Response:
    """Send a request its caller may not make, hold it to a refusal, and return the answer.

    Args:
        send: Sends the request.
        status: The HTTP status the refusal must have.
        code: The spec's error code its body must carry.
        unchanged: Reads what the request could have changed; it is called before and after.
        foreign: Names the body must not hold, since the caller did not send them.
    """
    before = unchanged()
    answer = send()
    body = body_of(answer)
    said = f"{answer.request.method} {answer.request.url} -> {answer.status_code}: {body[:500]}"
    assert (answer.status_code, problem_code(body)) == (status, code), said
    assert unchanged() == before, f"the refused call changed what it acts on: {said}"
    leaked = names_in(body, foreign)
    assert not leaked, f"the refusal names {leaked}, which its caller did not send: {said}"
    return answer

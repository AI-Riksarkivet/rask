"""OpenFGA's answers for a client double: the server's JSON decoded by the SDK's own deserializer, which refuses a body
missing a required field. The synchronous client's is used because it needs no running loop."""

import json
from typing import Any

from openfga_sdk.sync.api_client import ApiClient


__all__ = ["TIMESTAMP", "answer", "tuple_json"]

#: The write time the API requires on every tuple; no reader judges it.
TIMESTAMP = "2026-07-29T09:37:21Z"

_DECODER = ApiClient()


class _Wire:
    """The response body the deserializer reads, as the HTTP layer hands it over."""

    def __init__(self, payload: dict[str, Any]) -> None:
        self.data = json.dumps(payload)


def answer[Answer](payload: dict[str, Any], kind: type[Answer]) -> Answer:
    """The SDK's model `kind` of `payload`, the JSON body of an OpenFGA answer."""
    return _DECODER.deserialize(_Wire(payload), kind)


def tuple_json(user: str, relation: str, obj: str) -> dict[str, Any]:
    """One stored tuple as a `Read` answer lists it."""
    return {"key": {"user": user, "relation": relation, "object": obj}, "timestamp": TIMESTAMP}

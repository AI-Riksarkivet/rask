"""A create of a standing namespace keeps it on the backend's own refusal, and absorbs no other failure.

Asking whether it exists first would leave a window for another caller to create it in.
"""

from typing import Any, cast

import pytest
from lance_namespace import CreateNamespaceRequest, LanceNamespace, NamespaceAlreadyExistsError, TableNotFoundError

from catalog.api.v1.endpoints import namespaces as ns_ep


@pytest.mark.anyio
async def test_any_other_failure_propagates(monkeypatch: pytest.MonkeyPatch) -> None:
    """Read as a success, a broken backend would have the create door go on to seed ownership."""

    def _refuses_then_loses_it(_ns: Any, op: str, _req: Any) -> Any:  # noqa: ANN401 — `native.call`'s own signature
        raise {"create_namespace": NamespaceAlreadyExistsError("namespace already exists"), "describe_namespace": TableNotFoundError("gone")}[op]

    monkeypatch.setattr(ns_ep.native, "call", _refuses_then_loses_it)

    with pytest.raises(TableNotFoundError):
        await ns_ep.create_or_keep_namespace(cast(LanceNamespace, object()), ["acme"], CreateNamespaceRequest(id=["acme"], mode="exist_ok"))

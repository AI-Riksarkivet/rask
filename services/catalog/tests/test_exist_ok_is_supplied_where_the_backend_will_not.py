"""The catalog keeps a standing namespace on the backend's own refusal of the create, and absorbs only that refusal.

The create door judges the mode itself (`lance_docs/PROVENANCE.md`: lance-namespace 0.13.0's `dir` backend honours
`ExistOk`, and the door does not rely on it), and undrop's rerun relies on the same keep. Catching, never pre-checking:
an `exists?` read before a create leaves a window another caller can create the namespace in. What the keep answers is
held at the door by `tests/integration/test_a_namespace_mode_does_what_the_spec_says.py`; here, that any other failure of
the describe after the refusal propagates rather than reading as a keep.
"""

from typing import Any, cast

import pytest
from lance_namespace import (
    CreateNamespaceRequest,
    CreateNamespaceResponse,
    DescribeNamespaceResponse,
    LanceNamespace,
    NamespaceAlreadyExistsError,
    TableNotFoundError,
)

from catalog.api.v1.endpoints import namespaces as ns_ep


class _Backend:
    """A namespace backend that either accepts a create or refuses it the way the real one does."""

    def __init__(self, *, conflicts: bool, describe_raises: Exception | None = None) -> None:
        self.conflicts = conflicts
        self.describe_raises = describe_raises
        self.ops: list[str] = []


def _native(backend: _Backend):
    def call(_ns: Any, op: str, _req: Any) -> Any:
        backend.ops.append(op)
        if op == "create_namespace":
            if backend.conflicts:
                raise NamespaceAlreadyExistsError("namespace already exists")
            return CreateNamespaceResponse(properties={"fresh": "true"})
        if op == "describe_namespace":
            if backend.describe_raises is not None:
                raise backend.describe_raises
            return DescribeNamespaceResponse(properties={"kept": "true"})
        raise AssertionError(f"unexpected op {op!r}")

    return call


@pytest.mark.anyio
async def test_any_other_failure_propagates(monkeypatch: pytest.MonkeyPatch) -> None:
    """Only the conflict is absorbed. Swallowing the rest would turn a broken backend into a silent
    success, and on the create door that success would go on to seed ownership."""
    backend = _Backend(conflicts=True, describe_raises=TableNotFoundError("gone"))
    monkeypatch.setattr(ns_ep.native, "call", _native(backend))

    with pytest.raises(TableNotFoundError):
        await ns_ep.create_or_keep_namespace(cast(LanceNamespace, object()), ["acme"], CreateNamespaceRequest(id=["acme"], mode="exist_ok"))

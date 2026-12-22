"""Some rights are the estate admin's, because the object they are asked on can hold no grant of its own.

Grants are held by uuid, so nobody can hold one on a name in `__manifest` that has no uuid. The estate's own warehouse
belongs to no project, so no project's admin decides there.
"""

import logging
from pathlib import Path
from typing import Any

import pytest
from lance_namespace import RegisterTableRequest, connect

from lakehouse.governed.audit import AUDIT_LOGGER, AuditOutcome


def test_only_the_estate_admin_deregisters_a_table_no_uuid_identifies(
    governed_catalog: Any,  # noqa: ANN401 — the conftest's GovernedCatalog
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger=AUDIT_LOGGER)
    catalog = governed_catalog
    created = catalog.create_in_the_estate("alice", "db")
    assert created.status_code == 200, created.text
    connect("dir", {"root": str(tmp_path)}).register_table(RegisterTableRequest(id=["lance_catalog", "db", "lost"], location="held"))
    catalog.store.write((catalog.person("root"), "owner", "estate:rask"))

    unidentified = catalog.client.post("/v1/table/lance_catalog$db$lost/describe", headers=catalog.bearer("root"), json={})
    refused = catalog.client.post("/v1/table/lance_catalog$db$lost/deregister", headers=catalog.bearer("alice"), json={})
    removed = catalog.client.post("/v1/table/lance_catalog$db$lost/deregister", headers=catalog.bearer("root"), json={})
    described = catalog.client.post("/v1/table/lance_catalog$db$lost/describe", headers=catalog.bearer("alice"), json={})

    # Any other door answers the table's state, which the estate admin can end.
    assert (unidentified.status_code, unidentified.json().get("code"), unidentified.json().get("type", "").rsplit("/", 1)[-1]) == (
        409,
        19,
        "unidentifiedtableerror",
    )
    assert (refused.status_code, refused.json().get("detail"), removed.status_code, described.status_code) == (
        403,
        "can_deregister required on table:lance_catalog$db$lost",
        200,
        404,
    )
    # The audit trail names the estate's right that each decision was made on.
    assert [
        (record.__dict__["audit.outcome"], record.__dict__["audit.relation"])
        for record in caplog.records
        if record.name == AUDIT_LOGGER and record.__dict__.get("audit.reason") == "unidentified_table"
    ] == [(AuditOutcome.DENY, "can_deregister_unidentified_table"), (AuditOutcome.ALLOW, "can_deregister_unidentified_table")]


def test_only_the_estate_admin_declares_the_run_rule_on_a_namespace_no_project_owns(governed_catalog: Any) -> None:  # noqa: ANN401 — the conftest's GovernedCatalog
    """Both callers may create a namespace there. Elsewhere the run rule is declared by the project's admin."""
    catalog = governed_catalog
    catalog.store.write(
        (catalog.person("root"), "owner", "estate:rask"),
        (catalog.person("root"), "writer", "warehouse:lance_catalog"),
        (catalog.person("alice"), "writer", "warehouse:lance_catalog"),
    )
    declaring = {"properties": {"rask.requires_run": "true"}}

    refused = catalog.client.post("/v1/namespace/lance_catalog$staged/create", headers=catalog.bearer("alice"), json=declaring)
    declared = catalog.client.post("/v1/namespace/lance_catalog$staged/create", headers=catalog.bearer("root"), json=declaring)

    assert (refused.status_code, refused.json().get("detail"), declared.status_code) == (403, "can_declare_unowned_run_rule required on estate:rask", 200), (
        declared.text
    )

"""Skipping a warehouse's recovery window, or overriding a protection armed below, is its owner's ([[LH-633]]).

The recovery window is the warehouse owner's policy (ADR 0146), and a protection on a table is its own owner's, so the
rung that drops an object turns off neither: `purge=true` while the window is kept asks `can_skip_recovery_window`, on
the table or the namespace dropped, and `force=true` in a cascade that meets a protected descendant asks
`can_override_descendant_protection` on the namespace. A modifier is refused 403 with nothing changed; the warehouse's
owner is admitted. `force` over the dropped object's own protection asks nothing more than the drop.

Against the catalog as deployed, a real OpenFGA deciding on a store of the test's own, with the estate keeping a day's
window: alice makes `lance_catalog$db`, its tables `t` and `kept`, `open` beneath it holding `u`, and `sub` holding the
protected `p` (`kept` protected too); mona
modifies `db`, and owen owns the estate's warehouse.
"""

from typing import Any

import pyarrow as pa

from catalog.api.dependencies import request_settings
from catalog.core.config import get_settings
from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE, encode_arrow_stream


#: The Lance Namespace spec's code for a refused caller (`lance_docs/ns_catalog/spec.yaml`).
PERMISSION_DENIED = 15


def test_a_modifier_neither_purges_inside_the_window_nor_forces_past_a_protection_below_and_the_warehouse_owner_does(governed_catalog: Any) -> None:  # noqa: ANN401
    catalog = governed_catalog
    settings = get_settings().model_copy(update={"trash_grace_days": 1.0})
    catalog.client.app.dependency_overrides[request_settings] = lambda: settings
    alice, mona, owen = (catalog.bearer(person) for person in ("alice", "mona", "owen"))
    arrow = {**alice, "Content-Type": ARROW_STREAM_MEDIA_TYPE}
    rows = encode_arrow_stream(pa.table({"id": pa.array([1], pa.int64())}))
    assert catalog.create_in_the_estate("alice", "db").status_code == 200
    for namespace in ("lance_catalog$db$sub", "lance_catalog$db$open"):
        assert catalog.client.post(f"/v1/namespace/{namespace}/create", json={}, headers=alice).status_code == 200
    for table in ("lance_catalog$db$t", "lance_catalog$db$kept", "lance_catalog$db$sub$p", "lance_catalog$db$open$u"):
        assert catalog.client.post(f"/v1/table/{table}/create", content=rows, headers=arrow).status_code == 200
    for table in ("lance_catalog$db$kept", "lance_catalog$db$sub$p"):
        assert catalog.client.post(f"/management/v1/table/{table}/protection", json={"protected": True}, headers=alice).status_code == 200
    granted = catalog.client.post("/management/v1/namespace/lance_catalog$db/access/grant", json={"user": "dex~mona", "relation": "modifier"}, headers=alice)
    assert granted.status_code == 200, granted.text
    catalog.store.write((catalog.person("owen"), "owner", catalog.ESTATE))

    def describes(name: str, kind: str = "table") -> int:
        return catalog.client.post(f"/v1/{kind}/{name}/describe", json={}, headers=alice).status_code

    purged = catalog.client.post("/v1/table/lance_catalog$db$t/drop", params={"purge": "true"}, headers=mona)
    owner_purged = catalog.client.post("/v1/table/lance_catalog$db$t/drop", params={"purge": "true"}, headers=alice)
    cascade = {"json": {"behavior": "Cascade"}, "params": {"purge": "true"}}
    swept = catalog.client.post("/v1/namespace/lance_catalog$db$open/drop", **cascade, headers=mona)
    forced = catalog.client.post("/v1/namespace/lance_catalog$db$sub/drop", json={"behavior": "Cascade"}, params={"force": "true"}, headers=mona)
    refused = [(answer.status_code, answer.json().get("code")) for answer in (purged, owner_purged, swept, forced)]
    standing = (describes("lance_catalog$db$t"), describes("lance_catalog$db$open$u"), describes("lance_catalog$db$sub$p"))
    own_protection = catalog.client.post("/v1/table/lance_catalog$db$kept/drop", params={"force": "true"}, headers=mona)
    by_the_owner = (
        catalog.client.post("/v1/table/lance_catalog$db$t/drop", params={"purge": "true"}, headers=owen),
        catalog.client.post("/v1/namespace/lance_catalog$db$sub/drop", json={"behavior": "Cascade"}, params={"force": "true", "purge": "true"}, headers=owen),
    )

    assert refused == [(403, PERMISSION_DENIED)] * 4, [answer.text for answer in (purged, owner_purged, swept, forced)]
    assert [answer.json()["detail"].split(" required")[0] for answer in (purged, swept, forced)] == [
        "can_skip_recovery_window",
        "can_skip_recovery_window",
        "can_override_descendant_protection",
    ]
    assert standing == (200, 200, 200), "a refused drop must have changed nothing"
    assert own_protection.status_code == 200, own_protection.text
    assert [answer.status_code for answer in by_the_owner] == [200, 200], [answer.text for answer in by_the_owner]
    assert (describes("lance_catalog$db$t"), describes("lance_catalog$db$sub$p")) == (404, 404)

    branches = "/v1/table/lance_catalog$db$open$u/branches"
    catalog.ok(f"{branches}/create", "alice", json={"name": "b"})
    branch_purged = catalog.client.post(f"{branches}/delete", json={"name": "b"}, params={"purge": "true"}, headers=mona)
    branch_purged_by_the_owner = catalog.client.post(f"{branches}/delete", json={"name": "b"}, params={"purge": "true"}, headers=owen)
    assert (branch_purged.status_code, branch_purged.json()["detail"].split(" required")[0]) == (403, "can_skip_recovery_window"), branch_purged.text
    assert branch_purged_by_the_owner.status_code == 200, "the refused purge must have left the branch, which the owner's purge removes"

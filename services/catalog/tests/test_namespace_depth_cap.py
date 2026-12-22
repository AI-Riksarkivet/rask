"""How deep a namespace may be created.

OpenFGA gives up on a check that needs too many rewrite rules, which the shipped model reaches at depth 13. The catalog
answers that 503, and because the check starts at the warehouse, one deep branch would fail metadata reads on all of it.
"""

from catalog.core.identifiers import MAX_NAMESPACE_DEPTH
from tests.governed_catalog import GovernedCatalog


#: `MAX_NAMESPACE_DEPTH` is an exclusive bound.
DEEPEST_LEGAL_DEPTH = MAX_NAMESPACE_DEPTH - 1


def test_the_create_door_refuses_a_namespace_one_level_past_the_ceiling(governed_catalog: GovernedCatalog) -> None:
    catalog = governed_catalog
    catalog.store.write((catalog.person("alice"), "writer", "warehouse:lance_catalog"))
    chain = ["lance_catalog", *(f"n{level}" for level in range(2, DEEPEST_LEGAL_DEPTH + 2))]

    answers = [
        catalog.client.post(f"/v1/namespace/{'$'.join(chain[:length])}/create", headers=catalog.bearer("alice"), json={}) for length in range(2, len(chain) + 1)
    ]

    assert [answer.status_code for answer in answers] == [200] * (DEEPEST_LEGAL_DEPTH - 1) + [400], answers[-1].text
    assert (answers[-1].headers["content-type"], answers[-1].json()["code"]) == ("application/problem+json", 13), answers[-1].text

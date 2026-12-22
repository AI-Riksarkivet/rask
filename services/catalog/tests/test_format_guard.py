"""The table properties the catalog refuses."""

import pytest
from lance_namespace import InvalidInputError

from catalog.core.formats import reject_unsupported_properties


@pytest.mark.parametrize(
    "props",
    [
        # Has Lance delete versions inside any later commit, whatever holds them.
        pytest.param({"lance.auto_cleanup.interval": "1"}, id="commit-path-auto-cleanup"),
        # Lance plans a compaction from these when the plan names no option, over the table's maintenance policy.
        pytest.param({"lance.compaction.max_source_fragments": "2"}, id="compaction-config"),
        # On the schema metadata, where a create puts its properties, this key turns on Managed Blobs for good.
        pytest.param({"lance.blob.managed": "true"}, id="a-feature-flag-no-commit-clears"),
    ],
)
def test_rejects_a_property_no_door_honours(props: dict[str, str]) -> None:
    with pytest.raises(InvalidInputError):
        reject_unsupported_properties(props)

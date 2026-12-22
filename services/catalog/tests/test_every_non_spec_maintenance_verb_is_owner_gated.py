"""Every `/maintenance/` verb the catalog mounts needs the owner's rung, the disarm door alone excepted.

Each destroys history, rewrites fragments or replaces an index. A door's rung is the one of the map that lists its
suffix, whatever the door does, so the verbs are read off the app and a new one listed in the wrong map fails here.
"""

from typing import Final

import pytest
import router_walk

from catalog.api.authz.rungs import action_relation


OWNER_RELATION = "can_drop"
#: The maintainer door: it neither destroys history, rewrites a fragment nor replaces an index.
MAINTAINER_DOORS: Final = frozendict({"maintenance/disarm": "can_maintain"})


def _maintenance_suffixes() -> list[str]:
    """Every `/v1/table/{id}/maintenance/<verb>` POST the catalog mounts, as `action_relation` sees it."""
    marker = "/{id}/"
    suffixes = {path.split(marker, 1)[1] for path, route in router_walk.mounted() if "POST" in (route.methods or ()) and marker in path}
    return sorted(suffix for suffix in suffixes if suffix.startswith("maintenance/"))


@pytest.mark.parametrize("suffix", _maintenance_suffixes())
def test_a_maintenance_verb_clears_the_owner_bar_and_a_maintainer_door_the_maintainer_rung(suffix: str) -> None:
    assert action_relation("table", suffix, method="POST") == MAINTAINER_DOORS.get(suffix, OWNER_RELATION)

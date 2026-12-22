"""The YAML loader the chart tests parse a render with."""

from typing import Any

import yaml


#: The C loader parses a render about ten times faster to the same result. A PyYAML built without libyaml has none, so
#: naming it directly would fail at import there.
FAST_LOADER: Any = getattr(yaml, "CSafeLoader", yaml.SafeLoader)

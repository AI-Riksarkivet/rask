"""The files a lint over the repository's text reads: the tracked ones, and the untracked ones git does not ignore.

A CI container's copy has no `.git`. There every file counts but environments, caches and build output.
"""

import re
import subprocess
from collections.abc import Sequence
from pathlib import Path


UNTRACKED_PARTS = frozenset({".venv", "__pycache__", ".pytest_cache", ".ruff_cache", "node_modules", ".svelte-kit"})
#: Only where a build writes, so a tracked directory named `build` or `dist` elsewhere is read.
BUILD_OUTPUT = re.compile(r"(?:(?:packages|services)/[^/]+/|frontend/console/)?(?:dist|build)/")


def files_under(root: Path, scope: Sequence[str]) -> list[str]:
    """The files under each path in `scope`, relative to `root`."""
    if (root / ".git").exists():
        listed = subprocess.run(  # noqa: S603
            ["git", "ls-files", "--cached", "--others", "--exclude-standard", "--", *scope],  # noqa: S607
            cwd=root,
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        return listed.splitlines()
    return sorted(
        str(p.relative_to(root))
        for entry in scope
        for p in ([root / entry] if (root / entry).is_file() else (root / entry).rglob("*"))
        if p.is_file() and not _untracked(p.relative_to(root))
    )


def _untracked(relative: Path) -> bool:
    return bool(UNTRACKED_PARTS.intersection(relative.parts)) or BUILD_OUTPUT.match(relative.as_posix()) is not None

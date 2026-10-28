"""File checks that hold on every system."""

from __future__ import annotations

import os
import stat
from pathlib import Path

from ..core.paths import MODES_APPLY


def owner_only(path: str | os.PathLike[str]) -> bool:
    """Whether a file is its owner's alone: mode 0600 where file modes apply, and on Windows
    (where they don't, see `core.paths.MODES_APPLY`) simply there."""
    info = Path(path).stat()
    return stat.S_IMODE(info.st_mode) == 0o600 if MODES_APPLY else stat.S_ISREG(info.st_mode)

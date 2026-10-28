"""Where opentrader keeps its files: `OPENTRADER_HOME`, else ~/.opentrader.

Every path under it (the journal, risk.toml, the UI's login, the secrets file, chats) is built
from `home()`, so a server or a container can keep them all on one volume (`/data`)."""

from __future__ import annotations

import errno
import os
from pathlib import Path

# File modes such as 0600 mean something on Linux and macOS. Windows has none: a file in the
# user's own folder is kept from other accounts by the folder's ACL, and os.stat reports only
# whether it is read-only. So mode checks and mode reports apply only where modes do.
MODES_APPLY = os.name == "posix"


def home() -> Path:
    """Where opentrader keeps its files (env OPENTRADER_HOME, default ~/.opentrader)."""
    return Path(os.environ.get("OPENTRADER_HOME") or "~/.opentrader").expanduser()


def open_no_follow(path: str | os.PathLike[str]) -> int:
    """Open a file for reading, refusing a link (OSError) rather than following it. Windows
    has no O_NOFOLLOW, so there the link is looked for first."""
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    if not nofollow and os.path.islink(path):
        raise OSError(errno.ELOOP, "a link, not a file", str(path))
    return os.open(path, os.O_RDONLY | nofollow)

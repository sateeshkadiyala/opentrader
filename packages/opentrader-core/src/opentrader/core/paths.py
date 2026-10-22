"""Where opentrader keeps its files: `OPENTRADER_HOME`, else ~/.opentrader.

Every path under it (the journal, risk.toml, the UI's login, the secrets file, chats) is built
from `home()`, so a server or a container can keep them all on one volume (`/data`)."""

from __future__ import annotations

import os
from pathlib import Path


def home() -> Path:
    """Where opentrader keeps its files (env OPENTRADER_HOME, default ~/.opentrader)."""
    return Path(os.environ.get("OPENTRADER_HOME") or "~/.opentrader").expanduser()

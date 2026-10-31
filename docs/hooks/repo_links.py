"""MkDocs hook: links from docs/ to files elsewhere in the repo (`../deploy/Caddyfile`) work
on GitHub but not on the site, so on the site they point at the file on GitHub instead."""

import re
from pathlib import Path

REPO = "https://github.com/sateeshkadiyala/opentrader"
ROOT = Path(__file__).resolve().parents[2]
OUTSIDE = re.compile(r"\]\(\.\./([^)\s#]+)(#[^)\s]*)?\)")


def github_url(path: str, anchor: str = "") -> str:
    kind = "tree" if (ROOT / path).is_dir() else "blob"
    return f"{REPO}/{kind}/main/{path}{anchor}"


def on_page_markdown(markdown: str, **_: object) -> str:
    return OUTSIDE.sub(lambda m: f"]({github_url(m.group(1), m.group(2) or '')})", markdown)

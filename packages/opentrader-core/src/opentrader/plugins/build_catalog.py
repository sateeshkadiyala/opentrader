"""Rewrite (or `--check`) the catalog of Official plugins from this repository's manifests:
`python -m opentrader.plugins.build_catalog`. Run it from the workspace, where every package
is installed, after changing a manifest or a connector's descriptor."""

from __future__ import annotations

import sys
from collections.abc import Sequence

from .catalog import CATALOG_FILE, build_catalog, official_plugins, render


def main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    text = render(build_catalog(official_plugins()))
    if args == ["--check"]:
        same = CATALOG_FILE.is_file() and CATALOG_FILE.read_text(encoding="utf-8") == text
        print("catalog.json is current" if same else "catalog.json is out of date")
        return 0 if same else 1
    CATALOG_FILE.write_text(text, encoding="utf-8", newline="\n")
    print(f"wrote {CATALOG_FILE}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

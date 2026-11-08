"""The README and docs link to pages and headings that exist."""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
LINK = re.compile(r"\]\(([^)\s]+)\)")


def anchors(path):
    found, fence = set(), False
    for line in path.read_text().splitlines():
        if line.startswith("```"):
            fence = not fence
        elif not fence and line.startswith("#"):
            text = line.lstrip("#").strip().lower()
            found.add(re.sub(r"[^\w\- ]", "", text).replace(" ", "-"))
    return found


def test_every_link_in_the_docs_resolves():
    broken = []
    for page in [ROOT / "README.md", *sorted((ROOT / "docs").glob("*.md"))]:
        for target in LINK.findall(page.read_text()):
            if target.startswith(("http://", "https://", "mailto:")):
                continue
            path, _, anchor = target.partition("#")
            file = (page.parent / path).resolve() if path else page
            if not file.exists():
                broken.append(f"{page.name}: {target}")
            elif anchor and file.suffix == ".md" and anchor not in anchors(file):
                broken.append(f"{page.name}: {target}")
    assert not broken, broken


def test_the_readme_stays_short():
    assert len((ROOT / "README.md").read_text().splitlines()) <= 120


def test_the_docs_site_lists_every_page():
    config = (ROOT / "mkdocs.yml").read_text()
    listed = set(re.findall(r"^  - [^:]+: (\S+\.md)$", config, re.M))
    pages = {p.name for p in (ROOT / "docs").glob("*.md")}
    assert listed == pages


def test_the_docs_site_points_links_outside_docs_at_github():
    import importlib.util

    spec = importlib.util.spec_from_file_location("repo_links", ROOT / "docs/hooks/repo_links.py")
    hook = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(hook)
    repo = "https://github.com/sateeshkadiyala/opentrader"
    page = "[a](../deploy/Caddyfile), [b](../packages/opentrader-hosted), [c](risk.md#risk-limits)"
    assert hook.on_page_markdown(page) == (
        f"[a]({repo}/blob/main/deploy/Caddyfile), "
        f"[b]({repo}/tree/main/packages/opentrader-hosted), [c](risk.md#risk-limits)"
    )

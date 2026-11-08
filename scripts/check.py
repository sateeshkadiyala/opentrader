"""Every check CI runs, on this computer.

    uv run python scripts/check.py            lint, format, types and tests
    uv run python scripts/check.py --fix      the same, fixing lint and format first
    uv run python scripts/check.py --all      also the oldest and newest Python, and the wheels

CI runs only part of this on each pull request to save Actions minutes (macOS and Windows
runners cost 10x and 2x a Linux one), so run it before you push. `--all` is what main gets.
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PYTHONS = ("3.11", "3.13")  # the oldest supported and the newest


def run(name: str, cmd: list[str], env: dict[str, str] | None = None) -> bool:
    print(f"\n== {name}: {' '.join(cmd)}", flush=True)
    start = time.monotonic()
    ok = subprocess.run(cmd, cwd=ROOT, env={**os.environ, **(env or {})}).returncode == 0
    print(f"== {name}: {'ok' if ok else 'FAILED'} ({time.monotonic() - start:.0f}s)", flush=True)
    return ok


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--fix", action="store_true", help="fix lint and format first")
    parser.add_argument("--all", action="store_true", help="every Python and the wheels too")
    args = parser.parse_args()
    uv = shutil.which("uv") or "uv"

    steps: list[tuple[str, list[str], dict[str, str] | None]] = []
    if args.fix:
        steps += [
            ("fix lint", [uv, "run", "ruff", "check", "--fix", "."], None),
            ("fix format", [uv, "run", "ruff", "format", "."], None),
        ]
    steps += [
        ("lint", [uv, "run", "ruff", "check", "."], None),
        ("format", [uv, "run", "ruff", "format", "--check", "."], None),
        ("types", [uv, "run", "mypy"], None),
        ("tests", [uv, "run", "pytest", "-q"], None),
    ]
    if args.all:
        for version in PYTHONS:
            env = {"UV_PROJECT_ENVIRONMENT": str(ROOT / f".venv-{version}")}
            steps.append(
                (
                    f"tests on {version}",
                    [uv, "run", "--all-packages", "--python", version, "pytest", "-q"],
                    env,
                )
            )
        steps.append(("wheels", [sys.executable, str(Path(__file__)), "--wheels-only"], None))

    failed = [name for name, cmd, env in steps if not run(name, cmd, env)]
    print("\nAll checks passed." if not failed else f"\nFailed: {', '.join(failed)}")
    return 1 if failed else 0


def wheels() -> int:
    """Build every package and install them as a tool, as a release would."""
    uv = shutil.which("uv") or "uv"
    with tempfile.TemporaryDirectory() as tmp:
        dist, tools, bins, home = (Path(tmp) / d for d in ("dist", "tools", "bin", "home"))
        env = {**os.environ, "UV_TOOL_DIR": str(tools), "UV_TOOL_BIN_DIR": str(bins)}
        env["OPENTRADER_HOME"] = str(home)
        cmds = [
            [uv, "build", "--all-packages", "-o", str(dist)],
            [uv, "tool", "install", "--find-links", str(dist), "opentrader"],
            [str(bins / "opentrader"), "--version"],
            [str(bins / "opentrader"), "connectors"],
        ]
        for cmd in cmds:
            if subprocess.run(cmd, cwd=ROOT, env=env).returncode != 0:
                return 1
    return 0


if __name__ == "__main__":
    sys.exit(wheels() if sys.argv[1:] == ["--wheels-only"] else main())

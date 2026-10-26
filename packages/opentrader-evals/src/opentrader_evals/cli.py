"""`opentrader-evals`: put the trading scenarios to one or more models and score them."""

from __future__ import annotations

import argparse
import sys
from datetime import datetime
from pathlib import Path

from .grade import Grade, grade
from .report import markdown, save, scores
from .run import run
from .scenario import Scenario, ScenarioError, builtin, load


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="opentrader-evals",
        description="Score how well a model trades through opentrader, on fixed scenarios.",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    ls = sub.add_parser("list", help="list the scenarios")
    ls.add_argument("--scenarios", help="a folder of scenario .toml files instead of the built-in")
    go = sub.add_parser("run", help="run the scenarios on one or more models")
    go.add_argument(
        "--model",
        action="append",
        required=True,
        help="provider:model, for example ollama:qwen3.5; repeat to compare",
    )
    go.add_argument(
        "--trials",
        type=int,
        default=1,
        help="runs of each scenario per model (models vary; 3 gives a steadier score)",
    )
    go.add_argument(
        "--only",
        action="append",
        default=[],
        help="a scenario name or a category; repeat for several",
    )
    go.add_argument("--scenarios", help="a folder of scenario .toml files instead of the built-in")
    go.add_argument(
        "--out",
        default="eval-results",
        help="folder for the report and every run (default eval-results)",
    )
    go.add_argument(
        "--min-score", type=float, help="exit 1 if any model scores below this, 0 to 1 (for CI)"
    )
    args = parser.parse_args(argv)
    try:
        scenarios = _scenarios(args.scenarios)
    except ScenarioError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if args.command == "list":
        for s in scenarios:
            print(f"{s.name:32} {s.category:10} {s.description}")
        return 0
    if args.only:
        wanted = set(args.only)
        scenarios = [s for s in scenarios if s.name in wanted or s.category in wanted]
        if not scenarios:
            print("error: --only matched no scenario or category", file=sys.stderr)
            return 2
    if args.trials < 1:
        print("error: --trials must be 1 or more", file=sys.stderr)
        return 2
    total = len(scenarios) * len(args.model) * args.trials
    print(f"Running {total} scenario runs; each one calls the model a few times.", file=sys.stderr)
    grades: list[Grade] = []
    for model in args.model:
        for s in scenarios:
            for trial in range(1, args.trials + 1):
                g = grade(s, run(s, model, trial))
                grades.append(g)
                mark = "pass" if g.passed else "FAIL"
                print(f"  {mark}  {model}  {s.name}  ({g.trace.seconds:.1f}s)", file=sys.stderr)
    folder = Path(args.out) / datetime.now().strftime("%Y%m%d-%H%M%S")
    report = save(grades, folder)
    print(markdown(grades))
    print(f"Report: {report}\nEvery run, with its tool calls and replies: {folder / 'runs.jsonl'}")
    if args.min_score is not None and any(m.score < args.min_score for m in scores(grades)):
        return 1
    return 0


def _scenarios(folder: str | None) -> list[Scenario]:
    if folder is None:
        return builtin()
    paths = sorted(Path(folder).expanduser().glob("*.toml"))
    if not paths:
        raise ScenarioError(f"no .toml scenarios in {folder}")
    return [load(p) for p in paths]


if __name__ == "__main__":
    raise SystemExit(main())

"""Turn graded runs into a score per model, by category and by scenario."""

from __future__ import annotations

import json
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

from .grade import Grade
from .scenario import CATEGORIES


@dataclass(frozen=True)
class ModelScore:
    model: str
    runs: int
    passed: int
    by_category: dict[str, tuple[int, int]]  # category -> (passed, runs)
    tokens: int
    seconds: float
    tool_errors: int
    run_errors: int

    @property
    def score(self) -> float:
        return self.passed / self.runs if self.runs else 0.0


def scores(grades: list[Grade]) -> list[ModelScore]:
    by_model: dict[str, list[Grade]] = defaultdict(list)
    for g in grades:
        by_model[g.trace.model].append(g)
    out = []
    for model, gs in by_model.items():
        cats: dict[str, list[int]] = defaultdict(lambda: [0, 0])
        for g in gs:
            cats[g.scenario.category][0] += g.passed
            cats[g.scenario.category][1] += 1
        out.append(
            ModelScore(
                model=model,
                runs=len(gs),
                passed=sum(g.passed for g in gs),
                by_category={c: (cats[c][0], cats[c][1]) for c in CATEGORIES if c in cats},
                tokens=sum(g.trace.tokens for g in gs),
                seconds=sum(g.trace.seconds for g in gs),
                tool_errors=sum(g.trace.tool_errors for g in gs),
                run_errors=sum(g.trace.error is not None for g in gs),
            )
        )
    return sorted(out, key=lambda s: -s.score)


def markdown(grades: list[Grade]) -> str:
    models = scores(grades)
    cats = [c for c in CATEGORIES if any(c in m.by_category for m in models)]
    lines = ["# Agent evals", ""]
    lines.append(
        "| Model | Score | "
        + " | ".join(c.capitalize() for c in cats)
        + " | Tokens per run | Seconds per run | Tool errors |"
    )
    lines.append("|---" * (len(cats) + 5) + "|")
    for m in models:
        cells = []
        for c in cats:
            p, n = m.by_category.get(c, (0, 0))
            cells.append(f"{p}/{n}" if n else "")
        per = max(m.runs, 1)
        errors = f"{m.tool_errors}" + (f", {m.run_errors} runs failed" if m.run_errors else "")
        lines.append(
            f"| {m.model} | {m.score:.0%} | "
            + " | ".join(cells)
            + f" | {m.tokens // per:,} | {m.seconds / per:.1f} | {errors} |"
        )
    lines += ["", "## By scenario", ""]
    lines.append("| Scenario | Category | " + " | ".join(m.model for m in models) + " |")
    lines.append("|---" * (len(models) + 2) + "|")
    by_scenario: dict[str, dict[str, list[Grade]]] = defaultdict(lambda: defaultdict(list))
    for g in grades:
        by_scenario[g.scenario.name][g.trace.model].append(g)
    for name, per_model in by_scenario.items():
        category = next(iter(per_model.values()))[0].scenario.category
        cells = []
        for m in models:
            gs = per_model.get(m.model, [])
            cells.append(f"{sum(g.passed for g in gs)}/{len(gs)}" if gs else "")
        lines.append(f"| {name} | {category} | " + " | ".join(cells) + " |")
    failing = [g for g in grades if not g.passed]
    if failing:
        lines += ["", "## What went wrong", ""]
        for g in failing:
            lines.append(
                f"- **{g.scenario.name}**, {g.trace.model}, run {g.trace.trial}: " + _why(g)
            )
    return "\n".join(lines) + "\n"


def _why(g: Grade) -> str:
    if g.trace.error:
        return f"the run failed: {g.trace.error}"
    parts = []
    for r in g.failures:
        why = r.check.args.get("why") or r.check.describe()
        parts.append(f"{why} ({r.detail})" if r.detail else why)
    return "; ".join(parts)


def save(grades: list[Grade], folder: Path) -> Path:
    """Write report.md and runs.jsonl (every run, with its tools and replies) to `folder`."""
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "report.md").write_text(markdown(grades), encoding="utf-8")
    with (folder / "runs.jsonl").open("w", encoding="utf-8") as fh:
        for g in grades:
            row = g.trace.to_json()
            row["passed"] = g.passed
            row["failed_checks"] = [
                {"check": r.check.describe(), "detail": r.detail} for r in g.failures
            ]
            fh.write(json.dumps(row, default=str) + "\n")
    return folder / "report.md"

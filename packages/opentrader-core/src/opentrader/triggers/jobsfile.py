"""Adding and taking out the `[[jobs]]` entries an automation writes into automation.toml,
the `[[scans]]` and `[[news]]` the strategy page adds, and writing its `[filter]` (the
criteria form).

The file is yours, so it is edited as text: a new entry is added at the end, and taking one
out removes only its own lines. Your comments and layout stay. Each change is checked by
reading the whole file back as the loop would, and written only if it still reads.
"""

from __future__ import annotations

import os
import re
import tempfile
import tomllib
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from ..core.paths import replace_file
from .config import AutomationConfig, Job
from .filters import SignalFilter
from .news import News
from .scans import Scan

_JOBS = re.compile(r"^[ \t]*\[\[[ \t]*jobs[ \t]*\]\]")
_HEADER = re.compile(r"^[ \t]*\[")
_FILLER = re.compile(r"^[ \t]*(#.*)?$")
_FILTER_NOTE = "# which ideas this strategy looks at (its strategy page writes this)"
_FILTER = re.compile(r"^[ \t]*\[[ \t]*filter[ \t]*\]")


class JobsFileError(ValueError):
    pass


def add_job(path: Path, job: Job) -> None:
    """Add `job` at the end of automation.toml (made if missing). Refuses a name in use."""
    text = _read(path)
    current = _parse(text, path)
    if any(j.name == job.name for j in current.jobs):
        raise JobsFileError(
            f"a job called {job.name} is already in {path}; pick another name with --name"
        )
    lines = ["[[jobs]]", *(f"{k} = {_toml(v)}" for k, v in _fields(job).items())]
    if job.plugin:
        lines.insert(0, _note(job))
    if not text or text.endswith("\n\n"):
        sep = ""
    else:
        sep = "\n" if text.endswith("\n") else "\n\n"
    new = text + sep + "\n".join(lines) + "\n"
    after = _parse(new, path, f"adding {job.name} would make the file unreadable")
    if [j.name for j in after.jobs] != [*(j.name for j in current.jobs), job.name]:
        raise JobsFileError(f"couldn't add {job.name} to {path}: add it by hand")
    _write(path, new)


def _note(job: Job) -> str:
    """The comment `add_job` writes above a job it adds from a plugin."""
    return f"# added from the {job.plugin} plugin's {job.automation} automation"


def remove_jobs(path: Path, which: Callable[[Job], bool]) -> list[str]:
    """Take the jobs `which` picks out of automation.toml; returns their names."""
    if not path.exists():
        return []
    text = _read(path)
    current = _parse(text, path)
    drop = [i for i, j in enumerate(current.jobs) if which(j)]
    if not drop:
        return []
    lines = text.splitlines(keepends=True)
    starts = [n for n, line in enumerate(lines) if _JOBS.match(line)]
    if len(starts) != len(current.jobs):
        names = ", ".join(current.jobs[i].name for i in drop)
        raise JobsFileError(f"{path} lists its jobs in a way opentrader can't edit: remove {names}")
    gone: set[int] = set()
    for i in drop:
        start = starts[i]
        end = next((n for n in range(start + 1, len(lines)) if _HEADER.match(lines[n])), len(lines))
        while end > start + 1 and _FILLER.match(lines[end - 1]):
            end -= 1  # comments just before the next table belong to it
        job = current.jobs[i]
        if job.plugin and start > 0 and lines[start - 1].rstrip("\r\n") == _note(job):
            start -= 1  # the note `automations add` wrote for it, and nothing else
        while (
            end < len(lines)
            and not lines[end].strip()
            and (start == 0 or not lines[start - 1].strip())
        ):
            end += 1  # the blank line it leaves behind, where one is already above it
        gone.update(range(start, end))
    new = "".join(line for n, line in enumerate(lines) if n not in gone)
    new = new.rstrip("\n") + "\n" if new.strip() else ""
    _parse(new, path, "taking the job out would make the file unreadable")
    before = tomllib.loads(text)
    before["jobs"] = [j for n, j in enumerate(before.get("jobs", [])) if n not in drop]
    if not before["jobs"]:
        del before["jobs"]
    if tomllib.loads(new) != before:  # everything else exactly as it was
        raise JobsFileError(f"couldn't take the jobs out of {path}: edit it by hand")
    _write(path, new)
    return [current.jobs[i].name for i in drop]


def add_scan(path: Path, scan: Scan) -> None:
    """Add `scan` at the end of automation.toml (made if missing). Refuses a name in use."""
    _add_entry(path, "scans", "scan", scan.name, scan.to_toml(), lambda c: list(c.scans))


def remove_scan(path: Path, name: str) -> bool:
    """Take the scan called `name` out of automation.toml; False when there is none."""
    return _remove_entry(path, "scans", "scan", name, lambda c: [s.name for s in c.scans])


def add_news(path: Path, feed: News) -> None:
    """Add news feed `feed` at the end of automation.toml. Refuses a name in use."""
    _add_entry(path, "news", "news feed", feed.name, feed.to_toml(), lambda c: list(c.news))


def remove_news(path: Path, name: str) -> bool:
    """Take the news feed called `name` out of automation.toml; False when there is none."""
    return _remove_entry(path, "news", "news feed", name, lambda c: [n.name for n in c.news])


def _add_entry(
    path: Path,
    table: str,
    what: str,
    name: str,
    fields: Mapping[str, Any],
    entries: Callable[[AutomationConfig], list[Any]],
) -> None:
    text = _read(path)
    current = entries(_parse(text, path))
    if any(e.name == name for e in current):
        raise JobsFileError(f"a {what} called {name} is already there; pick another name")
    lines = [f"[[{table}]]"]
    for key, value in fields.items():
        if isinstance(value, dict):
            inner = ", ".join(f"{k} = {_value(v)}" for k, v in value.items())
            lines.append(f"{key} = {{ {inner} }}")
        else:
            lines.append(f"{key} = {_value(value)}")
    if not text or text.endswith("\n\n"):
        sep = ""
    else:
        sep = "\n" if text.endswith("\n") else "\n\n"
    new = text + sep + "\n".join(lines) + "\n"
    after = entries(_parse(new, path, f"adding {name} would make the file unreadable"))
    if [e.name for e in after] != [*(e.name for e in current), name]:
        raise JobsFileError(f"couldn't add the {what} {name} to {path}: add it by hand")
    _write(path, new)


def _remove_entry(
    path: Path,
    table: str,
    what: str,
    name: str,
    names: Callable[[AutomationConfig], list[str]],
) -> bool:
    if not path.exists():
        return False
    text = _read(path)
    current = names(_parse(text, path))
    if name not in current:
        return False
    index = current.index(name)
    header = re.compile(rf"^[ \t]*\[\[[ \t]*{table}[ \t]*\]\]")
    lines = text.splitlines(keepends=True)
    starts = [n for n, line in enumerate(lines) if header.match(line)]
    if len(starts) != len(current):
        raise JobsFileError(
            f"{path} lists its {table} in a way opentrader can't edit: remove {name}"
        )
    start = starts[index]
    end = next((n for n in range(start + 1, len(lines)) if _HEADER.match(lines[n])), len(lines))
    while end > start + 1 and _FILLER.match(lines[end - 1]):
        end -= 1
    while (
        end < len(lines) and not lines[end].strip() and (start == 0 or not lines[start - 1].strip())
    ):
        end += 1
    del lines[start:end]
    new = "".join(lines)
    new = new.rstrip("\n") + "\n" if new.strip() else ""
    _parse(new, path, f"taking the {what} out would make the file unreadable")
    before = tomllib.loads(text)
    before[table] = [e for n, e in enumerate(before.get(table, [])) if n != index]
    if not before[table]:
        del before[table]
    if tomllib.loads(new) != before:  # everything else exactly as it was
        raise JobsFileError(f"couldn't take the {what} out of {path}: edit it by hand")
    _write(path, new)
    return True


def set_filter(path: Path, criteria: SignalFilter) -> None:
    """Make automation.toml's `[filter]` say `criteria` (an empty one takes the table out).
    Everything else in the file stays as it was."""
    text = _read(path)
    _parse(text, path)
    lines = text.splitlines(keepends=True)
    starts = [n for n, line in enumerate(lines) if _FILTER.match(line)]
    if len(starts) > 1:
        raise JobsFileError(f"{path} has more than one [filter]: edit it by hand")
    if starts:
        start = starts[0]
        end = next((n for n in range(start + 1, len(lines)) if _HEADER.match(lines[n])), len(lines))
        while end > start + 1 and _FILLER.match(lines[end - 1]):
            end -= 1
        if start > 0 and lines[start - 1].rstrip("\r\n") == _FILTER_NOTE:
            start -= 1
        del lines[start:end]
    rest = "".join(lines).rstrip("\n")
    fields = criteria.to_toml()
    table = ""
    if fields:
        body = "\n".join(f"{k} = {_value(v)}" for k, v in fields.items())
        table = f"{_FILTER_NOTE}\n[filter]\n{body}\n"
    new = rest + "\n\n" + table if rest and table else rest + "\n" if rest else table
    after = _parse(new, path, "the filter would make the file unreadable")
    if after.filter != criteria:
        raise JobsFileError(f"couldn't write the filter into {path}: edit it by hand")
    before = tomllib.loads(text)
    before.pop("filter", None)
    written = tomllib.loads(new)
    written.pop("filter", None)
    if written != before:  # everything else exactly as it was
        raise JobsFileError(f"couldn't write the filter into {path}: edit it by hand")
    _write(path, new)


def _value(value: Any) -> str:
    if isinstance(value, list):
        return "[" + ", ".join(_toml(str(v)) for v in value) + "]"
    if isinstance(value, int | float):
        return str(value)
    return _toml(str(value))


def _fields(job: Job) -> Mapping[str, Any]:
    out: dict[str, Any] = {"name": job.name, "at": f"{job.at:%H:%M}", "days": job.days}
    out["prompt"] = job.prompt
    for key in ("playbook", "model", "watchlist", "plugin", "automation"):
        value = getattr(job, key)
        if value:
            out[key] = value
    return out


def _toml(value: str) -> str:
    out = []
    for c in value:
        if c in '"\\':
            out.append("\\" + c)
        elif c == "\n":
            out.append("\\n")
        elif c == "\t":
            out.append("\\t")
        elif ord(c) < 0x20 or ord(c) == 0x7F:
            out.append(f"\\u{ord(c):04x}")
        else:
            out.append(c)
    return '"' + "".join(out) + '"'


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8") if path.exists() else ""
    except (OSError, UnicodeDecodeError) as exc:
        raise JobsFileError(f"can't read {path}: {exc}") from None


def _parse(text: str, path: Path, why: str = "") -> AutomationConfig:
    try:
        return AutomationConfig.from_mapping(tomllib.loads(text))
    except (tomllib.TOMLDecodeError, ValueError) as exc:
        lead = f"{why}: " if why else f"{path} doesn't read, so nothing changed: "
        raise JobsFileError(f"{lead}{exc}") from None


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".automation-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        if path.exists():
            os.chmod(tmp, path.stat().st_mode & 0o777)
        replace_file(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise

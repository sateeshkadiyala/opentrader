"""The plugin kit: start a plugin, check it the way opentrader will, and package it.

There are two shapes of plugin, and the kit makes, checks and packages both:

- a **connector package**: a Python distribution with an `opentrader.connectors` entry point
  and an `opentrader-plugin.toml` next to its module. It runs code, so it is what brokers,
  data feeds, signal sources and notifiers are. `new` writes one whose adapter already works
  in memory for the ports asked for, with the contract tests for each port, so the author
  replaces one method at a time and keeps the tests green.
- a **pack**: a folder of text (playbooks, skills, teams, commands, watchlists, automations,
  MCP servers) shipped as a .zip. Nothing in it runs as code.

`check` reads a plugin as opentrader reads it: a pack goes through exactly what
`opentrader pack install` checks; a package has its manifest read and matched against its
pyproject.toml and the connectors its entry points really make (the port contracts each
says it implements), and its tests run. Checking a package imports its code: it is meant for
the author's own folder. `pack` checks first, then writes the .zip or builds the wheel.
"""

from __future__ import annotations

import importlib
import io
import os
import re
import shutil
import subprocess
import sys
import tomllib
import zipfile
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from ..connectors.descriptor import Connector, ConnectorDescriptor
from ..core.ports import Port, port_contract
from .kinds import Part
from .manifest import (
    MANIFEST_FILE,
    ConnectorEntry,
    ManifestError,
    read_manifest,
    satisfies,
)

Shape = Literal["connector", "pack"]
PORTS = ("broker", "market_data", "signals", "notifier")
PACK_DIRS = ("playbooks", "skills", "teams", "mcp", "commands", "watchlists", "automations")
_STAMP = (
    2026,
    1,
    1,
    0,
    0,
    0,
)  # every file in a .zip the kit writes, so the same folder zips the same


class KitError(ValueError):
    pass


NEW_NAME = re.compile(r"[a-z](?:[a-z0-9-]{0,62}[a-z0-9])?")  # a Python class and PyPI name
_DIST_NAME = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?")  # PEP 508


def _taken_names() -> set[str]:
    """opentrader's own plugins and packages, which a new one mustn't be mistaken for."""
    from .catalog import load_catalog
    from .host import SHIPPED_DIR

    names = {"core", "evals", "hosted", "yours", "plugin", "plugins"}
    names |= {e.id for e in load_catalog().entries}
    for path in SHIPPED_DIR.glob("*.toml"):
        names.add(path.stem)
    return names


@dataclass
class Report:
    """What `check` found: each line is ("ok" | "problem" | "note", words)."""

    shape: Shape
    name: str
    lines: list[tuple[str, str]] = field(default_factory=list)

    def ok(self, words: str) -> None:
        self.lines.append(("ok", words))

    def problem(self, words: str) -> None:
        self.lines.append(("problem", words))

    def note(self, words: str) -> None:
        self.lines.append(("note", words))

    @property
    def problems(self) -> list[str]:
        return [w for k, w in self.lines if k == "problem"]


# -- new ------------------------------------------------------------------------------------


def new_plugin(
    name: str, shape: Shape, where: Path, ports: Sequence[str] = ("market_data",)
) -> Path:
    """Write a new plugin called `name` in a new folder under `where`; returns the folder.
    A connector package gets an adapter for `ports` that works in memory."""
    if not NEW_NAME.fullmatch(name):
        raise KitError(
            f"{name!r}: a plugin's name is lowercase letters, digits and dashes, starting "
            "with a letter and not ending with a dash"
        )
    if name in _taken_names():
        raise KitError(f"{name!r} is the name of a plugin that comes with opentrader; pick another")
    if shape == "pack":
        folder = where / name
        files = _pack_files(name)
    else:
        bad = [p for p in ports if p not in PORTS]
        if bad or not ports:
            raise KitError(f"ports are some of {', '.join(PORTS)}; not {', '.join(bad) or 'none'}")
        folder = where / f"opentrader-{name}"
        files = _package_files(name, tuple(dict.fromkeys(ports)))
    if folder.exists():
        raise KitError(f"{folder} is already there; pick another name or folder")
    for rel, text in files.items():
        path = folder / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return folder


def _module(name: str) -> str:
    return "opentrader_" + name.replace("-", "_")


def _title(name: str) -> str:
    return " ".join(w.capitalize() for w in name.split("-"))


def _pack_files(name: str) -> dict[str, str]:
    title = _title(name)
    return {
        "pack.toml": f'name = "{name}"\ndescription = "{title}: what this pack is for."\n',
        "README.md": f"""# {title}

A pack for opentrader: text only, nothing in it runs as code.

- `playbooks/{name}/PLAYBOOK.md`: a persona with risk limits that can only tighten yours
- `skills/{name}-notes/SKILL.md`: know-how the agent reads when it needs it
- `commands/{name}.md`: `/{name}` in chat
- `watchlists/{name}.toml`: symbols the agent can look up

Check it as `opentrader pack install` will, then make the .zip:

```sh
opentrader plugins check .
opentrader plugins pack .
```
""",
        f"playbooks/{name}/PLAYBOOK.md": f"""---
name: {name}
description: "{title}: one line on how this playbook trades."
skills: [{name}-notes]
risk:
  max_position_pct: 5
---
You trade the {title} way. Say how you pick entries, where the stop goes and when you take
profit. Every order still goes through the trader's risk limits and approval.
""",
        f"skills/{name}-notes/SKILL.md": f"""---
name: {name}-notes
description: "Notes the {name} playbook reads before it sizes a trade."
---
Write the know-how here: a checklist, rules of thumb, what to look at first.
""",
        f"commands/{name}.md": f"""---
description: "Look over the {name} watchlist for setups."
---
Look over my {name} watchlist and tell me which names set up today, and why. {{args}}
""",
        f"watchlists/{name}.toml": f'description = "{title} names"\nsymbols = ["AAPL", "MSFT"]\n',
    }


def _package_files(name: str, ports: tuple[str, ...]) -> dict[str, str]:
    mod, title = _module(name), _title(name)
    contracts = ", ".join(f'"{port_contract(Port(p))}"' for p in ports)
    category = {
        "broker": "brokers",
        "market_data": "market-data",
        "signals": "signals",
        "notifier": "notifications",
    }
    categories = ", ".join(dict.fromkeys(f'"{category[p]}"' for p in ports))
    return {
        "pyproject.toml": f"""[project]
name = "opentrader-{name}"
version = "0.1.0"
description = "{title} for opentrader."
readme = "README.md"
requires-python = ">=3.11"
dependencies = ["opentrader-core>=0.1"]

[project.optional-dependencies]
test = ["opentrader-core[testing]>=0.1"]

[project.entry-points."opentrader.connectors"]
{name} = "{mod}:{_class(name)}"

[build-system]
requires = ["hatchling"]
build-backend = "hatchling.build"

[tool.hatch.build.targets.wheel]
packages = ["src/{mod}"]
""",
        f"src/{mod}/{MANIFEST_FILE}": f"""manifest_version = 1
id = "{name}"
title = "{title}"
publisher = "you"
summary = "{title}: one line on what it connects to."
requires = "opentrader>=0.1"
categories = [{categories}]

[[connectors]]
id = "{name}"
implements = [{contracts}]
""",
        f"src/{mod}/__init__.py": _adapter_source(name, ports),
        "tests/test_contracts.py": _tests_source(name, ports),
        "README.md": f"""# opentrader-{name}

{title} for opentrader: {", ".join(p.replace("_", " ") for p in ports)}.

The adapter in `src/{mod}/__init__.py` works in memory, so the contract tests pass from the
start. Replace each method with calls to the real service, one at a time, and keep them
passing:

```sh
pip install -e ".[test]"
opentrader plugins check .     # the manifest, the entry point, the ports, the tests
opentrader plugins pack .      # the wheel, in dist/
```

Then `pip install dist/*.whl` where opentrader runs, `opentrader plugins enable {name}`, and
`opentrader connect {name}:paper`. A plugin can't change risk limits, approvals or live
trading: every order it carries still goes through them.
""",
    }


def _class(name: str) -> str:
    return "".join(w.capitalize() for w in name.split("-")) + "Connector"


def _adapter_source(name: str, ports: tuple[str, ...]) -> str:
    title, cls = _title(name), _class(name)
    adapter = _title(name).replace(" ", "")
    port_set = ", ".join(f"Port.{p.upper()}" for p in ports)
    core = {"Port"}
    state = ['        self.mode = "paper"']
    if "market_data" in ports:
        core |= {"Bar", "Instrument", "Quote", "Timeframe"}
    if "broker" in ports:
        core |= {"Account", "ApprovedOrder", "Instrument", "Order", "OrderIntent"}
        core |= {"OrderStatus", "OrderType", "Position", "Side"}
        state += [
            "        self._orders: dict[str, Order] = {}",
            "        self._held: dict[str, tuple[Decimal, Decimal]] = {}  # symbol: (qty, avg)",
            '        self._cash = Decimal("100000")',
        ]
    if "signals" in ports:
        core.add("ChatMessage")
        state += ["        self._inbox: list[ChatMessage] = []", "        self._posted = 0"]
    if "notifier" in ports:
        core |= {"Notification", "SendResult"}
        state += ["        self.outbox: list[str] = []", "        self.reachable = True"]
    timed = {"market_data", "signals"} & set(ports)
    dates = (
        "from datetime import UTC, datetime" + (", timedelta" if timed else "") + "\n"
        if timed or "broker" in ports
        else ""
    )
    fill = {
        "core": "\n".join(f"    {c}," for c in sorted(core)),
        "state": "\n".join(state),
        "dates": dates,
    }
    parts = [
        f'''"""{title} for opentrader.

`{cls}` is what the `opentrader.connectors` entry point names: a descriptor (what it
is, the settings `opentrader connect` asks for) and `open`, which returns the adapter. The
adapter below keeps everything in memory so the contract tests pass from the start; replace
each method with calls to the real service. Keys arrive in `credentials`, from the OS
keychain: never log them or put them in an error.
"""

from __future__ import annotations

from collections.abc import Mapping
{fill["dates"]}from decimal import Decimal
from typing import Any

from opentrader.connectors import AuthField, ConnectorDescriptor, Mode, ValidationResult
from opentrader.core import (
{fill["core"]}
)

PRICES = {{"AAPL": Decimal("190.00"), "MSFT": Decimal("410.00")}}  # stand-ins for real quotes


class {adapter}:
    """The adapter: one object for every port in the descriptor."""

    def __init__(self, api_key: str, account: str = "paper") -> None:
        self._api_key = api_key  # send it to the service; never print it
        self.account_ref = "{name}:" + account
{fill["state"]}

    def _price(self, symbol: str) -> Decimal:
        if symbol not in PRICES:
            raise LookupError(f"{name} has no price for {{symbol}}")
        return PRICES[symbol]
'''
    ]
    if "market_data" in ports:
        parts.append("""
    # -- market data (MarketDataPort) ---------------------------------------------------
    def quote(self, instrument: Instrument) -> Quote:
        last = self._price(instrument.symbol)
        cents = Decimal("0.01")
        return Quote(instrument, last - cents, last + cents, last, datetime.now(UTC))

    def bars(
        self, instrument: Instrument, timeframe: Timeframe, start: datetime, end: datetime
    ) -> list[Bar]:
        last, out = self._price(instrument.symbol), []
        day = start.replace(hour=21, minute=0, second=0, microsecond=0)
        while day <= end:
            if day >= start and day.weekday() < 5:
                out.append(Bar(instrument, timeframe, day, last, last, last, last, Decimal(0)))
            day += timedelta(days=1)
        return out
""")
    if "broker" in ports:
        parts.append("""
    # -- broker (BrokerPort) --------------------------------------------------------------
    def account(self) -> Account:
        held = sum((q * self._price(s) for s, (q, _) in self._held.items()), Decimal(0))
        return Account(self.account_ref, "USD", self._cash, self._cash + held, self._cash)

    def positions(self) -> list[Position]:
        return [
            Position(self.account_ref, Instrument(s), q, p, q * self._price(s))
            for s, (q, p) in self._held.items()
            if q
        ]

    def orders(self, status: OrderStatus | None = None) -> list[Order]:
        return [o for o in self._orders.values() if status is None or o.status is status]

    def submit(self, order: ApprovedOrder) -> Order:
        if not isinstance(order, ApprovedOrder):  # only the order gate makes these
            raise TypeError("submit takes an ApprovedOrder")
        intent: OrderIntent = order.intent
        price = self._price(intent.instrument.symbol)
        fills = intent.order_type is OrderType.MARKET or (
            intent.limit_price is not None
            and (
                price <= intent.limit_price
                if intent.side is Side.BUY
                else price >= intent.limit_price
            )
        )
        oid = f"{len(self._orders) + 1}"
        placed = Order(oid, intent, OrderStatus.OPEN, submitted_at=datetime.now(UTC))
        if fills:
            placed = self._fill(placed, price)
        self._orders[oid] = placed
        return placed

    def _fill(self, order: Order, price: Decimal) -> Order:
        sym, qty = order.intent.instrument.symbol, order.intent.quantity
        held, avg = self._held.get(sym, (Decimal(0), Decimal(0)))
        if order.intent.side is Side.BUY:
            self._held[sym] = (held + qty, (held * avg + qty * price) / (held + qty))
            self._cash -= qty * price
        else:
            self._held[sym] = (held - qty, avg)
            self._cash += qty * price
        return Order(
            order.order_id,
            order.intent,
            OrderStatus.FILLED,
            qty,
            price,
            order.submitted_at,
            filled_at=datetime.now(UTC),
        )

    def cancel(self, order_id: str) -> Order:
        if order_id not in self._orders:
            raise LookupError(f"no order {order_id}")
        order = self._orders[order_id]
        if order.status is OrderStatus.OPEN:
            order = Order(
                order.order_id, order.intent, OrderStatus.CANCELED, submitted_at=order.submitted_at
            )
            self._orders[order_id] = order
        return order
""")
    if "signals" in ports:
        parts.append('''
    # -- signals (SignalSource) -----------------------------------------------------------
    def poll(self) -> list[ChatMessage]:
        """Messages since the last poll, oldest first. Must not block for long."""
        new, self._inbox = self._inbox, []
        return new

    def post_sample(self, text: str) -> None:
        """Stands in for someone posting in the chat; the real app does this."""
        self._posted += 1
        ts = datetime.now(UTC) + timedelta(microseconds=self._posted)
        mid = f"m{self._posted}"
        self._inbox.append(ChatMessage(self.account_ref, "sample-chat", mid, text, ts))
''')
    if "notifier" in ports:
        parts.append(f'''
    # -- notifier (Notifier) --------------------------------------------------------------
    def send(self, notification: Notification) -> SendResult:
        """Title and body are text (they may hold a chat call or a model's words): escape
        them for the app, so they can't ping a channel or become a link."""
        if not self.reachable:
            return SendResult(False, error="can't reach {name}")
        self.outbox.append(f"{{notification.title}}\\n{{notification.body}}")
        return SendResult(True, message_id=str(len(self.outbox)))
''')
    parts.append(f'''

class {cls}:
    descriptor = ConnectorDescriptor(
        id="{name}",
        title="{title}",
        ports=frozenset({{{port_set}}}),
        modes=frozenset({{"paper"}}),
        auth_fields=(
            AuthField("api_key", "API key", kind="secret", help="from your {title} settings"),
        ),
        description="{title}: one line on what it connects to.",
    )

    def validate(
        self, credentials: Mapping[str, str], mode: Mode, **context: Any
    ) -> ValidationResult:
        """Make one real read call with the keys. Say what went wrong, never the keys."""
        if not credentials.get("api_key"):
            return ValidationResult(ok=False, error="no API key")
        account = str(context.get("account", "paper"))
        return ValidationResult(ok=True, identity=f"{title} {{account}}")

    def open(self, credentials: Mapping[str, str], mode: Mode, **context: Any) -> {adapter}:
        return {adapter}(credentials["api_key"], str(context.get("account", "paper")))
''')
    return "".join(parts)


def _tests_source(name: str, ports: tuple[str, ...]) -> str:
    mod, cls = _module(name), _class(name)
    contracts = ["ConnectorContract"]
    body = [
        f"""

def adapter():
    return {cls}().open({{"api_key": "test-key"}}, "paper", account="paper")


class TestConnector(ConnectorContract):
    def make_connector(self):
        return {cls}()
"""
    ]
    if "broker" in ports:
        contracts.append("BrokerContract")
        body.append("""

class TestBroker(BrokerContract):
    def make_broker(self):
        return adapter()

    def resting_limit_price(self, broker, symbol):
        return Decimal("1.00")  # far below the market, so the order stays open
""")
    if "market_data" in ports:
        contracts.append("MarketDataContract")
        body.append("""

class TestMarketData(MarketDataContract):
    unknown_symbol = "ZZZZ"

    def make_market_data(self):
        return adapter()
""")
    if "signals" in ports:
        contracts.append("SignalSourceContract")
        body.append("""

class TestSignals(SignalSourceContract):
    def make_source(self):
        return adapter()

    def post(self, source, text):
        source.post_sample(text)  # for the real app: post in a test channel
""")
    if "notifier" in ports:
        contracts.append("NotifierContract")
        body.append("""

class TestNotifier(NotifierContract):
    def make_notifier(self):
        return adapter()

    def sent(self, notifier):
        return notifier.outbox  # for the real app: read the test channel back

    def break_it(self, notifier):
        notifier.reachable = False
""")
    names = "\n".join(f"    {c}," for c in sorted(contracts))
    decimal = "from decimal import Decimal\n\n" if "broker" in ports else ""
    head = f'''"""The contract tests opentrader holds every {name} adapter to, one class per port.
They run against the in-memory adapter now; point them at a paper or sandbox account once
the adapter talks to the real service, never at live money."""

{decimal}from opentrader.testing import (
{names}
)

from {mod} import {cls}
'''
    return head + "".join(body)


# -- check ----------------------------------------------------------------------------------


def shape_of(folder: Path) -> Shape:
    if (folder / "pyproject.toml").is_file():
        return "connector"
    if (folder / "pack.toml").is_file() or any((folder / d).is_dir() for d in PACK_DIRS):
        return "pack"
    raise KitError(
        f"{folder} is neither a plugin package (no pyproject.toml) nor a pack (no pack.toml "
        f"or {', '.join(d + '/' for d in PACK_DIRS[:3])}...)"
    )


def zip_folder(folder: Path) -> bytes:
    """The pack folder as a .zip, the same bytes every time for the same files. Only the
    folders a pack holds, and pack.toml, go in."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        names = [folder / "pack.toml"] if (folder / "pack.toml").is_file() else []
        for d in ("pack.toml", *PACK_DIRS, "desks"):
            if (folder / d).is_symlink():
                raise KitError(f"{d} is a link; a pack holds plain files and folders only")
        for d in PACK_DIRS + ("desks",):
            if (folder / d).is_dir():
                names += sorted(p for p in (folder / d).rglob("*") if p.is_file() or p.is_symlink())
        for path in names:
            rel = path.relative_to(folder).as_posix()
            if any(part.startswith(".") for part in rel.split("/")):
                continue  # .DS_Store and the like; a pack can't hold hidden files
            if path.is_symlink():
                raise KitError(f"{rel} is a link; a pack holds plain files only")
            info = zipfile.ZipInfo(rel, _STAMP)
            info.compress_type = zipfile.ZIP_DEFLATED
            z.writestr(info, path.read_bytes())
    return buf.getvalue()


def check_plugin(
    folder: Path,
    *,
    library: Any = None,
    teams: Any = None,
    version: str | None = None,
    run_tests: bool = True,
    runner: Callable[[list[str], Path], tuple[int, str]] | None = None,
) -> Report:
    """Check the plugin in `folder` as opentrader will read it. `library` and `teams` are
    what's installed (for a pack's notes on what it replaces); `version` is opentrader's."""
    from .host import opentrader_version

    folder = folder.resolve()
    shape = shape_of(folder)
    if shape == "pack":
        return _check_pack(folder, library, teams)
    return _check_package(folder, version or opentrader_version(), run_tests, runner or _run)


def _check_pack(folder: Path, library: Any, teams: Any) -> Report:
    from ..playbooks.loader import Library
    from ..playbooks.packs import PackError, read_pack

    report = Report("pack", folder.name)
    try:
        data = zip_folder(folder)
        with read_pack(data, library or Library(), teams, label=folder.name) as pack:
            report.name = pack.name
            report.ok(f"reads as opentrader pack install reads it: {len(pack.items)} items")
            for line in pack.describe()[2:]:
                report.note(line.strip())
            for flag in pack.flags:
                report.note(f"worth a look before people trust it: {flag.where}:{flag.line}")
    except (PackError, KitError, OSError) as exc:
        report.problem(str(exc))
    return report


def _pyproject(folder: Path) -> dict[str, Any]:
    try:
        return tomllib.loads((folder / "pyproject.toml").read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise KitError(f"pyproject.toml: {exc}") from None


def _find_manifest(folder: Path, modules: Iterable[str]) -> Path | None:
    for mod in modules:
        for base in (folder / "src", folder):
            path = base.joinpath(*mod.split(".")) / MANIFEST_FILE
            if path.is_file():
                return path
    found = sorted(folder.glob(f"src/*/{MANIFEST_FILE}")) + sorted(
        folder.glob(f"*/{MANIFEST_FILE}")
    )
    return found[0] if found else None


def _check_package(
    folder: Path,
    version: str,
    run_tests: bool,
    runner: Callable[[list[str], Path], tuple[int, str]],
) -> Report:
    report = Report("connector", folder.name)
    try:
        project = _pyproject(folder).get("project", {})
    except KitError as exc:
        report.problem(str(exc))
        return report
    report.name = str(project.get("name") or folder.name)
    if not _DIST_NAME.fullmatch(report.name):
        report.problem(
            f"pyproject.toml: name {report.name!r} isn't a valid package name (letters, digits, "
            "-, _ and ., starting and ending with a letter or digit)"
        )
    eps = project.get("entry-points", {})
    connectors: dict[str, str] = dict(eps.get("opentrader.connectors", {}))
    playbooks: dict[str, str] = dict(eps.get("opentrader.playbooks", {}))
    if not connectors and not playbooks:
        report.problem(
            'pyproject.toml has no [project.entry-points."opentrader.connectors"] (or '
            '"opentrader.playbooks"), so opentrader would never find this package'
        )
        return report
    modules = [v.split(":", 1)[0] for v in (*connectors.values(), *playbooks.values())]
    path = _find_manifest(folder, modules)
    if path is None:
        report.problem(
            f"no {MANIFEST_FILE} next to the module; opentrader would describe this package "
            "from its metadata only and mark it so"
        )
        return report
    try:
        manifest = read_manifest(path)
    except ManifestError as exc:
        report.problem(str(exc))
        return report
    report.ok(f"{path.relative_to(folder)}: plugin {manifest.id!r}, manifest_version 1")
    try:
        if not satisfies(manifest.requires, version):
            report.problem(f"requires {manifest.requires}, but this is opentrader {version}")
        else:
            report.ok(f"needs {manifest.requires}; this is opentrader {version}")
    except ManifestError as exc:
        report.problem(str(exc))
    if manifest.version and project.get("version") and manifest.version != project["version"]:
        report.problem(
            f"the manifest says version {manifest.version}, pyproject.toml {project['version']}; "
            "leave version out of the manifest and the package's is used"
        )
    listed = {e.id: e for e in manifest.connectors}
    for missing in sorted(set(connectors) - set(listed)):
        report.problem(f"entry point {missing!r} has no [[connectors]] entry in the manifest")
    for extra in sorted(set(listed) - set(connectors)):
        report.problem(f"the manifest lists connector {extra!r}, but no entry point makes it")
    src = folder / "src"
    added = [str(p) for p in (src, folder) if p.is_dir() and str(p) not in sys.path]
    sys.path[:0] = added
    tops = {m.split(".")[0].strip() for m in modules}
    # this folder's copy answers, not one imported earlier (installed, or another folder);
    # afterwards whatever was imported before is put back as it was
    kept = _forget(tops)
    try:
        for ep_name, target in sorted(connectors.items()):
            _check_connector(report, ep_name, target, listed.get(ep_name))
    finally:
        for p in added:
            sys.path.remove(p)
        _forget(tops)
        sys.modules.update(kept)
    if manifest.library:
        lib = path.parent / manifest.library
        if not lib.is_dir():
            report.problem(f"library {manifest.library!r} isn't a folder next to the manifest")
        else:
            sub = _check_pack(lib, None, None)
            for kind, words in sub.lines:
                report.lines.append((kind, f"library: {words}"))
    tests = folder / "tests"
    if not run_tests:
        report.note("tests not run (--no-tests)")
    elif not tests.is_dir():
        report.problem(
            "no tests/ folder: add the contract test for each port (opentrader.testing), as "
            "opentrader plugins new writes them"
        )
    else:
        try:
            import pytest  # noqa: F401
        except ImportError:
            report.problem('pytest isn\'t installed: pip install "opentrader-core[testing]"')
        else:
            code, out = runner(
                [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "tests"], folder
            )
            tail = [ln for ln in out.strip().splitlines() if ln.strip()][-1:] or ["no output"]
            if code == 0:
                report.ok(f"tests pass: {tail[0].strip('= ')}")
            else:
                report.problem(f"tests fail: {tail[0].strip('= ')}")
                for ln in out.splitlines():
                    if ln.startswith("FAILED"):
                        report.note(ln)
    return report


def _forget(tops: set[str]) -> dict[str, Any]:
    gone = {m: sys.modules.pop(m) for m in list(sys.modules) if m.split(".")[0] in tops}
    importlib.invalidate_caches()
    return gone


def _check_connector(
    report: Report, ep_name: str, target: str, entry: ConnectorEntry | None
) -> None:
    from .host import _contract_problems

    module, _, attr = target.partition(":")
    try:
        obj: Any = importlib.import_module(module.strip())
        for bit in attr.strip().split(".") if attr else ():
            obj = getattr(obj, bit)
        connector = obj() if isinstance(obj, type) else obj
    except Exception as exc:  # noqa: BLE001 - the author's code; say what broke
        report.problem(
            f"entry point {ep_name} = {target!r} doesn't load: {type(exc).__name__}: {exc}"
        )
        return
    if not isinstance(connector, Connector) or not isinstance(
        getattr(connector, "descriptor", None), ConnectorDescriptor
    ):
        report.problem(
            f"{target} isn't a connector: it needs a ConnectorDescriptor `descriptor`, "
            "`validate` and `open`"
        )
        return
    desc = connector.descriptor
    if desc.id != ep_name:
        report.problem(f"entry point {ep_name!r} makes connector {desc.id!r}; name them the same")
    ports = tuple(sorted(p.value for p in desc.ports))
    if entry is None:
        return
    problems = _contract_problems(
        entry, Part("connector", desc.id, desc.title, desc.description, {"ports": ports})
    )
    for p in problems:
        report.problem(p)
    if not problems:
        report.ok(
            f"connector {desc.id}: {', '.join(entry.implements)}; "
            f"modes {', '.join(sorted(desc.modes))}"
        )
    if "live" in desc.modes:
        report.note(
            f"connector {desc.id} can trade live: people turn that on with "
            "`opentrader live enable`, and every order still goes through their limits"
        )


def _run(cmd: list[str], cwd: Path) -> tuple[int, str]:
    env_path = [str(cwd / "src"), str(cwd)]
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(
        env_path + ([env["PYTHONPATH"]] if env.get("PYTHONPATH") else [])
    )
    done = subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, text=True, timeout=600)
    return done.returncode, done.stdout + done.stderr


# -- pack -----------------------------------------------------------------------------------


def build_plugin(
    folder: Path,
    out: Path | None = None,
    *,
    report: Report,
    runner: Callable[[list[str], Path], tuple[int, str]] | None = None,
) -> Path:
    """Write the plugin's .zip (a pack) or wheel (a package) into `out` (default dist/ in
    the folder), once `report` (from `check_plugin`) has no problems. Returns the file."""
    if report.problems:
        raise KitError("fix what check found first: " + report.problems[0])
    folder = folder.resolve()
    out = (out or folder / "dist").resolve()
    out.mkdir(parents=True, exist_ok=True)
    if report.shape == "pack":
        target = out / f"{report.name}.zip"
        target.write_bytes(zip_folder(folder))
        return target
    run = runner or _run
    uv = shutil.which("uv")
    if uv:
        cmd = [uv, "build", "--wheel", "--out-dir", str(out), str(folder)]
    else:
        try:
            import build  # noqa: F401
        except ImportError:
            raise KitError(
                "building a wheel needs uv (https://docs.astral.sh/uv/) or `pip install build`"
            ) from None
        cmd = [sys.executable, "-m", "build", "--wheel", "--outdir", str(out), str(folder)]
    before = set(out.glob("*.whl"))
    code, said = run(cmd, folder)
    wheels = sorted(set(out.glob("*.whl")) - before) or sorted(
        out.glob(f"{re.sub(r'[-.]+', '_', report.name)}-*.whl")
    )
    if code != 0 or not wheels:
        last = [ln for ln in said.strip().splitlines() if ln.strip()][-1:] or ["no output"]
        raise KitError(f"the wheel didn't build: {last[0]}")
    return wheels[-1]

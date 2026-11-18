"""`opentrader setup`: from a fresh install to a checked paper account and a first chat.

It picks a model (a provider key already in the environment, a model Ollama is serving on
this computer, or a key pasted now), checks the paper account, a quote and the model with one
real call each, and says what to try first. The choice is saved to settings.toml in the
opentrader home, so every command uses it without flags:

    model = "ollama:qwen3:8b"
    saved_keys = ["anthropic"]   # provider keys `setup` saved to the keychain
    kit = "swing-alpaca"         # the starter kit in use (`opentrader kits`)
    broker = "alpaca:paper"      # the kit's account and playbook, as defaults
    playbook = "swing"

`apply_settings` runs at the start of every command. The environment always wins: a set
OPENTRADER_MODEL or provider key is never replaced. A pasted key goes to the OS keychain (or
the encrypted secrets file), never to settings.toml, and is never printed.
"""

from __future__ import annotations

import getpass
import json
import os
import sys
import tomllib
import urllib.request
from collections.abc import Callable, MutableMapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .connectors import credentials
from .connectors.credentials import (
    KEYRING_SERVICE,
    KeychainUnavailableError,
    require_keychain,
    store_name,
)
from .core.paths import MAIN, home, strategy, strategy_home
from .surfaces.chat import PROVIDER_KEYS, PROVIDER_NAMES

# the model each provider starts with when a key is pasted or found
STARTER_MODELS = {"anthropic": "anthropic:claude-sonnet-5-5"}
PASTE_PROVIDERS = ("anthropic", "openai")
OLLAMA_SHOWN = 5  # local models listed, at most
OLLAMA_TIMEOUT = 1.5


SETTINGS_FILE = "settings.toml"
# what each strategy sets for itself, in its own settings.toml; the rest (the model, the
# keys setup saved) is one for every strategy, in the home's
STRATEGY_SETTINGS = ("kit", "broker", "playbook")
SHARED_SETTINGS = ("model", "saved_keys")


def settings_path() -> Path:
    """The settings every strategy shares (and main's own)."""
    return home() / SETTINGS_FILE


def strategy_settings_path() -> Path:
    """This strategy's own settings: main's are the home's settings.toml."""
    return strategy_home() / SETTINGS_FILE


def key_user(provider: str) -> str:
    """The keychain name a provider's API key is saved under."""
    return f"model:{provider}:api_key"


def load_settings(path: Path | None = None) -> dict[str, Any]:
    """The settings in force: the shared ones, with this strategy's kit, broker and
    playbook from its own file (or just the file at `path`)."""
    if path is not None:
        return _read_settings(path)
    return settings_of(strategy())


def settings_of(name: str) -> dict[str, Any]:
    """Strategy `name`'s settings in force, read from its files alone (the environment
    doesn't pick it), so a page can show every strategy's while it works on one."""
    if name == MAIN:
        return _read_settings(settings_path())
    shared = _read_settings(settings_path())
    own = _read_settings(strategy_home(name) / SETTINGS_FILE)
    mine = {k: v for k, v in own.items() if k not in SHARED_SETTINGS}
    return {k: v for k, v in shared.items() if k not in STRATEGY_SETTINGS} | mine


def _read_settings(path: Path) -> dict[str, Any]:
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, tomllib.TOMLDecodeError) as exc:
        print(f"warning: {path} ignored: {exc}", file=sys.stderr)
        return {}
    return data if isinstance(data, dict) else {}


SETTINGS = ("model", "saved_keys", "kit", "broker", "playbook")
# a setting and the environment variable it fills in, when that is unset
SETTING_ENV = {
    "model": "OPENTRADER_MODEL",
    "broker": "OPENTRADER_BROKER",
    "playbook": "OPENTRADER_PLAYBOOK",
}


# The variables apply_settings filled into this process from settings.toml, and with what:
# a kit's default, not something the person set, so a kit may replace it and a team's
# own playbook wins over it.
FILLED: dict[str, str] = {}


def from_settings(var: str) -> bool:
    """Whether os.environ[var] is settings.toml's default rather than the person's own."""
    return var in FILLED and os.environ.get(var) == FILLED[var]


class SettingsError(ValueError):
    """settings.toml is there but can't be read, so it isn't written over."""


def save_settings(model: str, saved_keys: list[str], path: Path | None = None) -> Path:
    return update_settings(path, model=model, saved_keys=sorted(set(saved_keys)))


def update_settings(path: Path | None = None, **changes: Any) -> Path:
    """Write settings.toml with `changes` over what it holds; None takes a setting out. A
    strategy's kit, broker and playbook go to its own file, the rest to the shared one.
    Returns the file the last change went to."""
    if path is not None or strategy() == MAIN:
        return _write_settings(path or settings_path(), changes)
    own = {k: v for k, v in changes.items() if k in STRATEGY_SETTINGS}
    shared = {k: v for k, v in changes.items() if k not in STRATEGY_SETTINGS}
    written = settings_path()
    if shared:
        written = _write_settings(written, shared)
    if own:
        written = _write_settings(strategy_settings_path(), own, shared=False)
    return written


def _write_settings(path: Path, changes: dict[str, Any], shared: bool = True) -> Path:
    try:
        current = tomllib.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        current = {}
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise SettingsError(f"{path} can't be read ({exc}); fix or remove it first") from None
    current.update(changes)
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = ["# Written by `opentrader setup` and `opentrader kits`. The environment wins."]
    others = sorted(
        k for k, v in current.items() if k not in SETTINGS and isinstance(v, (str, list))
    )
    for key in (*SETTINGS, *others):  # a setting it doesn't know is kept, not dropped
        value = current.get(key)
        if value is None or value == "":
            continue
        if isinstance(value, list):
            lines.append(f"{key} = [{', '.join(json.dumps(str(v)) for v in value)}]")
        else:
            lines.append(f"{key} = {json.dumps(str(value))}")
    if shared and "saved_keys" not in current:
        lines.append("saved_keys = []")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def apply_settings(
    environ: MutableMapping[str, str] | None = None, backend: Any | None = None
) -> None:
    """Fill in what `opentrader setup` saved, where the environment says nothing: the model,
    a kit's broker and playbook, and the provider keys it put in the keychain. A hosted
    customer's desk never reads provider keys from the keychain: the operator gives them."""
    env = os.environ if environ is None else environ
    settings = load_settings()
    for key, var in SETTING_ENV.items():
        value = settings.get(key)
        if isinstance(value, str) and value.strip() and not env.get(var):
            env[var] = value.strip()
            if environ is None:
                FILLED[var] = value.strip()
    wanted = [
        p
        for p in settings.get("saved_keys") or []
        if p in PROVIDER_KEYS and not env.get(PROVIDER_KEYS[p])
    ]
    if not wanted or env.get("OPENTRADER_HOSTED"):
        return
    try:
        keychain = backend if backend is not None else credentials._keyring()
        for provider in wanted:
            value = keychain.get_password(KEYRING_SERVICE, key_user(provider)) if keychain else None
            if value:
                env[PROVIDER_KEYS[provider]] = value
    except Exception as exc:  # the command still runs; the model call will say a key is missing
        print(f"warning: couldn't read the saved model keys: {type(exc).__name__}", file=sys.stderr)


def ollama_models(url: str | None = None, timeout: float = OLLAMA_TIMEOUT) -> list[str]:
    """The models Ollama serves on this computer, newest first, or [] if it isn't running."""
    base = url or os.environ.get("OLLAMA_API_URL") or "http://localhost:11434"
    if "://" not in base:
        base = f"http://{base}"
    try:
        with urllib.request.urlopen(f"{base.rstrip('/')}/api/tags", timeout=timeout) as resp:
            data = json.loads(resp.read())
    except (OSError, ValueError):
        return []
    rows = [m for m in data.get("models") or [] if isinstance(m, dict) and m.get("name")]
    rows.sort(key=lambda m: str(m.get("modified_at") or ""), reverse=True)
    return [str(m["name"]) for m in rows]


@dataclass(frozen=True)
class Choice:
    label: str
    model: str | None  # None: ask for one
    paste: str | None = None  # a provider whose key is pasted now


def choices(environ: MutableMapping[str, str], local: list[str]) -> list[Choice]:
    out = []
    for provider, model in STARTER_MODELS.items():
        if environ.get(PROVIDER_KEYS[provider]):
            out.append(Choice(f"{model}  ({PROVIDER_KEYS[provider]} is set)", model))
    for name in local[:OLLAMA_SHOWN]:
        out.append(Choice(f"ollama:{name}  (Ollama, on this computer, no key)", f"ollama:{name}"))
    for provider in PASTE_PROVIDERS:
        if not environ.get(PROVIDER_KEYS[provider]):
            who = PROVIDER_NAMES[provider]
            out.append(Choice(f"{who}, with an API key you paste now", None, provider))
    out.append(Choice("another model: type provider:model", None))
    return out


Ask = Callable[[str], str]


@dataclass(frozen=True)
class KitSteps:
    """What setup needs to offer starter kits, so it doesn't load them itself."""

    choices: Callable[[], list[tuple[str, str, str]]]  # (name, title, summary), first = default
    use: Callable[[str], list[str]]  # set the kit up; what changed, in words
    left: Callable[[str], list[str]]  # its readiness checklist items still to do


def _pick_kit(
    wanted: str | None, kits: KitSteps, ask: Ask, out: Callable[[str], None]
) -> str | None:
    found = kits.choices()
    names = [n for n, _, _ in found]
    if wanted:
        if wanted not in names:
            out(f"  no starter kit called {wanted}; the kits are {', '.join(names)}")
            return None
        return wanted
    out("  A starter kit sets up a desk for one way of trading. Pick one (you can change later):")
    for i, (_, title, summary) in enumerate(found, 1):
        out(f"  {i}) {title}: {summary}")
    while True:
        answer = ask("Pick one [1]: ").strip() or "1"
        if answer.isdigit() and 1 <= int(answer) <= len(found):
            return names[int(answer) - 1]
        out(f"  Type a number from 1 to {len(found)}.")


def setup(
    model: str | None,
    *,
    check: Callable[[str], int],
    ask: Ask = input,
    secret: Ask = getpass.getpass,
    out: Callable[[str], None] = print,
    local: Callable[[], list[str]] = ollama_models,
    environ: MutableMapping[str, str] | None = None,
    backend: Any | None = None,
    skip_check: bool = False,
    kits: KitSteps | None = None,
    kit: str | None = None,
) -> int:
    """The guided first run. `check` runs doctor on the chosen model and returns its exit
    code. Ctrl-C or Ctrl-D at any question stops without saving."""
    env = os.environ if environ is None else environ
    out("opentrader setup: a paper trading account in a few minutes. No real money moves.")
    try:
        picked = _pick_model(model, env, ask, secret, out, local, backend)
    except (EOFError, KeyboardInterrupt):
        out("\nstopped; nothing saved")
        return 1
    except KeychainUnavailableError as exc:
        out(f"  {exc}")
        out("  Set the key in your environment instead, then run setup again.")
        return 1
    if picked is None:
        return 1
    model, saved = picked
    previous = load_settings().get("saved_keys") or []
    try:
        path = save_settings(model, [*previous, *saved] if saved else list(previous))
    except SettingsError as exc:
        out(f"error: {exc}")
        return 1
    env["OPENTRADER_MODEL"] = model
    out("")
    chosen = None
    if kits is not None:
        out("Step 2 of 3: a starter kit")
        try:
            chosen = _pick_kit(kit, kits, ask, out)
        except (EOFError, KeyboardInterrupt):
            out("\nstopped; the model is saved, no kit was set up")
            return 1
        if chosen is None:
            return 1
        try:
            used = kits.use(chosen)
        except ValueError as exc:
            out(f"  the kit wasn't set up: {exc}")
            return 1
        for line in used:
            out(f"  {line}")
        out("  Every order shows you a ticket first, and nothing is placed without your yes.")
    else:
        out("Step 2 of 3: the account")
        out("  Paper trading on the built-in simulator, starting with $100,000, with Yahoo")
        out("  Finance prices. Every order shows you a ticket first, and nothing is placed")
        out("  without your yes. For an Alpaca paper account later:")
        out("  opentrader connect alpaca:paper --oauth")
    out("")
    out("Step 3 of 3: a check")
    if skip_check:
        out("  skipped; run `opentrader doctor` any time")
        failed = 0
    else:
        out("  The model gets one small call; the account and a quote are checked too.")
        failed = check(model)
    out("")
    out(f"Saved to {path}. Every command now uses {model}.")
    left = kits.left(chosen) if kits is not None and chosen else []
    if left:
        out("Still to do for this kit (`opentrader kits` shows it again):")
        for line in left:
            out(f"  - {line}")
    if failed:
        out("Something above failed. Fix it, then run `opentrader doctor` to check again.")
    out("Try it:")
    out("  opentrader chat      then ask: What's AAPL at? Or: buy 10 AAPL with a stop 3% below")
    out("  opentrader ui        the same in your browser, with charts and your journal")
    return 1 if failed else 0


def _pick_model(
    model: str | None,
    env: MutableMapping[str, str],
    ask: Ask,
    secret: Ask,
    out: Callable[[str], None],
    local: Callable[[], list[str]],
    backend: Any | None,
) -> tuple[str, list[str]] | None:
    out("")
    out("Step 1 of 3: the model")
    if model:
        out(f"  {model}")
        return model, []
    options = choices(env, local())
    if not any(c.model and c.model.startswith("ollama:") for c in options):
        out("  No Ollama on this computer. For a free local model, install it from")
        out("  https://ollama.com, run `ollama pull qwen3:8b`, then run setup again.")
    for i, c in enumerate(options, 1):
        out(f"  {i}) {c.label}")
    while True:
        answer = ask("Pick one [1]: ").strip() or "1"
        if answer.isdigit() and 1 <= int(answer) <= len(options):
            break
        out(f"  Type a number from 1 to {len(options)}.")
    choice = options[int(answer) - 1]
    if choice.paste:
        return _paste_key(choice.paste, env, ask, secret, out, backend)
    if choice.model:
        return choice.model, []
    while True:
        typed = ask("Model (provider:model, such as ollama:qwen3:8b): ").strip()
        if ":" in typed and all(typed.split(":", 1)):
            return typed, []
        out("  A model is a provider and a name with a colon between, such as ollama:qwen3:8b.")


def _paste_key(
    provider: str,
    env: MutableMapping[str, str],
    ask: Ask,
    secret: Ask,
    out: Callable[[str], None],
    backend: Any | None,
) -> tuple[str, list[str]] | None:
    who = PROVIDER_NAMES[provider]
    keychain = require_keychain(backend)
    value = secret(f"{who} API key (hidden; it goes to {store_name(keychain)}): ").strip()
    if not value:
        out("  no key given; nothing saved")
        return None
    keychain.set_password(KEYRING_SERVICE, key_user(provider), value)
    env[PROVIDER_KEYS[provider]] = value
    out(f"  saved to {store_name(keychain)}")
    model = STARTER_MODELS.get(provider)
    if model is None:
        while True:
            typed = ask(f"Which {who} model? ({provider}:<name>): ").strip()
            if typed.startswith(f"{provider}:") and typed.split(":", 1)[1]:
                model = typed
                break
            out(f"  Give it as {provider}:<name>.")
    return model, [provider]

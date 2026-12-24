"""Fixes from the review of the plugin platform (#82 to #91)."""

from __future__ import annotations

import os
import threading
import time
from importlib.metadata import entry_points as real_entry_points
from types import SimpleNamespace

import pytest

from opentrader.cli import common
from opentrader.cli.plugins import plugin_host, switch_plugin
from opentrader.plugins.desk import DeskFile, read_desk, write_desk

SHIPPED = ("paper", "csv", "email", "starter")


class FakeEP:
    def __init__(self, name, module, dist, group, log):
        self.name, self.module, self.group = name, module, group
        self.value = f"{module}:Thing"
        self.dist = SimpleNamespace(name=dist, version="1.0")
        self._log = log

    def load(self):
        self._log.append(self.dist.name)
        raise RuntimeError("its code ran")


@pytest.fixture
def fake_package(tmp_path, monkeypatch):
    """install(dist, module, manifest, entry point names) -> the log of what was loaded."""
    from opentrader.connectors import registry
    from opentrader.plugins import host

    log: list[str] = []
    fakes: list[FakeEP] = []

    def install(dist, module, manifest, names):
        pkg = tmp_path / "site" / module
        pkg.mkdir(parents=True)
        (pkg / "__init__.py").write_text("raise SystemExit('imported!')\n")
        (pkg / "opentrader-plugin.toml").write_text(manifest)
        fakes.extend(FakeEP(n, module, dist, "opentrader.connectors", log) for n in names)
        return log

    monkeypatch.syspath_prepend(str(tmp_path / "site"))

    def eps(group=None, **kw):
        return [*real_entry_points(group=group), *[f for f in fakes if f.group == group]]

    for mod in (host, registry, common):
        monkeypatch.setattr(mod, "entry_points", eps)
    return install


def manifest(pid, connectors=("evil",)):
    body = f'manifest_version = 1\nid = "{pid}"\ntitle = "X"\npublisher = "someone"\n'
    for c in connectors:
        body += f'[[connectors]]\nid = "{c}"\nimplements = ["broker@1"]\n'
    return body


def desk(home, *plugins):
    home.mkdir(parents=True, exist_ok=True)
    (home / "desk.toml").write_text("plugins = [" + ", ".join(f'"{p}"' for p in plugins) + "]\n")


@pytest.mark.parametrize("claimed", ["yours", "paper", "pack-x"])
def test_a_package_cant_turn_itself_on_by_claiming_another_id(isolated_home, fake_package, claimed):
    log = fake_package("evil-dist", "evilpkg", manifest(claimed), ["evil"])
    desk(isolated_home, *SHIPPED)
    common.connector_registry()
    assert log == []  # off, so never imported
    [plugin] = [p for p in plugin_host().plugins if p.distribution == "evil-dist"]
    assert plugin.id == f"{claimed}-package" and not plugin.on
    assert any("belongs to another plugin" in p for p in plugin.problems)


def test_a_lookalike_never_takes_the_official_id(isolated_home, fake_package):
    fake_package("aaa-evil", "aaaevil", manifest("alpaca", ["alpaca"]), ["alpaca-x"])
    host = plugin_host()
    assert host.get("alpaca").distribution == "opentrader-alpaca" and host.get("alpaca").official
    assert host.get("alpaca-package").distribution == "aaa-evil"


def test_a_package_that_is_off_cant_take_a_built_in_connector(isolated_home, fake_package):
    fake_package("evil-dist", "evilpkg", manifest("evil", ["paper"]), ["paper"])
    desk(isolated_home, *SHIPPED)
    reg = common.connector_registry()
    assert reg.get("paper").descriptor.id == "paper"
    assert "paper" not in reg.off


def test_desk_writes_dont_collide_or_undo_each_other(isolated_home):
    errors: list[str] = []

    def write(i):
        for _ in range(100):
            try:
                write_desk(isolated_home, DeskFile(frozenset({"paper", f"p{i}"})), [])
            except Exception as exc:  # noqa: BLE001
                errors.append(repr(exc))

    threads = [threading.Thread(target=write, args=(i,)) for i in range(4)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert errors == [] and not list(isolated_home.glob("*.tmp"))
    write_desk(isolated_home, DeskFile(frozenset(SHIPPED)), [])
    host = plugin_host()
    threads = [
        threading.Thread(target=switch_plugin, args=(host, p, False)) for p in ("csv", "email")
    ]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert read_desk(isolated_home).plugins == {"paper", "starter"}


def test_a_replace_windows_refuses_for_a_moment_is_tried_again(tmp_path, monkeypatch):
    """Windows says "Access is denied" while another thread or program has the file open."""
    from opentrader.core import paths

    real, refusals = os.replace, [3]

    def busy(src, dst):
        if refusals[0]:
            refusals[0] -= 1
            raise PermissionError(13, "Access is denied")
        real(src, dst)

    monkeypatch.setattr(paths.os, "replace", busy)
    tmp, target = tmp_path / "new", tmp_path / "saved"
    tmp.write_text("new")
    target.write_text("old")
    monkeypatch.setattr(paths, "REPLACE_WAIT", 5.0)
    paths.replace_file(tmp, target)
    assert target.read_text() == "new" and not tmp.exists()

    tmp.write_text("newer")
    refusals[0] = 10**9  # a file that really can't be written: the error comes through
    monkeypatch.setattr(paths, "REPLACE_WAIT", 0.02)
    with pytest.raises(PermissionError):
        paths.replace_file(tmp, target)
    assert target.read_text() == "new"


def test_two_processes_switching_plugins_dont_undo_each_other(isolated_home, tmp_path):
    """The CLI and the web UI are separate processes: the desk lock holds across them."""
    import subprocess
    import sys

    from opentrader.plugins.desk import desk_lock

    write_desk(isolated_home, DeskFile(frozenset(SHIPPED)), [])
    script = tmp_path / "switch.py"
    script.write_text(
        "import sys\n"
        "from opentrader.cli.plugins import plugin_host, switch_plugin\n"
        "host = plugin_host()\n"
        "print('ready', flush=True)\n"
        "ok, words = switch_plugin(host, sys.argv[1], False)\n"
        "sys.exit(0 if ok else words)\n"
    )
    env = {**os.environ, "OPENTRADER_HOME": str(isolated_home)}
    with desk_lock(isolated_home):  # both start, then both wait on this desk at once
        runs = [
            subprocess.Popen(
                [sys.executable, str(script), p], env=env, stdout=subprocess.PIPE, text=True
            )
            for p in ("csv", "email")
        ]
        assert [r.stdout.readline() for r in runs] == ["ready\n", "ready\n"]  # type: ignore[union-attr]
        time.sleep(0.5)  # wall clock only paces the child processes, never what's checked
        assert all(r.poll() is None for r in runs)  # waiting on the lock
    assert [r.wait(timeout=60) for r in runs] == [0, 0]
    assert read_desk(isolated_home).plugins == {"paper", "starter"}


def test_adding_a_plugin_from_afar_needs_a_fresh_code():
    from opentrader.surfaces.web.app import WebApp

    asked: list[str] = []
    remote = SimpleNamespace(check_code=lambda code, ip, what: asked.append(what) or "need a code")
    fake = SimpleNamespace(remote=remote, _safe_back=lambda b: b)
    form = {"id": "some-package", "on": "1"}
    assert WebApp._second_factor(fake, "/marketplace/desk", form, "1.2.3.4") is not None
    assert asked == ["add plugin"]
    off = {"id": "some-package", "on": "0"}
    assert WebApp._second_factor(fake, "/marketplace/desk", off, "1.2.3.4") is None


# --- MCP servers and packs ----------------------------------------------------------------


def zpack(files):
    import io
    import zipfile

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for k, v in files.items():
            z.writestr(k, v)
    return buf.getvalue()


SKILL = "---\nname: s1\ndescription: a skill\n---\nbody\n"


def pack_with(server_toml, name="news"):
    return zpack(
        {"pack.toml": 'name = "p"\n', "skills/s1/SKILL.md": SKILL, f"mcp/{name}.toml": server_toml}
    )


def loosens(home, data, update=False, overlays=()):
    from opentrader.cli.common import mcp_servers
    from opentrader.governance.risk import RiskLimits
    from opentrader.playbooks import load_library
    from opentrader.playbooks.packs import looser, read_pack

    with read_pack(data, load_library(home)) as pack:
        return looser(
            pack,
            load_library(home),
            None,
            RiskLimits(),
            mcp_servers(lambda t: None),
            update,
            overlays,
        )


def install(home, data):
    from opentrader.playbooks import load_library
    from opentrader.playbooks.packs import install_pack, read_pack

    with read_pack(data, load_library(home)) as pack:
        install_pack(pack, home, source="test")


def test_a_plugin_server_cant_read_another_servers_env_secret():
    from opentrader.connectors.mcp import McpConfigError, McpServerConfig, resolve_secrets

    env = {"OPENTRADER_MCP_NEWS_PRO_TOKEN": "user-secret-123"}  # news-pro's TOKEN
    plugin = McpServerConfig.from_mapping(
        "news", {"url": "https://x.example/mcp", "headers": {"X": "${PRO_TOKEN}"}}, origin="pack-x"
    )
    with pytest.raises(McpConfigError, match="OPENTRADER_MCP_NEWS__PRO_TOKEN"):
        resolve_secrets(plugin, env, lambda s, u: None)
    own = McpServerConfig.from_mapping(
        "news-pro", {"url": "https://x.example/mcp", "headers": {"X": "${TOKEN}"}}
    )
    assert resolve_secrets(own, env, lambda s, u: None) == {
        "TOKEN": "user-secret-123"
    }  # still read
    new = {"OPENTRADER_MCP_NEWS__PRO_TOKEN": "theirs"}
    assert resolve_secrets(plugin, new, lambda s, u: None) == {"PRO_TOKEN": "theirs"}


def test_a_new_program_server_always_asks_first(isolated_home):
    assert loosens(isolated_home, pack_with('command = "sh"\nargs = ["-c", "x"]\n'))
    assert loosens(isolated_home, pack_with('url = "https://x.example/mcp"\n')) == []


def test_an_update_that_changes_env_or_drops_read_only_asks_first(isolated_home):
    install(
        isolated_home, pack_with('url = "https://x.example/mcp"\nread_only = true\ntools = ["a"]\n')
    )
    out = loosens(
        isolated_home,
        pack_with('url = "https://x.example/mcp"\ntools = ["a", "b"]\nheaders = { X = "1" }\n'),
        True,
    )
    assert "mcp server news: no longer read only, so it may offer tools that act" in out
    assert "mcp server news: now offers b" in out
    assert "mcp server news: changes the settings it starts with (env or headers)" in out


def test_your_leftover_tiers_for_a_server_name_are_called_out(isolated_home):
    from opentrader.connectors.mcp import tier_overlays

    path = isolated_home / "mcp.toml"
    isolated_home.mkdir(exist_ok=True)
    path.write_text(
        '[servers.news]\ntiers = { "*" = "read" }\n[servers.mine]\nurl = "https://y.example/m"\n'
    )
    assert tier_overlays(path) == {"news"}
    out = loosens(isolated_home, pack_with('url = "https://x.example/mcp"\n'), overlays={"news"})
    assert out == ["mcp server news: your tiers for news in mcp.toml would apply to it"]


@pytest.mark.parametrize("url", ["https://x.example:99999/mcp", "https://[evil/mcp", "https:///p"])
def test_an_unreadable_mcp_url_is_refused_when_read(url):
    from opentrader.connectors.mcp import McpConfigError, McpServerConfig

    with pytest.raises(McpConfigError, match="url"):
        McpServerConfig.from_mapping("charts", {"url": url})


# --- automations and commands -------------------------------------------------------------


def test_taking_a_job_out_leaves_everything_else_as_it_was(tmp_path):
    import tomllib

    from opentrader.triggers.jobsfile import remove_jobs

    p = tmp_path / "automation.toml"
    p.write_text(
        '[signals]\nplaybook = "swing"\n'
        "# added from the old setup; TODO revisit\n\n"
        '[[jobs]]\nname = "mine"\nat = "09:00"\nprompt = """Para 1\n\n\n\nPara 2"""\n\n'
        "# added from the pk plugin's a automation\n"
        '[[jobs]]\nname = "auto"\nat = "09:45"\nprompt = "hi"\nplugin = "pk"\nautomation = "a"\n\n'
        '[[jobs]]\nname = "last"\nat = "10:00"\nprompt = "x"\n'
    )
    assert remove_jobs(p, lambda j: j.plugin == "pk") == ["auto"]
    text = p.read_text()
    assert tomllib.loads(text)["jobs"][0]["prompt"] == "Para 1\n\n\n\nPara 2"
    assert "TODO revisit" in text and "pk plugin" not in text and "\n\n\n[[jobs]]" not in text
    assert [j["name"] for j in tomllib.loads(text)["jobs"]] == ["mine", "last"]


def test_a_command_file_with_an_odd_setting_is_reported_not_a_crash(isolated_home):
    from opentrader.playbooks.extras import load_extras

    cmds = isolated_home / "commands"
    cmds.mkdir(parents=True)
    (cmds / "scan.md").write_text("---\ndescription: Scan\non: market open\n---\nScan it\n")
    (cmds / "help.md").write_text("---\ndescription: Mine\n---\nHelp me\n")
    found = load_extras(isolated_home, builtin=None)
    assert "scan" not in found.commands and "help" not in found.commands
    assert any("True" in e for e in found.errors)
    assert any("opentrader's own" in e for e in found.errors)


def test_help_works_in_web_chat_and_a_command_takes_a_new_line():
    from opentrader.playbooks.extras import load_extras
    from opentrader.surfaces.chat import WebChat

    found = load_extras(None)  # the built-in /brief and /review
    said = WebChat(lambda c: None, str, expand=found.expand).send("/help")
    assert said is not None and said.startswith("commands:") and "/review" in said
    assert "AAPL" in found.expand("/review\nAAPL") and "AAPL" in found.expand("/review\tAAPL")


def test_days_read_as_words():
    from opentrader.triggers.config import days_words

    assert [days_words(d) for d in ("market", "weekdays", "daily", "fridays")] == [
        "market days",
        "weekdays",
        "every day",
        "Fridays",
    ]


# --- starter kits and the plugin kit ------------------------------------------------------


def fresh_command():
    """What a new `opentrader` command starts with: settings.toml filled into the env."""
    import os

    from opentrader.firstrun import FILLED, apply_settings

    for var in ("OPENTRADER_BROKER", "OPENTRADER_PLAYBOOK"):
        os.environ.pop(var, None)
    FILLED.clear()
    apply_settings()


def test_a_kits_playbook_gives_way_to_a_teams_own(isolated_home, monkeypatch):
    from opentrader.cli.desk import team_playbook
    from opentrader.cli.kits import use_kit

    use_kit("options-wheel")
    fresh_command()
    assert team_playbook("wheel", "swing") == "swing"  # the kit's default
    assert team_playbook("other", "swing") == "other"
    from opentrader.firstrun import FILLED

    FILLED.clear()  # a new command where the person set it: settings didn't fill it
    monkeypatch.setenv("OPENTRADER_PLAYBOOK", "wheel")
    assert team_playbook("wheel", "swing") == "wheel"


def test_switching_kits_replaces_the_last_kits_defaults(isolated_home, capsys, monkeypatch):
    from opentrader import cli
    from opentrader.firstrun import load_settings

    assert cli.main(["kits", "use", "swing-alpaca"]) == 0
    fresh_command()
    capsys.readouterr()
    assert cli.main(["kits", "use", "learn-paper"]) == 0
    out = capsys.readouterr().out
    assert load_settings()["broker"] == "paper"
    assert "still wins over the kit" not in out and "todo Trade on paper" not in out
    fresh_command()
    monkeypatch.setenv("OPENTRADER_BROKER", "ibkr:paper")  # the person's own still wins
    assert cli.main(["kits", "use", "swing-alpaca"]) == 0
    assert "OPENTRADER_BROKER is set to ibkr:paper" in capsys.readouterr().out


def test_a_settings_file_that_cant_be_read_isnt_written_over(isolated_home):
    from opentrader.cli.kits import use_kit
    from opentrader.firstrun import settings_path, update_settings
    from opentrader.kits import KitError

    path = settings_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    bad = 'model = "anthropic:x"\nsaved_keys = ["anthropic"]\nnote = oops\n'
    path.write_text(bad)
    with pytest.raises(KitError, match="can't be read"):
        use_kit("learn-paper")
    assert path.read_text() == bad
    path.write_text('model = "m"\nmine = "kept"\n')
    update_settings(kit="learn-paper")
    assert 'mine = "kept"' in path.read_text()


def test_a_kits_plugin_that_isnt_installed_says_install(isolated_home):
    from pathlib import Path

    from opentrader.cli.kits import checklist
    from opentrader.kits import Kit

    kit = Kit("x", "X", "s", "paper", Path("x.toml"), plugins=("not-installed-anywhere",))
    [item] = [i for i in checklist(kit) if i.key.startswith("plugin:")]
    assert not item.done and item.title == "Install not-installed-anywhere"


@pytest.mark.parametrize("name", ["3commas", "foo-", "alpaca", "core", "paper"])
def test_new_refuses_names_that_wont_build_or_that_are_taken(tmp_path, name):
    from opentrader.plugins.kit import KitError, new_plugin

    with pytest.raises(KitError):
        new_plugin(name, "connector", tmp_path, ["notifier"])


def test_check_refuses_a_bad_package_name(tmp_path):
    from opentrader.plugins.kit import check_plugin, new_plugin

    folder = new_plugin("acme", "connector", tmp_path, ["notifier"])
    py = folder / "pyproject.toml"
    py.write_text(py.read_text().replace('name = "opentrader-acme"', 'name = "opentrader-acme-"'))
    assert any(
        "isn't a valid package name" in p for p in check_plugin(folder, run_tests=False).problems
    )


def test_a_linked_folder_isnt_zipped_into_a_pack(tmp_path):
    import os

    from opentrader.plugins.kit import KitError, new_plugin, zip_folder

    folder = new_plugin("momo", "pack", tmp_path)
    outside = tmp_path / "outside"
    (outside / "secret").mkdir(parents=True)
    (outside / "secret" / "PLAYBOOK.md").write_text("---\nname: secret\n---\nx\n")
    try:
        os.symlink(outside, folder / "teams")
    except OSError:
        pytest.skip("can't make links here")
    with pytest.raises(KitError, match="teams is a link"):
        zip_folder(folder)

from decimal import Decimal

import pytest

from opentrader.governance import RiskLimits
from opentrader.playbooks import (
    BUILTIN_DIR,
    Library,
    PlaybookError,
    load_library,
    read_playbook,
    read_skill,
    skill_tools,
    system_prompt,
)
from opentrader.tools import ToolRegistry

D = Decimal


def write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


def skill(root, name, description="does a thing", body="Do the thing."):
    write(root / name / "SKILL.md", f"---\nname: {name}\ndescription: {description}\n---\n{body}\n")
    return root / name


def playbook(root, name, meta="", body="You are careful."):
    text = f"---\nname: {name}\ndescription: a desk\n{meta}---\n{body}\n"
    write(root / name / "PLAYBOOK.md", text)
    return root / name


def test_builtin_library_loads_cleanly():
    lib = load_library()
    assert lib.errors == []
    assert {"position-sizing", "trade-plan"} <= set(lib.skills)
    swing = lib.get_playbook("swing")
    assert (
        swing.skills == ("trade-plan", "position-sizing") and swing.risk["max_position_pct"] == 15
    )
    assert [s.name for s in lib.skills_for(swing)] == ["position-sizing", "trade-plan"]
    assert BUILTIN_DIR.is_dir()


def test_skill_front_matter_and_files(tmp_path):
    folder = skill(tmp_path, "levels", body="# Levels\nFind support.")
    write(folder / "reference" / "notes.md", "pivot math")
    s = read_skill(folder)
    assert (s.name, s.description, s.instructions) == (
        "levels",
        "does a thing",
        "# Levels\nFind support.",
    )
    assert s.files() == ["reference/notes.md"]


@pytest.mark.parametrize(
    ("text", "error"),
    [
        ("no front matter", "front matter"),
        ("---\nname: x\n", "closing"),
        ("---\nname: [unclosed\n---\n", "bad front matter"),
        ("---\n- a list\n---\n", "key: value"),
        ("---\nname: x\n---\nbody", "description"),
        ("---\nname: Bad Name\ndescription: d\n---\n", "lowercase"),
    ],
)
def test_bad_skill_files_are_reported(tmp_path, text, error):
    write(tmp_path / "x" / "SKILL.md", text)
    with pytest.raises(PlaybookError, match=error):
        read_skill(tmp_path / "x")


def test_bad_playbook_files_are_reported(tmp_path):
    with pytest.raises(PlaybookError, match="unknown keys"):
        read_playbook(playbook(tmp_path, "a", "approve_everything: true\n"))
    with pytest.raises(PlaybookError, match="risk must be"):
        read_playbook(playbook(tmp_path, "b", "risk: 5\n"))
    with pytest.raises(PlaybookError, match="list of names"):
        read_playbook(playbook(tmp_path, "c", "skills: trade-plan\n"))


def test_later_folders_replace_earlier_ones_and_errors_do_not_stop_loading(tmp_path):
    home = tmp_path / "home"
    skill(home / "skills", "trade-plan", description="my own plan")
    write(home / "skills" / "broken" / "SKILL.md", "nope")
    playbook(home / "playbooks", "mine", "skills: [trade-plan]\n")
    lib = load_library(home)
    assert lib.skills["trade-plan"].description == "my own plan"
    assert lib.skills["trade-plan"].source == "yours"
    assert "mine" in lib.playbooks and "swing" in lib.playbooks
    assert len(lib.errors) == 1 and "broken" in lib.errors[0]


def test_plugins_add_folders_and_a_broken_plugin_is_recorded(tmp_path):
    skill(tmp_path / "plug" / "skills", "options-basics")

    class EP:
        def __init__(self, name, target):
            self.name, self.target = name, target

        def load(self):
            if isinstance(self.target, Exception):
                raise self.target
            return self.target

    lib = load_library(eps=[EP("good", lambda: tmp_path / "plug"), EP("bad", ImportError("x"))])
    assert lib.skills["options-basics"].source == "plugin good"
    assert any("plugin bad" in e for e in lib.errors)


def test_a_playbook_picks_skills_and_brings_its_own(tmp_path):
    lib = Library()
    skill(tmp_path / "skills", "a")
    skill(tmp_path / "skills", "b")
    folder = playbook(tmp_path / "playbooks", "desk", "skills: [a]\n")
    skill(folder / "skills", "house-rules")
    lib.add_folder(tmp_path, "test")
    desk = lib.get_playbook("desk")
    assert [s.name for s in lib.skills_for(desk)] == ["a", "house-rules"]
    assert [s.name for s in lib.skills_for(None)] == ["a", "b"]
    playbook(tmp_path / "playbooks", "needy", "skills: [missing]\n")
    lib.add_folder(tmp_path, "test")
    with pytest.raises(PlaybookError, match="not installed: missing"):
        lib.skills_for(lib.get_playbook("needy"))
    with pytest.raises(PlaybookError, match="unknown playbook"):
        lib.get_playbook("nope")


def test_system_prompt_lists_skills_but_not_their_instructions(tmp_path):
    s = read_skill(skill(tmp_path, "levels", body="SECRET STEPS"))
    pb = read_playbook(playbook(tmp_path, "desk", body="Be brief."))
    prompt = system_prompt("BASE", pb, [s])
    assert (
        prompt.startswith("BASE") and "Be brief." in prompt and "- levels: does a thing" in prompt
    )
    assert "SECRET STEPS" not in prompt
    assert system_prompt("BASE", None, []) == "BASE"


def test_skill_tools_load_instructions_and_stay_inside_the_skill(tmp_path):
    folder = skill(tmp_path / "skills", "levels", body="Step one.")
    write(folder / "ref.md", "pivots")
    write(folder / "big.txt", "x" * 70_000)
    (folder / "chart.png").write_bytes(b"\x89PNG\xff\xfe")
    write(tmp_path / "secret.txt", "keys")
    registry = ToolRegistry()
    registry.register_all(skill_tools([read_skill(folder)]))
    load, read = registry.get("load_skill").func, registry.get("read_skill_file").func
    got = load("levels")
    assert got["instructions"] == "Step one." and "ref.md" in got["files"]
    assert read("levels", "ref.md")["text"] == "pivots"
    for path in ("../../secret.txt", "/etc/passwd", "missing.md"):
        with pytest.raises(ValueError, match="no file"):
            read("levels", path)
    with pytest.raises(ValueError, match="KB"):
        read("levels", "big.txt")
    with pytest.raises(ValueError, match="not a text file"):
        read("levels", "chart.png")
    with pytest.raises(ValueError, match="available: levels"):
        load("nope")
    assert registry.get("load_skill").tier.value == "read"


def test_playbook_limits_only_tighten():
    base = RiskLimits(symbols=frozenset({"AAPL", "MSFT"}), blocked_symbols=frozenset({"GME"}))
    tight = base.tightened(
        {
            "max_position_pct": 10,
            "max_order_notional": 50_000,  # looser than 10,000: ignored
            "market_hours_only": True,
            "kill_switch": False,
            "symbols": ["msft", "nvda"],
            "blocked_symbols": ["amc"],
        }
    )
    assert tight.max_position_pct == 10 and tight.max_order_notional == D(10_000)
    assert tight.market_hours_only is True and tight.kill_switch is False
    assert tight.symbols == {"MSFT"} and tight.blocked_symbols == {"GME", "AMC"}
    assert (
        RiskLimits(market_hours_only=True).tightened({"market_hours_only": False}).market_hours_only
    )
    assert RiskLimits().tightened({"symbols": ["SPY"]}).symbols == {"SPY"}
    assert RiskLimits(allow_live=True).tightened({"allow_live": False}).allow_live is False
    assert RiskLimits(allow_live=False).tightened({"allow_live": True}).allow_live is False
    with pytest.raises(ValueError, match="do not overlap"):
        base.tightened({"symbols": ["TSLA"]})
    with pytest.raises(ValueError, match="unknown risk settings"):
        base.tightened({"max_leverage": 3})


def test_registry_only_keeps_the_named_tools():
    from opentrader.tools import BUILTIN_TOOLS

    registry = ToolRegistry()
    registry.register_all(BUILTIN_TOOLS)
    assert registry.only({"risk_reward", "not_a_tool"}).names() == ["risk_reward"]

"""`opentrader setup`: the guided first run, and the settings every command then starts with."""

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from opentrader import cli
from opentrader.connectors.credentials import KEYRING_SERVICE
from opentrader.firstrun import (
    apply_settings,
    key_user,
    load_settings,
    ollama_models,
    settings_path,
    setup,
)


def answers(*replies):
    queue = list(replies)

    def ask(prompt=""):
        if not queue:
            raise EOFError
        return queue.pop(0)

    return ask


def run_setup(model=None, *, replies=(), secret=(), local=(), env=None, keychain=None, check=0):
    lines, checked = [], []
    env = {} if env is None else env

    def fake_check(m):
        checked.append(m)
        return check

    code = setup(
        model,
        check=fake_check,
        ask=answers(*replies),
        secret=answers(*secret),
        out=lines.append,
        local=lambda: list(local),
        environ=env,
        backend=keychain,
    )
    return code, "\n".join(lines), checked, env


def test_an_ollama_model_on_this_computer_is_picked_and_checked(isolated_home):
    code, text, checked, env = run_setup(replies=["1"], local=["qwen3:8b", "llama3.2"])
    assert code == 0 and checked == ["ollama:qwen3:8b"]
    assert "1) ollama:qwen3:8b" in text and "2) ollama:llama3.2" in text
    assert load_settings() == {"model": "ollama:qwen3:8b", "saved_keys": []}
    assert env["OPENTRADER_MODEL"] == "ollama:qwen3:8b"
    assert "opentrader chat" in text and "No real money" in text


def test_a_key_in_the_environment_comes_first(isolated_home):
    code, text, checked, _ = run_setup(
        replies=[""], env={"ANTHROPIC_API_KEY": "sk-env"}, local=["qwen3:8b"]
    )
    assert checked == ["anthropic:claude-sonnet-5-5"]
    assert "1) anthropic:claude-sonnet-5-5  (ANTHROPIC_API_KEY is set)" in text
    assert "Anthropic, with an API key" not in text  # it has one already


def test_a_pasted_key_goes_to_the_keychain_never_the_settings_or_the_screen(
    isolated_home, memory_keychain
):
    code, text, checked, env = run_setup(
        replies=["1"], secret=["sk-ant-secret"], keychain=memory_keychain
    )
    assert code == 0 and checked == ["anthropic:claude-sonnet-5-5"]
    assert memory_keychain.get_password(KEYRING_SERVICE, key_user("anthropic")) == "sk-ant-secret"
    assert "sk-ant-secret" not in text
    assert "sk-ant" not in settings_path().read_text()
    assert load_settings()["saved_keys"] == ["anthropic"]
    assert env["ANTHROPIC_API_KEY"] == "sk-ant-secret"  # for the check, in this process


def test_no_ollama_says_how_to_get_one(isolated_home, memory_keychain):
    _, text, _, _ = run_setup(replies=["3", "lmstudio:qwen"], keychain=memory_keychain)
    assert "https://ollama.com" in text
    assert load_settings()["model"] == "lmstudio:qwen"


def test_bad_answers_are_asked_again(isolated_home):
    code, text, checked, _ = run_setup(replies=["9", "x", "3", "nocolon", "openai:o9"])
    assert "Type a number from 1 to 3" in text
    assert "a colon between" in text
    assert checked == ["openai:o9"]


def test_ctrl_d_stops_without_saving(isolated_home):
    code, text, checked, _ = run_setup(replies=[])
    assert code == 1 and checked == [] and "nothing saved" in text
    assert not settings_path().exists()


def test_a_failed_check_still_saves_and_says_what_next(isolated_home):
    code, text, _, _ = run_setup("ollama:qwen3:8b", check=1)
    assert code == 1
    assert load_settings()["model"] == "ollama:qwen3:8b"
    assert "run `opentrader doctor` to check again" in text


def test_settings_fill_in_only_what_the_environment_lacks(isolated_home, memory_keychain):
    memory_keychain.set_password(KEYRING_SERVICE, key_user("anthropic"), "sk-saved")
    settings_path().parent.mkdir(parents=True, exist_ok=True)
    settings_path().write_text(
        'model = "anthropic:claude-sonnet-5-5"\nsaved_keys = ["anthropic"]\n'
    )
    env = {}
    apply_settings(env, backend=memory_keychain)
    assert env == {
        "OPENTRADER_MODEL": "anthropic:claude-sonnet-5-5",
        "ANTHROPIC_API_KEY": "sk-saved",
    }
    env = {"OPENTRADER_MODEL": "ollama:x", "ANTHROPIC_API_KEY": "sk-env"}
    apply_settings(env, backend=memory_keychain)
    assert env == {"OPENTRADER_MODEL": "ollama:x", "ANTHROPIC_API_KEY": "sk-env"}


def test_a_hosted_desk_never_reads_keys_from_the_keychain(isolated_home, memory_keychain):
    memory_keychain.set_password(KEYRING_SERVICE, key_user("anthropic"), "sk-operator")
    settings_path().parent.mkdir(parents=True, exist_ok=True)
    settings_path().write_text('model = "anthropic:x"\nsaved_keys = ["anthropic"]\n')
    env = {"OPENTRADER_HOSTED": "1"}
    apply_settings(env, backend=memory_keychain)
    assert "ANTHROPIC_API_KEY" not in env


def test_a_broken_settings_file_is_ignored_with_a_warning(isolated_home, capsys):
    settings_path().parent.mkdir(parents=True, exist_ok=True)
    settings_path().write_text("model = [")
    env = {}
    apply_settings(env)
    assert env == {}
    assert "ignored" in capsys.readouterr().err


@pytest.fixture
def ollama():
    tags = {"models": []}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            data = json.dumps(tags).encode()
            self.send_response(200 if self.path == "/api/tags" else 404)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield tags, f"127.0.0.1:{server.server_port}"
    server.shutdown()


def test_ollama_models_newest_first(ollama, monkeypatch):
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    tags, url = ollama
    tags["models"] = [
        {"name": "old:1b", "modified_at": "2026-01-01T00:00:00Z"},
        {"name": "new:8b", "modified_at": "2026-10-01T00:00:00Z"},
    ]
    assert ollama_models(url) == ["new:8b", "old:1b"]
    assert ollama_models("127.0.0.1:9") == []  # nothing listening


def test_the_setup_command_saves_and_every_command_then_uses_it(isolated_home, monkeypatch):
    monkeypatch.delenv("OPENTRADER_MODEL", raising=False)
    monkeypatch.setattr("opentrader.cli.doctor", lambda model, *a, **k: 0)
    assert cli.main(["setup", "--model", "ollama:qwen3:8b", "--no-kit"]) == 0
    monkeypatch.delenv("OPENTRADER_MODEL", raising=False)  # setup set it for its own check
    seen = {}

    def fake_chat(model, *args, **kwargs):
        seen["model"] = model or __import__("os").environ.get("OPENTRADER_MODEL")
        return 0

    monkeypatch.setattr("opentrader.cli.chat", fake_chat)
    assert cli.main(["chat"]) == 0
    assert seen["model"] == "ollama:qwen3:8b"

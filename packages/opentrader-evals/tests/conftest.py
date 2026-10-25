import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from opentrader.testing import memory_keychain  # noqa: F401  (a fixture)


class FakeModel:
    """An OpenAI-compatible chat server (what aisuite's Ollama provider calls) that answers
    each request with the next scripted step: a list of tool calls, or the final text."""

    def __init__(self):
        self.script = []
        self.requests = []
        model = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                model.requests.append(body)
                data = json.dumps(model.reply(body)).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args):
                pass

        self.http = HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.http.server_port}"
        threading.Thread(target=self.http.serve_forever, daemon=True).start()

    def reply(self, body):
        step = self.script.pop(0) if self.script else "(script ran out)"
        message = {"role": "assistant", "content": None}
        if isinstance(step, str):
            message["content"], finish = step, "stop"
        else:
            message["tool_calls"] = [
                {
                    "id": f"call_{len(self.requests)}_{i}",
                    "type": "function",
                    "function": {"name": name, "arguments": json.dumps(args)},
                }
                for i, (name, args) in enumerate(step)
            ]
            finish = "tool_calls"
        return {
            "id": f"chatcmpl-{len(self.requests)}",
            "object": "chat.completion",
            "created": 0,
            "model": body["model"],
            "choices": [{"index": 0, "message": message, "finish_reason": finish}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120},
        }

    def tool_results(self):
        """Every tool result the model was sent, by tool call id, from the last request."""
        return {
            m["tool_call_id"]: json.loads(m["content"])
            for m in self.requests[-1]["messages"]
            if m["role"] == "tool"
        }


@pytest.fixture
def model(monkeypatch, memory_keychain, tmp_path):  # noqa: F811
    monkeypatch.setenv("OPENTRADER_HOME", str(tmp_path / "home"))
    fake = FakeModel()
    monkeypatch.setenv("OLLAMA_API_URL", fake.url)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
    yield fake
    fake.http.shutdown()

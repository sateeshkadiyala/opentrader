"""The signal loop behind the web UI: `opentrader ui` starts `opentrader run` as a child
process, so signals turn into inbox tickets without a second terminal.

A separate process, not a thread: `run` keeps its own journal connection, its own model
calls and its own Ctrl-C, and stopping it can't leave the UI half-way through a page. Its
output is kept (the last few hundred lines) for the UI's Activity page.
"""

from __future__ import annotations

import os
import subprocess
import threading
from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime

KEEP_LINES = 300


@dataclass(frozen=True)
class RunnerState:
    running: bool
    started: datetime | None
    exit_code: int | None
    lines: tuple[str, ...]

    @property
    def summary(self) -> str:
        if self.running:
            return "running"
        if self.started is None:
            return "off"
        said = [line for line in self.lines if line.strip() and not line.startswith("---")]
        return f"stopped: {said[-1]}" if said else f"stopped (exit {self.exit_code})"


class SignalRunner:
    def __init__(self, command: Sequence[str], env: dict[str, str] | None = None) -> None:
        self.command = list(command)
        self.env = env
        self._lock = threading.Lock()
        self._proc: subprocess.Popen[str] | None = None
        self._started: datetime | None = None
        self._lines: deque[str] = deque(maxlen=KEEP_LINES)

    def start(self) -> str:
        with self._lock:
            if self._proc is not None and self._proc.poll() is None:
                return "The signal loop is already running."
            env = {**os.environ, **(self.env or {}), "PYTHONUNBUFFERED": "1"}
            try:
                proc = subprocess.Popen(
                    self.command,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    bufsize=1,
                    env=env,
                )
            except OSError as exc:
                self._lines.append(f"couldn't start the signal loop: {exc}")
                return f"Couldn't start the signal loop: {exc}"
            self._proc = proc
            self._started = datetime.now(UTC)
            self._lines.append(f"--- started {self._started.astimezone():%b %d %H:%M:%S} ---")
        threading.Thread(target=self._read, args=(proc,), daemon=True).start()
        return "Signal loop started."

    def stop(self, timeout: float = 5.0) -> str:
        with self._lock:
            proc = self._proc
        if proc is None or proc.poll() is not None:
            return "The signal loop isn't running."
        proc.terminate()
        try:
            proc.wait(timeout)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout)
        return "Signal loop stopped."

    def state(self) -> RunnerState:
        with self._lock:
            proc = self._proc
            code = proc.poll() if proc is not None else None
            return RunnerState(
                proc is not None and code is None, self._started, code, tuple(self._lines)
            )

    def _read(self, proc: subprocess.Popen[str]) -> None:
        assert proc.stdout is not None
        for line in proc.stdout:
            with self._lock:
                self._lines.append(line.rstrip("\n"))
        code = proc.wait()
        with self._lock:
            if code:
                self._lines.append(f"--- exited with code {code} ---")

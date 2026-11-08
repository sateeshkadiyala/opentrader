"""The signal loop behind the web UI: `opentrader ui` starts `opentrader run` as a child
process, so signals turn into inbox tickets without a second terminal.

A separate process, not a thread: `run` keeps its own journal connection, its own model
calls and its own Ctrl-C, and stopping it can't leave the UI half-way through a page. Its
output is kept (the last few hundred lines) for the UI's Activity page.

The child gets a session (and process group) of its own, and dies with the UI: if the UI is
killed outright (SIGKILL, the OOM killer) it gets no chance to stop the loop, and a loop left
running would hold the journal's run lock against the next `opentrader ui`. So the child
asks Linux for a SIGTERM when its parent goes (`watch_parent`), and everywhere also checks
every second that its parent is still the UI.
"""

from __future__ import annotations

import os
import re
import signal
import subprocess
import sys
import threading
import time
from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime

from ..governance.calendar import MARKET_TZ

KEEP_LINES = 300
PARENT_ENV = "OPENTRADER_PARENT_PID"  # set for the child: the UI's process id
PR_SET_PDEATHSIG = 1
# what `opentrader run` prints for each signal or job it handled: "09:31:02  signal:s1: ..."
_OUTCOME = re.compile(
    r"^\d\d:\d\d:\d\d  (?P<origin>\S+): (?:failed, (?P<error>.*)|.*waiting in `opentrader inbox`"
    r"|no order.*)$"
)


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

    def _this_run(self) -> tuple[str, ...]:
        starts = [i for i, line in enumerate(self.lines) if line.startswith("--- started")]
        return self.lines[starts[-1] :] if starts else self.lines

    @property
    def last_failure(self) -> str | None:
        """Why the latest signal or job the loop handled failed; None when it worked, or
        when nothing has been handled yet in this run."""
        for line in reversed(self._this_run()):
            m = _OUTCOME.match(line)
            if m:
                error = m.group("error")
                return None if error is None else (error.strip() or "no reason given")
        return None

    @property
    def no_sources(self) -> bool:
        """The loop started with no chat sources and no jobs: it only handles signals typed
        in, sent by `opentrader signal` or by a webhook."""
        lines = self._this_run()
        none = any("signals and jobs (none)" in line for line in lines)
        return none and not any(line.startswith("reading ") for line in lines)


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
            # The loop's own time stamps in New York time, like the rest of the UI (Windows
            # ignores TZ, so the loop also stamps in New York when PARENT_ENV is set)
            zone = {"TZ": str(MARKET_TZ)} if os.name == "posix" else {}
            env = {
                **os.environ,
                **zone,
                **(self.env or {}),
                "PYTHONUNBUFFERED": "1",
                PARENT_ENV: str(os.getpid()),
            }
            # Linux sends the parent-death signal when the *thread* that started the child
            # ends, and pages run on short-lived threads. So the child is started by the
            # thread that reads its output, which lives exactly as long as the child.
            started: list[subprocess.Popen[str] | OSError] = []
            ready = threading.Event()
            threading.Thread(target=self._spawn, args=(env, started, ready), daemon=True).start()
            ready.wait()
            proc = started[0]
            if isinstance(proc, OSError):
                self._lines.append(f"couldn't start the signal loop: {proc}")
                return f"Couldn't start the signal loop: {proc}"
            self._proc = proc
            self._started = datetime.now(UTC)
            stamp = self._started.astimezone(MARKET_TZ)
            self._lines.append(f"--- started {stamp:%b %d %H:%M:%S} New York time ---")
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

    def _spawn(
        self,
        env: dict[str, str],
        started: list[subprocess.Popen[str] | OSError],
        ready: threading.Event,
    ) -> None:
        try:
            proc = subprocess.Popen(
                self.command,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
                env=env,
                # its own process group: a Ctrl-C meant for the UI isn't also the loop's,
                # and the UI stops it itself
                start_new_session=os.name == "posix",
                creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
            )
        except OSError as exc:
            started.append(exc)
            ready.set()
            return
        started.append(proc)
        ready.set()
        self._read(proc)

    def _read(self, proc: subprocess.Popen[str]) -> None:
        assert proc.stdout is not None
        for line in proc.stdout:
            with self._lock:
                self._lines.append(line.rstrip("\n"))
        code = proc.wait()
        with self._lock:
            if code:
                self._lines.append(f"--- exited with code {code} ---")


def watch_parent(interval: float = 1.0) -> bool:
    """In a loop the UI started: end this process when the UI's process ends. Does nothing
    (and returns False) in a loop started from a terminal."""
    try:
        parent = int(os.environ.get(PARENT_ENV, ""))
    except ValueError:
        return False
    if sys.platform.startswith("linux"):
        try:
            import ctypes

            libc = ctypes.CDLL(None, use_errno=True)
            libc.prctl(PR_SET_PDEATHSIG, signal.SIGTERM, 0, 0, 0)
        except (OSError, AttributeError):
            pass  # the check below still ends it, a second later

    def orphaned() -> bool:
        if sys.platform == "win32":
            # a venv's python.exe starts the real interpreter as its own child, so the parent
            # process id is the launcher's: ask whether the UI's process is still there
            return not _alive(parent)
        return os.getppid() != parent

    def watch() -> None:
        while not orphaned():
            time.sleep(interval)
        _end()

    if orphaned():  # the UI went before the parent-death signal was set up
        _end()
    threading.Thread(target=watch, daemon=True, name="watch-parent").start()
    return True


def _alive(pid: int) -> bool:
    """Whether a Windows process is still running."""
    if sys.platform != "win32":
        raise NotImplementedError
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return False
    try:
        code = wintypes.DWORD()
        return bool(kernel32.GetExitCodeProcess(handle, ctypes.byref(code))) and code.value == 259
    finally:
        kernel32.CloseHandle(handle)  # 259 above: STILL_ACTIVE


def _end() -> None:
    """Stop the way Ctrl-C or `kill` would, so the loop's cleanup runs; then for sure."""
    if sys.platform == "win32":
        signal.raise_signal(signal.SIGTERM)  # os.kill on Windows ends the process outright
    else:
        # to the whole process: raise_signal would send it to this (watching) thread only,
        # leaving the main thread asleep until the hard exit below
        os.kill(os.getpid(), signal.SIGTERM)
    time.sleep(5)
    os._exit(1)

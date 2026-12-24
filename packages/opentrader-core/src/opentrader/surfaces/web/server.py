"""Serving the app: the login key, TLS, and the HTTP server with its limits."""

from __future__ import annotations

import io
import os
import re
import secrets
import socket
import socketserver
import ssl
import stat
import sys
import tempfile
import threading
import time
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import quote

from ...core.paths import open_no_follow, replace_file
from .app import WebApp
from .common import MAX_FORM, Response
from .html import _page

_KEY_TEXT = re.compile(r"^[A-Za-z0-9_-]{32,128}$")


def login_key(path: Path, new: bool = False) -> tuple[str, str]:
    """The UI's login key, kept in `path` (~/.opentrader/ui.key) so the link, and the tabs
    signed in with it, keep working when the UI restarts. Made on first use, or when `new`
    (`opentrader ui --new-key`): random, written to a private file (0600) in one step, so a
    second UI starting at the same moment reads the same key. A key file anyone else could
    read, a link or one that isn't ours is not used, and is replaced with a new key. Returns
    the key and a note for the terminal ("" when the saved key was used)."""
    why = "made a new login key" if new else ""
    if not new:
        key, problem = _read_key(path)
        if key:
            return key, ""
        why = problem
    key = secrets.token_urlsafe(32)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".ui-key-", dir=path.parent)  # mkstemp: mode 0600
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(key + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        if new or why:
            replace_file(tmp, path)  # rotate, or replace a file that can't be used
        else:
            try:
                os.link(tmp, path)  # never over a key another UI just wrote
            except FileExistsError:
                theirs, _ = _read_key(path)
                if theirs:
                    return theirs, ""
                replace_file(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)
    return key, (why or "made a login key") + f", saved in {path}"


def _read_key(path: Path) -> tuple[str | None, str]:
    """The saved key, or None and why it can't be used ("" when there's no file)."""
    try:
        fd = open_no_follow(path)
    except FileNotFoundError:
        return None, ""
    except OSError:
        return None, f"{path} can't be read (a link?), so made a new login key"
    with os.fdopen(fd, encoding="utf-8") as fh:
        info = os.fstat(fh.fileno())
        if not stat.S_ISREG(info.st_mode):
            return None, f"{path} isn't a file, so made a new login key"
        if hasattr(os, "getuid") and (info.st_uid != os.getuid() or info.st_mode & 0o077):
            return None, f"{path} could be read by others, so made a new login key"
        text = fh.read(200).strip()
    if not _KEY_TEXT.match(text):
        return None, f"{path} didn't hold a key, so made a new login key"
    return text, ""


def tls_context(cert: str, key: str) -> ssl.SSLContext:
    """A server context for `--tls-cert`/`--tls-key`: TLS 1.2 or newer, the stdlib's
    default ciphers. Raises OSError or ssl.SSLError when the files can't be used."""
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(cert, key)
    return context


# Remote mode's limits on connections: this many at once (one more is hung up on at once,
# not given a thread), and overall deadlines for the TLS handshake and for each request (its
# line, headers and body). A timeout on each read isn't one: a byte every 29 seconds would
# hold a thread for ever. On 127.0.0.1 none of these apply.
MAX_CONNECTIONS = 64


HANDSHAKE_SECONDS = 10.0


REQUEST_SECONDS = 15.0


class _Server(ThreadingHTTPServer):
    """ThreadingHTTPServer, on IPv6 when the address is one, with the TLS handshake made on
    the request's own thread (so a slow or silent client holds up only itself). `slots`
    caps the connections served at once (None: no cap)."""

    daemon_threads = True
    tls: ssl.SSLContext | None = None
    slots: threading.BoundedSemaphore | None = None

    def process_request(self, request: Any, client_address: Any) -> None:
        if self.slots is not None and not self.slots.acquire(blocking=False):
            self.shutdown_request(request)  # full: hang up rather than start a thread
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            if self.slots is not None:
                self.slots.release()  # its thread never started
            raise

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            if self.slots is not None:
                self.slots.release()

    def finish_request(self, request: Any, client_address: Any) -> None:
        if self.tls is None:
            return super().finish_request(request, client_address)
        request.settimeout(HANDSHAKE_SECONDS)  # for the whole handshake, not each read
        try:
            wrapped = self.tls.wrap_socket(request, server_side=True)
        except (ssl.SSLError, OSError):
            return  # not TLS, or it gave up; the socket is closed for us
        try:
            super().finish_request(wrapped, client_address)
        finally:
            wrapped.close()


class _Server6(_Server):
    address_family = socket.AF_INET6


class _UnixServer(_Server):
    address_family = getattr(socket, "AF_UNIX", socket.AF_INET)  # WebServer checks it's there
    allow_reuse_address = False

    def server_bind(self) -> None:
        socketserver.TCPServer.server_bind(self)  # a path: no host name or port to look up
        self.server_name, self.server_port = "localhost", 0


class _Paced(io.RawIOBase):
    """A socket's reads, all due by `end` (a time.monotonic() time; none when it's None)."""

    def __init__(self, sock: socket.socket) -> None:
        self.sock = sock
        self.end: float | None = None

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: Any) -> int:
        if self.end is not None:
            left = self.end - time.monotonic()
            if left <= 0:
                raise TimeoutError("the request took too long")
            self.sock.settimeout(min(left, 30))
        return self.sock.recv_into(buffer)


class WebServer:
    def __init__(
        self,
        app: WebApp,
        port: int = 8700,
        host: str = "127.0.0.1",
        tls: ssl.SSLContext | None = None,
        unix: str | None = None,
    ) -> None:
        """Serve `app` on host:port: 127.0.0.1 unless remote mode allowed another address
        (see `remote.server_plan`), over TLS when `tls` is given. Or on the unix socket
        `unix` instead (a hosted customer's UI, see `remote.InstanceAuth`): made 0600, in a
        folder that should be its user's alone."""
        self.app = app  # `opentrader ui` puts another strategy's app here when it switches
        self.tls = tls
        self.unix = unix
        paced = app.remote is not None
        owner = self

        class Handler(BaseHTTPRequestHandler):
            timeout = 30

            def setup(self) -> None:
                super().setup()
                self.paced: _Paced | None = None
                if paced:
                    self.rfile.close()  # the socket's own reader: its file is released
                    self.paced = _Paced(self.connection)
                    self.rfile = io.BufferedReader(self.paced)

            def handle_one_request(self) -> None:
                if self.paced is not None:  # the line, headers and body, by this time
                    self.paced.end = time.monotonic() + REQUEST_SECONDS
                super().handle_one_request()

            def version_string(self) -> str:  # no Python version in the Server header
                return "opentrader"

            def _serve(self, method: str) -> None:
                raw = (self.headers.get("Content-Length") or "0").strip()
                if not re.fullmatch(r"[0-9]{1,12}", raw):
                    # a body we can't measure: answer, then hang up (it may still be coming)
                    self.close_connection = True
                    self._send(Response(400, _page("Bad request", "<p>Bad Content-Length.</p>")))
                    return
                length = int(raw)
                body = self.rfile.read(min(length, MAX_FORM + 1)) if length else b""
                headers = {k.lower(): v for k, v in self.headers.items()}
                # a unix socket's peer has no address
                peer = self.client_address[0] if isinstance(self.client_address, tuple) else ""
                try:
                    resp = owner.app.handle(method, self.path, headers, body, peer)
                except Exception as exc:  # show it, don't drop the connection
                    if paced:  # a remote browser gets no internals; the server's log does
                        ref = secrets.token_hex(4)
                        print(f"error {ref}: {type(exc).__name__}: {exc}", file=sys.stderr)
                        text = f"<p>Something went wrong (error {ref}).</p>"
                    else:
                        text = f"<p>{escape(type(exc).__name__)}: {escape(str(exc))}</p>"
                    resp = Response(500, _page("Error", text))
                self._send(resp)

            def _send(self, resp: Response) -> None:
                data = resp.body.encode()
                self.send_response(resp.status)
                self.send_header("Content-Type", resp.content_type)
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Frame-Options", "DENY")
                # same-origin, not no-referrer: with no-referrer the browser sends "Origin: null"
                self.send_header("Referrer-Policy", "same-origin")
                self.send_header(
                    "Content-Security-Policy",
                    "default-src 'none'; style-src 'unsafe-inline'; script-src 'self'; "
                    "connect-src 'self'; form-action 'self'; base-uri 'none'",
                )
                for name, value in resp.headers:
                    self.send_header(name, value)
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self) -> None:  # noqa: N802 (http.server's naming)
                self._serve("GET")

            def do_POST(self) -> None:  # noqa: N802
                self._serve("POST")

            def log_message(self, format: str, *args: Any) -> None:
                pass  # the URL carries the login key; keep it out of the terminal

        if unix is not None:
            if not hasattr(socket, "AF_UNIX"):
                raise OSError("a unix socket needs Linux or macOS (the hosted gateway's setup)")
            path = Path(unix)
            if path.is_socket():
                path.unlink()  # left by a UI that stopped
            # an AF_UNIX server's address is its path; typeshed only knows TCP's (host, port)
            self.httpd: _Server = _UnixServer(
                unix,  # type: ignore[arg-type]
                Handler,
                bind_and_activate=False,
            )
        else:
            server = _Server6 if ":" in host else _Server
            self.httpd = server((host.strip("[]"), port), Handler, bind_and_activate=False)
        self.httpd.tls = tls
        if paced:
            self.httpd.slots = threading.BoundedSemaphore(MAX_CONNECTIONS)
            self.httpd.request_queue_size = MAX_CONNECTIONS
        try:
            self.httpd.server_bind()
            if unix is not None:
                os.chmod(unix, 0o600)
            self.httpd.server_activate()
        except BaseException:
            self.httpd.server_close()
            raise
        app.port = self.port

    @property
    def port(self) -> int:
        if self.unix is not None:
            return 0
        return int(self.httpd.server_address[1])

    @property
    def login_url(self) -> str:
        """The link to open: with the key on 127.0.0.1; the sign-in page in remote mode."""
        if self.app.remote is not None:
            return self.app.remote.plan.url(self.port) + "/login"
        return f"http://127.0.0.1:{self.port}/login?key={quote(self.app.key)}"

    def start(self) -> None:
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def stop(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        if self.unix is not None:
            Path(self.unix).unlink(missing_ok=True)

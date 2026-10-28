"""The local web UI: `opentrader ui` serves the desk to a browser on this machine.

Three panes, like a chat app: pages on the left, the open page in the middle, and a chat with
the agent on the right. The pages cover the account and positions, the inbox (approve or
decline tickets), signals, the journal, results and settings (doctor, standing rules,
automation.toml and risk limits). Nothing here can do more than the CLI can: approving a
ticket goes through the same claim, re-check and price-drift guard as a Telegram tap, new
and retried signals wait for `opentrader run` like ones from `opentrader signal`, rules and
risk limits go through the same checks and hard caps as `opentrader rules` and risk.toml
(loosening a limit needs a ticked confirm, and live trading is turned on only in the
terminal), and the chat is `opentrader chat`, with its order prompts as buttons. Orders
the user enters on a symbol's page (the order ticket, Add or Change stop and target, an
option's Close) are reviewed and then placed through the order gate (see `trading.py`).

By default it listens on 127.0.0.1 only, and every request needs the key from the link that
`opentrader ui` prints (kept in ~/.opentrader/ui.key, so it survives a restart; see
`login_key`), held in a strict same-site cookie. Requests whose Host header isn't
this machine are refused, so a web page can't reach the UI by rebinding a domain name to
127.0.0.1. On your own server (remote mode, see `remote.py`) the key link is off: you sign in
with a password and a two-factor code, over TLS only, every form carries a CSRF token, and a
live approval or a looser limit also wants a fresh code. The pages are plain HTML from the
standard library, and work without scripts; one small script of our own (no others may load)
keeps the chat live, counts waiting tickets in the tab's title and, if asked, shows a browser
notification for each new one.

The package: `app` routes requests to the page groups (`desk`, `signals`, `settings`,
`results`, on top of `base`), which build pages from `html`, `forms` and `parts`; `server`
serves the app, and `assets` holds its stylesheet and script."""

from .app import WebApp
from .common import MAX_FORM, BacktestRequest, Response, Snapshot, Step, SymbolData, read_symbol
from .html import plain_page, sign_in_page
from .server import WebServer, login_key, tls_context

__all__ = [
    "MAX_FORM",
    "BacktestRequest",
    "Response",
    "Snapshot",
    "Step",
    "SymbolData",
    "WebApp",
    "WebServer",
    "login_key",
    "plain_page",
    "read_symbol",
    "sign_in_page",
    "tls_context",
]

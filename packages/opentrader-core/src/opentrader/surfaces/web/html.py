"""The page shell: the sidebar, the chat pane, sign-in and plain pages."""

from __future__ import annotations

import re
from collections.abc import Sequence
from html import escape

from ..chat import (
    ChatState,
    ChatSummary,
    Entry,
    WebChat,
    missing_key,
    shorten,
)
from ..markdown import render as markdown
from ..runner import RunnerState
from .assets import _CSS
from .common import THEMES, _count
from .forms import _ticket_body
from .parts import (
    _ADD_PLUGIN,
    _CODE_BOX,
    _LIVE_CANCEL,
    _LOOSEN_BOX,
    _REAL_MONEY,
    _RESUME_ASK,
    _TOOL_ASK,
    _TRUST_BOX,
    _back_field,
)

_NAV = [
    ("/", "Desk"),
    ("/inbox", "Inbox"),
    ("/signals", "Signals"),
    ("/activity", "Activity"),
    ("/journal", "Journal"),
    ("/report", "Results"),
    ("/backtest", "Backtest"),
    ("/marketplace", "Marketplace"),
    ("/settings", "Settings"),
]


def _page(
    title: str,
    body: str,
    *,
    side: str = "",
    chat: str = "",
    live: bool = False,
    waiting: int = 0,
) -> str:
    """A whole page. `waiting` tickets in the inbox show in the tab's title, "(2) Desk ·
    opentrader", which the script keeps current."""
    solo = "" if side else " solo"
    script = '<script src="/app.js"></script>' if chat or side else ""
    badge = f"({waiting}) " if waiting else ""
    return (
        _HTML_OPEN + '<head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f"<title>{badge}{escape(title)} · opentrader</title><style>{_CSS}</style></head>"
        f'<body><div class="app{solo}">{side}'
        f'<main class="center" data-live="{int(live)}"><div class="inner">'
        f"<h1>{escape(title)}</h1>{body}</div></main>{chat}</div>{script}</body></html>"
    )


_HTML_OPEN = '<!doctype html><html lang="en">'


_NO_SIGNALS = (
    '<div class="empty">No signals yet. Signals are trade calls from your sources (set up on '
    '<a href="/activity">Activity</a>) or from the form above. Orders from a symbol\'s order '
    'ticket aren\'t signals: they wait in the <a href="/inbox">Inbox</a>, then show in the '
    '<a href="/journal">Journal</a>.</div>'
)


_ORDERS_ELSEWHERE = (
    "Orders from a symbol's order ticket don't go through the loop: find them in the "
    '<a href="/inbox">Inbox</a> and the <a href="/journal">Journal</a>.'
)


_NO_CHATS = '<li class="muted none">None yet</li>'


_SHEET = "#chat"  # on a phone, a chat form's redirect comes back to the open chat sheet


_HALTED = (
    '<div class="halted" role="alert"><strong>Trading is halted.</strong> Every new order is '
    'blocked until you resume trading on the <a href="/">Desk</a>.</div>'
)


def _side(
    here: str,
    waiting: int,
    halted: bool,
    chats: Sequence[ChatSummary] = (),
    chat: WebChat | None = None,
    back: str = "/",
    loop: RunnerState | None = None,
    mode: str | None = None,
    older: int = 0,
    theme: str = "",
) -> str:
    links = []
    settings = here == "/risk" or here.startswith("/settings")
    for href, name in _NAV:
        badge = ""
        if href == "/inbox" and waiting:
            label = f"{_count(waiting, 'ticket')} waiting"
            badge = f'<span class="badge" aria-label="{label}" title="{label}">{waiting}</span>'
        chosen = (
            href == here
            or (href == "/settings" and settings)
            or (href == "/report" and here.startswith("/report/"))
            or (href == "/marketplace" and here.startswith("/marketplace/"))
        )
        cls = ' class="here" aria-current="page"' if chosen else ""
        links.append(f'<a href="{href}"{cls}><span>{name}</span>{badge}</a>')
    if chat is not None:  # on a phone the chat is a sheet over the page; this opens it
        links.append('<a href="#chat" class="chat-tab"><span>Chat</span></a>')
    status = (
        '<span class="bad">● Trading halted</span>'
        if halted
        else '<span class="good">●</span> Trading allowed'
    )
    if loop is not None:
        status += "<br>" + _loop_status(loop)
    search = (
        '<form method="get" action="/symbol" class="search" role="search"><input name="s" '
        'placeholder="Symbol" maxlength="10" aria-label="Symbol to open" '
        'autocomplete="off"><button class="small" aria-label="Open symbol">Go</button></form>'
    )
    convo = ""
    if chat is not None:
        convo = (
            '<div class="section"><span>Chats</span><form method="post" action="/chat/new">'
            f'{_back_field(back)}<button class="small">New</button></form></div>'
            f'<ul class="chats">{_chat_items(chats, chat, back)}'
            f"{_more_chats(older, len(chats))}</ul>"
        )
    pill = (
        f'<span class="pill {"live" if mode == "live" else ""}">{escape(mode)}</span>'
        if mode
        else '<span class="pill none" title="The broker could not be opened">no broker</span>'
    )
    return (
        f'<aside class="side"><div class="brand"><strong>opentrader</strong>{pill}</div>'
        f'{search}<nav>{"".join(links)}</nav>{convo}<div class="status">{status}'
        f"{_theme_switch(theme, back)}</div></aside>"
    )


def _theme_switch(theme: str, back: str) -> str:
    """Auto (follow the OS), Light and Dark: a form, so it works without the script."""
    chosen = theme if theme in THEMES else "auto"
    buttons = "".join(
        f'<button name="theme" value="{t}" aria-pressed="{str(t == chosen).lower()}"'
        f"{' class=on' if t == chosen else ''}>{t.capitalize()}</button>"
        for t in THEMES
    )
    return (
        f'<form method="post" action="/theme" class="theme" aria-label="Colour theme">'
        f"{_back_field(back)}<span>Theme</span>{buttons}</form>"
    )


def _loop_status(loop: RunnerState) -> str:
    """The signal loop in the sidebar: running (and whether its last pass worked), off or
    stopped."""
    summary = loop.summary
    if summary == "running":
        failed = loop.last_failure
        if failed:
            return (
                f'<a href="/activity" class="loop" title="{escape(shorten(failed, 300))}">'
                '<span class="warn">●</span> Signal loop running, last pass failed: '
                f'<span class="why">{escape(shorten(failed, 60))}</span></a>'
            )
        return (
            '<a href="/activity" class="loop" title="running">'
            '<span class="good">●</span> Signal loop running</a>'
        )
    word = "off" if summary == "off" else "stopped"
    return (
        f'<a href="/activity" class="loop" title="{escape(summary)}">'
        f'<span class="bad">●</span> Signal loop {word}</a>'
    )


def _more_chats(older: int, shown: int = 1) -> str:
    """The link under the chat list: to the older chats when there are more than fit, else
    to the page where chats are renamed and deleted (none while there are no chats)."""
    if not shown:
        return ""
    if older:
        return f'<li class="more"><a href="/chats#older">Older chats ({older})</a></li>'
    return '<li class="more"><a href="/chats">Rename or delete chats</a></li>'


def _chat_items(chats: Sequence[ChatSummary], chat: WebChat, back: str, sheet: bool = False) -> str:
    """The saved chats, each a button that opens it. In the phone's chat sheet (`sheet`)
    the forms come back to the sheet: a redirect keeps the action's #chat."""
    current = chat.state().chat_id
    to = _SHEET if sheet else ""
    items = "".join(
        f"<li{' class=here' if c.chat_id == current else ''}>"
        f'<form method="post" action="/chat/open{to}">{_back_field(back)}'
        f'<input type="hidden" name="id" value="{escape(c.chat_id)}">'
        f'<button title="{escape(c.title)}"><span>{escape(c.title)}</span></button></form></li>'
        for c in chats
    )
    return items or _NO_CHATS


def _chat_pane(
    state: ChatState,
    back: str,
    models: Sequence[str] = (),
    playbooks: Sequence[str] = (),
    chats: str = "",
    teams: Sequence[str] = (),
) -> str:
    """The chat. `chats` is the list of saved chats (HTML), shown in the pane on a phone,
    where the sidebar's list doesn't fit. `teams` fills the team picker."""
    uses = state.uses or state.model
    nokey = missing_key(uses)
    model = escape(uses) if uses else "Default model"
    flag = (
        f' <span class="nokey" title="{escape(nokey)} is not set">· no key</span>' if nokey else ""
    )
    back_field = _back_field(back)

    def option(m: str) -> str:
        key = missing_key(m)
        label = f' label="{escape(m)} (no {escape(key)} set)"' if key else ""
        return f'<option value="{escape(m)}"{label}>'

    options = "".join(option(m) for m in models)
    books = '<option value="">No playbook</option>' + "".join(
        f"<option{' selected' if p == state.playbook else ''}>{escape(p)}</option>"
        for p in playbooks
    )
    team_options = '<option value="">No team</option>' + "".join(
        f"<option{' selected' if t == state.team else ''}>{escape(t)}</option>" for t in teams
    )
    team_picker = (
        f'<label>Team <select name="team">{team_options}</select></label>'
        '<span class="muted">A team\'s lead can ask its specialists (a researcher, a risk '
        "manager) before it proposes; you approve every order as before. With no playbook "
        "picked, the team's own applies.</span>"
        if teams or state.team
        else ""
    )
    on_team = (
        f' <span class="team-name" title="The agent leads this team">· {escape(state.team)}</span>'
        if state.team
        else ""
    )
    warn = (
        f'<p class="nokey-note">{escape(uses or "")} needs {escape(nokey)}, which isn\'t '
        "set: replies will fail. Set it before starting <code>opentrader ui</code>, or pick "
        "another model.</p>"
        if nokey
        else ""
    )
    settings = f"""<details class="settings"><summary title="The model the next reply uses">\
<span class="model">{model}</span>{on_team}{flag}</summary><div class="menu">
    <form method="post" action="/chat/settings{_SHEET}">{back_field}
      <label>Model <input name="model" list="models" value="{escape(state.model or "")}"
        placeholder="{escape(uses or "provider:model")}" maxlength="100"
        autocomplete="off"></label>
      <datalist id="models">{options}</datalist>
      {warn}
      <label>Playbook <select name="playbook">{books}</select></label>
      {team_picker}
      <button class="primary">Use for this chat</button>
      <span class="muted">The chat keeps its history when you switch. New chat starts on the
        default again.</span>
    </form>
    <form method="post" action="/chat/rename{_SHEET}" class="rename-open">{back_field}
      <input type="hidden" name="id" value="{escape(state.chat_id)}">
      <label>Name <input name="title" value="{escape(state.title)}" maxlength="80" required
        placeholder="Name this chat" autocomplete="off"></label>
      <button class="small">Rename</button>
      <a href="/chats">All chats: rename or delete</a>
    </form></div></details>"""
    sheet_chats = (
        f'<details class="sheet-list"><summary>Chats</summary><ul class="chats sheet-chats">'
        f"{chats}</ul></details>"
        if chats
        else ""
    )
    return f"""
<section class="chat" id="chat" aria-label="Chat with the agent">
  <div class="chat-head"><strong>Agent</strong>{settings}
    <form method="post" action="/chat/new{_SHEET}">{
        back_field
    }<button class="small">New chat</button>
    </form><a href="#" class="chat-close" aria-label="Close the chat">Close</a></div>
  {sheet_chats}
  <div class="log" id="log" aria-live="polite" data-v="{state.version}"
    data-busy="{int(state.busy)}" data-stopping="{int(state.stopping)}">{_chat_log(state)}</div>
  <form method="post" action="/chat/send{_SHEET}" class="compose" id="compose">{back_field}
    <div class="said" id="said" role="status" hidden></div>
    <div class="box"><textarea name="text" rows="1" maxlength="4000" required
      aria-label="Message to the agent" placeholder="Ask about a stock or a trade"></textarea>
    <button class="primary send"{" hidden" if state.busy else ""}>Send</button>
    <button class="stop" formaction="/chat/stop{_SHEET}" formnovalidate{
        "" if state.busy else " hidden"
    }>Stop</button></div>
    <div class="hint">Enter to send, Shift+Enter for a new line. Orders wait for your Approve.</div>
  </form>
</section>"""


def _chat_log(state: ChatState) -> str:
    if not state.entries:
        return (
            '<div class="hello"><strong>What are we trading today?</strong>Ask about a stock, '
            "your positions or a trade idea. Every order the agent proposes shows up here as a "
            "ticket and waits for your Approve.</div>"
        )
    parts: list[str] = []
    tools: list[str] = []

    def fold() -> None:
        if tools:
            n = len(tools)
            parts.append(
                f'<details class="tools" data-k="t{len(parts)}"><summary>Used {n} '
                f"tool{'s' * (n != 1)}</summary>"
                + "".join(f"<div>{escape(t)}</div>" for t in tools)
                + "</details>"
            )
            tools.clear()

    for e in state.entries:
        if e.role == "tool":
            tools.append(e.text)
            continue
        fold()
        if e.role == "consult":
            parts.append(_consult_card(e, f"c{len(parts)}"))
            continue
        parts.append(_chat_entry(e))
    fold()
    if state.busy:
        label = "Stopping" if state.stopping else "Working"
        parts.append(
            f'<div class="typing" role="status" aria-label="{label}">'
            "<span></span><span></span><span></span></div>"
        )
    return "".join(parts)


def _consult_card(e: Entry, key: str) -> str:
    """The lead asking one of its team's specialists, folded like tool calls: who, what,
    the answer, and the tools it used."""
    c = e.card or {}
    if not c:
        return f'<div class="note">{escape(e.text)}</div>'
    role = escape(c.get("role", "specialist"))
    used = [t for t in c.get("tools", "").split(", ") if t]
    n = len(used)
    how = f"{n} tool{'s' * (n != 1)} · " if n else ""
    if c.get("error"):
        head = f'Asked the {role} · <span class="bad">no answer</span>'
        body = f'<p class="bad">{escape(c["error"])}</p>'
    else:
        head = f"Asked the {role} · {how}{escape(c.get('seconds', '?'))}s"
        body = f'<div class="answer">{markdown(c.get("answer", ""))}</div>'
    facts = f"{escape(c.get('model', ''))} · {escape(c.get('tokens', '0'))} tokens"
    if used:
        facts = f"Tools: {escape(', '.join(used))} · " + facts
    return (
        f'<details class="tools consult" data-k="{key}"><summary>{head}</summary>'
        f'<p class="q"><strong>Question</strong> {escape(c.get("question", ""))}</p>'
        f'{body}<p class="muted facts">{facts}</p></details>'
    )


def _chat_entry(e: Entry) -> str:
    text = escape(e.text)
    if e.role == "you":
        return f'<div class="msg you">{text}</div>'
    if e.role == "agent":
        return f'<div class="msg agent">{markdown(e.text)}</div>'
    if e.role == "error":
        return f'<div class="note bad">{text}</div>'
    if e.role == "ask":
        if e.answer is not None:
            cls = "good" if e.answer == "Approved" else "muted"
            action = f'<div class="done {cls}">{escape(e.answer)}</div>'
        else:
            ask = escape(e.ask_id or "")
            live = _REAL_MONEY if (e.card or {}).get("live") else ""
            if not e.card:
                live = _TOOL_ASK  # a tool call: a code in remote mode, as for real money
            action = (
                f'<form method="post" action="/chat/answer{_SHEET}" class="answer">'
                f'<input type="hidden" name="ask" value="{ask}">{live}'
                '<button class="primary" name="yes" value="1">Approve</button>'
                '<button name="yes" value="0">Decline</button></form>'
            )
        return f'<div class="tk">{_ticket_body(e)}{action}</div>'
    return f'<div class="note">{text}</div>'


_LOOSENING = (
    "/settings/risk/confirm",
    "/settings/mcp/tier",
    "/settings/library/install",
)  # a ticked confirm loosens


_POST_FORM = re.compile(r'(<form method="post"[^>]*>)')


def _remote_html(html: str, csrf: str) -> str:
    """A page or the chat log as remote mode serves it: the CSRF token in every form that
    posts and in a meta tag (for the script's own posts), and a code box after each Real
    money box, tool approval, loosening confirm, Resume trading and a live order's Cancel."""
    token = escape(csrf)
    html = html.replace("<head>", f'<head><meta name="csrf" content="{token}">', 1)
    html = _POST_FORM.sub(rf'\1<input type="hidden" name="_csrf" value="{token}">', html)
    boxes = (_REAL_MONEY, _LOOSEN_BOX, _TRUST_BOX, _TOOL_ASK, _RESUME_ASK, _LIVE_CANCEL)
    for box in (*boxes, _ADD_PLUGIN):
        html = html.replace(box, box + _CODE_BOX)
    return html


def sign_in_page(message: str = "", username: str = "", footer: str = "") -> str:
    """The sign-in page on its own, for the hosted gateway: `footer` replaces the line
    under the form."""
    return _page("Sign in", _sign_in_form(True, message, username, footer))


def plain_page(title: str, body: str) -> str:
    """A page with no sidebar or chat (the hosted gateway's setup and notices)."""
    return _page(title, body)


_SIGN_IN_FOOTER = (
    "This is your own opentrader server. Five wrong tries lock this address out for 15 minutes."
)


def _sign_in_form(ready: bool, message: str = "", username: str = "", footer: str = "") -> str:
    if not ready:
        return (
            '<p class="bad">No login is set up for this UI.</p><p>On the server, run '
            "<code>opentrader ui login setup</code>, then reload this page.</p>"
        )
    note = f'<p class="bad" role="alert">{escape(message)}</p>' if message else ""
    return (
        f'{note}<form method="post" action="/login" class="card signin">'
        '<label>Username <input name="username" autocomplete="username" required '
        f'autocapitalize="none" spellcheck="false" value="{escape(username)}"></label>'
        '<label>Password <input name="password" type="password" '
        'autocomplete="current-password" required></label>'
        '<label>Code from your authenticator app <input name="code" inputmode="numeric" '
        'autocomplete="one-time-code" maxlength="6" required placeholder="123456"></label>'
        '<button class="primary">Sign in</button></form>'
        f'<p class="muted">{escape(footer or _SIGN_IN_FOOTER)}</p>'
    )


_SIGNED_OUT = (
    "<p>You are signed out, or your session ended (after 12 hours unused, or 7 days).</p>"
    '<p><a href="/login">Sign in again</a>.</p>'
)


_STALE_FORM = (
    "<p>That form is from a session that ended, or from another site. Nothing was done.</p>"
    '<p><a href="/">Reload the desk</a> and try again.</p>'
)

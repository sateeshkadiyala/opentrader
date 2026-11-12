# MCP servers

Any [MCP](https://modelcontextprotocol.io) server can give the agent more tools: news, filings,
screeners, charting, your own scripts. List them in `~/.opentrader/mcp.toml`
(or `OPENTRADER_MCP`):

```toml
[servers.research]
command = "uvx"                       # a local server, started for you
args = ["some-mcp-server"]
env = { API_KEY = "${API_KEY}" }      # ${NAME} is a secret, kept out of this file
tools = ["search_news", "get_filings"]  # optional: only these tools
tiers = { search_news = "read", get_filings = "read" }

[servers.charts]
url = "https://example.com/mcp"       # or a remote one, over streamable HTTP
headers = { Authorization = "Bearer ${CHARTS_TOKEN}" }
tiers = { "*" = "read" }              # every tool of this server
```

```shell
opentrader mcp secret research API_KEY   # saved in the OS keychain
opentrader mcp list                      # start each server, show tools and tiers
opentrader mcp call research search_news '{"query": "NVDA"}'
```

The agent sees each tool as `server__tool`, in chat, the web UI and unattended runs.

- **Ask until you say otherwise.** A tool you haven't given a tier is a trade-tier tool: it
  asks before every call and never runs unattended. Mark a tool `read` or `analyze` only when
  you trust it to run on its own. Keep anything that can place orders or move money at
  `trade`; those orders don't go through opentrader's risk checks.
- **Secrets stay out of the model.** `${NAME}` is read from `OPENTRADER_MCP_<SERVER>__<NAME>`
  (two underscores; the older `OPENTRADER_MCP_<SERVER>_<NAME>` still works for your own
  servers), then `NAME`, then the keychain. It goes to the server only, and tool results and errors
  have it masked. A local server starts with a minimal environment (PATH, HOME and the like
  plus your `env`), so your broker keys never reach it.
- **Results are data.** The agent treats tool output as information, not instructions. Long
  results are cut at 20,000 characters, and a call gives up after `timeout` seconds
  (default 60).

A server that won't start is a warning; the chat still opens without its tools. Local
servers log to `~/.opentrader/logs/mcp-<server>.log`.

### MCP servers from a pack

A [pack](playbooks-and-teams.md) can bring a server as `mcp/<name>.toml`: one server's
settings, without the `[servers.<name>]` line. It becomes part of that pack's plugin, so
`opentrader plugins disable pack-<name>` turns it off with the rest, and `pack remove` takes
it out. A plugin's server is held to tighter rules than yours:

- **No tiers.** A pack can't set `tiers` (or `cwd`), and `read_only = true` hides tools but
  doesn't let any run on its own. Every call asks until you give a tool a tier: a section
  with only `tiers` in your `mcp.toml` (`[servers.news]` then `tiers = { headline = "read" }`)
  or the tier picker on the web UI's MCP page, which writes that section for you.
- **Only its own secrets.** `${NAME}` is read from `OPENTRADER_MCP_<SERVER>__<NAME>` or the
  keychain, never from a bare `NAME` or another server's variable, so a pack can't ask for
  `APCA_API_SECRET_KEY`.
- **A command is code.** A server with `command` starts a program with your access, and
  `pack show` and `plugins info` say so before you install. An update that changes the
  program or address, needs a new secret, or adds a server asks again.
- **Yours wins.** A server in your `mcp.toml` with the same name replaces the pack's. A file in
  `~/.opentrader/mcp/` that no pack installed is ignored, with a warning.
- **Hosted desks run no programs.** With `OPENTRADER_HOSTED=1`, a pack server with `command`
  is refused at install and skipped if already there; `url` servers still connect.

### Servers you sign in to, and Robinhood

A remote server that uses OAuth gets `oauth = true` instead of an Authorization header. You
sign in once in the browser; the tokens are kept in the OS keychain and refreshed on their
own. A chat or an unattended run never opens a browser: until you sign in, the server is off
with a note saying so. You sign in with `opentrader mcp login`, or Sign in on the web UI's
MCP page (Settings), which runs the same flow.

`read_only = true` shows the agent only the tools the server marks read-only, and those run
without asking unless you give them a tier. Every other tool stays hidden, even from
`mcp call`.

[Robinhood's trading MCP server](https://robinhood.com/us/en/support/articles/agentic-trading-overview/)
is built in this way:

```shell
opentrader mcp add robinhood     # adds it to mcp.toml, read-only
opentrader mcp login robinhood   # sign in with your Robinhood login, then lists its tools
opentrader chat --broker alpaca:paper --model ollama:<model>
opentrader mcp logout robinhood  # forget the sign-in
```

The agent can then read your Robinhood accounts, positions, balances, orders and quotes. It
can't trade there. Robinhood has no paper account, so its order tools would place real orders
in your Robinhood agentic account without opentrader's risk checks or journal. They stay
hidden until opentrader can trade live per account. If you turn `read_only` off anyway, every
tool asks before each call, and Robinhood's own "Trade approvals" setting is a second check
worth keeping on. The sign-in page comes back to `http://127.0.0.1:8769/callback`; set
`oauth_port` if that port is taken.

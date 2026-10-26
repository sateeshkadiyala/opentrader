# opentrader-hosted

Host [opentrader](https://github.com/sateeshkadiyala/opentrader) for several customers on
one server. Groundwork, not a finished product: read "What it doesn't do yet" below first.
Before you host anyone, read [OPERATING.md](OPERATING.md) on market data, broker terms,
securities rules and running it.

**One process per customer.** opentrader stays single-user. Each customer gets their own
`opentrader ui` process (an instance) with their own `OPENTRADER_HOME`: journal, risk.toml,
automation, playbooks, chats, sign-in and encrypted secrets. A gateway in front signs
customers in and passes each one's requests to their own instance, and nowhere else.

```shell
uv run opentrader-hosted user add alice --public-url https://trade.example.com
uv run opentrader-hosted serve --host 127.0.0.1 --behind-proxy --public-url https://trade.example.com
```

`user add` prints a one-time setup link (it lasts 3 days). Alice opens it, picks a password
and adds a two-factor code to her authenticator app; one code is checked before anything is
saved. Then she signs in at the gateway, her desk starts, and from there it is the web UI as
on your own server. There is no public sign-up.

## The operator's commands

| Command | What it does |
| --- | --- |
| `user add NAME [--allow-live]` | A customer, their folder and key, and their setup link |
| `user invite NAME` | A new setup link (a lost phone or password); the old sign-in works until it's used |
| `user list` | Each customer: invited, active or disabled, paper only or live allowed, running or not |
| `user disable NAME` / `user enable NAME` | Disable signs them out everywhere and stops their desk; files are kept |
| `user live NAME on\|off` | Whether live trading may be turned on for them |
| `user remove NAME --keep-data\|--delete-data` | Off the roster, after typing the name. Keep moves their home and key to `removed/` |
| `exec NAME -- ARGS` | `opentrader ARGS` as that customer: `connect alpaca:paper`, `doctor`, `live enable` |
| `serve [-- UI FLAGS]` | The gateway. Flags after `--` go to every `opentrader ui`, such as `--model` |

Every command takes `--root` (env `OPENTRADER_HOSTED_ROOT`, default `~/.opentrader-hosted`).
Names are 1 to 32 lower-case letters, digits and `-`, starting with a letter.

## What's where

```text
ROOT/                 0700
  customers.json      the roster (0600); invites only as their SHA-256
  homes/NAME/         the customer's OPENTRADER_HOME (0700)
  keys/NAME.key       their secrets-file key (0600, random); --keys (env OPENTRADER_HOSTED_KEYS) moves them
  run/NAME.sock       their instance's socket (0600, in a 0700 folder); --run-dir if ROOT is long
  usage.toml          model usage caps for every instance; usage/NAME.toml for one customer
  logs/NAME.log       what their instance prints
  gateway.jsonl       sign-ins, refusals and setups: names and addresses only
```

## How customers are kept apart

- **Their own process and files.** An instance is started with only its own home, journal and
  key file, and none of the gateway's environment but `PATH`, locale, `TZ`, CA files and the
  model keys (`ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, `OLLAMA_API_URL`) and your OAuth app
  (`OPENTRADER_*_OAUTH_CLIENT_ID` and `_SECRET`); `--pass-env NAME` adds one, never an
  `OPENTRADER_` one. Your own broker keys or journal never reach a customer.
- **Their own key.** Each customer's `secrets.json` is encrypted under their own random key;
  another customer's key is a "wrong key" error, never their secrets.
- **Unreachable but through the gateway.** An instance listens only on a unix socket in a
  0700 folder, and answers only requests that carry the random secret it was started with.
- **The cookie can't be bent.** It holds the customer's name and a session id, and the id is
  looked up only in that customer's own sessions. Headers a browser sends under the gateway's
  own names (`X-Opentrader-*`), `X-Forwarded-*` and `__Host-` cookies are dropped before a
  request is passed on; the instance gets the address the gateway saw and the session's CSRF
  token from the gateway alone.
- **Sign-in is remote mode's**, the same code: scrypt passwords, TOTP codes good once, five
  failures from an address (counted across every customer, and not cleared by signing in to
  your own desk) lock it out for 15 minutes, and an unknown or disabled name is turned away
  exactly like a wrong password.

## Paper only, unless you opt a customer in

Instances run with `OPENTRADER_PAPER_ONLY=1`: `opentrader live enable` refuses, an account
turned on before counts as off, and the order gate blocks every live order. `user add
--allow-live` or `user live NAME on` lifts that for one customer; live trading is then still
off until `opentrader-hosted exec NAME -- live enable <ref>` (the account number typed, as
ever), and every live approval in the browser wants the customer's fresh two-factor code.

## Connect with Alpaca

Customers connect their own Alpaca account from **Settings, Connectors** through your OAuth
app: register `https://<public URL>/settings/connectors/callback` as its redirect URI and give
the gateway `OPENTRADER_ALPACA_OAUTH_CLIENT_ID` and `OPENTRADER_ALPACA_OAUTH_CLIENT_SECRET`
(every instance gets them; see docs/self-hosting.md). Every customer comes back to that same
address, on a redirect from Alpaca that doesn't carry the gateway's SameSite=Strict cookie. So
when a customer's own desk starts a sign-in, the gateway gives that browser a one-time cookie
for its way back (SameSite=Lax, ten minutes, that sign-in's `state` only), and passes the
callback to that customer's desk only. Or connect keys for them with `exec NAME -- connect ...`.

## TLS

As for `opentrader ui` on your own server, plain HTTP is never served: give `--tls-cert` and
`--tls-key`, or put a TLS proxy in front with `--behind-proxy --public-url https://...`
(`--trusted-proxy` for its address). `deploy/docker-compose.hosted.yml` puts Caddy in front.

## What it doesn't do yet

- Instances run as the gateway's OS user. Customers can't run code, but for defence in depth a
  real deployment should give each its own user or container.
- A desk starts at its customer's first sign-in and its signal loop runs only while it does;
  `--idle-minutes` stops idle desks, so leave it at 0 if customers rely on scheduled jobs.
- No billing, quotas, email of invites, password reset by the customer, or admin web page.

# Running it on a server

## Run it on your own server

> **This puts your trading desk on the internet.** Anyone who gets your password and your
> phone's codes can place orders. Run it on a **paper account first**, for weeks. The safer
> way to reach it from your phone is to keep it off the public internet entirely: a firewall
> that lets only your own addresses in, or a VPN such as [Tailscale](https://tailscale.com)
> or WireGuard, with the UI listening on the VPN address. If you do turn on live trading,
> keep its caps low (`opentrader live enable --max-order 500 --max-orders-per-day 3`).

`opentrader ui` can run on a VPS or a home server, for one person: you. It is not
multi-user. Any address but 127.0.0.1 is remote mode, and it refuses to start unless both:

- **a login is set up**: `opentrader ui login setup` makes one user with a password (typed
  twice, hidden) and two-factor codes from an authenticator app (it prints an `otpauth://`
  link and the key, and a QR code if `qrencode` is installed, then checks one code before
  saving anything);
- **the connection is encrypted**: either the UI serves TLS itself (`--tls-cert` and
  `--tls-key`), or a TLS proxy such as Caddy is in front (`--behind-proxy --public-url
  https://...`). Plain HTTP on a public interface is never served.

```shell
opentrader ui login setup                 # username, password, then a code to check
opentrader ui login show                  # who, where it's kept; never a secret
opentrader ui --host 0.0.0.0 --tls-cert cert.pem --tls-key key.pem \
    --allowed-host trade.example.com:8700        # TLS here, https://trade.example.com:8700
opentrader ui --host 127.0.0.1 --behind-proxy --public-url https://trade.example.com
opentrader ui login reset                 # delete it; every session is signed out
```

What changes on a server:

- **Signing in** is the username, the password and a code. The key link is off. Five wrong
  tries from one address (for IPv6, one /64) lock it out for 15 minutes, and many failures
  from everywhere slow every attempt; sign-ins and lockouts go in the journal (`ui_login`, `ui_login_failed`),
  never with the password or the code. Each code works once.
- **Sessions** last 12 hours unused, or 7 days in all, in a `Secure; HttpOnly;
  SameSite=Strict` cookie for that host and port. Settings has Sign out and **Sign out
  everywhere**. Signing in always makes a new session.
- **Real money wants a fresh code.** Approving a live order (in the inbox, on the order
  ticket, Close, or in the chat), approving a tool call the chat asks about, and loosening a
  risk limit or an MCP tool's tier each need a code typed on the card, on top of the Real
  money box; so do Resume trading and cancelling a live order (it may be a stop). Halting
  needs no code, and paper approvals need only the session. The live rules don't change: live trading
  is turned on only in the terminal, with the account number typed; standing rules,
  unattended runs and Telegram taps never place a live order.
- **Only your names.** The UI answers only to the host in `--public-url`, the address it
  listens on, and any `--allowed-host`. Behind a proxy it takes requests only from
  `--trusted-proxy` (default 127.0.0.1; a network wider than /16, or /48 for IPv6, is
  refused), and reads `X-Forwarded-For` and `-Proto` only from there. It serves at most 64
  connections at once, and a TLS handshake or a request that takes over 10 or 15 seconds is
  hung up on. Every form carries a CSRF token, cross-site posts are refused, and pages are sent
  with HSTS and the same strict Content-Security-Policy.
- **Saved keys without a keychain.** A server usually has no OS keychain, so keys go to an
  encrypted file, `secrets.json` (0600), instead: set `OPENTRADER_SECRETS=file` (it's picked
  on its own when no keychain works) and the key in `OPENTRADER_SECRETS_KEY` or a file named
  by `OPENTRADER_SECRETS_KEY_FILE` (`openssl rand -base64 32`; a key file anyone on the
  machine can read is refused, its group may). Keep the key off the disk the data is on: the
  doctor fails a key file inside `OPENTRADER_HOME`. `opentrader connect` and every connector work the same; nothing is ever written
  unencrypted, and a wrong key is an error, not an empty store. The UI's two-factor secret is
  kept there too (or in the keychain), apart from the password's scrypt hash in
  `ui-login.json` (0600).
- **`OPENTRADER_HOME`** moves every file (journal, risk.toml, login, secrets, chats) to one
  folder, such as a Docker volume.

`opentrader doctor` checks a server setup too: the login, its two-factor secret, the
permissions of `ui-login.json` and `secrets.json`, the secrets key, the TLS certificate (it
fails within 14 days of expiry) and that the public URL is https. Pass the same `--host`,
`--tls-cert`, `--behind-proxy` and `--public-url` as `ui`, or set `OPENTRADER_UI_HOST`,
`OPENTRADER_TLS_CERT`, `OPENTRADER_TLS_KEY`, `OPENTRADER_BEHIND_PROXY=1` and
`OPENTRADER_PUBLIC_URL`, which `ui` reads too.

**Docker with Caddy.** The `Dockerfile` builds an image (Python slim, uv, a non-root user,
`/data` as `OPENTRADER_HOME`) that runs `opentrader ui --host 0.0.0.0 --behind-proxy`, and
[`deploy/docker-compose.yml`](../deploy/docker-compose.yml) puts Caddy in front for TLS (it gets
the certificate itself; see [`deploy/Caddyfile`](../deploy/Caddyfile)). Only Caddy publishes
ports, and the UI trusts only Caddy's fixed address:

```shell
cd deploy
echo "OPENTRADER_DOMAIN=trade.example.com" > .env
mkdir -p secrets && openssl rand -base64 32 > secrets/opentrader_secrets_key
sudo chown 10001:10001 secrets/opentrader_secrets_key && sudo chmod 400 secrets/opentrader_secrets_key
docker compose run --rm opentrader ui login setup
docker compose run --rm opentrader connect alpaca:paper
docker compose up -d
```

The model: a hosted one needs only its key in the environment (`ANTHROPIC_API_KEY` in
`deploy/.env`). For Ollama, `OLLAMA_API_URL` says where it runs: the compose file points it at
the Docker host (`http://host.docker.internal:11434`; Ollama there must listen beyond
localhost, so firewall port 11434), or at an `ollama` service you uncomment in the file.

**systemd.** [`deploy/opentrader.service`](../deploy/opentrader.service) runs the UI as its own
user on 127.0.0.1 behind a Caddy on the same machine, with its files in
`/var/lib/opentrader`; its comments list the setup commands.

## Model usage and monthly caps

Every model call is recorded in the journal as a `model_usage` event: the model, the input and
output tokens, and where it came from (`chat`, `signal`, `job`, `team:<role>`, `reviewer` or
`doctor`). Providers that don't report token counts (Ollama often doesn't) are recorded as
unknown rather than estimated; they count as calls but not toward a cap. `opentrader usage`
shows this month, by model and by surface, with the cap and what's left of it:

```text
model usage in October 2026 (New York time)
  1,234,560 tokens (1,100,000 in, 134,560 out), 312 calls
  cap 5,000,000 tokens: 3,765,440 left (24% used)
by model
  anthropic:claude-sonnet-5-5: 1,234,560 tokens (1,100,000 in, 134,560 out), 300 calls, about $5.32
  ollama:qwen3:8b: 0 tokens (0 in, 0 out), 12 calls, 12 with no token count from the provider
by surface
  chat: 900,000 tokens (800,000 in, 100,000 out), 200 calls
  signal: 334,560 tokens (300,000 in, 34,560 out), 112 calls, 12 with no token count from the provider
```

Caps live in `~/.opentrader/usage.toml` (`OPENTRADER_USAGE` moves it), a file of its own
next to risk.toml, so whoever hosts opentrader can own it while the user keeps editing their
risk limits. No file means no caps:

```toml
monthly_tokens = 5_000_000     # every model together; 0 or left out: no cap
warn_pct = 80                  # warn once a cap is this far used; 0: no warning

[models."anthropic:claude-sonnet-5-5"]
monthly_tokens = 2_000_000     # this model's own cap (optional)
input_per_million = 3.00       # dollars, for the estimated cost (optional)
output_per_million = 15.00
```

Months are calendar months in New York time. Once a cap is reached, new model calls are
refused until the next month or until the cap is raised (the file is read again when it
changes): the chat says so, a signal is skipped and recorded as skipped (retry it from Signals
once the cap allows), a scheduled job fails with the reason, and a team's specialist can't
answer. The reviewer is never let through: in block mode a refused review counts as a reject,
so the order is blocked; in advise mode it is unavailable, so a human decides and no standing
rule approves it. A file that can't be read (a typo, no permission to it) refuses every call
until it is fixed; only a missing file means no caps. A call already under way finishes, so a
month can end slightly past its cap. Each cap journals `usage_warning` once a month when it
passes `warn_pct`, and `usage_cap_reached` when it is reached (a cap raised during the month
is a new cap, and says both again); both go out as the `usage` alert. `opentrader doctor` shows the month's use too, and its own model calls count under
`doctor`; when the caps can't be read it skips them.

The usage lives in the journal, so every process on it (`opentrader ui`, its signal loop, a
terminal chat) counts toward the same month; with `--journal ""` only that session is counted.
With `OPENTRADER_HOSTED=1` (one instance per customer, each with its own `OPENTRADER_HOME`),
the web UI shows the caps but can't change them, and the refusal says to ask the provider
(without showing where the provider keeps the file, or what is wrong with it).

## Hosting it for several customers

`opentrader ui` on a server is for one person. To host opentrader for several customers,
[`packages/opentrader-hosted`](../packages/opentrader-hosted) runs **one opentrader process per
customer**, each with its own `OPENTRADER_HOME` (journal, risk.toml, automation, playbooks,
chats, sign-in and encrypted secrets), behind a gateway that signs customers in and passes each
one's requests to their own process and nowhere else. It is groundwork: read its README for
what it doesn't do yet, and [OPERATING.md](../packages/opentrader-hosted/OPERATING.md) for what to
settle before hosting anyone (market data licences, broker terms, securities rules).

```shell
uv run opentrader-hosted user add alice --public-url https://trade.example.com   # prints a setup link
uv run opentrader-hosted serve --host 127.0.0.1 --behind-proxy --public-url https://trade.example.com
uv run opentrader-hosted user list                 # invited, active or disabled; running or not
uv run opentrader-hosted exec alice -- connect alpaca:paper   # opentrader as that customer
uv run opentrader-hosted user disable alice        # signs her out and stops her desk
uv run opentrader-hosted user remove alice --keep-data
```

- **Invite only.** `user add` prints a one-time link (it lasts 3 days); the customer picks a
  password and adds a two-factor code, checked before anything is saved. Sign-in, sessions,
  lockouts and CSRF are the ones above, with failed tries counted by address across every
  customer.
- **Kept apart.** Each process gets only its own folder (0700), its own secrets key (one per
  customer, kept outside their folder) and none of the gateway's environment but the model
  keys and the OAuth app for Connect with Alpaca; it listens on a unix socket only the gateway can open, with a secret of its own. The
  gateway drops any `X-Forwarded-*` or `X-Opentrader-*` header a browser sends.
- **Paper only.** Customers' processes run with `OPENTRADER_PAPER_ONLY=1`: `opentrader live
  enable` refuses and every live order is blocked. `user add --allow-live` (or `user live NAME
  on`) lifts that for one customer; live trading is then turned on as ever, and each live
  approval still wants the customer's fresh code.
- **https only**, by the same rules as above. `deploy/docker-compose.hosted.yml` and
  `deploy/opentrader-hosted.service` put it behind the same Caddyfile.

Nothing changes for `opentrader ui` itself unless the gateway starts it.

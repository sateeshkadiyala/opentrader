# Before you host opentrader for other people

The code in this package keeps customers apart and keeps them on paper. Whether you may run it
as a service is a different question, and the code can't answer it. This page lists what to
settle first. **It is not legal advice.** The rules depend on your country, on what you charge
for, and on what the service does for each customer. Treat each section as a set of questions
for a securities lawyer and for your data and broker vendors, and get the answers in writing.

## 1. Market data

Every quote a customer sees, and every price the risk checks use, comes from a data feed.
Data that is free for your own use is usually not free to show to other people.

- **Yahoo Finance (`yfinance`, the default feed).** It is an unofficial library over Yahoo's
  website. Yahoo's terms allow personal use only, and it can break or be blocked without
  notice. Don't run a customer service on it. Give every hosted customer a licensed feed
  instead: their broker's own data, which opentrader already uses when a customer trades on
  Alpaca or IBKR, or a data vendor you hold a redistribution licence with.
- **The broker's own data.** When each customer connects their own Alpaca or IBKR account,
  the data comes under that customer's own agreement with the broker. Ask the broker whether
  showing it through your service is covered. Ask which feed it is (for example, IEX only or
  the full consolidated tape) and whether it may be shown to customers in real time.
- **Real-time US exchange data that you supply yourself.** The exchanges charge per viewer,
  with different fees for non-professional and professional subscribers, and they require
  usage reporting and audits. Delayed data (15 minutes or more) is cheaper but not always
  free. Budget for this before pricing the service.
- **Crypto and options data** come with their own terms (for example, OPRA for US options).

## 2. Brokers

- **Customers' own accounts.** Each customer should connect their own account (Connect with
  Alpaca, or their own keys through `opentrader-hosted exec NAME -- connect ...`). Never trade
  for customers through one account of yours.
- **Third-party app terms.** Registering an OAuth app at Alpaca makes you a third-party app
  under its terms. Read what those terms require from you (security, privacy policy,
  branding, support) and whether a paid service needs a separate agreement, such as Alpaca's
  Broker API.
- **Other brokers.** IBKR and Schwab have their own rules for third-party software that places
  orders for their clients. Check them before offering those connectors to customers.

## 3. Securities rules (United States)

These are the questions to bring to a lawyer. The answers decide which features you may turn
on for customers.

- **Investment adviser.** Does the service give personalized advice for pay? Examples are the
  agent sizing a trade for a customer's account, or a desk recommending what to buy.
  Personalized advice can require registering as an investment adviser with the SEC or a
  state. Advice that is general and impersonal may fall under exclusions such as the
  publisher's exclusion. A trading agent that knows each customer's positions is close to the
  line, so ask about it directly.
- **Discretion.** Standing rules approve orders with no click from the customer, and the
  signal loop proposes orders unattended. Is that discretionary authority over customer
  accounts, and what does that need?
- **Relayed group signals.** Customers can feed in Telegram and Discord signals, which come
  from strangers. Who is responsible for a trade made on one?
- **Broker-dealer.** opentrader sends orders to the customer's own broker and never holds
  money or routes orders itself. Check that nothing you add changes that, such as pooled
  accounts or payment for order flow.
- **Marketing.** Performance claims, paper challenge results and testimonials are regulated
  when an adviser makes them.
- **Outside the US**, ask the same questions under that country's rules. Some countries
  license any service that recommends trades to the public.

Until you have answers, keep customers **paper-only**, which is the default. `user live NAME
on` is the switch that changes it, one customer at a time.

## 4. Customers' data and money

- **Privacy.** You hold customers' trades, positions, chats and broker sign-ins. You need a
  privacy policy, a way for a customer to get their data and to delete it (`user remove NAME
  --delete-data`), and a plan for a breach.
- **Model providers.** Chats and positions go to the model provider you configure. Say so in
  your privacy policy, and check the provider's terms on data retention and on using it for
  training.
- **Terms of service.** Your terms should say that opentrader makes no promise of returns,
  that the customer approves their own trades, and that trading carries risk.
- **Costs.** The model key is shared, so set a cap in `usage.toml` for every customer (see the
  "Model usage and monthly caps" in docs/self-hosting.md), or in `usage/NAME.toml` for one customer.
  Adding or deleting a `usage/NAME.toml` restarts that customer's desk within a minute, on
  the file that applies now. Price the service so the cap covers the model, data and hosting.

## 5. Running it

- **One OS user or container per customer.** Today every instance runs as the operator's user,
  so isolation relies on customers being unable to run code on the server. Before real
  customers, give each instance its own OS user or container.
- **TLS** always, as `serve` enforces. Put a reverse proxy such as Caddy in front (see
  `deploy/docker-compose.hosted.yml`).
- **Backups** of the customer root, encrypted, with a restore you have tested. The customer
  keys live outside each customer's home, so back them up separately and store them apart
  from the data.
- **Updates.** Watch this repository for security fixes and restart instances after updating.
- **Monitoring.** Watch disk use, model spend, and failed sign-ins. The gateway logs failed
  sign-ins as `ui_login_failed` in `gateway.jsonl`.
- **Start small.** Begin with a few people you know, on paper, with low caps. Get the legal
  answers above before you charge anyone or turn on live trading.

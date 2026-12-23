# Options and crypto

## Options

Options are off until you allow them in `~/.opentrader/risk.toml`:

```toml
asset_classes = ["equity", "option"]
max_options_pct = 10            # long option premium held, as % of equity (cap 100)
option_price_band_pct = 20      # limit distance from the bid/ask midpoint (cap 50)
allow_covered_options = true    # write covered calls and cash-secured puts
allow_same_day_expiry = false   # open positions in contracts that expire today
```

Then ask the agent things like "show me NVDA calls for next month" or "sell a covered call on
my AAPL". To look at a chain yourself:

```shell
opentrader options AAPL                      # the nearest expiry, 8 strikes a side
opentrader options AAPL --expiry 2027-01-15 --right put --strikes 12
```

Contracts are named by OCC symbol, such as `AAPL261120C00190000` (AAPL, Nov 20 2026, call,
strike 190). Prices are per share and a contract is 100 shares, so a 2.50 ask costs $250.
Option orders always carry a limit price and go out as day orders, and every one asks you;
standing rules never approve them. On top of the usual checks:

- A bought option can expire worthless, so its whole premium counts against
  `max_risk_per_trade_pct`, and all long premium together against `max_options_pct`.
- Selling to open is allowed only covered. A call needs 100 shares a contract that no other
  call covers, and a put needs strike x 100 of buying power. Naked options are refused.
- A closing order can't be bigger than the position, so it never flips long to short.
- Expired contracts are refused. Contracts expiring today can be closed, but not opened
  unless `allow_same_day_expiry` is on.
- Allow and block lists apply to the underlying stock.

Chains come from Yahoo Finance or from Alpaca's options data (the free plan's feed is
delayed). On Alpaca, your account's options level also applies, and Alpaca handles exercise
and assignment.

### At expiry

On the paper simulator, a contract you still hold after the close on its expiry date (4 p.m.
New York time, 1 p.m. on an early-close day) is settled the next time the account is read,
against the stock's close that day (its daily bar; the last price when the feed has none).
It follows OCC's rule: a contract $0.01 or more in the money is exercised, anything less
expires worthless. There is no setting to stop it, so close a contract before the bell if
you don't want the shares: after it, the paper broker takes no orders on the contract.

| Held at expiry, in the money | What happens |
| --- | --- |
| a call you bought | exercised: 100 shares a contract bought at the strike |
| a put you bought | exercised: 100 shares a contract sold at the strike |
| a call you wrote (covered) | assigned: the shares are called away at the strike |
| a put you wrote (cash-secured) | assigned: 100 shares a contract bought at the strike |

Each leg of a spread settles on its own, shares bought first, so a vertical that ends in the
money on both legs nets out: a 190/200 call spread with the stock at 205 buys 100 at 190 and
delivers them at 200. The paper broker never sells short, so a put exercised without the
shares, or a written call whose shares aren't there (a spread's short leg left uncovered when
the long one ended out of the money), settles in cash at its intrinsic value instead; so does
everything on a stock whose shares the cash can't pay for (cash set aside for puts and spreads
you still hold doesn't count). Each contract settled is journaled
as `option_exercise`, `option_assignment` or `option_expired`, with the fills, and shown on
the desk and in the journal ("AAPL 190 call exercised: bought 100 AAPL at 190"); the
`expiries` alert sends it. Results score an exercised or assigned contract at its intrinsic
value at expiry (its premium included) and start the shares from the stock's price then, so
the two trades add up to the cash that moved and a challenge sees no loss on the day.

A real broker may differ. Brokers can exercise or let a contract lapse on their own terms
(a "do not exercise" request, a long call your account can't pay for, an early assignment
before expiry, a short call that leaves you short the stock), and settle the next business
day. On Alpaca, exercise and assignment happen at Alpaca and arrive as account activities.
opentrader reads them (every few minutes, the last 10 days) for the contracts it opened, and
journals them like the paper simulator does, so the desk, journal, results and the `expiries`
alert show them. Results close the contract at nothing and start the shares at the strike,
since Alpaca reports no settlement price; the total is the same cash. The broker's positions
and cash are always right.

After an exercise or assignment moves shares, opentrader checks the stops on them. If the
shares are all gone (a covered call assigned, say), it cancels their stops, which would
otherwise sell shares you no longer hold and could leave you short. If stops would sell more
than is left, or shares arrived with no stop, it says so in an `expiries` alert and leaves
the stops to you.

### Spreads

A vertical spread or an iron condor is one ticket: every leg fills together at one net price,
or none does. Ask the agent things like "buy the AAPL Nov 190/200 call spread for 1.60" or
"sell a 170/180/200/210 iron condor for at least 2.20"; it uses `propose_option_spread` with
the contracts bought, the contracts sold, how many spreads and the net price.

- A vertical is a call bought and a call sold (or two puts), same expiry, different strikes,
  one contract each. Buying the dearer leg (the lower call, the higher put) is a debit spread,
  which can lose the debit: 1.60 on a 190/200 call spread is $160 a spread. Otherwise it is a
  credit spread, which can lose the width less the credit: 10 - 1.70 = $830 a spread.
- An iron condor sells a put spread below a call spread for a credit. It can lose the wider
  wing less the credit, since the price can end past one wing only.
- To close one, propose the same contracts the other way round: a debit spread closes for a
  credit, an iron condor as a reverse iron condor for a debit. A spread opens every leg or
  closes every leg; one that would do some of each is refused.

The checks treat a spread by what it can lose: its max loss counts against
`max_risk_per_trade_pct`, `max_order_notional`, `max_position_pct`, buying power and, with
spreads held or open, `max_options_pct`. The net limit is checked against the legs' mid
prices netted, within `option_price_band_pct`. Each short leg is covered by the order's own
long leg, so a spread needs no shares or cash-secured strike and `allow_covered_options` doesn't
apply to it. Once filled, the legs are positions of their own, and a long leg that covers a
short one can't be sold alone unless shares (for a call) or cash (for a put) would cover the
short. Closing a spread skips the sizing checks, as any order that only reduces does.

The ticket, the inbox and notifications show the legs, the net debit or credit, and the max
loss and gain at expiry. Results score each leg as its own contract, so the legs' P&L add up
to the spread's. The paper simulator fills a spread when the legs' quotes reach the net limit
(legs bought at the ask, sold at the bid), at the limit, and sets aside only what a credit
spread can lose. Alpaca takes spreads as one multi-leg order (it needs options level 3 on your
account). The Schwab and Interactive Brokers connectors don't take spreads yet, so the checks
block them there.

## Crypto

Crypto is off until you allow it in `~/.opentrader/risk.toml`:

```toml
asset_classes = ["equity", "crypto"]
max_crypto_pct = 10             # all crypto held plus open buys, as % of equity (cap 100)
crypto_stop_limit_pct = 2       # a crypto stop's limit, this far below the stop (more than 0, at most 25)
```

Then ask for "buy $500 of bitcoin" or "what's ETH doing this week?". Pairs are named
`BTC/USD` (or `BTC-USD`); a bare `BTC` is a stock ticker (a bitcoin fund), so it stays one.
Only US dollar pairs trade. It works on the paper simulator and on Alpaca paper, with quotes
from Yahoo Finance or Alpaca's crypto data, which is free.

- **Any time of day.** Crypto never closes, so `market_hours_only` doesn't apply to it and
  the quote-age check runs around the clock.
- **Fractions.** Quantities can be fractions of a coin, such as 0.015. `get_risk_limits`
  gives `max_quantity` cut to 6 decimals.
- **Cash only.** Crypto can't be bought on margin or sold short.
- **Market and limit orders**, as good-till-canceled orders, and stop-losses (below).
- **You always approve.** Standing rules never approve crypto.

### Crypto stop-losses

Brokers take no plain stop orders and no brackets for crypto, so a crypto stop is a
**stop-limit sell**: once the price falls to the stop, a sell limit `crypto_stop_limit_pct`
(2% by default) below it is placed. It sells at that limit or better. **In a fast drop past
the limit it may not fill, and the coins stay unsold**, resting as a limit order until the
price comes back. A wider gap fills more often but can sell lower.

- **On coins you hold**: ask the agent for a stop ("protect my bitcoin with a stop at
  57,000"), or use Add stop under Position on the pair's page in the web UI. A stop at 57,000
  goes in as a stop-limit with its limit at 55,860.
- **On a buy**: give it a stop-loss, in the chat or on the pair's order ticket. The buy goes
  first, alone. Once it has filled, opentrader places the stop-limit sell for the coins it
  bought, linked to the buy in the journal, with no second approval: you approved the buy
  with its stop. A partly filled buy waits until it is done filling. A buy that rests (a
  limit) gets its stop when opentrader next sees it filled: `opentrader run` checks each
  minute while a stop waits, and a chat checks after every turn. The stop is placed once,
  even across restarts. If it can't be placed (the broker refuses it or can't be reached),
  the journal says so, the Desk shows "has no stop" with an Add stop button, and destinations
  in `[[notify]]` that take `failures` get an alert. It is never tried again on its own, so it
  can't end up placed twice.
- **Sizing measures to the limit.** `max_risk_per_trade_pct` (and `max_loss_at_stop` in
  `get_risk_limits`) counts the loss down to the stop-limit's limit, the worst it fills at,
  so `require_stop_loss` (the swing playbook) now takes crypto buys that carry a stop-loss.
- **No take-profit on crypto.** With no one-cancels-other orders, a target and a stop would
  each hold the same coins. Sell at your target later with a limit order.
- A playbook can widen `crypto_stop_limit_pct`, never narrow it.

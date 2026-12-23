# Challenges and backtests

## Paper challenges

A challenge is a goal on your paper account with rules to reach it by, so you can practise a
playbook before real money is on the line:

```bash
opentrader challenge start october-swing --goal 5 --days 30 --max-drawdown 5 --max-risk 2 --playbook swing
opentrader challenge          # how the running one stands
opentrader challenge list     # every challenge and how it went
```

The defaults are +5% in 30 days, at most a 5% fall from the account's high, at most 2% of the
starting equity risked on one trade (entry to stop-loss, to a crypto stop-limit's limit, an
option's whole premium, or the whole cost of a buy with no stop), and a stop-loss on every
stock buy (a crypto buy without one isn't a break, but its whole cost counts as its risk)
(`--no-stop` drops that rule; a limit of 0 drops the others). A written put risks its strike
less the premium; a written call needs the shares to cover it.
`--playbook` makes every buy go through that playbook. Breaking a rule or falling past the
drawdown limit fails the challenge at once, the way funded-trader challenges work; reaching
the goal by the end passes it, and ending short misses it. `opentrader challenge stop NAME`
ends one early; a stopped challenge shows as stopped, never passed.

Only trades opened during the challenge count, and it is scored from the journal: the closed
trades, the daily equity snapshots and, while it runs, the paper account's equity now. In the
web UI it lives under Results → Challenges, with a progress bar, the rules and any breaks, a
form to start one and the past ones. The agent can read it with its `get_challenge` tool, so
it knows the rules it is trading under. Challenges are for paper accounts only.

## Backtesting

Test a strategy on daily history before trusting it with an order. A backtest sizes every
trade with your own risk limits (risk.toml, tightened by `--playbook`), fills at the next
day's open with 5 bps slippage, and counts a day that touches both the stop and the target
as the stop.

```shell
opentrader backtest list                          # strategies and their settings
opentrader backtest breakout AAPL MSFT NVDA --start 2022-01-01
opentrader backtest sma-cross SPY --set fast=10 --set slow=30 --playbook swing --save
```

Built in: `sma-cross` (moving average crossover), `breakout` (close above the 20-day high)
and `rsi-dip` (oversold dips above the 200-day average). Each sets its stop from the
average true range. `--end`, `--equity`, `--slippage-bps` and `--fee` (per order) change the
test's last day, starting money and costs.

`signals` replays the calls your journal received from TradingView, Telegram, Discord or by
hand, so you can see how following a group would have gone:

```shell
opentrader backtest signals --source telegram --author some_trader
opentrader backtest signals --signals-file calls.csv   # date,symbol,side,entry,stop,target
```

A call made before the 9:30 New York open is tried that day, a later one from the next day.
An entry price waits up to 3 days as a limit (`--set entry_days=5`). Calls without an entry
buy at the open.

The report shows the return against buy and hold, the yearly rate, max drawdown, Sharpe,
win rate, profit factor, average R, and which limit set each size. The web UI has a
Backtest page with the equity curve and saved runs, and the agent has a `backtest` tool,
so you can ask "how would a breakout strategy have done on NVDA since 2023?" It is history,
not a forecast: daily bars can't show intraday order, and the daily loss and order count
limits aren't simulated.

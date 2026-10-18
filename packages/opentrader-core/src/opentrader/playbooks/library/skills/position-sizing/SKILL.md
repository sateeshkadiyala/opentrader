---
name: position-sizing
description: Size a stock position from the account, an entry and a stop, risking a fixed share of equity
---

# Position sizing

Use this when the user asks how many shares to buy, or before proposing any new position.

1. Get the account with `get_account` and use its `equity`. Do not guess it.
2. Agree the entry and the stop with the user. The stop is where the trade idea is wrong,
   not a round number of dollars. If there is no stop, ask for one before sizing.
3. Use the user's risk per trade. If they have not said, use 1% of equity and say so.
4. Call `position_size` with the equity, risk percent, entry and stop.
5. Call `get_risk_limits` with the symbol and the stop (and the limit price for a limit
   buy). Its `buy.max_shares` is the most the risk checks will pass, priced the way they
   price it (the live ask for a market buy, which can be far from the last trade outside
   market hours). Buy the smaller of that and the `position_size` result.
6. Report the shares, the dollar risk if the stop is hit, and the position's share of equity.
   If a limit cut the size, say which one (`buy.limited_by`).

Round shares down, never up. Sizing is arithmetic, not advice: it says how much, not whether.

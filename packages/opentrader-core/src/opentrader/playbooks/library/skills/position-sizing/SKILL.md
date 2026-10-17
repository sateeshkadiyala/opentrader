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
5. Check the result against the account:
   - If the position's value is more than a quarter of equity, say that the stop is too
     tight for the size, and offer a smaller risk percent or a wider stop.
   - If it is more than the buying power, size down to what the account can pay for.
6. Report the shares, the dollar risk if the stop is hit, and the position's share of equity.
   The risk checks block a buy whose stop-loss would lose more than the account's
   `max_risk_per_trade_pct` (2% unless the user changed it), so stay under it.

Round shares down, never up. Sizing is arithmetic, not advice: it says how much, not whether.

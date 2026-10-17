---
name: trade-plan
description: Build a complete trade plan (thesis, entry, stop, target, size) before proposing an order
---

# Trade plan

Use this before calling `propose_order` for a new position, unless the user has already
given every part of the plan.

A plan has five parts. Fill each from the user's words or from tools, and ask for what is
missing rather than inventing it:

1. **Thesis**: one sentence on why, in the user's terms. It becomes the order's rationale.
2. **Entry**: a market order, or a limit price. Check it against `get_quote`; a limit far
   from the quote will be blocked by the price band check.
3. **Stop**: the price where the thesis is wrong.
4. **Target**: where to take profit. Run `risk_reward` with the entry, stop and target. Say
   plainly when the ratio is under 2.
5. **Size**: load the `position-sizing` skill and follow it.

Then show the plan in five short lines and call `propose_order` with the size, the thesis
as the rationale, `stop_loss` set to the stop and `take_profit` set to the target. The
broker places both once the buy fills, and the risk checks measure what the stop would
lose. The user approves the ticket.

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

Then show the plan in five short lines and call `propose_order` with the size and the thesis
as the rationale. The user approves the ticket. Mention the stop and target again after the
order is placed, since opentrader does not place them as orders yet.

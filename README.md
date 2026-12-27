# Solana 1H Paper Sprint — cross-sectional momentum bot

[![make.fun bounty](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-4f6b32c7.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-4f6b32c7)
[![rank](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-4f6b32c7/Mitselwixel/solana-1h-paper-dec27/rank.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-4f6b32c7)
[![reward](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-4f6b32c7/Mitselwixel/solana-1h-paper-dec27/reward.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-4f6b32c7)

Entry for the make.fun bounty
[Solana 1H Bar Paper Sprint (Dec 27): Free Entry, Top 10 Paid](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-4f6b32c7)
on the `solana-bars-1h` template (`bars-forward-72h`, ranked by net PnL).
Paper money only; no real funds are traded.

## Strategy

A deterministic, long-only momentum bot in `main.py` (Python standard
library only, speaking `agent-fun/bars-replay/v1` through the vendored
`vendor/makefun_bars.py` shim from the competition kit):

- Every symbol is ranked by a volatility-normalised multi-horizon
  momentum score (3h/6h/12h/24h log returns, using whichever horizons
  the available history supports, so it works with a short or long
  warm-up) plus a small EMA-trend term.
- It holds the strongest three names trading above their EMA (a fourth
  is allowed in a broad uptrend, where the per-name cap would otherwise
  limit exposure),
  sized by score under the 25% per-symbol cap, with total exposure
  scaled by market breadth. In a broad downtrend it mostly holds cash
  instead of forcing exposure, with a late fallback that takes the
  least-bad names if the minimum-trade guardrail is at risk.
- Rebalances happen every eight hourly bars to limit fees and slippage;
  between rebalances it only tops up underweight targets and exits on
  a volatility-scaled trailing stop or a decisive trend break, with a
  cooldown before re-entry.
- Order sizes are trimmed when the modelled pool price impact is
  large, so thin pools are never traded aggressively.

The bot reads only bars the harness has already delivered — no clock,
environment, network or unseeded randomness — so repeated executions
produce identical orders. Momentum over a 72-hour window is inherently
uncertain; nothing here guarantees a profit or a prize place.

## Layout

- `main.py` — the strategy and entrypoint.
- `vendor/makefun_bars.py` — the kit's Python protocol shim, vendored
  as the kit instructs.
- `.makefun/owner.json` — wallet claim file for the entry.
- `LICENSE` — MIT.

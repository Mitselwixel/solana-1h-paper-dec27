"""Cross-sectional momentum bot for the make.fun solana-bars-1h template.

Strategy (deterministic, long-only, no lookahead):
  * Rank every symbol by a volatility-normalised multi-horizon momentum
    score (3h/6h/12h/24h log returns, using whichever horizons the
    available history supports, so the bot can act on a short warm-up
    and also on a long one) plus a small EMA-trend term.
  * Hold the strongest three to four names that are above their EMA,
    sized by score under the per-symbol weight cap, with total exposure
    scaled by market breadth (how many symbols are trending up).  In a
    broad downtrend the bot mostly sits in cash instead of forcing
    exposure; a late fallback still takes the least-bad names if the
    minimum-trade guardrail would otherwise be missed.
  * Rebalance every eight bars (fees and slippage punish churn), top up
    underweight targets on the bars in between (sell proceeds only
    settle into cash on the following bar), and exit between
    rebalances only on a volatility-scaled trailing stop or a decisive
    trend break, with a cooldown before re-entry.
  * Order size is trimmed when the modelled pool impact is large, so
    thin pools are never traded aggressively.

Only bars already delivered by the harness are read; nothing here reads
the clock, the environment, the network or any unseeded randomness, so
two executions produce identical orders.
"""

import math
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars  # noqa: E402

# --- strategy constants -------------------------------------------------
HORIZONS = ((3, 0.20), (6, 0.30), (12, 0.30), (24, 0.20))
REBALANCE_EVERY = 8          # scored bars between full rebalances
MAX_NAMES = 3                # concentrated, but never a single bet
MIN_HISTORY = 4              # closes needed before a symbol is scored
SCORE_FLOOR = 0.30           # minimum momentum z-score to be held
WEIGHT_CAP = 0.242           # just under the 25% per-symbol cap
TOPUP_BAND = 0.035           # only trade drifts larger than 3.5% of equity
MIN_TRADE_FRACTION = 0.004   # ignore dust orders below 0.4% of equity
MAX_IMPACT_BPS = 80          # shrink orders whose pool impact exceeds this
BUY_SLIPPAGE_BPS = 400
SELL_SLIPPAGE_BPS = 600
FALLBACK_BAR = 42            # scored bar after which min-trades is enforced
MIN_TRADES_TARGET = 8

# --- mutable run state (reset per process; the harness runs us fresh) ---
closes = {}        # symbol -> [close, ...] in price units, oldest first
last_bar_t = {}    # symbol -> t of the last bar recorded
peaks = {}         # symbol -> highest close since the position was seen
cooldown_until = {}  # symbol -> scored bar before which it is not re-bought
targets = {}       # symbol -> target weight (fraction of equity)
last_rebalance = -10 ** 9
fills_seen = 0
orders_sent = 0
peak_equity = 0


def _record_bars(state, batch):
    for bar in batch.get("bars", []):
        symbol = bar["symbol"]
        if last_bar_t.get(symbol) == bar["t"]:
            continue
        last_bar_t[symbol] = bar["t"]
        scale = 10 ** state.symbols[symbol]["price_scale"]
        closes.setdefault(symbol, []).append(int(bar["c"]) / scale)
        if len(closes[symbol]) > 96:
            del closes[symbol][:-96]


def _volatility(history):
    """Hourly log-return stdev over the recent window, floored/capped."""
    window = history[-25:]
    rets = [math.log(window[i] / window[i - 1]) for i in range(1, len(window))
            if window[i] > 0 and window[i - 1] > 0]
    if len(rets) < 2:
        return 0.004
    mean = sum(rets) / len(rets)
    var = sum((r - mean) ** 2 for r in rets) / len(rets)
    return min(0.03, max(0.0012, math.sqrt(var)))


def _ema(history, span):
    alpha = 2.0 / (span + 1.0)
    value = history[0]
    for price in history[1:]:
        value += alpha * (price - value)
    return value


def _signal(symbol):
    """Momentum score, EMA, volatility for one symbol, or None."""
    history = closes.get(symbol, [])
    if len(history) < MIN_HISTORY or history[-1] <= 0:
        return None
    vol = _volatility(history)
    weighted = 0.0
    weight_sum = 0.0
    for horizon, weight in HORIZONS:
        if len(history) > horizon and history[-1 - horizon] > 0:
            ret = math.log(history[-1] / history[-1 - horizon])
            weighted += weight * ret / (vol * math.sqrt(horizon))
            weight_sum += weight
    if weight_sum == 0:
        return None
    span = min(12, len(history))
    ema = _ema(history[-36:], span)
    trend_z = math.log(history[-1] / ema) / (vol * math.sqrt(max(2.0, span / 2.0)))
    score = weighted / weight_sum + 0.25 * trend_z
    return {"score": score, "ema": ema, "vol": vol, "close": history[-1]}


def _choose_targets(state, signals, scored_bar, force):
    """Pick the names to hold and their target weights."""
    ranked = sorted(signals.items(), key=lambda kv: (-kv[1]["score"], kv[0]))
    breadth = 0.0
    if ranked:
        up = sum(1 for _, s in ranked if s["score"] > 0 and s["close"] >= s["ema"])
        breadth = up / len(ranked)

    # A fourth name is allowed only in a broad uptrend, where the extra
    # exposure (the per-name cap binds at three names) is worth having.
    name_limit = MAX_NAMES + 1 if breadth >= 0.7 else MAX_NAMES
    picked = []
    for symbol, sig in ranked:
        if len(picked) >= name_limit:
            break
        if not force:
            if sig["score"] <= SCORE_FLOOR:
                continue
            if sig["close"] < sig["ema"] * 0.998:
                continue
            if scored_bar < cooldown_until.get(symbol, -1):
                continue
        picked.append((symbol, sig))
    if not picked:
        return {}

    if force:
        exposure = 0.55
    else:
        exposure = min(0.97, max(0.35, 0.30 + 0.65 * breadth))
        mean_score = sum(s["score"] for _, s in picked) / len(picked)
        if mean_score > 0.8:
            exposure = max(exposure, 0.95)
        elif mean_score < 0.25:
            exposure = min(exposure, 0.68)
    # Drawdown brake: after a deep equity fall, run at half exposure.
    if peak_equity > 0 and state.equity < 0.88 * peak_equity:
        exposure = min(exposure, 0.50)

    # Score-proportional weights, iteratively capped per name.
    raw = {sym: 0.60 + max(0.0, sig["score"]) for sym, sig in picked}
    weights = {}
    remaining = exposure
    pool = dict(raw)
    while pool and remaining > 1e-9:
        total = sum(pool.values())
        capped = [s for s in pool if remaining * pool[s] / total > WEIGHT_CAP]
        if not capped:
            for s in pool:
                weights[s] = remaining * pool[s] / total
            break
        for s in capped:
            weights[s] = WEIGHT_CAP
            remaining -= WEIGHT_CAP
            del pool[s]
    return weights


def _exit_orders(state, signals, scored_bar):
    """Trailing-stop / trend-break exits for held positions."""
    orders = []
    exited = set()
    for symbol in sorted(state.positions):
        holding = state.positions[symbol]
        sig = signals.get(symbol)
        if sig is None or holding.qty <= 0:
            continue
        peaks[symbol] = max(peaks.get(symbol, sig["close"]), sig["close"])
        stop_distance = min(0.09, max(0.03, 3.2 * sig["vol"]))
        stopped = sig["close"] < peaks[symbol] * (1.0 - stop_distance)
        broken = sig["score"] < -0.9 and sig["close"] < sig["ema"] * (1.0 - 1.5 * sig["vol"])
        if stopped or broken:
            orders.append({"side": "sell", "symbol": symbol, "qty": holding.qty,
                           "max_slippage_bps": SELL_SLIPPAGE_BPS})
            exited.add(symbol)
            cooldown_until[symbol] = scored_bar + (12 if stopped else 6)
            peaks.pop(symbol, None)
            targets.pop(symbol, None)
    return orders, exited


def _orders_toward_targets(state, exited):
    """Sell overweights / non-targets, buy underweights with free cash."""
    orders = []
    equity = state.equity
    if equity <= 0:
        return orders
    min_trade = max(2_000_000, int(equity * MIN_TRADE_FRACTION))

    for symbol in sorted(state.positions):
        if symbol in exited:
            continue
        holding = state.positions[symbol]
        held_value = state.value(symbol, holding.qty)
        target_value = int(equity * targets.get(symbol, 0.0))
        excess = held_value - target_value
        if excess <= equity * TOPUP_BAND and symbol in targets:
            continue
        if excess < min_trade and symbol in targets:
            continue
        if target_value <= 0 or excess >= held_value * 0.97:
            qty = holding.qty
        else:
            qty = int(holding.qty * excess / held_value) if held_value > 0 else 0
        if qty > 0:
            orders.append({"side": "sell", "symbol": symbol, "qty": qty,
                           "max_slippage_bps": SELL_SLIPPAGE_BPS})

    cash = state.cash
    for symbol in sorted(targets, key=lambda s: (-targets[s], s)):
        if symbol in exited:
            continue
        holding = state.positions.get(symbol)
        held_value = state.value(symbol, holding.qty) if holding else 0
        want = int(equity * targets[symbol]) - held_value
        if want <= equity * TOPUP_BAND or want < min_trade:
            continue
        amount = min(want, int(cash * 0.995), int(state.weight_room(symbol) * 0.99))
        impact = state.impact_bps(symbol, amount) if amount > 0 else None
        if impact is not None and impact > MAX_IMPACT_BPS:
            amount = int(amount * MAX_IMPACT_BPS / impact)
        if amount < min_trade:
            continue
        orders.append({"side": "buy", "symbol": symbol,
                       "notional_quote_units": amount,
                       "max_slippage_bps": BUY_SLIPPAGE_BPS})
        cash -= amount
        if cash < min_trade:
            break
    return orders


def on_batch(state, batch):
    global last_rebalance, fills_seen, orders_sent, peak_equity
    _record_bars(state, batch)
    for fill in batch.get("fills", []):
        if fill.get("status") == "filled" and not str(fill.get("client_id", "")).startswith("_"):
            fills_seen += 1
    if state.warming_up:
        return []
    scored_bar = state.seq - state.warmup_bars
    peak_equity = max(peak_equity, state.equity)

    signals = {}
    for symbol in sorted(state.symbols):
        sig = _signal(symbol)
        if sig is not None:
            signals[symbol] = sig
    if not signals:
        return []

    # Forget peaks of positions that have fully closed.
    for symbol in list(peaks):
        if symbol not in state.positions:
            peaks.pop(symbol, None)

    orders, exited = _exit_orders(state, signals, scored_bar)

    force = (scored_bar >= FALLBACK_BAR
             and fills_seen + orders_sent < MIN_TRADES_TARGET)
    due = scored_bar - last_rebalance >= REBALANCE_EVERY
    if due or (force and not targets):
        new_targets = _choose_targets(state, signals, scored_bar, force)
        # An empty choice in a downtrend is a decision too: stay in cash
        # until the next scheduled rebalance instead of re-checking hourly.
        targets.clear()
        targets.update(new_targets)
        last_rebalance = scored_bar

    orders.extend(_orders_toward_targets(state, exited))
    orders = orders[: state.hello["caps"]["max_orders_per_bar"]]
    orders_sent += len(orders)
    return orders


if __name__ == "__main__":
    makefun_bars.run(on_batch)

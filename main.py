"""Donchian breakout paper bot for hourly Solana bars.

Paper money only; no real funds are traded. The idea is deliberately
plain: an hourly close that clears the highest close of the previous
twelve hours says buyers just paid more than anyone managed all
half-day, so the bot joins that move instead of predicting it. Each
position then rides with a trailing exit -- it is sold when the close
falls under the lowest close of the previous six hours, or when it
gives back four percent from the best close seen since entry,
whichever comes first. A thirty-six hour time stop keeps a stale
breakout from squatting on capital through the whole forward window.

Risk is handled before enthusiasm: at most four positions at once,
each entry spends a fixed slice of equity, never more than the
weight room the harness allows, and the slice is cut down whenever
the pool impact estimate says the order itself would move the price
more than the breakout is worth. Breakouts are ranked by how far the
close cleared the channel, so when several symbols trigger on the
same bar the strongest one gets the capital first.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bars  # noqa: E402

CHANNEL_BARS = 12
EXIT_BARS = 6
MIN_HISTORY = 14
MAX_POSITIONS = 4
ENTRY_EQUITY_BPS = 1_800
TRAILING_GIVEBACK_BPS = 400
TIME_STOP_BARS = 36
MAX_IMPACT_BPS = 45
MAX_SLIPPAGE_BPS = 120
COOLDOWN_BARS = 3
# A close one tick over the channel is noise, not a breakout; the
# dev-window replay showed those entries paying fees for nothing.
MIN_BREAKOUT_BPS = 8

_closes = {}
_peak = {}
_entered_seq = {}
_cooldown_until = {}
_orders_sent = 0


def _remember(symbol, close):
    history = _closes.setdefault(symbol, [])
    history.append(close)
    if len(history) > 96:
        del history[:-96]


def _channel_high(symbol):
    """Highest close of the CHANNEL_BARS bars before the latest one."""
    history = _closes.get(symbol, [])
    if len(history) < MIN_HISTORY:
        return None
    return max(history[-CHANNEL_BARS - 1 : -1])


def _exit_floor(symbol):
    history = _closes.get(symbol, [])
    if len(history) < EXIT_BARS + 1:
        return None
    return min(history[-EXIT_BARS - 1 : -1])


def _spend_for(state, symbol):
    budget = state.equity * ENTRY_EQUITY_BPS // 10_000
    spend = min(budget, state.weight_room(symbol), state.cash)
    if spend <= 0:
        return 0
    impact = state.impact_bps(symbol, spend)
    if impact is not None and impact > MAX_IMPACT_BPS:
        spend = spend * MAX_IMPACT_BPS // max(impact, 1)
    return spend


def on_batch(state, batch):
    global _orders_sent
    for bar in batch["bars"]:
        _remember(bar["symbol"], int(bar["c"]))
    if state.warming_up:
        return []

    orders = []
    held = {s for s, h in state.positions.items() if h.qty > 0}

    # Exits first: a broken channel or a deep give-back ends the trade
    # before any new breakout is allowed to compete for the cash.
    for symbol in sorted(held):
        close = state.close(symbol)
        if close is None:
            continue
        _peak[symbol] = max(_peak.get(symbol, close), close)
        floor = _exit_floor(symbol)
        giveback = _peak[symbol] * (10_000 - TRAILING_GIVEBACK_BPS) // 10_000
        age = state.seq - _entered_seq.get(symbol, state.seq)
        if (floor is not None and close < floor) or close <= giveback or age >= TIME_STOP_BARS:
            orders.append(
                {
                    "side": "sell",
                    "symbol": symbol,
                    "qty": state.positions[symbol].qty,
                    "max_slippage_bps": MAX_SLIPPAGE_BPS,
                }
            )
            _cooldown_until[symbol] = state.seq + COOLDOWN_BARS
            _peak.pop(symbol, None)
            _entered_seq.pop(symbol, None)

    selling = {o["symbol"] for o in orders}
    open_slots = MAX_POSITIONS - len(held - selling)
    if open_slots > 0:
        candidates = []
        for symbol in sorted(state.symbols):
            if symbol in held or state.seq < _cooldown_until.get(symbol, -1):
                continue
            close = state.close(symbol)
            high = _channel_high(symbol)
            if close is None or high is None or close <= high:
                continue
            # Rank by breakout strength in basis points over the channel.
            strength = (close - high) * 10_000 // high
            if strength < MIN_BREAKOUT_BPS:
                continue
            candidates.append((strength, symbol))
        candidates.sort(reverse=True)
        for _strength, symbol in candidates[:open_slots]:
            spend = _spend_for(state, symbol)
            if spend <= 0:
                continue
            orders.append(
                {
                    "side": "buy",
                    "symbol": symbol,
                    "notional_quote_units": spend,
                    "max_slippage_bps": MAX_SLIPPAGE_BPS,
                }
            )
            _entered_seq[symbol] = state.seq
            _peak[symbol] = state.close(symbol)

    cap = state.hello["caps"].get("max_orders_per_bar", len(orders))
    orders = orders[:cap]
    _orders_sent += len(orders)
    return orders


if __name__ == "__main__":
    makefun_bars.run(on_batch)

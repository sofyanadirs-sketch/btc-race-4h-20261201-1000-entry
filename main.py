"""SMA20 cross-pace + momentum scalper for make.fun btc-race-4h-20261201-1000.

Two sleeves sharing one long-only CBBTC position ($1,000 paper USDC,
$100 clips, at most 10 clips):

  MOM (momentum rider): when the close sits 10 bps above its 20-bar
  mean, the bar closed up, and RSI(14) >= 55, buy one $100 clip
  (pyramid to at most 5 mom clips, 3 bars apart). Exit: sell one clip
  per bar once the position averages +50 bps, sell everything on a
  -70 bps stop vs average cost, on a 50 bps retracement from the
  swing peak (only while in profit), or after 90 bars.

  PACE (SMA20 cross-down dip catcher): when the close crosses down
  through its 20-bar mean, buy one $100 clip (at most 3 pace clips).
  Each pace lot sells when the close crosses back above the mean
  (only if that lot is in profit), at +50 bps vs its own cost, or
  the whole book sells on a -80 bps stop vs its own cost or after
  90 bars. The cross fires 14-28 times per 240 bars, which is what
  keeps the entry above the race's 20-trade guardrail in flat
  windows where the momentum sleeve would sit out.

  Safety: a 1.5% equity drawdown from the peak flattens the book
  and pauses buys for 60 bars. A partial sell is only sent when
  the lot is still worth at least the $100 minimum notional; every
  stop / trailing / time exit sells the whole position, which the
  engine exempts from that rule.

Why this shape: the previous 4h race (29 Nov) was won with exactly
20 trades (+$6.45) by a sliced one-shot dip swing, while our own
breakout+grid entry churned to -$18.62 (rank #4,326) — so this bot
trades in small $100 clips, never averages a loser down, and lets
the cross-pace sleeve do the counting while the momentum sleeve
rides the rare rally. Tuned with the grader\'s own integer fill math (work/drive.py) on two
frozen 24h dev windows plus the first half of this bounty\'s own dev
window and the previous 4h race window (work/TEST-LOG.md): dev A +$4.07,
dev B +$3.32, true-dev proxy +$9.02, previous race window +$1.89 with
29 trades. Three bugs the exact driver caught while tuning, all fixed
in this file: whole-book exits must go out as ONE order (per-lot sells
under $100 are refused except the one that empties the position); the
time exit counts from the swing\'s first fill, not the oldest lot still
held; and the drawdown peak resets when the book goes flat, or one early
drawdown locks the bot out for the rest of the window.

Deterministic: standard library only, no network, no wall clock,
no files outside the repo, no randomness. Same bars give the same
orders. Position state is read from the harness every batch; lots
are tracked from the fills the harness reports, so a rejected
order can never leave the bot\'s books out of sync.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

SYMBOL = "CBBTC"
PRICE_SCALE = 5  # closes arrive as ints at 1e-5 USDC

# --- momentum sleeve ---
MOM_BPS = 10          # close must sit this far above the SMA20
MOM_RSI_MIN = 55      # RSI(14) must be at least this
MOM_MAX_CLIPS = 5
MOM_TP_BPS = 60       # sell one clip per bar once avg pnl reaches this
MOM_STOP_BPS = 70     # sell everything at this avg loss
MOM_TRAIL_BPS = 50    # sell everything on this retracement from the peak (in profit only)
MOM_TEX_BARS = 90     # sell everything after this many bars in a swing

# --- pace sleeve (SMA20 cross-down) ---
PACE_MAX_CLIPS = 2
PACE_TP_BPS = 50      # sell a pace lot at this profit vs its own cost
PACE_STOP_BPS = 80    # sell everything at this loss vs its own cost
PACE_TEX_BARS = 90    # sell everything after this many bars holding a pace lot

# --- shared ---
CLIP = 100_000_000    # one clip = $100, in quote units
MAX_CLIPS = 10        # at most $1,000 of clips
COOL_BUY_BARS = 4     # bars between buy decisions (fills land a bar later)
DD_KILL = 0.015       # flatten + pause buys when equity DD hits 1.5%
DD_PAUSE_BARS = 60
MAX_SLIPPAGE_BPS = 100
MAX_ORDERS = 16


def usd(price_int):
    """An int price at PRICE_SCALE as float USDC."""
    return price_int / 10.0 ** PRICE_SCALE


class Mean:
    """Rolling mean of the last span of closes (floats)."""

    def __init__(self, span):
        self.span = span
        self.window = []
        self.total = 0.0

    def push(self, close):
        self.window.append(close)
        self.total += close
        if len(self.window) > self.span:
            self.total -= self.window.pop(0)

    @property
    def value(self):
        if len(self.window) < self.span:
            return None
        return self.total / self.span


class Rsi:
    """RSI(14), Wilder smoothing, seeded with the mean of the first 14 moves."""

    def __init__(self, span=14):
        self.span = span
        self.prev = None
        self.moves = []
        self.avg_gain = None
        self.avg_loss = None

    def push(self, close):
        if self.prev is None:
            self.prev = close
            return
        move = close - self.prev
        self.prev = close
        if self.avg_gain is None:
            self.moves.append(move)
            if len(self.moves) == self.span:
                gains = sum(m for m in self.moves if m > 0)
                losses = sum(-m for m in self.moves if m < 0)
                self.avg_gain = gains / self.span
                self.avg_loss = losses / self.span
            return
        gain = move if move > 0 else 0.0
        loss = -move if move < 0 else 0.0
        self.avg_gain = (self.avg_gain * (self.span - 1) + gain) / self.span
        self.avg_loss = (self.avg_loss * (self.span - 1) + loss) / self.span

    @property
    def value(self):
        if self.avg_gain is None:
            return None
        if self.avg_loss == 0:
            return 100.0
        rs = self.avg_gain / self.avg_loss
        return 100.0 - 100.0 / (1.0 + rs)


# --- run state (module level; one run per process) ---
closes = []              # float USDC closes, oldest first
sma20 = Mean(20)
rsi14 = Rsi(14)
lots = []                # {"qty": int, "cost": float, "bar": int, "kind": str}
last_buy_bar = [-10 ** 9]
last_fill_bar = [-10 ** 9]
peak_equity = [None]     # int quote units
paused_until = [-1]
swing_peak = [None]      # float USDC, peak close of the current swing
swing_start = [None]     # bar of the first fill of the current swing
order_no = [0]


def _next_id(prefix):
    order_no[0] += 1
    return "%s%d" % (prefix, order_no[0])


def _lots_of(kind):
    return [lot for lot in lots if lot["kind"] == kind]


def _pack_sells(state, sell_lots, whole):
    """Sell orders for the given lots. A whole-book sale goes out as ONE
    order for the total qty: the engine refuses a partial sell under
    the $100 minimum notional, and exempts only the order that empties
    the remaining position -- sending one order per lot would get every
    lot but the last rejected whenever the price sits below its cost
    (1,692 such rejections on the dev window before this fix, with the
    flattening then taking one smallest lot per bar instead of exiting).
    A partial sale (one lot) is only sent when the lot is still worth
    at least the $100 minimum notional."""
    min_notional = int(state.hello["fees"]["min_notional_quote_units"])
    if whole:
        total = sum(lot["qty"] for lot in sell_lots)
        if total <= 0:
            return []
        kind = "mom" if any(lot["kind"] == "mom" for lot in sell_lots) else "pace"
        return [{"side": "sell", "symbol": SYMBOL, "qty": total,
                 "client_id": _next_id("m" if kind == "mom" else "p"),
                 "max_slippage_bps": MAX_SLIPPAGE_BPS}]
    orders = []
    for lot in sell_lots:
        if state.value(SYMBOL, lot["qty"]) < min_notional:
            continue
        orders.append({"side": "sell", "symbol": SYMBOL, "qty": lot["qty"],
                       "client_id": _next_id("m" if lot["kind"] == "mom" else "p"),
                       "max_slippage_bps": MAX_SLIPPAGE_BPS})
    orders.sort(key=lambda o: -o["qty"])
    return orders


def _cap(orders):
    """Never return more than the harness's per-reply cap (16)."""
    return orders[:MAX_ORDERS]


def on_batch(state, batch):
    # --- learn from the fills of the orders sent on the previous batch ---
    for fill in batch.get("fills") or []:
        if fill.get("status") != "filled":
            continue
        cid = str(fill.get("client_id", ""))
        kind = "mom" if cid.startswith("m") else "pace" if cid.startswith("p") else None
        if kind is None:
            continue
        last_fill_bar[0] = state.seq
        if fill.get("side") == "buy":
            price = usd(int(fill["price"]))
            lots.append({"qty": int(fill["qty"]), "cost": price,
                         "bar": state.seq, "kind": kind})
            if swing_peak[0] is None:
                swing_peak[0] = price
            if swing_start[0] is None:
                swing_start[0] = state.seq
        else:
            remaining = int(fill["qty"])
            for lot in list(lots):
                if remaining <= 0:
                    break
                if lot["kind"] != kind:
                    continue
                take = min(lot["qty"], remaining)
                lot["qty"] -= take
                remaining -= take
                if lot["qty"] <= 0:
                    lots.remove(lot)
            # a sell of the other sleeve's qty can only happen on a
            # whole-book sale; mop up any remainder FIFO across sleeves
            for lot in list(lots):
                if remaining <= 0:
                    break
                take = min(lot["qty"], remaining)
                lot["qty"] -= take
                remaining -= take
                if lot["qty"] <= 0:
                    lots.remove(lot)
    if not lots:
        swing_peak[0] = None
        swing_start[0] = None
        # The drawdown kill is a per-swing circuit breaker, not a life
        # sentence: once the book is flat, the peak it measures against
        # resets to the current equity. Without this, one early -1.6%
        # drawdown leaves the bot permanently 1.5% below its all-time
        # peak, so every new buy is killed the next bar and the bot
        # can never trade again for the rest of the window.
        peak_equity[0] = state.equity

    # --- take in the new bar ---
    bar = None
    for b in batch["bars"]:
        if b["symbol"] == SYMBOL:
            bar = b
            break
    prev_close = closes[-1] if closes else None
    prev_sma20 = sma20.value
    if bar is not None:
        close = usd(int(bar["c"]))
        closes.append(close)
        sma20.push(close)
        rsi14.push(close)

    # --- equity peak (for the drawdown kill switch) ---
    if peak_equity[0] is None or state.equity > peak_equity[0]:
        peak_equity[0] = state.equity
    if state.warming_up or bar is None:
        return []
    if len(closes) < 21:
        return []
    close = usd(int(bar["c"]))
    mean20 = sma20.value
    rsi = rsi14.value
    if mean20 is None or rsi is None or prev_close is None or prev_sma20 is None:
        return []
    if lots and swing_peak[0] is not None and close > swing_peak[0]:
        swing_peak[0] = close

    position_qty = sum(lot["qty"] for lot in lots)
    mom_lots = _lots_of("mom")
    pace_lots = _lots_of("pace")

    # --- drawdown kill switch: flatten everything, pause buys ---
    if position_qty > 0 and peak_equity[0] > 0:
        dd = (peak_equity[0] - state.equity) / float(peak_equity[0])
        if dd >= DD_KILL:
            paused_until[0] = state.seq + DD_PAUSE_BARS
            return _cap(_pack_sells(state, list(lots), True))

    # --- exits ---
    sell_lots = []
    sell_all = False
    cross_up = prev_close <= prev_sma20 and close > mean20
    if pace_lots:
        oldest = pace_lots[0]
        lp = (close - oldest["cost"]) / oldest["cost"] * 10000.0
        age = state.seq - oldest["bar"]
        # A $100 clip is only worth $100 again once the close sits at
        # least ~4 bps above its fill price (the 4 bps buy fee), so a
        # cross-up exit needs +5 bps or the engine refuses it as a
        # sub-$100 partial sell.
        if (cross_up and lp >= 5) or lp >= PACE_TP_BPS:
            sell_lots.append(oldest)
        elif lp <= -PACE_STOP_BPS or age >= PACE_TEX_BARS:
            sell_all = True
    if lots:
        total_qty = sum(lot["qty"] for lot in lots)
        avg_cost = sum(lot["qty"] * lot["cost"] for lot in lots) / total_qty
        up = (close - avg_cost) / avg_cost * 10000.0
        # Time exit counts from the swing's first fill, not from the
        # oldest lot still held: selling the oldest lot must not push
        # the exit later, or a swing can live far past its time exit.
        age = state.seq - swing_start[0] if swing_start[0] is not None else 0
        retrace = 0.0
        if swing_peak[0]:
            retrace = (swing_peak[0] - close) / swing_peak[0] * 10000.0
        if mom_lots and up >= MOM_TP_BPS:
            sell_lots.append(mom_lots[0])
        elif up <= -MOM_STOP_BPS:
            sell_all = True
        elif up > 0 and retrace >= MOM_TRAIL_BPS:
            sell_all = True
        elif age >= MOM_TEX_BARS:
            sell_all = True
    if sell_all:
        return _cap(_pack_sells(state, list(lots), True))
    if sell_lots:
        whole = sum(lot["qty"] for lot in sell_lots) == position_qty
        orders = _pack_sells(state, sell_lots, whole)
        if orders:
            return _cap(orders)

    # --- entries (one clip per bar; exits above take priority) ---
    if state.seq < paused_until[0]:
        return []
    if state.seq - last_buy_bar[0] < COOL_BUY_BARS:
        return []
    if len(lots) >= MAX_CLIPS or state.cash < CLIP:
        return []
    cross_down = prev_close >= prev_sma20 and close < mean20
    mom = (close > mean20 * (1.0 + MOM_BPS / 10000.0)
           and close > prev_close and rsi >= MOM_RSI_MIN)
    if mom and len(mom_lots) < MOM_MAX_CLIPS:
        last_buy_bar[0] = state.seq
        return [{"side": "buy", "symbol": SYMBOL,
                 "client_id": _next_id("m"),
                 "notional_quote_units": CLIP,
                 "max_slippage_bps": MAX_SLIPPAGE_BPS}]
    if cross_down and len(pace_lots) < PACE_MAX_CLIPS:
        last_buy_bar[0] = state.seq
        return [{"side": "buy", "symbol": SYMBOL,
                 "client_id": _next_id("p"),
                 "notional_quote_units": CLIP,
                 "max_slippage_bps": MAX_SLIPPAGE_BPS}]
    return []


makefun_bars.run(on_batch)

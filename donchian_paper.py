"""DONCHIAN SUPPORT BUY, daily paper trader - Nifty 500. PAPER ONLY, no real orders.
Runs once a day after the close (16:30 IST) on daily candles (Dhan, Yahoo as backup). Uses the same helpers
and the same CSV layout as ema_break_paper.py, so it shows on the dashboard like the EMA50 card.

ENTRY (checked on today's daily candle, long only)
  1. the lower Donchian channel (lowest low of the last L days) stepped UP versus yesterday's value, but only
     a SLIGHT step: at most 3% (a big jump means an old crash low just dropped out, not a support)
  2. today's low is the lowest low of the window = the candle touched the lower channel (support)
  L is AUTO: the signal counts if ANY length from 100 to 300 (step 10) fires. This is the "length chosen so the
  old low rolls out exactly at the support candle" idea, done without looking into the future.
  Buy at today's close (paper fill at 15:25, same style as EMA50). Skip if the stop is more than 12% away.
STOP     0.1% below the signal candle's low.
EXIT     HALF50: when the day's high reaches the highest high of the previous 49 days (a new 50-day high),
         half of the shares are sold at that level (at the open if it gaps above). The other half rides until
         a daily close below the lowest low of the previous 50 days, then leaves at the next open.
         The initial stop stays active all the time.
SIZE     Rs 50,000 per trade, max 12 positions, capital Rs 5,00,000.
Back-test (5 years, Nifty 500, AUTO entries, 3% cap): HALF50 about +346k, PF 2.0, win rate about 10%, a few big
winners make most of the profit. Many small losses are normal for this strategy.
Files for the dashboard: paper_don_account.csv, paper_don_trades.csv, paper_don_positions.csv,
paper_don_pending.csv"""
import numpy as np
import pandas as pd

import ema_break_paper as eb
from ema_break_paper import read_csv, num, bar_at, POS_COLS, TRD_COLS, ACC_COLS, PEN_COLS

# ---------------- SETTINGS ----------------
CAPITAL = 500000
POSITION_VALUE = 50000
MAX_POSITIONS = 12
MAX_SL_PCT = 0.12
SL_BUFFER = 0.001
STEP_CAP = 0.03
LENGTHS = list(range(100, 301, 10))
SLIP_PCT = 0.0005
COST_PCT = 0.0025
DP_CHARGE = 15
MIN_BARS = 320
START_DATE = "2026-12-07"
ACC_FILE = "paper_don_account.csv"
TRD_FILE = "paper_don_trades.csv"
POS_FILE = "paper_don_positions.csv"
PEN_FILE = "paper_don_pending.csv"


def don_signals(df):
    """-> fire (bool array), lens (text of the lengths that fired), pm49 (highest high of the previous 49 days),
    pl50 (lowest low of the previous 50 days)."""
    h = pd.Series(df["High"].values.astype(float))
    l = pd.Series(df["Low"].values.astype(float))
    n = len(l)
    fire = np.zeros(n, dtype=bool)
    cnt = np.zeros(n, dtype=int)
    first = np.zeros(n, dtype=int)
    for L in LENGTHS:
        dc = l.rolling(L).min()
        prev = dc.shift(1)
        ok = ((dc > prev) & (l <= dc) & prev.notna() & ((dc / prev - 1) <= STEP_CAP)).values
        newly = ok & ~fire
        first[newly] = L
        cnt += ok
        fire |= ok
    pm49 = h.rolling(49).max().shift(1).values
    pl50 = l.rolling(50).min().shift(1).values
    return fire, first, cnt, pm49, pl50


def process_day(data, sig, d, pos, pen, trd, acc):
    ds = f"{d:%Y-%m-%d}"
    cash = CAPITAL + sum(num(t["net_pnl"]) for t in trd) + sum(num(p["part_net"]) for p in pos) \
        - sum(num(p["fill"]) * int(p["qty"]) for p in pos)
    next_id = max([int(t["trade_id"]) for t in trd] + [0]) + 1
    pid = max([int(p["id"]) for p in pos] + [0]) + 1
    new_trades = []

    def sell_leg(p, qty, raw_px):
        nonlocal cash
        if qty <= 0:
            return
        fill = num(p["fill"])
        px = raw_px * (1 - SLIP_PCT)
        gross = (px - fill) * qty
        c = COST_PCT * fill * qty + DP_CHARGE
        net = gross - c
        cash += qty * fill + net
        p["qty"] = int(p["qty"]) - qty
        p["part_net"] = round(num(p["part_net"]) + net, 2)
        p["part_gross"] = round(num(p["part_gross"]) + gross, 2)
        p["part_cost"] = round(num(p["part_cost"]) + c, 2)
        p["sold_qty"] = int(num(p["sold_qty"])) + qty
        p["sold_val"] = round(num(p["sold_val"]) + px * qty, 2)

    def close_trade(p, why, tm):
        nonlocal next_id
        fill, qty0 = num(p["fill"]), int(p["qty0"])
        r0 = fill - num(p["sl0"])
        net = num(p["part_net"])
        new_trades.append({
            "trade_id": next_id, "symbol": p["symbol"], "setup": "DONCHIAN SUPPORT", "flags": p["flags"],
            "signal_date": p["signal_date"], "entry_date": p["entry_date"], "entry_time": p["entry_time"],
            "entry_price": round(fill, 2), "qty": qty0, "invested": round(fill * qty0, 2),
            "stop_loss": round(num(p["sl0"]), 2), "target1": p["t1p"], "target2": p["t2"],
            "leg1_date": p["leg1_date"], "leg1_time": p["leg1_time"], "leg1_qty": p["leg1_qty"],
            "leg1_price": p["leg1_price"], "exit_date": ds, "exit_time": tm,
            "exit_qty": int(num(p["sold_qty"])),
            "exit_price": round(num(p["sold_val"]) / max(num(p["sold_qty"]), 1), 2), "exit_reason": why,
            "days_held": int(p["days"]), "gross_pnl": round(num(p["part_gross"]), 2),
            "costs": round(num(p["part_cost"]), 2), "net_pnl": round(net, 2),
            "net_pct": round(100 * net / (fill * qty0), 2),
            "r_multiple": round(net / (qty0 * r0), 2) if r0 > 0 else 0, "cash_after": round(cash, 2)})
        next_id += 1

    keep = []
    # (a) exits on today's candle
    for p in pos:
        df = data[p["symbol"]]
        b = bar_at(df, d)
        if b is None:
            keep.append(p)
            continue
        op, hi, lo, cl = b
        i = df.index.get_loc(d)
        fire, first, cnt, pm49, pl50 = sig[p["symbol"]]
        p["days"] = int(p["days"]) + 1
        flag = str(p.get("exit_flag") or "")
        flag = "" if flag in ("nan", "None") else flag
        sl = num(p["sl"])
        if flag:
            sell_leg(p, int(p["qty"]), op)
            close_trade(p, "50D_LOW_EXIT", "09:15")
            continue
        if op <= sl:
            sell_leg(p, int(p["qty"]), op)
            close_trade(p, "SL", "09:15")
            continue
        if lo <= sl:
            sell_leg(p, int(p["qty"]), sl)
            close_trade(p, "SL", "15:15")
            continue
        if int(num(p["k"])) == 0 and not np.isnan(pm49[i]) and hi >= pm49[i]:     # new 50-day high: sell half
            px = max(op, pm49[i])
            q = int(p["qty"]) // 2
            sell_leg(p, q, px)
            p["k"] = 1
            p["leg1_date"], p["leg1_time"], p["leg1_qty"], p["leg1_price"] = ds, "10:30", q, round(px, 2)
        keep.append(p)
    pos = keep
    # (b) end of day: 50-day-low exit flag, mark to market
    for p in pos:
        df = data[p["symbol"]]
        b = bar_at(df, d)
        if b is None:
            continue
        op, hi, lo, cl = b
        i = df.index.get_loc(d)
        pl50 = sig[p["symbol"]][4]
        if not np.isnan(pl50[i]):
            p["st_line"] = round(float(pl50[i]), 2)
            if cl < pl50[i]:
                p["exit_flag"] = "50D_LOW_EXIT"
        p["last_price"] = round(cl, 2)
        p["open_pnl"] = round((cl - num(p["fill"])) * int(p["qty"]) + num(p["part_net"]), 2)
    # (c) scan today's close for support signals, buy at the close
    held = {p["symbol"] for p in pos} | {t["symbol"] for t in new_trades}
    cands = []
    for sym, df in data.items():
        if sym in held or d not in df.index:
            continue
        i = df.index.get_loc(d)
        fire, first, cnt, pm49, pl50 = sig[sym]
        if not fire[i]:
            continue
        cl, lo = float(df["Close"].iloc[i]), float(df["Low"].iloc[i])
        sl = lo * (1 - SL_BUFFER)
        fill = cl * (1 + SLIP_PCT)
        risk = (fill - sl) / fill
        if sl >= fill or risk > MAX_SL_PCT:
            continue
        cands.append((risk, sym, cl, sl, int(first[i]), int(cnt[i])))
    cands.sort()
    bought = []
    for risk, sym, cl, sl, L, cnt in cands[:max(MAX_POSITIONS - len(pos), 0)]:
        fill = round(cl * (1 + SLIP_PCT), 2)
        qty = int(POSITION_VALUE // fill)
        if qty < 1 or qty * fill > cash:
            continue
        cash -= qty * fill
        sl = round(sl, 2)
        pos.append({"id": pid, "symbol": sym, "setup": "DONCHIAN SUPPORT",
                    "flags": "first length %d, %d lengths fired, SL %.2f risk %.1f%%" % (L, cnt, sl, 100 * risk),
                    "signal_date": ds, "entry_date": ds, "entry_time": "15:25", "fill": fill,
                    "qty": qty, "sl": sl, "sl0": sl, "t1p": "", "t2": "", "days": 0,
                    "last_price": round(cl, 2), "st_line": "", "open_pnl": 0, "sec_id": "", "t3": "",
                    "qty0": qty, "k": 0, "part_net": 0, "part_gross": 0, "part_cost": 0, "sold_qty": 0,
                    "sold_val": 0, "leg1_date": "", "leg1_time": "", "leg1_qty": "", "leg1_price": "",
                    "exit_flag": ""})
        pid += 1
        bought.append(sym)
    print(f"  scan {ds}: {len(cands)} support signals, bought {len(bought)} at the close")
    pen = []
    trd = trd + new_trades
    mv = sum(num(p["last_price"]) * int(p["qty"]) for p in pos)
    inv = sum(num(p["fill"]) * int(p["qty"]) for p in pos)
    realized = sum(num(t["net_pnl"]) for t in trd) + sum(num(p["part_net"]) for p in pos)
    acc = [a for a in acc if str(a["date"]) != ds] + [{
        "date": ds, "cash": round(cash, 2), "invested_at_cost": round(inv, 2), "open_positions": len(pos),
        "market_value": round(mv, 2), "equity": round(cash + mv, 2), "realized_pnl_total": round(realized, 2),
        "closed_trades": len(trd), "pending_orders": 0}]
    print(f"{ds}: bought {bought}, closed {[(t['symbol'], t['exit_reason'], t['net_pnl']) for t in new_trades]}, "
          f"open {len(pos)}, cash {cash:.0f}, equity {cash + mv:.0f}")
    return pos, pen, trd, acc


def run(data):
    data = {s: df for s, df in data.items() if len(df) >= MIN_BARS}
    syms = len(data)
    counts = {}
    for df in data.values():
        for d in df.index[-12:]:
            counts[d] = counts.get(d, 0) + 1
    complete = sorted(d for d, n in counts.items() if n >= 0.8 * syms)
    acc_df = read_csv(ACC_FILE, ACC_COLS)
    first = acc_df.empty
    last = None if first else pd.Timestamp(str(acc_df["date"].iloc[-1]))
    todo = [d for d in complete if f"{d:%Y-%m-%d}" >= START_DATE and (last is None or d > last)]
    if not todo:
        print("No new complete trading day to process (holiday, data not ready, or already done).")
        return
    if first:
        todo = todo[-1:]       # first run: only today's scan, no history replay
    sig = {s: don_signals(df) for s, df in data.items()}
    pos = read_csv(POS_FILE, POS_COLS).to_dict("records")
    pen = read_csv(PEN_FILE, PEN_COLS).to_dict("records")
    trd = read_csv(TRD_FILE, TRD_COLS).to_dict("records")
    acc = acc_df.to_dict("records")
    for d in todo:
        pos, pen, trd, acc = process_day(data, sig, d, pos, pen, trd, acc)
    pd.DataFrame(pos, columns=POS_COLS).to_csv(POS_FILE, index=False)
    pd.DataFrame(pen, columns=PEN_COLS).to_csv(PEN_FILE, index=False)
    pd.DataFrame(trd, columns=TRD_COLS).to_csv(TRD_FILE, index=False)
    pd.DataFrame(acc, columns=ACC_COLS).to_csv(ACC_FILE, index=False)


def main():
    syms = eb.symbols()
    print("Nifty 500 symbols:", len(syms))
    import dhan_daily
    data = dhan_daily.fetch_history(syms, 760, 120)
    if len(data) < 400:
        print("Dhan gave too few stocks - trying Yahoo instead")
        data = eb.fetch_history(syms)
    if len(data) < 400:
        print("STOP: only", len(data), "stocks have data - nothing changed.")
        return
    run(data)


if __name__ == "__main__":
    main()

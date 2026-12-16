"""EMA50 + resistance breakout, daily paper trader - Nifty 500. PAPER ONLY, no real orders.
Copy of the TradingView scanner "EMA CROSS SCANNER 400 - SAFE 1" logic. Runs once a day after the
close (16:25 IST) on daily candles from Yahoo (no Dhan token needed).

SETUP (same state machine as the Pine script, bar by bar)
  ARM    a GREEN candle closes above the 50 EMA after the previous close was at/below it.
         Two lines are fixed on that candle:
           breakout line = higher of (last swing high, that candle's high)
           swing low     = lower  of (last swing low,  that candle's low)
  CANCEL the setup is dropped if a candle closes below the 50 EMA before the breakout.
  BUY    first candle that closes above the breakout line AND above the 50 EMA.
SKIP   if the stop (swing low) is more than 10% below the price.
ENTRY  next morning's open (skipped if it gaps more than 3% above the signal close or opens
       at/below the stop).
STOP   the swing low line.
TARGETS +5% (T1), +10% (T2), +15% (T3) from the fill; one third of the shares sold at each.
LADDER after each target the stop jumps up by the size of the FIRST stop gap (fill - first stop),
       never above the previous target:  T1 -> entry, T2 -> entry + gap (max T1), T3 closes the trade.
EXIT   remaining shares leave at the stop, or at the next open after a close below the 50 EMA.
SIZE   about Rs 40,000 per trade (so T1 gives about Rs 2,000 on the full position), max 12 positions.
Files for the dashboard: paper_ema_account.csv, paper_ema_trades.csv, paper_ema_positions.csv,
paper_ema_pending.csv"""
import os
import time
from datetime import datetime, timedelta, timezone
import numpy as np
import pandas as pd

# ---------------- SETTINGS ----------------
UNIVERSE_FILE = "ind_nifty500list.csv"
CAPITAL = 500000
EMA_LEN = 50
PIV_L, PIV_R = 3, 3          # pivot bars left / right (matches the Pine script)
EXIT_MODE = "Close below EMA"   # or "Touch EMA" (low <= EMA), as in the Pine script
MAX_SL_PCT = 0.10
GAP_LIMIT = 0.03
T_PCT = (0.02, 0.03, 0.04)     # T1 = Rs 1000, T2 = Rs 1500, T3 = Rs 2000 on the full position
POSITION_VALUE = 50000        # 50,000 x 2% = Rs 1000 at T1 (quantity adjusts to the price)
MAX_POSITIONS = 12
SLIP_PCT = 0.0005
COST_PCT = 0.0025
DP_CHARGE = 15
START_DATE = "2026-12-07"
ACC_FILE = "paper_ema_account.csv"
TRD_FILE = "paper_ema_trades.csv"
POS_FILE = "paper_ema_positions.csv"
PEN_FILE = "paper_ema_pending.csv"
IST = timezone(timedelta(hours=5, minutes=30))

POS_COLS = ["id", "symbol", "setup", "flags", "signal_date", "entry_date", "entry_time", "fill",
            "qty", "sl", "sl0", "t1p", "t2", "days", "last_price", "st_line", "open_pnl", "sec_id",
            "t3", "qty0", "k", "part_net", "part_gross", "part_cost", "sold_qty", "sold_val",
            "leg1_date", "leg1_time", "leg1_qty", "leg1_price", "exit_flag"]
TRD_COLS = ["trade_id", "symbol", "setup", "flags", "signal_date", "entry_date", "entry_time",
            "entry_price", "qty", "invested", "stop_loss", "target1", "target2", "leg1_date", "leg1_time",
            "leg1_qty", "leg1_price", "exit_date", "exit_time", "exit_qty", "exit_price", "exit_reason",
            "days_held", "gross_pnl", "costs", "net_pnl", "net_pct", "r_multiple", "cash_after"]
ACC_COLS = ["date", "cash", "invested_at_cost", "open_positions", "market_value", "equity",
            "realized_pnl_total", "closed_trades", "pending_orders"]
PEN_COLS = ["symbol", "setup", "entry", "sl", "t1", "t2", "qty", "signal_date", "flags"]


# ---------------- PINE STATE MACHINE ----------------
def pine_signals(df, ema_len=EMA_LEN, L=PIV_L, R=PIV_R, exit_mode=EXIT_MODE):
    """Replays the Pine script over the candles. Returns arrays: buy (bool), line (breakout line at
    the buy), low (swing-low stop at the buy)."""
    o = df["Open"].values.astype(float)
    h = df["High"].values.astype(float)
    l = df["Low"].values.astype(float)
    c = df["Close"].values.astype(float)
    n = len(c)
    e = pd.Series(c).ewm(span=ema_len, adjust=False).mean().values
    buy = np.zeros(n, dtype=bool)
    line = np.full(n, np.nan)
    low = np.full(n, np.nan)
    swH = swL = np.nan
    armed = in_trade = False
    lvH = lvL = np.nan
    for i in range(n):
        if i >= L + R:
            ctr = i - R
            if h[ctr] >= h[ctr - L:i + 1].max():
                swH = h[ctr]
            if l[ctr] <= l[ctr - L:i + 1].min():
                swL = l[ctr]
        fresh = i > 0 and c[i - 1] <= e[i - 1] and c[i] > e[i] and c[i] > o[i]
        b = armed and c[i] > lvH and c[i] > e[i]
        cancel = armed and c[i] < e[i]
        exitc = (l[i] <= e[i]) if exit_mode == "Touch EMA" else (c[i] < e[i])
        sell = in_trade and exitc
        if b:
            armed, in_trade = False, True
            buy[i], line[i], low[i] = True, lvH, lvL
        if cancel:
            armed = False
        if sell:
            in_trade = False
        if fresh and not armed and not in_trade:
            armed = True
            lvH = max(h[i] if np.isnan(swH) else swH, h[i])
            lvL = min(l[i] if np.isnan(swL) else swL, l[i])
    return buy, line, low, e


# ---------------- DATA ----------------
def symbols():
    u = pd.read_csv(UNIVERSE_FILE)
    u.columns = [x.strip() for x in u.columns]
    if "Series" in u.columns:
        u = u[u["Series"].astype(str).str.strip() == "EQ"]
    return sorted({str(s).strip().upper() for s in u["Symbol"]})


def fetch_history(syms):
    import yfinance as yf
    out = {}
    for i in range(0, len(syms), 100):
        chunk = syms[i:i + 100]
        tk = [s + ".NS" for s in chunk]
        try:
            data = yf.download(tk, period="2y", interval="1d", group_by="ticker",
                               auto_adjust=True, threads=True, progress=False)
        except Exception as e:
            print("chunk failed", i, e)
            continue
        for s, t in zip(chunk, tk):
            try:
                d = data[t].dropna(subset=["Open", "High", "Low", "Close"])
                d.index = pd.to_datetime(d.index).tz_localize(None).normalize()
                d = d[(d["Low"] > 0) & (d["High"] >= d["Low"])]
                if len(d) >= 120:
                    out[s] = d[["Open", "High", "Low", "Close", "Volume"]].fillna(0)
            except Exception:
                continue
        print(f"history {min(i + 100, len(syms))}/{len(syms)}", flush=True)
        time.sleep(1)
    return out


# ---------------- ENGINE ----------------
def read_csv(path, cols):
    if os.path.exists(path):
        try:
            d = pd.read_csv(path)
            for c in cols:
                if c not in d.columns:
                    d[c] = ""
            return d
        except Exception:
            pass
    return pd.DataFrame(columns=cols)


def num(x, default=0.0):
    try:
        v = float(x)
        return default if np.isnan(v) else v
    except Exception:
        return default


def bar_at(df, d):
    if d not in df.index:
        return None
    r = df.loc[d]
    return float(r["Open"]), float(r["High"]), float(r["Low"]), float(r["Close"])


for risk, sym, cl, lo_, ln in cands[:max(MAX_POSITIONS - len(pos), 0)]:
        if init:
            continue
        fill = round(cl * (1 + SLIP_PCT), 2)           # entry at the signal candle's close
        qty = int(POSITION_VALUE // fill)
        if qty < 1 or qty * fill > cash:
            continue
        mid = round((ln + lo_) / 2, 2)                 # first stop: middle of resistance line and support
        pos.append({"id": pid, "symbol": sym, "setup": "EMA50 BREAK",
                    "flags": "line %.2f support %.2f SL %.2f risk %.1f%%" % (ln, lo_, mid, 100 * (fill - mid) / fill),
                    "signal_date": ds, "entry_date": ds, "entry_time": "15:25", "fill": fill,
                    "qty": qty, "sl": mid, "sl0": mid,
                    "t1p": round(fill * (1 + T_PCT[0]), 2), "t2": round(fill * (1 + T_PCT[1]), 2),
                    "days": 0, "last_price": round(cl, 2), "st_line": "", "open_pnl": 0, "sec_id": "",
                    "t3": round(fill * (1 + T_PCT[2]), 2), "qty0": qty, "k": 0,
                    "part_net": 0, "part_gross": 0, "part_cost": 0, "sold_qty": 0, "sold_val": 0,
                    "leg1_date": "", "leg1_time": "", "leg1_qty": "", "leg1_price": "", "exit_flag": ""})
        pid += 1
        bought.append(sym)
    print(f"  scan {ds}: {len(cands)} breakouts, entered today at the close")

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
            "trade_id": next_id, "symbol": p["symbol"], "setup": "EMA50 BREAK", "flags": p["flags"],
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

    def ladder(p, k):
        fill, sl0 = num(p["fill"]), num(p["sl0"])
        gap = fill - sl0
        prev_t = fill if k == 1 else fill * (1 + T_PCT[k - 2])
        new = min(sl0 + k * gap, prev_t)
        p["sl"] = round(max(num(p["sl"]), new), 2)

    keep = []
    # (a) exits and targets on today's candle
    for p in pos:
        b = bar_at(data[p["symbol"]], d)
        if b is None:
            keep.append(p)
            continue
        op, hi, lo, cl = b
        p["days"] = int(p["days"]) + 1
        flag = str(p.get("exit_flag") or "")
        flag = "" if flag in ("nan", "None") else flag
        fill, sl = num(p["fill"]), num(p["sl"])
        tag = "TRAIL_SL" if sl >= fill else "SL"
        if flag:
            sell_leg(p, int(p["qty"]), op)
            close_trade(p, "EMA_EXIT", "09:15")
            continue
        if op <= sl:
            sell_leg(p, int(p["qty"]), op)
            close_trade(p, tag, "09:15")
            continue
        if lo <= sl:
            sell_leg(p, int(p["qty"]), sl)
            close_trade(p, tag, "15:15")
            continue
        done = False
        while int(p["k"]) < 3:
            k = int(p["k"])
            tgt = fill * (1 + T_PCT[k])
            if hi < tgt:
                break
            px = max(op, tgt)
            q0 = int(p["qty0"])
            qty = int(p["qty"]) if k == 2 else min(q0 // 3, int(p["qty"]))
            sell_leg(p, qty, px)
            if p["leg1_date"] in ("", None) or str(p["leg1_date"]) == "nan":
                p["leg1_date"], p["leg1_time"], p["leg1_qty"], p["leg1_price"] = ds, "10:30", qty, round(px, 2)
            p["k"] = k + 1
            if k + 1 == 3:
                close_trade(p, "T3", "10:30")
                done = True
                break
            ladder(p, k + 1)
        if not done:
            keep.append(p)
    pos = keep
    # (b) fill yesterday's orders at today's open
    held = {p["symbol"] for p in pos}
    sold_today = {t["symbol"] for t in new_trades}
    bought = []
    pen_sorted = sorted(pen, key=lambda o: (float(o["entry"]) - float(o["sl"])) / float(o["entry"]))
    for o_ in pen_sorted:
        sym = o_["symbol"]
        b = bar_at(data[sym], d) if sym in data else None
        if init or b is None or sym in held or sym in sold_today or len(pos) >= MAX_POSITIONS:
            continue
        op, hi, lo, cl = b
        sl = float(o_["sl"])
        if op > float(o_["entry"]) * (1 + GAP_LIMIT) or op <= sl:
            continue
        fill = round(op * (1 + SLIP_PCT), 2)
        if (fill - sl) / fill > MAX_SL_PCT:
            continue
        qty = int(POSITION_VALUE // fill)
        if qty < 1 or qty * fill > cash:
            continue
        cash -= qty * fill
        p = {"id": pid, "symbol": sym, "setup": "EMA50 BREAK", "flags": o_["flags"],
             "signal_date": o_["signal_date"], "entry_date": ds, "entry_time": "09:15", "fill": fill,
             "qty": qty, "sl": round(sl, 2), "sl0": round(sl, 2), "t1p": round(fill * (1 + T_PCT[0]), 2),
             "t2": round(fill * (1 + T_PCT[1]), 2), "days": 1, "last_price": round(cl, 2), "st_line": "",
             "open_pnl": 0, "sec_id": "", "t3": round(fill * (1 + T_PCT[2]), 2), "qty0": qty, "k": 0,
             "part_net": 0, "part_gross": 0, "part_cost": 0, "sold_qty": 0, "sold_val": 0,
             "leg1_date": "", "leg1_time": "", "leg1_qty": "", "leg1_price": "", "exit_flag": ""}
        pid += 1
        bought.append(sym)
        if lo <= sl:                                   # stopped on the entry day
            sell_leg(p, qty, sl)
            close_trade(p, "SL", "15:15")
            continue
        # same-day targets for a new position
        done = False
        while p["k"] < 3 and hi >= fill * (1 + T_PCT[p["k"]]):
            k = p["k"]
            tgt = fill * (1 + T_PCT[k])
            q = int(p["qty"]) if k == 2 else qty // 3
            sell_leg(p, q, tgt)
            if p["leg1_date"] == "":
                p["leg1_date"], p["leg1_time"], p["leg1_qty"], p["leg1_price"] = ds, "10:30", q, round(tgt, 2)
            p["k"] = k + 1
            if k + 1 == 3:
                close_trade(p, "T3", "10:30")
                done = True
                break
            ladder(p, k + 1)
        if not done:
            pos.append(p)
    # (c) end of day: EMA exit flag, mark to market
    for p in pos:
        b = bar_at(data[p["symbol"]], d)
        if b is None:
            continue
        op, hi, lo, cl = b
        e = sig[p["symbol"]][3]
        i = data[p["symbol"]].index.get_loc(d)
        ev = e[i]
        p["st_line"] = round(float(ev), 2)
        exitc = (lo <= ev) if EXIT_MODE == "Touch EMA" else (cl < ev)
        if exitc:
            p["exit_flag"] = "EMA_EXIT"
        p["last_price"] = round(cl, 2)
        p["open_pnl"] = round((cl - num(p["fill"])) * int(p["qty"]) + num(p["part_net"]), 2)
    # (d) scan today's close for new buy signals -> orders for tomorrow's open
    pen = []
    held = {p["symbol"] for p in pos}
    cands = []
    for sym, df in data.items():
        if sym in held or d not in df.index:
            continue
        i = df.index.get_loc(d)
        buy, line, low, e = sig[sym]
        if not buy[i]:
            continue
        cl = float(df["Close"].iloc[i])
        if not (low[i] < cl) or (cl - low[i]) / cl > MAX_SL_PCT:
            continue
        cands.append(((cl - low[i]) / cl, sym, cl, float(low[i]), float(line[i])))
    cands.sort()
    for risk, sym, cl, lo_, ln in cands[:max(MAX_POSITIONS - len(pos), 0)]:
        pen.append({"symbol": sym, "setup": "EMA50 BREAK", "entry": round(cl, 2), "sl": round(lo_, 2),
                    "t1": round(cl * (1 + T_PCT[0]), 2), "t2": round(cl * (1 + T_PCT[1]), 2), "qty": "",
                    "signal_date": ds,
                    "flags": "line %.2f SL %.2f risk %.1f%%" % (ln, lo_, 100 * risk)})
    print(f"  scan {ds}: {len(cands)} breakouts, {len(pen)} orders for tomorrow")
    trd = trd + new_trades
    mv = sum(num(p["last_price"]) * int(p["qty"]) for p in pos)
    inv = sum(num(p["fill"]) * int(p["qty"]) for p in pos)
    realized = sum(num(t["net_pnl"]) for t in trd) + sum(num(p["part_net"]) for p in pos)
    acc = [a for a in acc if str(a["date"]) != ds] + [{
        "date": ds, "cash": round(cash, 2), "invested_at_cost": round(inv, 2), "open_positions": len(pos),
        "market_value": round(mv, 2), "equity": round(cash + mv, 2), "realized_pnl_total": round(realized, 2),
        "closed_trades": len(trd), "pending_orders": len(pen)}]
    print(f"{ds}: bought {bought}, closed {[(t['symbol'], t['exit_reason'], t['net_pnl']) for t in new_trades]}, "
          f"open {len(pos)}, cash {cash:.0f}, equity {cash + mv:.0f}")
    return pos, pen, trd, acc


def run(data):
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
    sig = {s: pine_signals(df) for s, df in data.items()}
    pos = read_csv(POS_FILE, POS_COLS).to_dict("records")
    pen = read_csv(PEN_FILE, PEN_COLS).to_dict("records")
    trd = read_csv(TRD_FILE, TRD_COLS).to_dict("records")
    acc = acc_df.to_dict("records")
    for d in todo:
        pos, pen, trd, acc = process_day(data, sig, d, pos, pen, trd, acc, first)
    pd.DataFrame(pos, columns=POS_COLS).to_csv(POS_FILE, index=False)
    pd.DataFrame(pen, columns=PEN_COLS).to_csv(PEN_FILE, index=False)
    pd.DataFrame(trd, columns=TRD_COLS).to_csv(TRD_FILE, index=False)
    pd.DataFrame(acc, columns=ACC_COLS).to_csv(ACC_FILE, index=False)


def main():
    syms = symbols()
    print("Nifty 500 symbols:", len(syms))
    import dhan_daily
    data = dhan_daily.fetch_history(syms, 760, 120)
    if len(data) < 400:
        print("Dhan gave too few stocks - trying Yahoo instead")
        data = fetch_history(syms)
    if len(data) < 400:
        print("STOP: only", len(data), "stocks have data - nothing changed.")
        return
    run(data)


if __name__ == "__main__":
    main()

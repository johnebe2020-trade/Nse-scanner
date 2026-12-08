"""VCP (Volatility Contraction Pattern) daily paper trader - Nifty 500. PAPER ONLY, no real orders.
Runs once a day after the close (16:20 IST) on daily candles from Yahoo (no Dhan token needed).

SETUP (checked on the signal day's close, all must be true)
  1 trend   : close > 50 DMA > 150 DMA > 200 DMA, 200 DMA higher than 22 days ago,
              close within 25% of the 52-week high and 30%+ above the 52-week low
  2 pattern : 2 to 4 pullbacks (each at least 4% deep) from the base high, each SMALLER than the one
              before, first one <= 35% deep, last one <= 12% deep, last low not lower than the previous low
  3 volume  : average volume during the last pullback is below the 50-day average (dry-up)
  4 breakout: close above the pivot (high just before the last pullback), no more than 5% above it,
              volume >= 1.5 x 50-day average, close in the upper half of the day's range
BUY    next day's open (slippage 0.05%), only if the open is between the pivot and pivot +5%
STOP   just below the last pullback low (cap: 8% under the fill, floor: 2%)
LADDER stop to entry+0.3% at +1R, to entry+1R at +2R, to entry+2R at +3R ... (R = fill - first stop)
EXIT   stop hit (gap-down exits at the open) | close below 50 DMA | after +2R, close below 21 EMA
       (close based exits are executed at the NEXT open)
SIZE   risk 1% of capital per trade, position at most 15% of capital, max 10 positions
Files for the dashboard: paper_vcp_account.csv, paper_vcp_trades.csv, paper_vcp_positions.csv,
paper_vcp_pending.csv"""
import os
import sys
import time
from datetime import datetime, timedelta, timezone
import numpy as np
import pandas as pd

# ---------------- SETTINGS ----------------
UNIVERSE_FILE = "ind_nifty500list.csv"
CAPITAL = 500000
RISK_PCT = 0.01
MAX_POS_PCT = 0.15
MAX_POSITIONS = 10
MIN_PRICE = 50
MIN_TURNOVER = 5e7           # 50-day average traded value, Rs 5 crore
VOL_MULT = 1.5
SWING = 0.04                 # a pullback must be at least this deep to count
MAX_FIRST, MAX_LAST = 0.35, 0.12
MAX_EXT = 0.05
MIN_BASE, BASE_MAX = 20, 130
SL_BUFFER, SL_MAX, SL_MIN = 0.99, 0.08, 0.02
SLIP_PCT = 0.0005
COST_PCT = 0.0025
DP_CHARGE = 15
START_DATE = "2026-12-07"
ACC_FILE = "paper_vcp_account.csv"
TRD_FILE = "paper_vcp_trades.csv"
POS_FILE = "paper_vcp_positions.csv"
PEN_FILE = "paper_vcp_pending.csv"
IST = timezone(timedelta(hours=5, minutes=30))

POS_COLS = ["id", "symbol", "setup", "flags", "signal_date", "entry_date", "entry_time", "fill",
            "qty", "sl", "sl0", "t1p", "t2", "days", "last_price", "st_line", "open_pnl", "sec_id",
            "pivot", "hc", "exit_flag"]
TRD_COLS = ["trade_id", "symbol", "setup", "flags", "signal_date", "entry_date", "entry_time",
            "entry_price", "qty", "invested", "stop_loss", "target1", "target2", "exit_date",
            "exit_time", "exit_qty", "exit_price", "exit_reason", "days_held", "gross_pnl", "costs",
            "net_pnl", "net_pct", "r_multiple", "cash_after"]
ACC_COLS = ["date", "cash", "invested_at_cost", "open_positions", "market_value", "equity",
            "realized_pnl_total", "closed_trades", "pending_orders"]
PEN_COLS = ["symbol", "setup", "entry", "sl", "t1", "t2", "qty", "pivot", "signal_date", "flags"]


def now_ist():
    return datetime.now(IST)


# ---------------- PATTERN ----------------
def zigzag(h, l, thr):
    """alternating swing points [(type, idx, price)], starting at the highest high of the window"""
    i0 = int(np.argmax(h))
    pts = [["H", i0, float(h[i0])]]
    mode = "down"
    ext = None
    for i in range(i0 + 1, len(h)):
        if mode == "down":
            if h[i] > pts[-1][2]:
                pts[-1] = ["H", i, float(h[i])]
                ext = None
                continue
            if ext is None or l[i] < ext[1]:
                ext = (i, float(l[i]))
            if (pts[-1][2] - ext[1]) / pts[-1][2] >= thr:
                pts.append(["L", ext[0], ext[1]])
                mode, ext = "up", None
        else:
            if l[i] < pts[-1][2]:
                pts[-1] = ["L", i, float(l[i])]
                ext = None
                continue
            if ext is None or h[i] > ext[1]:
                ext = (i, float(h[i]))
            if (ext[1] - pts[-1][2]) / ext[1] >= thr:
                pts.append(["H", ext[0], ext[1]])
                mode, ext = "down", None
    return pts


def detect(df):
    """df = daily candles, the LAST row is the signal day. Returns a dict or None."""
    n = len(df)
    if n < 230:
        return None
    c = df["Close"].values.astype(float)
    h = df["High"].values.astype(float)
    l = df["Low"].values.astype(float)
    v = df["Volume"].values.astype(float)
    close = c[-1]
    if close < MIN_PRICE:
        return None
    s50, s150, s200 = c[-50:].mean(), c[-150:].mean(), c[-200:].mean()
    if not (close > s50 > s150 > s200 and s200 > c[-222:-22].mean()):
        return None
    if close < 0.75 * h[-252:].max() or close < 1.30 * l[-252:].min():
        return None
    avgv = v[-51:-1].mean()
    if avgv <= 0 or avgv * close < MIN_TURNOVER or v[-1] < VOL_MULT * avgv:
        return None
    if close <= (h[-1] + l[-1]) / 2:
        return None
    w = min(BASE_MAX, n - 1)
    off = n - 1 - w
    pts = zigzag(h[off:n - 1], l[off:n - 1], SWING)
    pairs = [(pts[k], pts[k + 1]) for k in range(len(pts) - 1) if pts[k][0] == "H" and pts[k + 1][0] == "L"]
    pairs = pairs[-4:]
    if len(pairs) < 2:
        return None
    depths = [(a[2] - b[2]) / a[2] for a, b in pairs]
    if any(depths[i] >= depths[i - 1] for i in range(1, len(depths))):
        return None
    if depths[0] > MAX_FIRST or depths[-1] > MAX_LAST:
        return None
    if pairs[-1][1][2] < pairs[-2][1][2] * 0.98:
        return None
    pivot = pts[-1][2] if pts[-1][0] == "H" else pts[-2][2]
    if not (close > pivot and close <= pivot * (1 + MAX_EXT)):
        return None
    seg = v[off + pairs[-1][0][1]: n - 1]
    if len(seg) == 0 or seg.mean() > avgv:
        return None
    if w - pairs[0][0][1] < MIN_BASE:
        return None
    return dict(pivot=round(pivot, 2), low=round(pairs[-1][1][2], 2), depths=depths,
                volx=round(v[-1] / avgv, 2), close=close, base=w - pairs[0][0][1])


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
                if len(d) >= 60:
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


def costs_for(fill, qty):
    return COST_PCT * fill * qty + DP_CHARGE


def ladder_sl(fill, r, hc, sl):
    g = (hc - fill) / r if r > 0 else 0
    if g >= 1 - 1e-9:
        k = int(g + 1e-9)
        new = fill * 1.003 if k < 2 else fill + (k - 1) * r
        sl = max(sl, round(new, 2))
    return sl


def bar(data, sym, d):
    df = data.get(sym)
    if df is None or d not in df.index:
        return None
    r = df.loc[d]
    return float(r["Open"]), float(r["High"]), float(r["Low"]), float(r["Close"])


def process_day(data, d, pos, pen, trd, acc, init):
    """one trading day d. pos/pen/trd are lists of dicts. Returns updated lists."""
    ds = f"{d:%Y-%m-%d}"
    realized = sum(float(t["net_pnl"]) for t in trd)
    cash = CAPITAL + realized - sum(float(p["fill"]) * int(p["qty"]) for p in pos)
    next_id = max([int(t["trade_id"]) for t in trd] + [0]) + 1
    pid = max([int(p["id"]) for p in pos] + [0]) + 1
    new_trades = []

    def close_out(p, raw_px, why):
        nonlocal cash, next_id
        qty, fill = int(p["qty"]), float(p["fill"])
        px = raw_px * (1 - SLIP_PCT)
        gross = (px - fill) * qty
        c = costs_for(fill, qty)
        net = gross - c
        cash += qty * fill + net
        r0 = fill - float(p["sl0"])
        new_trades.append({
            "trade_id": next_id, "symbol": p["symbol"], "setup": "VCP", "flags": p["flags"],
            "signal_date": p["signal_date"], "entry_date": p["entry_date"], "entry_time": p["entry_time"],
            "entry_price": round(fill, 2), "qty": qty, "invested": round(fill * qty, 2),
            "stop_loss": round(float(p["sl0"]), 2), "target1": "", "target2": "", "exit_date": ds,
            "exit_time": "09:15" if why in ("TREND_BREAK", "EMA21_TRAIL") else "15:15",
            "exit_qty": qty, "exit_price": round(px, 2), "exit_reason": why,
            "days_held": int(p["days"]), "gross_pnl": round(gross, 2), "costs": round(c, 2),
            "net_pnl": round(net, 2), "net_pct": round(100 * net / (fill * qty), 2),
            "r_multiple": round(net / (qty * r0), 2) if r0 > 0 else 0, "cash_after": round(cash, 2)})
        next_id += 1

    keep = []
    # (a) flagged exits at today's open, (b) stop checks on today's range
    for p in pos:
        b = bar(data, p["symbol"], d)
        if b is None:
            keep.append(p)
            continue
        o, hi, lo, cl = b
        flag = str(p.get("exit_flag") or "")
        flag = "" if flag in ("nan", "None") else flag
        sl = float(p["sl"])
        p["days"] = int(p["days"]) + 1
        if flag:
            close_out(p, o, flag)
            continue
        if o <= sl:
            close_out(p, o, "TRAIL_SL" if sl >= float(p["fill"]) else "SL")
            continue
        if lo <= sl:
            close_out(p, sl, "TRAIL_SL" if sl >= float(p["fill"]) else "SL")
            continue
        keep.append(p)
    pos = keep
    # (c) fill pending orders from yesterday's scan at today's open
    held = {p["symbol"] for p in pos}
    sold_today = {t["symbol"] for t in new_trades}
    bought = []
    for o_ in pen:
        sym = o_["symbol"]
        b = bar(data, sym, d)
        if init or b is None or sym in held or sym in sold_today or len(pos) >= MAX_POSITIONS:
            continue
        op, hi, lo, cl = b
        pivot = float(o_["pivot"])
        if not (pivot <= op <= pivot * (1 + MAX_EXT)):
            continue
        fill = round(op * (1 + SLIP_PCT), 2)
        sl = round(float(o_["sl"]), 2)
        sl = min(max(sl, fill * (1 - SL_MAX)), fill * (1 - SL_MIN))
        sl = round(sl, 2)
        eq = CAPITAL + sum(float(t["net_pnl"]) for t in trd + new_trades)
        qty = int(min(RISK_PCT * eq / (fill - sl), MAX_POS_PCT * CAPITAL / fill))
        if qty < 1 or qty * fill > cash:
            continue
        cash -= qty * fill
        p = {"id": pid, "symbol": sym, "setup": "VCP", "flags": o_["flags"], "signal_date": o_["signal_date"],
             "entry_date": ds, "entry_time": "09:15", "fill": round(fill, 2), "qty": qty, "sl": sl, "sl0": sl,
             "t1p": "-", "t2": "-", "days": 1, "last_price": round(cl, 2), "st_line": "", "open_pnl": 0,
             "sec_id": "", "pivot": pivot, "hc": round(max(fill, cl), 2), "exit_flag": ""}
        pid += 1
        # same-day stop check for the new position
        if lo <= sl:
            close_out(p, sl, "SL")
        else:
            pos.append(p)
        bought.append(sym)
    # (d) end of day: ladder, close-based exit flags, mark to market
    for p in pos:
        b = bar(data, p["symbol"], d)
        if b is None:
            continue
        o, hi, lo, cl = b
        df = data[p["symbol"]]
        df = df[df.index <= d]
        fill, sl0 = float(p["fill"]), float(p["sl0"])
        r = fill - sl0
        hc = max(float(p["hc"]), cl)
        p["hc"] = round(hc, 2)
        p["sl"] = ladder_sl(fill, r, hc, float(p["sl"]))
        s50 = df["Close"].tail(50).mean()
        e21 = df["Close"].ewm(span=21, adjust=False).mean().iloc[-1]
        p["st_line"] = round(float(e21), 2)
        g = (hc - fill) / r if r > 0 else 0
        if len(df) >= 50 and cl < s50:
            p["exit_flag"] = "TREND_BREAK"
        elif g >= 2 and cl < e21:
            p["exit_flag"] = "EMA21_TRAIL"
        p["last_price"] = round(cl, 2)
        p["open_pnl"] = round((cl - fill) * int(p["qty"]), 2)
    # (e) scan at today's close -> orders for tomorrow's open
    pen = []
    held = {p["symbol"] for p in pos}
    free = MAX_POSITIONS - len(pos)
    cands = []
    for sym, df in data.items():
        if sym in held or d not in df.index:
            continue
        sig = detect(df[df.index <= d])
        if sig:
            cands.append((sig["volx"], sym, sig))
    cands.sort(reverse=True)
    for _, sym, sig in cands[:max(free, 0)]:
        sl = round(max(sig["low"] * SL_BUFFER, 0.01), 2)
        pen.append({"symbol": sym, "setup": "VCP", "entry": sig["pivot"], "sl": sl, "t1": "", "t2": "",
                    "qty": "", "pivot": sig["pivot"], "signal_date": ds,
                    "flags": "%dC %s vol %.1fx" % (len(sig["depths"]),
                                                   ">".join("%d%%" % round(100 * x) for x in sig["depths"]),
                                                   sig["volx"])})
    print(f"  scan {ds}: {len(cands)} VCP breakouts, {len(pen)} orders for tomorrow")
    trd = trd + new_trades
    mv = sum(float(p["last_price"]) * int(p["qty"]) for p in pos)
    inv = sum(float(p["fill"]) * int(p["qty"]) for p in pos)
    realized = sum(float(t["net_pnl"]) for t in trd)
    acc = [a for a in acc if str(a["date"]) != ds] + [{
        "date": ds, "cash": round(cash, 2), "invested_at_cost": round(inv, 2), "open_positions": len(pos),
        "market_value": round(mv, 2), "equity": round(cash + mv, 2), "realized_pnl_total": round(realized, 2),
        "closed_trades": len(trd), "pending_orders": len(pen)}]
    print(f"{ds}: bought {bought}, sold {[(t['symbol'], t['exit_reason']) for t in new_trades]}, open {len(pos)}, "
          f"cash {cash:.0f}, equity {cash + mv:.0f}")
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
    print("latest dates in data:", [(f"{d:%Y-%m-%d}", n) for d, n in sorted(counts.items())[-4:]], "of", syms, "stocks")
    if not todo:
        print("No new complete trading day to process (holiday, data not ready, or already done).")
        return
    if first:
        todo = todo[-1:]       # first run: only today's scan, no history replay
    pos = read_csv(POS_FILE, POS_COLS).to_dict("records")
    pen = read_csv(PEN_FILE, PEN_COLS).to_dict("records")
    trd = read_csv(TRD_FILE, TRD_COLS).to_dict("records")
    acc = acc_df.to_dict("records")
    for d in todo:
        pos, pen, trd, acc = process_day(data, d, pos, pen, trd, acc, first)
    pd.DataFrame(pos, columns=POS_COLS).to_csv(POS_FILE, index=False)
    pd.DataFrame(pen, columns=PEN_COLS).to_csv(PEN_FILE, index=False)
    pd.DataFrame(trd, columns=TRD_COLS).to_csv(TRD_FILE, index=False)
    pd.DataFrame(acc, columns=ACC_COLS).to_csv(ACC_FILE, index=False)


def main():
    syms = symbols()
    print("Nifty 500 symbols:", len(syms))
    import dhan_daily
    data = dhan_daily.fetch_history(syms, 760, 60)
    if len(data) < 400:
        print("Dhan gave too few stocks - trying Yahoo instead")
        data = fetch_history(syms)
    if len(data) < 400:
        print("STOP: only", len(data), "stocks have data - nothing changed.")
        return
    run(data)


if __name__ == "__main__":
    main()

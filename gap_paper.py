"""Gap-up reversal daily paper trader - Nifty 500. PAPER ONLY, no real orders.
Runs once a day after the close (16:35 IST) on daily candles from Yahoo (no Dhan token needed).

WATCHLIST (built on each day's close; stocks in a strong downtrend that are starting to turn)
  1 downtrend : close below the 200 DMA, 50 DMA below the 200 DMA, 50 DMA lower than 20 days ago,
                close at least 30% below the 52-week high
  2 reversal  : the lowest low of the last 15 days was made at least 3 days ago (no new low since),
                price has bounced at least 4% from that low, and the close is above the 8 EMA
  3 liquidity : 50-day average traded value at least Rs 5 crore, price at least Rs 20
BUY    next day's open, only if it GAPS UP between 2% and 8% above the previous close
       (gap bigger than 8% is skipped: stop would be too far). Slippage 0.05%.
STOP   the previous day's close (the gap fills = the idea is wrong). R = fill - stop.
LADDER stop to entry+0.3% at +1R, to entry+1R at +2R, to entry+2R at +3R ...  (same as VCP)
EXIT   stop hit (gap-down exits at the open). Stopped out on the entry day = GAP_FILLED.
SIZE   risk 1% of capital per trade, position at most 15% of capital, max 10 positions
The dashboard 'pending' table shows the WATCHLIST: buy above = previous close + 2% (needed gap level).
Files: paper_gap_account.csv, paper_gap_trades.csv, paper_gap_positions.csv, paper_gap_pending.csv"""
import os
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
MIN_PRICE = 20
MIN_TURNOVER = 5e7           # 50-day average traded value, Rs 5 crore
MIN_DD = 0.30                # at least this far below the 52-week high
BOUNCE_MIN = 0.04            # bounced at least this much off the 15-day low
MIN_GAP, MAX_GAP = 0.02, 0.08
WATCH_MAX = 40               # watchlist size on the dashboard (deepest downtrends first)
SLIP_PCT = 0.0005
COST_PCT = 0.0025
DP_CHARGE = 15
START_DATE = "2026-12-07"
ACC_FILE = "paper_gap_account.csv"
TRD_FILE = "paper_gap_trades.csv"
POS_FILE = "paper_gap_positions.csv"
PEN_FILE = "paper_gap_pending.csv"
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


# ---------------- WATCHLIST ----------------
def watch(df):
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
    avgv = v[-50:].mean()
    if avgv <= 0 or avgv * close < MIN_TURNOVER:
        return None
    s50, s200 = c[-50:].mean(), c[-200:].mean()
    if not (close < s200 and s50 < s200 and s50 < c[-70:-20].mean()):
        return None
    dd = 1 - close / h[-252:].max()
    if dd < MIN_DD:
        return None
    win = l[-15:]
    idx = int(np.argmin(win))
    if idx > 11:                       # the low must be at least 3 days old
        return None
    low = float(win[idx])
    if close < low * (1 + BOUNCE_MIN):
        return None
    ema8 = pd.Series(c).ewm(span=8, adjust=False).mean().iloc[-1]
    if close <= ema8:
        return None
    return dict(close=close, dd=dd, low=low, bounce=close / low - 1)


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

    def close_out(p, raw_px, why, t_exit):
        nonlocal cash, next_id
        qty, fill = int(p["qty"]), float(p["fill"])
        px = raw_px * (1 - SLIP_PCT)
        gross = (px - fill) * qty
        c = costs_for(fill, qty)
        net = gross - c
        cash += qty * fill + net
        r0 = fill - float(p["sl0"])
        new_trades.append({
            "trade_id": next_id, "symbol": p["symbol"], "setup": "GAP", "flags": p["flags"],
            "signal_date": p["signal_date"], "entry_date": p["entry_date"], "entry_time": p["entry_time"],
            "entry_price": round(fill, 2), "qty": qty, "invested": round(fill * qty, 2),
            "stop_loss": round(float(p["sl0"]), 2), "target1": "", "target2": "", "exit_date": ds,
            "exit_time": t_exit, "exit_qty": qty, "exit_price": round(px, 2), "exit_reason": why,
            "days_held": int(p["days"]), "gross_pnl": round(gross, 2), "costs": round(c, 2),
            "net_pnl": round(net, 2), "net_pct": round(100 * net / (fill * qty), 2),
            "r_multiple": round(net / (qty * r0), 2) if r0 > 0 else 0, "cash_after": round(cash, 2)})
        next_id += 1

    # (a) stops on today's range for positions held from before
    keep = []
    for p in pos:
        b = bar(data, p["symbol"], d)
        if b is None:
            keep.append(p)
            continue
        o, hi, lo, cl = b
        sl = float(p["sl"])
        p["days"] = int(p["days"]) + 1
        why = "TRAIL_SL" if sl >= float(p["fill"]) else "SL"
        if o <= sl:
            close_out(p, o, why, "09:15")
            continue
        if lo <= sl:
            close_out(p, sl, why, "intraday")
            continue
        keep.append(p)
    pos = keep
    # (b) buy at today's open if it gapped up 2-8% over yesterday's close (watchlist from yesterday)
    held = {p["symbol"] for p in pos}
    sold_today = {t["symbol"] for t in new_trades}
    bought = []
    cands = []
    if not init:
        for o_ in pen:
            sym = o_["symbol"]
            b = bar(data, sym, d)
            if b is None or sym in held or sym in sold_today:
                continue
            prev = float(o_["pivot"])
            gap = b[0] / prev - 1
            if MIN_GAP <= gap <= MAX_GAP:
                cands.append((gap, sym, o_, b))
    cands.sort(key=lambda x: x[0], reverse=True)
    for gap, sym, o_, b in cands:
        if len(pos) >= MAX_POSITIONS:
            break
        op, hi, lo, cl = b
        fill = round(op * (1 + SLIP_PCT), 2)
        sl = round(float(o_["pivot"]), 2)
        eq = CAPITAL + sum(float(t["net_pnl"]) for t in trd + new_trades)
        qty = int(min(RISK_PCT * eq / (fill - sl), MAX_POS_PCT * CAPITAL / fill))
        if qty < 1 or qty * fill > cash:
            continue
        cash -= qty * fill
        p = {"id": pid, "symbol": sym, "setup": "GAP", "flags": "gap +%.1f%% %s" % (100 * gap, o_["flags"]),
             "signal_date": o_["signal_date"], "entry_date": ds, "entry_time": "09:15", "fill": fill,
             "qty": qty, "sl": sl, "sl0": sl, "t1p": "-", "t2": "-", "days": 1, "last_price": round(cl, 2),
             "st_line": "", "open_pnl": 0, "sec_id": "", "pivot": sl, "hc": round(max(fill, cl), 2),
             "exit_flag": ""}
        pid += 1
        if lo <= sl:                                  # the gap filled on the same day
            close_out(p, sl, "GAP_FILLED", "intraday")
        else:
            pos.append(p)
        bought.append(sym)
    # (c) end of day: ladder and mark to market
    for p in pos:
        b = bar(data, p["symbol"], d)
        if b is None:
            continue
        o, hi, lo, cl = b
        fill, sl0 = float(p["fill"]), float(p["sl0"])
        r = fill - sl0
        hc = max(float(p["hc"]), cl)
        p["hc"] = round(hc, 2)
        p["sl"] = ladder_sl(fill, r, hc, float(p["sl"]))
        p["last_price"] = round(cl, 2)
        p["open_pnl"] = round((cl - fill) * int(p["qty"]), 2)
    # (d) build tomorrow's watchlist from today's close
    held = {p["symbol"] for p in pos}
    found = []
    for sym, df in data.items():
        if sym in held or d not in df.index:
            continue
        w = watch(df[df.index <= d])
        if w:
            found.append((w["dd"], sym, w))
    found.sort(reverse=True)
    pen = []
    for _, sym, w in found[:WATCH_MAX]:
        pen.append({"symbol": sym, "setup": "GAP WATCH", "entry": round(w["close"] * (1 + MIN_GAP), 2),
                    "sl": round(w["close"], 2), "t1": "", "t2": "", "qty": "", "pivot": round(w["close"], 2),
                    "signal_date": ds,
                    "flags": "down %d%% from high, bounce +%.0f%%" % (round(100 * w["dd"]), 100 * w["bounce"])})
    print(f"  watchlist {ds}: {len(found)} reversal stocks, showing {len(pen)}")
    trd = trd + new_trades
    mv = sum(float(p["last_price"]) * int(p["qty"]) for p in pos)
    inv = sum(float(p["fill"]) * int(p["qty"]) for p in pos)
    realized = sum(float(t["net_pnl"]) for t in trd)
    acc = [a for a in acc if str(a["date"]) != ds] + [{
        "date": ds, "cash": round(cash, 2), "invested_at_cost": round(inv, 2), "open_positions": len(pos),
        "market_value": round(mv, 2), "equity": round(cash + mv, 2), "realized_pnl_total": round(realized, 2),
        "closed_trades": len(trd), "pending_orders": len(pen)}]
    print(f"{ds}: bought {bought}, sold {[(t['symbol'], t['exit_reason']) for t in new_trades]}, "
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
        todo = todo[-1:]       # first run: only today's watchlist, no history replay
    pos = read_csv(POS_FILE, POS_COLS).to_dict("records")
    pen = read_csv(PEN_FILE, PEN_COLS).to_dict("records")
    trd = read_csv(TRD_FILE, TRD_COLS).to_dict("records")
    acc = acc_df.to_dict("records")
    for d in todo:
        pos, pen, trd, acc = process_day(data, d, pos, pen, trd, acc, first)
        first = False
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

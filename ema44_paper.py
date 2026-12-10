"""44 EMA breakout, daily paper trader - all NSE F&O stocks. PAPER ONLY, no real orders.
Runs once a day after the close (16:25 IST) on daily candles (Yahoo, no Dhan token needed).
The F&O stock list comes from the public Dhan scrip master (stock futures underlyings).

SETUP (all on daily candles, 44 EMA)
  WATCH   a candle closes BELOW the 44 EMA (the stock has broken down). While it stays below, the
          highest high of the run that came before the breakdown is its RESISTANCE (where the stock
          went up, turned and fell through the 44 EMA).
  BUY     a GREEN candle that closes ABOVE the 44 EMA after the previous close was at/below it,
          with GOOD VOLUME (volume >= VOL_MULT x the 20-day average volume).
  STOP    the low of that breakout candle.
  TARGET  the resistance. The whole position is sold there.
SKIP    if the resistance is not above the price, if reward:risk (resistance vs stop) is below MIN_RR,
        or if the stop is more than MAX_SL_PCT below the price.
ENTRY   next morning's open (skipped if it gaps more than GAP_LIMIT above the signal close, or opens
        at/below the stop, or at/above the resistance).
EXIT    stop or target, whichever comes first (if both could be hit in one candle the stop is taken).
SIZE    Rs 20,000 per trade, at most 5 open trades, capital Rs 1,00,000.
Files for the dashboard: paper_ema44_account.csv, paper_ema44_trades.csv, paper_ema44_positions.csv,
paper_ema44_pending.csv"""
import os, io, csv, time
from datetime import timedelta, timezone
import numpy as np
import pandas as pd

# ---------------- SETTINGS ----------------
CAPITAL = 100000
EMA_LEN = 44
VOL_LEN = 20                 # days used for the average volume
VOL_MULT = 1.5               # breakout candle volume must be at least this many times the average
MAX_BELOW = 60               # a breakdown older than this many candles is forgotten
MAX_SL_PCT = 0.08            # skip if the stop is further than this below the close
MIN_RR = 1.0                 # (resistance - close) / (close - stop) must be at least this
GAP_LIMIT = 0.03
POSITION_VALUE = 20000
MAX_POSITIONS = 5
SLIP_PCT = 0.0005
COST_PCT = 0.0025
DP_CHARGE = 15
START_DATE = "2026-12-09"
MASTER = "https://images.dhan.co/api-data/api-scrip-master.csv"
UNIVERSE_CACHE = "ema44_universe.txt"
ACC_FILE = "paper_ema44_account.csv"
TRD_FILE = "paper_ema44_trades.csv"
POS_FILE = "paper_ema44_positions.csv"
PEN_FILE = "paper_ema44_pending.csv"
IST = timezone(timedelta(hours=5, minutes=30))
SETUP = "EMA44 BREAK"

POS_COLS = ["id", "symbol", "setup", "flags", "signal_date", "entry_date", "entry_time", "fill",
            "qty", "sl", "t1p", "t2", "days", "last_price", "open_pnl", "sec_id", "target"]
TRD_COLS = ["trade_id", "symbol", "setup", "flags", "signal_date", "entry_date", "entry_time",
            "entry_price", "qty", "invested", "stop_loss", "target1", "target2", "exit_date",
            "exit_time", "exit_price", "exit_reason", "days_held", "gross_pnl", "costs", "net_pnl",
            "net_pct", "r_multiple", "cash_after"]
ACC_COLS = ["date", "cash", "invested_at_cost", "open_positions", "market_value", "equity",
            "realized_pnl_total", "closed_trades", "pending_orders"]
PEN_COLS = ["symbol", "setup", "entry", "sl", "t1", "t2", "qty", "signal_date", "flags"]


# ---------------- SIGNALS ----------------
def ema44_signals(df, ema_len=EMA_LEN, vol_len=VOL_LEN, vol_mult=VOL_MULT, max_below=MAX_BELOW):
    """Bar by bar. Returns arrays: buy (bool), res (resistance at the buy), low (stop at the buy), ema.
    resistance = highest high of the run above the EMA that ended with the breakdown."""
    o = df["Open"].values.astype(float)
    h = df["High"].values.astype(float)
    l = df["Low"].values.astype(float)
    c = df["Close"].values.astype(float)
    v = df["Volume"].values.astype(float)
    n = len(c)
    e = pd.Series(c).ewm(span=ema_len, adjust=False).mean().values
    avgv = pd.Series(v).rolling(vol_len).mean().shift(1).values        # average of the 20 days before
    buy = np.zeros(n, dtype=bool)
    res = np.full(n, np.nan)
    low = np.full(n, np.nan)
    run_high = np.nan          # highest high of the current run above the EMA
    res_now = np.nan           # resistance of the current breakdown
    below = 0                  # candles since the breakdown
    for i in range(n):
        if i < ema_len:
            continue
        above = c[i] > e[i]
        if above:
            if i > 0 and c[i - 1] <= e[i - 1]:                          # cross up
                ok = (not np.isnan(res_now) and below <= max_below
                      and c[i] > o[i] and not np.isnan(avgv[i]) and avgv[i] > 0
                      and v[i] >= vol_mult * avgv[i])
                if ok:
                    buy[i], res[i], low[i] = True, res_now, l[i]
                res_now, below = np.nan, 0
                run_high = h[i]
            else:
                run_high = h[i] if np.isnan(run_high) else max(run_high, h[i])
        else:
            if i > 0 and c[i - 1] > e[i - 1]:                           # breakdown
                res_now = run_high if not np.isnan(run_high) else h[i]
                below = 0
            below += 1
            run_high = np.nan
    return buy, res, low, e


# ---------------- DATA ----------------
def symbols():
    import requests
    try:
        txt = requests.get(MASTER, timeout=90).text
        out = set()
        for r in csv.DictReader(io.StringIO(txt)):
            if r.get("SEM_EXM_EXCH_ID") == "NSE" and r.get("SEM_INSTRUMENT_NAME") == "FUTSTK":
                s = r.get("SEM_TRADING_SYMBOL", "").split("-")[0].strip().upper()
                if s:
                    out.add(s)
        out = sorted(out)
        if len(out) >= 100:
            with open(UNIVERSE_CACHE, "w") as f:
                f.write("\n".join(out))
            return out
        print("master gave only", len(out), "F&O stocks")
    except Exception as e:
        print("master download failed:", e)
    if os.path.exists(UNIVERSE_CACHE):
        print("using the saved F&O list")
        return [x.strip() for x in open(UNIVERSE_CACHE) if x.strip()]
    return []


def fetch_history(syms):
    import yfinance as yf
    out = {}
    for i in range(0, len(syms), 50):
        chunk = syms[i:i + 50]
        tk = [s + ".NS" for s in chunk]
        try:
            data = yf.download(tk, period="1y", interval="1d", group_by="ticker",
                               auto_adjust=True, threads=True, progress=False)
        except Exception as e:
            print("chunk failed", i, e)
            continue
        for s, t in zip(chunk, tk):
            try:
                d = data[t].dropna(subset=["Open", "High", "Low", "Close"])
                d.index = pd.to_datetime(d.index).tz_localize(None).normalize()
                d = d[(d["Low"] > 0) & (d["High"] >= d["Low"])]
                if len(d) >= EMA_LEN + 30:
                    out[s] = d[["Open", "High", "Low", "Close", "Volume"]].fillna(0)
            except Exception:
                continue
        print(f"history {min(i + 50, len(syms))}/{len(syms)}", flush=True)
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


def process_day(data, sig, d, pos, pen, trd, acc, init):
    ds = f"{d:%Y-%m-%d}"
    cash = CAPITAL + sum(num(t["net_pnl"]) for t in trd) - sum(num(p["fill"]) * int(p["qty"]) for p in pos)
    next_id = max([int(t["trade_id"]) for t in trd] + [0]) + 1
    pid = max([int(p["id"]) for p in pos] + [0]) + 1
    new_trades = []

    def close_trade(p, raw_px, why, tm):
        nonlocal cash, next_id
        qty, fill = int(p["qty"]), num(p["fill"])
        px = raw_px * (1 - SLIP_PCT)
        gross = (px - fill) * qty
        cost = COST_PCT * fill * qty + DP_CHARGE
        net = gross - cost
        cash += qty * fill + net
        r0 = fill - num(p["sl"])
        new_trades.append({
            "trade_id": next_id, "symbol": p["symbol"], "setup": SETUP, "flags": p["flags"],
            "signal_date": p["signal_date"], "entry_date": p["entry_date"], "entry_time": p["entry_time"],
            "entry_price": round(fill, 2), "qty": qty, "invested": round(fill * qty, 2),
            "stop_loss": round(num(p["sl"]), 2), "target1": p["t1p"], "target2": p["t2"],
            "exit_date": ds, "exit_time": tm, "exit_price": round(px, 2), "exit_reason": why,
            "days_held": int(p["days"]), "gross_pnl": round(gross, 2), "costs": round(cost, 2),
            "net_pnl": round(net, 2), "net_pct": round(100 * net / (fill * qty), 2),
            "r_multiple": round(net / (qty * r0), 2) if r0 > 0 else 0, "cash_after": round(cash, 2)})
        next_id += 1

    keep = []
    # (a) exits on today's candle (stop first if both are inside the candle)
    for p in pos:
        b = bar_at(data[p["symbol"]], d)
        if b is None:
            keep.append(p)
            continue
        op, hi, lo, cl = b
        p["days"] = int(p["days"]) + 1
        sl, tgt = num(p["sl"]), num(p["target"])
        if op <= sl:
            close_trade(p, op, "SL", "09:15")
        elif lo <= sl:
            close_trade(p, sl, "SL", "15:15")
        elif op >= tgt:
            close_trade(p, op, "TARGET", "09:15")
        elif hi >= tgt:
            close_trade(p, tgt, "TARGET", "10:30")
        else:
            keep.append(p)
    pos = keep
    # (b) fill yesterday's orders at today's open
    held = {p["symbol"] for p in pos}
    sold_today = {t["symbol"] for t in new_trades}
    bought = []
    for o_ in sorted(pen, key=lambda o: (float(o["entry"]) - float(o["sl"])) / float(o["entry"])):
        sym = o_["symbol"]
        b = bar_at(data[sym], d) if sym in data else None
        if init or b is None or sym in held or sym in sold_today or len(pos) >= MAX_POSITIONS:
            continue
        op, hi, lo, cl = b
        sl, tgt = float(o_["sl"]), float(o_["t2"])
        if op > float(o_["entry"]) * (1 + GAP_LIMIT) or op <= sl or op >= tgt:
            continue
        fill = round(op * (1 + SLIP_PCT), 2)
        if (fill - sl) / fill > MAX_SL_PCT:
            continue
        qty = int(POSITION_VALUE // fill)
        if qty < 1 or qty * fill > cash:
            continue
        cash -= qty * fill
        p = {"id": pid, "symbol": sym, "setup": SETUP, "flags": o_["flags"],
             "signal_date": o_["signal_date"], "entry_date": ds, "entry_time": "09:15", "fill": fill,
             "qty": qty, "sl": round(sl, 2), "t1p": round(tgt, 2), "t2": round(tgt, 2), "days": 1,
             "last_price": round(cl, 2), "open_pnl": 0, "sec_id": "", "target": round(tgt, 2)}
        pid += 1
        bought.append(sym)
        if lo <= sl:                                   # stopped on the entry day
            close_trade(p, sl, "SL", "15:15")
        elif hi >= tgt:
            close_trade(p, tgt, "TARGET", "10:30")
        else:
            pos.append(p)
    # (c) mark to market
    for p in pos:
        b = bar_at(data[p["symbol"]], d)
        if b is None:
            continue
        p["last_price"] = round(b[3], 2)
        p["open_pnl"] = round((b[3] - num(p["fill"])) * int(p["qty"]), 2)
    # (d) scan today's close for new buy signals -> orders for tomorrow's open
    pen = []
    held = {p["symbol"] for p in pos}
    cands = []
    for sym, df in data.items():
        if sym in held or d not in df.index:
            continue
        i = df.index.get_loc(d)
        buy, res, low, e = sig[sym]
        if not buy[i]:
            continue
        cl = float(df["Close"].iloc[i])
        risk, reward = cl - low[i], res[i] - cl
        if risk <= 0 or risk / cl > MAX_SL_PCT or reward <= 0 or reward / risk < MIN_RR:
            continue
        cands.append((risk / cl, sym, cl, float(low[i]), float(res[i]), reward / risk))
    cands.sort()
    for rk, sym, cl, lo_, rs, rr in cands[:max(MAX_POSITIONS - len(pos), 0)]:
        pen.append({"symbol": sym, "setup": SETUP, "entry": round(cl, 2), "sl": round(lo_, 2),
                    "t1": round(rs, 2), "t2": round(rs, 2), "qty": "", "signal_date": ds,
                    "flags": "resistance %.2f SL %.2f risk %.1f%% RR %.1f" % (rs, lo_, 100 * rk, rr)})
    print(f"  scan {ds}: {len(cands)} breakouts, {len(pen)} orders for tomorrow")
    trd = trd + new_trades
    mv = sum(num(p["last_price"]) * int(p["qty"]) for p in pos)
    inv = sum(num(p["fill"]) * int(p["qty"]) for p in pos)
    realized = sum(num(t["net_pnl"]) for t in trd)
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
    sig = {s: ema44_signals(df) for s, df in data.items()}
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
    print("F&O stocks:", len(syms))
    if len(syms) < 100:
        print("STOP: F&O list not available - nothing changed.")
        return
    data = fetch_history(syms)
    if len(data) < 0.8 * len(syms):
        print("STOP: only", len(data), "stocks have data - nothing changed.")
        return
    run(data)


if __name__ == "__main__":
    main()

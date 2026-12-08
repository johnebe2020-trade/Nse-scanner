"""Nifty 500 Momentum paper trader (monthly rotation). PAPER ONLY, no real orders.
Runs once a day after the close (16:30 IST) on daily candles from Yahoo (no Dhan token needed).

UNIVERSE  Nifty 500 (file ind_nifty500list.csv in the repo). Stocks with no Yahoo data are skipped.
FILTER    close between Rs 5 and Rs 250, 20-day average traded value at least Rs 1 crore
SCORE     score = ROC(20 days) * 0.7 + (vol_surge - 1) * 100 * 0.3     (same formula as the scanner)
          vol_surge = average volume of last 5 days / average volume of the 15 days before
PORTFOLIO top 10 by score, equal money in each (capital / 10)
ROTATION  first run, then every 30 calendar days. A holding STAYS if it is still in the top
          KEEP_RANK (15) of the ranking, otherwise it is sold and replaced by the best-ranked
          names not held. (KEEP_RANK = 0 means sell everything and rebuy the top 10.)
FILLS     rotation is decided on the close, executed at NEXT day's open (slippage 0.2%)
STOP      disaster stop 20% under the fill, checked on every daily range (gap-down exits at the open).
          A stopped-out slot stays in cash until the next rotation.
Files for the dashboard: paper_mom_account.csv, paper_mom_trades.csv, paper_mom_positions.csv,
paper_mom_pending.csv, plus paper_mom_state.json (date of last rotation)"""
import os
import json
import time
from datetime import datetime, timedelta, timezone
import pandas as pd

# ---------------- SETTINGS ----------------
UNIVERSE_FILE = "ind_nifty500list.csv"
CAPITAL = 500000
MAX_PRICE, MIN_PRICE = 5.0
MIN_TURNOVER = 1e7           # 20-day average traded value, Rs 1 crore
TOP_N = 10
KEEP_RANK = 15
LOOKBACK = 20
REBALANCE_DAYS = 30
SLIP_PCT = 0.002             # small caps: 0.2% each way
COST_PCT = 0.0025
DP_CHARGE = 15
STOP_PCT = 0.20             # disaster stop under the fill
MIN_STOCKS = 400            # fewer stocks than this with data = something is wrong, change nothing
START_DATE = "2026-12-07"
ACC_FILE = "paper_mom_account.csv"
TRD_FILE = "paper_mom_trades.csv"
POS_FILE = "paper_mom_positions.csv"
PEN_FILE = "paper_mom_pending.csv"
STATE_FILE = "paper_mom_state.json"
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


# ---------------- RANKING ----------------
def rank_universe(data, d):
    """ranking on the close of day d: list of dicts sorted by score, best first"""
    rows = []
    for sym, df in data.items():
        if d not in df.index:
            continue
        df = df[df.index <= d]
        if len(df) < LOOKBACK + 5:
            continue
        c, v = df["Close"].values, df["Volume"].values
        price = float(c[-1])
        if price < MIN_PRICE or price > CAPITAL / TOP_N:
            continue
        if (c[-20:] * v[-20:]).mean() < MIN_TURNOVER:
            continue
        roc = (price / c[-LOOKBACK] - 1) * 100
        prior = v[-LOOKBACK:-5].mean()
        surge = v[-5:].mean() / prior if prior > 0 else 1.0
        score = roc * 0.7 + (surge - 1) * 100 * 0.3
        rows.append({"symbol": sym, "price": price, "roc": roc, "surge": surge, "score": score})
    rows.sort(key=lambda r: r["score"], reverse=True)
    for i, r in enumerate(rows):
        r["rank"] = i + 1
    return rows


# ---------------- DATA ----------------
def symbols():
    u = pd.read_csv(UNIVERSE_FILE)
    u.columns = [x.strip() for x in u.columns]
    if "Series" in u.columns:
        u = u[u["Series"].astype(str).str.strip() == "EQ"]
    return sorted({str(x).strip().upper() for x in u["Symbol"]})


def fetch_history(syms):
    import yfinance as yf
    out = {}
    for i in range(0, len(syms), 100):
        chunk = syms[i:i + 100]
        tk = [s + ".NS" for s in chunk]
        try:
            data = yf.download(tk, period="6mo", interval="1d", group_by="ticker",
                               auto_adjust=True, threads=True, progress=False)
        except Exception as e:
            print("chunk failed", i, e)
            continue
        for s, t in zip(chunk, tk):
            try:
                d = data[t].dropna(subset=["Open", "High", "Low", "Close"])
                d.index = pd.to_datetime(d.index).tz_localize(None).normalize()
                d = d[(d["Low"] > 0) & (d["High"] >= d["Low"])]
                if len(d) >= LOOKBACK + 5:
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


def read_state():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except Exception:
        return {}


def bar(data, sym, d):
    df = data.get(sym)
    if df is None or d not in df.index:
        return None
    r = df.loc[d]
    return float(r["Open"]), float(r["High"]), float(r["Low"]), float(r["Close"])


def process_day(data, d, pos, pen, trd, acc, state, init):
    ds = f"{d:%Y-%m-%d}"
    realized = sum(float(t["net_pnl"]) for t in trd)
    cash = CAPITAL + realized - sum(float(p["fill"]) * int(p["qty"]) for p in pos)
    next_id = max([int(t["trade_id"]) for t in trd] + [0]) + 1
    pid = max([int(p["id"]) for p in pos] + [0]) + 1
    new_trades, bought = [], []

    def close_out(p, raw_px, why, t_exit):
        nonlocal cash, next_id, pos
        qty, fill = int(p["qty"]), float(p["fill"])
        px = raw_px * (1 - SLIP_PCT)
        gross = (px - fill) * qty
        c = COST_PCT * fill * qty + DP_CHARGE
        net = gross - c
        cash += qty * fill + net
        sl0 = p["sl0"]
        r0 = fill - float(sl0) if str(sl0) not in ("", "nan") else 0
        new_trades.append({
            "trade_id": next_id, "symbol": p["symbol"], "setup": "MOM", "flags": p["flags"],
            "signal_date": p["signal_date"], "entry_date": p["entry_date"], "entry_time": p["entry_time"],
            "entry_price": round(fill, 2), "qty": qty, "invested": round(fill * qty, 2),
            "stop_loss": round(float(sl0), 2) if r0 else "", "target1": "", "target2": "", "exit_date": ds,
            "exit_time": t_exit, "exit_qty": qty, "exit_price": round(px, 2), "exit_reason": why,
            "days_held": int(p["days"]), "gross_pnl": round(gross, 2), "costs": round(c, 2),
            "net_pnl": round(net, 2), "net_pct": round(100 * net / (fill * qty), 2),
            "r_multiple": round(net / (qty * r0), 2) if r0 > 0 else "", "cash_after": round(cash, 2)})
        next_id += 1
        pos = [q for q in pos if q is not p]

    # (a) yesterday's rotation orders at today's open: sells first, then buys
    if not init:
        for o_ in [x for x in pen if x["setup"] == "SELL"]:
            p = next((q for q in pos if q["symbol"] == o_["symbol"]), None)
            b = bar(data, o_["symbol"], d)
            if p is None or b is None:
                continue
            close_out(p, b[0], "ROTATION", "09:15")
        held = {p["symbol"] for p in pos}
        eq_base = CAPITAL + sum(float(t["net_pnl"]) for t in trd + new_trades)
        for o_ in [x for x in pen if x["setup"] == "BUY"]:
            sym = o_["symbol"]
            b = bar(data, sym, d)
            if b is None or sym in held or len(pos) >= TOP_N:
                continue
            op, hi, lo, cl = b
            fill = round(op * (1 + SLIP_PCT), 2)
            qty = int(min(eq_base / TOP_N, cash) / fill)
            if qty < 1:
                continue
            cash -= qty * fill
            sl = round(fill * (1 - STOP_PCT), 2)
            pos.append({"id": pid, "symbol": sym, "setup": "MOM", "flags": o_["flags"],
                        "signal_date": o_["signal_date"], "entry_date": ds, "entry_time": "09:15",
                        "fill": fill, "qty": qty, "sl": sl, "sl0": sl, "t1p": "-", "t2": "-", "days": 0,
                        "last_price": round(cl, 2), "st_line": "", "open_pnl": 0, "sec_id": "",
                        "pivot": "", "hc": round(max(fill, cl), 2), "exit_flag": ""})
            pid += 1
            held.add(sym)
            bought.append(sym)
    # (a2) disaster stop on today's range (old positions and today's new buys)
    if not init:
        for p in list(pos):
            b = bar(data, p["symbol"], d)
            if b is None or str(p["sl"]) in ("", "nan"):
                continue
            op, hi, lo, cl = b
            sl = float(p["sl"])
            if op <= sl:
                close_out(p, op, "DISASTER_SL", "09:15")
            elif lo <= sl:
                close_out(p, sl, "DISASTER_SL", "intraday")
    pen = []

    # (b) mark to market
    for p in pos:
        b = bar(data, p["symbol"], d)
        p["days"] = int(p["days"]) + 1
        if b is None:
            continue
        cl = b[3]
        p["last_price"] = round(cl, 2)
        p["open_pnl"] = round((cl - float(p["fill"])) * int(p["qty"]), 2)

    # (c) rotation decision on today's close
    last = state.get("last_rebalance")
    due = last is None or (d - pd.Timestamp(last)).days >= REBALANCE_DAYS
    if due:
        ranking = rank_universe(data, d)
        rank_of = {r["symbol"]: r["rank"] for r in ranking}
        keep_limit = KEEP_RANK if KEEP_RANK else 0
        held = [p["symbol"] for p in pos]
        kept = [s for s in held if rank_of.get(s, 10 ** 6) <= keep_limit]
        dropped = [s for s in held if s not in kept]
        need = TOP_N - len(kept)
        buys = [r for r in ranking if r["symbol"] not in kept][:max(need, 0)]
        for s in dropped:
            pen.append({"symbol": s, "setup": "SELL", "entry": "", "sl": "", "t1": "", "t2": "", "qty": "",
                        "pivot": "", "signal_date": ds, "flags": "dropped, rank %s" % rank_of.get(s, "n/a")})
        for r in buys:
            pen.append({"symbol": r["symbol"], "setup": "BUY", "entry": round(r["price"], 2), "sl": "",
                        "t1": "", "t2": "", "qty": "", "pivot": "", "signal_date": ds,
                        "flags": "rank %d score %.1f ROC %.1f%% vol %.1fx" % (r["rank"], r["score"], r["roc"], r["surge"])})
        state["last_rebalance"] = ds
        print(f"  ROTATION {ds}: {len(ranking)} qualify, keep {kept}, sell {dropped}, buy {[r['symbol'] for r in buys]}")

    trd = trd + new_trades
    mv = sum(float(p["last_price"]) * int(p["qty"]) for p in pos)
    inv = sum(float(p["fill"]) * int(p["qty"]) for p in pos)
    realized = sum(float(t["net_pnl"]) for t in trd)
    acc = [a for a in acc if str(a["date"]) != ds] + [{
        "date": ds, "cash": round(cash, 2), "invested_at_cost": round(inv, 2), "open_positions": len(pos),
        "market_value": round(mv, 2), "equity": round(cash + mv, 2), "realized_pnl_total": round(realized, 2),
        "closed_trades": len(trd), "pending_orders": len(pen)}]
    print(f"{ds}: bought {bought}, sold {[t['symbol'] for t in new_trades]}, open {len(pos)}, "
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
    if not todo:
        print("No new complete trading day to process (holiday, data not ready, or already done).")
        return
    if first:
        todo = todo[-1:]       # first run: only today's ranking, no history replay
    pos = read_csv(POS_FILE, POS_COLS).to_dict("records")
    pen = read_csv(PEN_FILE, PEN_COLS).to_dict("records")
    trd = read_csv(TRD_FILE, TRD_COLS).to_dict("records")
    acc = acc_df.to_dict("records")
    state = read_state()
    for d in todo:
        pos, pen, trd, acc = process_day(data, d, pos, pen, trd, acc, state, first)
    pd.DataFrame(pos, columns=POS_COLS).to_csv(POS_FILE, index=False)
    pd.DataFrame(pen, columns=PEN_COLS).to_csv(PEN_FILE, index=False)
    pd.DataFrame(trd, columns=TRD_COLS).to_csv(TRD_FILE, index=False)
    pd.DataFrame(acc, columns=ACC_COLS).to_csv(ACC_FILE, index=False)
    with open(STATE_FILE, "w") as f:
        json.dump(state, f)


def main():
    syms = symbols()
    print("Nifty 500 symbols:", len(syms))
    import dhan_daily
    data = dhan_daily.fetch_history(syms, 210, 25)
    if len(data) < 400:
        print("Dhan gave too few stocks - trying Yahoo instead")
        data = fetch_history(syms)
    print("Stocks with data:", len(data))
    if len(data) < MIN_STOCKS:
        print("STOP: only", len(data), "stocks have data - nothing changed.")
        return
    run(data)


if __name__ == "__main__":
    main()

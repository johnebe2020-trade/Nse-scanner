"""DONCHIAN - YOUR EXIT IDEA vs THE 50-DAY-LOW EXIT (same entries, same money rules). PAPER STUDY.
Entry (unchanged): lower Donchian steps up slightly (3% cap) and the candle's low equals it; buy at the close,
stop 0.1% under that candle's low.
EXITS compared (the initial stop is always active):
  UP20 / UP50 / UP100  sell when today's HIGH equals the upper Donchian channel of that length
                       (= a new 20 / 50 / 100 day high). Sold at the old channel level (or the open if it gaps above).
  HALF50  sell half at the upper-50 touch, ride the other half until the close goes below the 50-day low
  DON50   (baseline) close below the lowest low of the previous 50 days, exit next open
  DON20   (baseline) same with 20 days
Entry lengths: AUTO (100..300), 210, 150, 252 with the 3% step cap.
Needs donchain_backtest.py and ema50_backtest.py in the same folder.
Output: log tables + donchian_exit2_summary.csv"""
import os
import sys

import numpy as np
import pandas as pd

import donchain_backtest as db
from ema50_backtest import load_data

EXITS = ["UP20", "UP50", "UP100", "HALF50", "DON50", "DON20"]
KEYS = [("AUTO", "3%"), ("210", "3%"), ("150", "3%"), ("252", "3%")]


def add_upper(arr):
    for a in arr.values():
        h = pd.Series(a["h"])
        for N in (20, 50, 100):
            a[f"pm{N}"] = h.rolling(N - 1).max().shift(1).values      # highest high of the previous N-1 days


def simulate(arr, by_date, lkey, mode, start):
    dates = sorted({d for a in arr.values() for d in a["dates"] if d >= start})
    cash = float(db.CAPITAL)
    pos, trades, equity = [], [], []

    def sell(p, qty, raw):
        nonlocal cash
        px = raw * (1 - db.SLIP)
        net = (px - p["fill"]) * qty - (db.COST * p["fill"] * qty + db.DP)
        cash += qty * p["fill"] + net
        p["net"] += net
        p["qty"] -= qty

    def close(p, why, d):
        r0 = p["fill"] - p["sl0"]
        trades.append(dict(symbol=p["sym"], entry_date=p["entry_date"], exit_date=d, qty=p["qty0"],
                           stop_pct=round(100 * r0 / p["fill"], 2), net=round(p["net"], 2),
                           r=round(p["net"] / (p["qty0"] * r0), 2) if r0 > 0 else 0.0, reason=why, days=p["days"]))

    up_n = {"UP20": 20, "UP50": 50, "UP100": 100, "HALF50": 50}.get(mode)
    for d in dates:
        keep = []
        for p in pos:
            a = arr[p["sym"]]
            i = a["idx"].get(d)
            if i is None:
                keep.append(p)
                continue
            op, hi, lo = a["o"][i], a["h"][i], a["l"][i]
            p["days"] += 1
            if p["flag"]:
                sell(p, p["qty"], op)
                close(p, "RULE_EXIT", d)
                continue
            if op <= p["sl"]:
                sell(p, p["qty"], op)
                close(p, "SL", d)
                continue
            if lo <= p["sl"]:
                sell(p, p["qty"], p["sl"])
                close(p, "SL", d)
                continue
            if up_n and not (mode == "HALF50" and p["half"]):
                lvl = a[f"pm{up_n}"][i]
                if not np.isnan(lvl) and hi >= lvl:
                    px = max(op, lvl)
                    if mode == "HALF50":
                        q = p["qty"] // 2
                        if q >= 1:
                            sell(p, q, px)
                        p["half"] = True
                    else:
                        sell(p, p["qty"], px)
                        close(p, "UPPER_TOUCH", d)
                        continue
            cl = a["c"][i]
            p["last"] = cl
            if mode in ("DON50", "HALF50") and cl < a["pl50"][i]:
                p["flag"] = True
            elif mode == "DON20" and cl < a["pl20"][i]:
                p["flag"] = True
            keep.append(p)
        pos = keep
        held = {p["sym"] for p in pos}
        cands = []
        for s, i in by_date[lkey].get(d, []):
            if s in held:
                continue
            a = arr[s]
            cl, lo = a["c"][i], a["l"][i]
            sl = lo * (1 - db.SL_BUFFER)
            fill = cl * (1 + db.SLIP)
            risk = (fill - sl) / fill
            if sl >= fill or risk > db.MAX_SL_PCT:
                continue
            cands.append((risk, s, cl, sl))
        cands.sort()
        for risk, s, cl, sl in cands[:max(db.MAX_POSITIONS - len(pos), 0)]:
            fill = round(cl * (1 + db.SLIP), 2)
            qty = int(db.POS_VALUE // fill)
            if qty < 1 or qty * fill > cash:
                continue
            cash -= qty * fill
            pos.append(dict(sym=s, entry_date=d, fill=fill, qty=qty, qty0=qty, sl=round(sl, 2), sl0=round(sl, 2),
                            net=0.0, days=0, flag=False, last=cl, half=False))
        for p in pos:
            a = arr[p["sym"]]
            i = a["idx"].get(d)
            if i is not None:
                p["last"] = a["c"][i]
        equity.append((d, cash + sum(p["last"] * p["qty"] for p in pos)))
    return trades, equity, len(pos)


def main():
    data = load_data()
    if len(data) < (30 if os.getenv("SELFTEST") else 300):
        print("STOP: only", len(data), "stocks have data.")
        sys.exit(1)
    first = min(df.index[0] for df in data.values())
    start = first + pd.Timedelta(days=db.WARMUP_DAYS)
    arr, by_date = db.prepare(data)
    add_upper(arr)
    rows, store = [], {}
    for lkey in KEYS:
        for ex in EXITS:
            tr, eq, opn = simulate(arr, by_date, lkey, ex, start)
            m = db.metrics(tr, eq, opn)
            m.update(length=lkey[0], cap=lkey[1], exit=ex)
            rows.append(m)
            store[(lkey[0], ex)] = tr
        print(f"  done {lkey}", flush=True)
    res = pd.DataFrame(rows)
    cols = ["length", "exit", "trades", "win_pct", "net", "ret_pct", "pf", "avg_net", "avg_r", "best_r", "max_dd",
            "avg_days", "last180_net", "sl", "rule", "open_now"]
    cols = [c for c in cols if c in res.columns]
    pd.set_option("display.width", 250)
    pd.set_option("display.max_columns", 50)
    for k in KEYS:
        print(f"\n=== ENTRY LENGTH {k[0]} (step cap {k[1]}) ===")
        print(res[res["length"] == k[0]].sort_values("net", ascending=False)[cols].to_string(index=False))
    res[cols].to_csv("donchian_exit2_summary.csv", index=False)
    # how concentrated is the profit? net without the 5 best trades
    print("\n=== PROFIT WITHOUT THE 5 BEST TRADES (AUTO entries) ===")
    for ex in EXITS:
        t = pd.DataFrame(store[("AUTO", ex)])
        if t.empty:
            continue
        print(f"  {ex:7s} total {t['net'].sum():>10,.0f}   without top 5: {t['net'].sort_values().iloc[:-5].sum():>10,.0f}")


if __name__ == "__main__":
    main()

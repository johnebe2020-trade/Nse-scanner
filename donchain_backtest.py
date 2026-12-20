"""DONCHIAN LOWER-CHANNEL SUPPORT BUY - back-test on Nifty 500 daily candles. PAPER STUDY, no orders.
ENTRY RULE (daily candle, long only)
  1. lower Donchian value now is HIGHER than the lower Donchian value of the previous candle
     (the old low has just dropped out of the window, so the channel stepped up)
     ... but only a SLIGHT step up (like the picture: 21,281 -> 21,743 = +2.2%). The size of the step is limited:
     CAP 3% (tight), CAP 6% (loose) and no cap (for comparison).
  2. this candle's low equals the lower Donchian value (it made the lowest low of the window = support)
  Buy at that candle's close, stop = just below that candle's low (0.1%).
LENGTHS tested: 150, 210, 252 and AUTO (the signal counts if ANY length from 100 to 300, step 10, fires - this is
  the "choose the length so that the old low rolls out exactly at the support candle" idea, done without hindsight).
EXITS tested (the initial stop is always active):
  DON20  close below the lowest low of the previous 20 days, exit next open
  DON50  same with 50 days
  EMA50  close below the 50 EMA, exit next open
  SWING  stop ratchets up to the latest confirmed 3/3 swing low
  ATR3   stop ratchets up to highest close since entry minus 3 x ATR(14)
  R2/R3/R5  full exit at 2R / 3R / 5R (R = entry minus stop)
Sizing: Rs 50,000 per trade, max 12 positions, Rs 5 lakh. Costs/slippage same as the EMA50 study.
Output: log tables + donchian_bt_summary.csv, donchian_bt_trades_best.csv"""
import os
import sys
from collections import Counter

import numpy as np
import pandas as pd

from ema50_backtest import load_data

CAPITAL = 500000
POS_VALUE = 50000
MAX_POSITIONS = 12
MAX_SL_PCT = 0.12
SL_BUFFER = 0.001
SLIP = 0.0005
COST = 0.0025
DP = 15
LENGTHS = {"150": [150], "210": [210], "252": [252], "AUTO": list(range(100, 301, 10))}
CAPS = {"3%": 0.03, "6%": 0.06, "nocap": None}
EXITS = ["DON20", "DON50", "EMA50", "SWING", "ATR3", "R2", "R3", "R5"]
WARMUP_DAYS = 450


def prepare(data):
    arr = {}
    for s, df in data.items():
        o, h, l, c = (df[k].values.astype(float) for k in ("Open", "High", "Low", "Close"))
        n = len(c)
        sr = pd.Series
        ema50 = sr(c).ewm(span=50, adjust=False).mean().values
        tr = np.maximum(h - l, np.maximum(np.abs(h - np.r_[c[0], c[:-1]]), np.abs(l - np.r_[c[0], c[:-1]])))
        atr = sr(tr).rolling(14).mean().values
        pl = {N: sr(l).rolling(N).min().shift(1).values for N in (20, 50)}      # lowest low of the previous N days
        swing = np.full(n, np.nan)                                               # latest confirmed 3/3 swing low
        last = np.nan
        for i in range(n):
            ctr = i - 3
            if ctr >= 3 and l[ctr] <= l[ctr - 3:i + 1].min():
                last = l[ctr]
            swing[i] = last
        sig = {}
        low_s = sr(l)
        for key, lens in LENGTHS.items():
            for cname, cap in CAPS.items():
                fire = np.zeros(n, dtype=bool)
                for L in lens:
                    dc = low_s.rolling(L).min()
                    prev = dc.shift(1)
                    ok = (dc > prev) & (low_s <= dc) & prev.notna()
                    if cap is not None:
                        ok &= (dc / prev - 1) <= cap
                    fire |= ok.values
                sig[(key, cname)] = fire
        arr[s] = dict(idx={d: i for i, d in enumerate(df.index)}, dates=df.index, o=o, h=h, l=l, c=c, ema50=ema50,
                      atr=atr, pl20=pl[20], pl50=pl[50], swing=swing, sig=sig)
    keys = [(k, c) for k in LENGTHS for c in CAPS]
    by_date = {k: {} for k in keys}
    for s, a in arr.items():
        for k in keys:
            for i in np.nonzero(a["sig"][k])[0]:
                by_date[k].setdefault(a["dates"][i], []).append((s, int(i)))
    return arr, by_date


def simulate(arr, by_date, lkey, exit_mode, start):
    """lkey = (length name, cap name)"""
    dates = sorted({d for a in arr.values() for d in a["dates"] if d >= start})
    cash = float(CAPITAL)
    pos, trades, equity = [], [], []
    mult = {"R2": 2, "R3": 3, "R5": 5}.get(exit_mode)

    def sell(p, qty, raw):
        nonlocal cash
        px = raw * (1 - SLIP)
        net = (px - p["fill"]) * qty - (COST * p["fill"] * qty + DP)
        cash += qty * p["fill"] + net
        p["net"] += net
        p["qty"] -= qty

    def close(p, why, d):
        r0 = p["fill"] - p["sl0"]
        trades.append(dict(symbol=p["sym"], entry_date=p["entry_date"], exit_date=d, fill=round(p["fill"], 2),
                           qty=p["qty0"], stop_pct=round(100 * r0 / p["fill"], 2), net=round(p["net"], 2),
                           r=round(p["net"] / (p["qty0"] * r0), 2) if r0 > 0 else 0.0, reason=why, days=p["days"]))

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
            tag = "TRAIL_SL" if p["sl"] > p["sl0"] else "SL"
            if p["flag"]:
                sell(p, p["qty"], op)
                close(p, "RULE_EXIT", d)
                continue
            if op <= p["sl"]:
                sell(p, p["qty"], op)
                close(p, tag, d)
                continue
            if lo <= p["sl"]:
                sell(p, p["qty"], p["sl"])
                close(p, tag, d)
                continue
            if mult and hi >= p["fill"] + mult * (p["fill"] - p["sl0"]):
                sell(p, p["qty"], max(op, p["fill"] + mult * (p["fill"] - p["sl0"])))
                close(p, "TARGET", d)
                continue
            # end of day updates for the next session
            cl = a["c"][i]
            p["last"] = cl
            p["hc"] = max(p["hc"], cl)
            if exit_mode == "DON20" and cl < a["pl20"][i]:
                p["flag"] = True
            elif exit_mode == "DON50" and cl < a["pl50"][i]:
                p["flag"] = True
            elif exit_mode == "EMA50" and cl < a["ema50"][i]:
                p["flag"] = True
            elif exit_mode == "SWING" and not np.isnan(a["swing"][i]) and a["swing"][i] > p["sl"]:
                p["sl"] = a["swing"][i] * (1 - SL_BUFFER)
            elif exit_mode == "ATR3" and not np.isnan(a["atr"][i]):
                p["sl"] = max(p["sl"], p["hc"] - 3 * a["atr"][i])
            keep.append(p)
        pos = keep
        held = {p["sym"] for p in pos}
        cands = []
        for s, i in by_date[lkey].get(d, []):
            if s in held:
                continue
            a = arr[s]
            cl, lo = a["c"][i], a["l"][i]
            sl = lo * (1 - SL_BUFFER)
            fill = cl * (1 + SLIP)
            risk = (fill - sl) / fill
            if sl >= fill or risk > MAX_SL_PCT:
                continue
            cands.append((risk, s, cl, sl))
        cands.sort()
        for risk, s, cl, sl in cands[:max(MAX_POSITIONS - len(pos), 0)]:
            fill = round(cl * (1 + SLIP), 2)
            qty = int(POS_VALUE // fill)
            if qty < 1 or qty * fill > cash:
                continue
            cash -= qty * fill
            pos.append(dict(sym=s, entry_date=d, fill=fill, qty=qty, qty0=qty, sl=round(sl, 2), sl0=round(sl, 2),
                            net=0.0, days=0, flag=False, last=cl, hc=cl))
        for p in pos:                                  # mark open positions (those not seen today keep last price)
            a = arr[p["sym"]]
            i = a["idx"].get(d)
            if i is not None:
                p["last"] = a["c"][i]
        equity.append((d, cash + sum(p["last"] * p["qty"] for p in pos)))
    return trades, equity, len(pos)


def metrics(trades, equity, open_now, last_days=180):
    t = pd.DataFrame(trades)
    if t.empty:
        return dict(trades=0, net=0)
    net = t["net"]
    wins, losses = net[net > 0].sum(), -net[net < 0].sum()
    eq = pd.Series([e for _, e in equity], index=[d for d, _ in equity])
    cut = eq.index[-1] - pd.Timedelta(days=last_days)
    ex = Counter(t["reason"])
    return dict(trades=len(t), win_pct=round(100 * (net > 0).mean(), 1), net=round(net.sum()),
                ret_pct=round(100 * net.sum() / CAPITAL, 1), pf=round(wins / losses, 2) if losses else 99.0,
                avg_net=round(net.mean()), avg_r=round(t["r"].mean(), 2),
                best_r=round(t["r"].max(), 1), max_dd=round((eq - eq.cummax()).min()),
                avg_stop_pct=round(t["stop_pct"].mean(), 1), avg_days=round(t["days"].mean()),
                last180_net=round(t[pd.to_datetime(t["exit_date"]) >= cut]["net"].sum()),
                sl=ex.get("SL", 0), trail=ex.get("TRAIL_SL", 0), rule=ex.get("RULE_EXIT", 0),
                target=ex.get("TARGET", 0), open_now=open_now)


def main():
    data = load_data()
    if len(data) < (30 if os.getenv("SELFTEST") else 300):
        print("STOP: only", len(data), "stocks have data.")
        sys.exit(1)
    first = min(df.index[0] for df in data.values())
    last = max(df.index[-1] for df in data.values())
    start = first + pd.Timedelta(days=WARMUP_DAYS)
    print(f"{len(data)} stocks, candles {first:%Y-%m-%d} to {last:%Y-%m-%d}, trading from {start:%Y-%m-%d}", flush=True)
    arr, by_date = prepare(data)
    for k in by_date:
        print(f"signals length {k[0]} cap {k[1]}: {sum(len(v) for v in by_date[k].values())}", flush=True)
    rows, trade_store = [], {}
    for lkey in by_date:
        for ex in EXITS:
            tr, eq, opn = simulate(arr, by_date, lkey, ex, start)
            m = metrics(tr, eq, opn)
            m.update(length=lkey[0], cap=lkey[1], exit=ex)
            rows.append(m)
            trade_store[(lkey[0], lkey[1], ex)] = tr
        print(f"  done length {lkey[0]} cap {lkey[1]}", flush=True)
    res = pd.DataFrame(rows).sort_values("net", ascending=False)
    cols = ["length", "cap", "exit", "trades", "win_pct", "net", "ret_pct", "pf", "avg_net", "avg_r", "best_r", "max_dd",
            "avg_stop_pct", "avg_days", "last180_net", "sl", "trail", "rule", "target", "open_now"]
    pd.set_option("display.width", 250)
    pd.set_option("display.max_columns", 50)
    print("\n=== ALL COMBINATIONS (sorted by net Rs) ===")
    print(res[cols].to_string(index=False))
    res[cols].to_csv("donchian_bt_summary.csv", index=False)
    print("\n=== BEST EXIT FOR EACH LENGTH + CAP ===")
    print(res.sort_values("net", ascending=False).groupby(["length", "cap"]).head(1)[cols].to_string(index=False))
    print("\n=== AVERAGE OVER ALL EXITS, PER CAP ===")
    print(res.groupby("cap")[["trades", "net", "pf", "avg_r"]].mean().round(2).to_string())
    print("\n=== AVERAGE OVER ALL LENGTHS, PER EXIT ===")
    print(res.groupby("exit")[["net", "pf", "avg_r", "max_dd", "avg_days"]].mean().round(2)
          .sort_values("net", ascending=False).to_string())
    top = res.iloc[0]
    t = pd.DataFrame(trade_store[(top["length"], top["cap"], top["exit"])])
    t.to_csv("donchian_bt_trades_best.csv", index=False)
    if not t.empty:
        t["year"] = pd.to_datetime(t["exit_date"]).dt.year
        print(f"\nBest = length {top['length']} cap {top['cap']} exit {top['exit']}, by exit year:")
        print(t.groupby("year")["net"].agg(["count", "sum"]).round(0).to_string())


if __name__ == "__main__":
    main()

"""HMA + UT Bot, NO STOP LOSS version. One-year backtest, all NSE EQ stocks.
Everything is the same as hma_ut.py (entry, volume surge, sizing, costs,
Rs 5 lakh capital, Rs 2000 target sizing) except the stop loss never exits
the trade. The UT stop distance is still used for the target prices and the
quantity, and as the 'R' yardstick, but nothing sells when it is touched.
Exits tested:
   FIXED20 - half at 1.5R, half at 3R, otherwise sell at the close of bar 20
   FIXED60 - same targets, but wait up to 60 bars
   HMA     - sell at the next open after the HMA turns red (max 60 bars)
Needs hma_ut.py and simple_backtest.py in the same folder."""
import sys
from collections import defaultdict
import numpy as np
import pandas as pd
import simple_backtest as sb
import hma_ut as hu


def fixed_nosl_step(p, i, o, h, c, first, bars):
    done = [(hu.TP1_PART, p["t1"])] if p["half"] else []
    rem = 1 - hu.TP1_PART if p["half"] else 1.0
    if not p["half"] and h[i] >= p["t1"]:
        p["half"] = True
        p["t1"] = p["t1"] if first else max(o[i], p["t1"])
        done = [(hu.TP1_PART, p["t1"])]
        rem = 1 - hu.TP1_PART
    if p["half"] and h[i] >= p["t2"]:
        px = p["t2"] if first else max(o[i], p["t2"])
        return done + [(rem, px)], "T2"
    if p["days"] >= bars:
        return done + [(rem, c[i])], "TIME"
    return None


def run_exit(model, S, pl, j):
    o, h, c, green = S["o"], S["h"], S["c"], S["green"]
    n = len(c)
    if model in ("FIXED20", "FIXED60"):
        bars = 20 if model == "FIXED20" else 60
        pos = dict(t1=pl["t1"], t2=pl["t2"], days=1, half=False)
        k = j
        r = fixed_nosl_step(pos, j, o, h, c, True, bars)
        while r is None and k < n - 1:
            k += 1
            pos["days"] += 1
            r = fixed_nosl_step(pos, k, o, h, c, False, bars)
        if r is None:
            rem = 1 - hu.TP1_PART if pos["half"] else 1.0
            legs = ([(hu.TP1_PART, pos["t1"])] if pos["half"] else []) + [(rem, c[n - 1])]
            return legs, "OPEN", k
        return r[0], r[1], k
    k = j
    while True:
        if k - j + 1 >= hu.TREND_BARS:
            return [(1.0, c[k])], "TIME", k
        if not green[k]:
            if k + 1 < n:
                return [(1.0, o[k + 1])], "HMA", k + 1
            return [(1.0, c[k])], "OPEN", k
        if k >= n - 1:
            return [(1.0, c[k])], "OPEN", k
        k += 1


def simulate(sym, S, first_i, model):
    o, h, dates = S["o"], S["h"], S["dates"]
    n = len(o)
    out = []
    busy = -1
    for i in range(max(first_i, 80), n - 1):
        if i <= busy:
            continue
        pl = hu.plan_at(S, i)
        if pl is None:
            continue
        j = i + 1
        E = pl["entry"]
        if o[j] >= E:
            if o[j] > pl["skip"]:
                continue
            fill = o[j]
        elif h[j] >= E:
            fill = E
        else:
            continue
        legs, why, k = run_exit(model, S, pl, j)
        q = min(pl["qty"], int(hu.CAPITAL * hu.MAX_POSITION_PCT / fill))
        if q < 1:
            continue
        e = fill * (1 + sb.SLIP_PCT)
        risk = fill - pl["sl"]
        if risk <= 0:
            risk = E - pl["sl"]
        gross = sum(f * (px * (1 - sb.SLIP_PCT) - e) for f, px in legs) * q
        cost = sb.COST_PCT * e * q + sb.DP_CHARGE * len(legs)
        pnl = gross - cost
        out.append(dict(sym=sym, entry_date=dates[j], exit_date=dates[min(k, n - 1)],
                        why=why, pnl=pnl, Rn=pnl / (q * risk),
                        risk_pct=pl["risk_pct"], vol_x=pl["vol_x"],
                        days=k - j + 1, value=e * q))
        busy = k
    return out


def peak_money(rows):
    ev = defaultdict(lambda: [0.0, 0.0])
    for t in rows:
        ev[t["entry_date"]][0] += t["value"]
        ev[t["exit_date"]][1] += t["value"]
    cur = peak = 0.0
    over = 0
    for d in sorted(ev):
        cur += ev[d][0]
        peak = max(peak, cur)
        if cur > hu.CAPITAL:
            over += 1
        cur -= ev[d][1]
    return peak, over


def max_dd(rows):
    cum = peak = dd = 0.0
    for t in sorted(rows, key=lambda x: x["exit_date"]):
        cum += t["pnl"]
        peak = max(peak, cum)
        dd = max(dd, peak - cum)
    return dd


def report(name, rows, mid):
    print(f"\n=== {name} ===")
    if not rows:
        print("  no trades")
        return
    print("  group             N  win%   NetR    PF |  H1 N  H1 R |  H2 N  H2 R | HOLDS")
    hu.line("ALL", rows, mid)
    for lab, lo, hi in [("vol 1.5-2.5x", 1.5, 2.5), ("vol 2.5-4x", 2.5, 4),
                        ("vol 4x+", 4, 1e9)]:
        hu.line(lab, [t for t in rows if lo <= t["vol_x"] < hi], mid)
    s = hu.stat(rows)
    r = np.array([t["Rn"] for t in rows])
    p = np.array([t["pnl"] for t in rows])
    peak, over = peak_money(rows)
    print(f"  total P&L Rs {s['pnl']:.0f}  avg per trade Rs {s['pnl'] / s['n']:.0f}"
          f"  avg days held {np.mean([t['days'] for t in rows]):.1f}")
    print(f"  worst trade Rs {p.min():.0f} ({r.min():.1f}R)  avg loser "
          f"Rs {p[p <= 0].mean():.0f}  avg winner Rs {p[p > 0].mean():.0f}")
    print(f"  losers deeper than -1R: {(r <= -1).sum()}  -2R: {(r <= -2).sum()}"
          f"  -3R: {(r <= -3).sum()}  of {len(r)} trades")
    print(f"  max drawdown of closed trades Rs {max_dd(rows):.0f}")
    print(f"  peak money in open trades Rs {peak:.0f} (capital Rs {hu.CAPITAL}); "
          f"days above capital: {over}")
    ex = defaultdict(int)
    for t in rows:
        ex[t["why"]] += 1
    print("  exits:", dict(ex))
    months = defaultdict(list)
    for t in rows:
        months[t["entry_date"].strftime("%Y-%m")].append(t["Rn"])
    print("  by month (N/NetR):", "  ".join(
        f"{m}:{len(v)}/{np.mean(v):.2f}" for m, v in sorted(months.items())))


def main():
    df = pd.read_csv(sb.FILE)
    df.columns = df.columns.str.strip()
    df = df[df["SERIES"].str.strip() == "EQ"]
    symbols = df["SYMBOL"].str.strip().str.upper().tolist()
    data = sb.download_all(symbols)
    print(f"Price data for {len(data)} symbols", flush=True)
    if not data:
        sys.exit("No data downloaded.")
    end = max(d.index[-1] for d in data.values())
    start = end - pd.Timedelta(days=sb.TEST_DAYS)
    mid = start + (end - start) / 2
    print(f"Window {start:%d-%b-%Y} to {end:%d-%b-%Y}; H1 up to "
          f"{mid:%d-%b-%Y}, H2 after", flush=True)
    res = {"FIXED20": [], "FIXED60": [], "HMA": []}
    for s, d in data.items():
        if len(d) < 150:
            continue
        S = hu.prep(d)
        first_i = max(80, int(np.searchsorted(d.index.values,
                                              np.datetime64(start))))
        if first_i >= len(d) - 1:
            continue
        for m in res:
            res[m] += simulate(s, S, first_i, m)
    print({m: len(v) for m, v in res.items()}, "trades")
    report("NO STOP: half at 1.5R, half at 3R, sell at bar 20", res["FIXED20"], mid)
    report("NO STOP: half at 1.5R, half at 3R, wait up to 60 bars", res["FIXED60"], mid)
    report("NO STOP: sell at next open after HMA turns red", res["HMA"], mid)


if __name__ == "__main__":
    main()

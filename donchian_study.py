"""DONCHIAN SIGNAL QUALITY STUDY (study only, no orders, does not touch donchian_paper.py).
For every AUTO / 3% support signal in the Nifty 500 history it records how the signal looked
(how many lengths fired, which first length, size of the step up, reversal candle, volume, trend)
and what the live exit (HALF50 with the 0.1% stop) made from it, one trade per signal, no position limit.
Then it prints win rate, profit factor and average R for each group, so we can see which filter, if any,
separates winners from losers. Output: donchian_study_signals.csv"""
import os
import sys
import numpy as np
import pandas as pd
from ema50_backtest import load_data

LENGTHS = list(range(100, 301, 10))
STEP_CAP = 0.03
SL_BUFFER = 0.001
MAX_SL_PCT = 0.12
SLIP = 0.0005
COST = 0.0025
WARMUP = 320


def one_stock(sym, df):
    o, h, l, c = (df[k].values.astype(float) for k in ("Open", "High", "Low", "Close"))
    v = df["Volume"].values.astype(float)
    n = len(c)
    ls = pd.Series(l)
    fire = np.zeros(n, dtype=bool)
    cnt = np.zeros(n, dtype=int)
    first = np.zeros(n, dtype=int)
    step = np.zeros(n)
    for L in LENGTHS:
        dc = ls.rolling(L).min()
        prev = dc.shift(1)
        ok = ((dc > prev) & (ls <= dc) & prev.notna() & ((dc / prev - 1) <= STEP_CAP)).values
        newly = ok & ~fire
        first[newly] = L
        step[newly] = (dc / prev - 1).values[newly]
        cnt += ok
        fire |= ok
    pm49 = pd.Series(h).rolling(49).max().shift(1).values
    pl50 = ls.rolling(50).min().shift(1).values
    vavg = pd.Series(v).rolling(20).mean().shift(1).values
    sma200 = pd.Series(c).rolling(200).mean().values
    rows = []
    for i in np.nonzero(fire)[0]:
        if i < WARMUP or i >= n - 1:
            continue
        sl = l[i] * (1 - SL_BUFFER)
        fill = c[i] * (1 + SLIP)
        risk = (fill - sl) / fill
        if sl >= fill or risk > MAX_SL_PCT:
            continue
        qty = 1.0
        half = False
        flag = False
        pnl = 0.0
        exit_i, why = n - 1, "OPEN"

        def leg(q, px):
            return (px * (1 - SLIP) - fill) * q - COST * fill * q

        for j in range(i + 1, n):
            if flag:
                pnl += leg(qty, o[j]); exit_i, why = j, "50D_LOW"; qty = 0; break
            if o[j] <= sl:
                pnl += leg(qty, o[j]); exit_i, why = j, "SL"; qty = 0; break
            if l[j] <= sl:
                pnl += leg(qty, sl); exit_i, why = j, "SL"; qty = 0; break
            if not half and not np.isnan(pm49[j]) and h[j] >= pm49[j]:
                pnl += leg(0.5, max(o[j], pm49[j])); qty -= 0.5; half = True
            if not np.isnan(pl50[j]) and c[j] < pl50[j]:
                flag = True
        if qty > 0:
            pnl += leg(qty, c[n - 1])
        rng = max(h[i] - l[i], 1e-9)
        rows.append(dict(symbol=sym, date=df.index[i], cnt=int(cnt[i]), first_len=int(first[i]),
                         step_pct=round(100 * step[i], 2), risk_pct=round(100 * risk, 2),
                         bull=int(c[i] > o[i]), close_pos=round((c[i] - l[i]) / rng, 2),
                         lower_wick=round((min(o[i], c[i]) - l[i]) / rng, 2),
                         vol_ratio=round(v[i] / vavg[i], 2) if vavg[i] and not np.isnan(vavg[i]) else np.nan,
                         above200=int(c[i] > sma200[i]) if not np.isnan(sma200[i]) else -1,
                         days=exit_i - i, why=why, half=int(half),
                         r=round(pnl / (fill - sl), 2), net_pct=round(100 * pnl / fill, 2)))
    return rows


def table(t, col, bins=None, labels=None):
    g = pd.cut(t[col], bins=bins, labels=labels, include_lowest=True) if bins is not None else t[col]
    out = []
    for k, d in t.groupby(g, observed=True):
        w, lo = d.loc[d.r > 0, "r"].sum(), -d.loc[d.r < 0, "r"].sum()
        out.append(dict(group=k, n=len(d), win_pct=round(100 * (d.r > 0).mean(), 1),
                        pf=round(w / lo, 2) if lo else 99.0, avg_r=round(d.r.mean(), 2),
                        median_r=round(d.r.median(), 2)))
    print(f"\n--- by {col} ---")
    print(pd.DataFrame(out).to_string(index=False))


def main():
    data = load_data()
    if len(data) < (30 if os.getenv("SELFTEST") else 300):
        print("STOP: only", len(data), "stocks have data.")
        sys.exit(1)
    rows = []
    for s, df in data.items():
        if len(df) > WARMUP + 5:
            rows += one_stock(s, df)
    t = pd.DataFrame(rows)
    print("signals:", len(t))
    if t.empty:
        return
    t.to_csv("donchian_study_signals.csv", index=False)
    w, lo = t.loc[t.r > 0, "r"].sum(), -t.loc[t.r < 0, "r"].sum()
    print(f"ALL: n {len(t)}  win {100 * (t.r > 0).mean():.1f}%  PF {w / lo:.2f}  avg R {t.r.mean():.2f}")
    table(t, "cnt", [0, 1, 2, 4, 7, 99], ["1", "2", "3-4", "5-7", "8+"])
    table(t, "first_len", [0, 150, 200, 250, 300], ["100-150", "160-200", "210-250", "260-300"])
    table(t, "step_pct", [-0.01, 1, 2, 3.01], ["0-1%", "1-2%", "2-3%"])
    table(t, "bull")
    table(t, "close_pos", [-0.01, 0.33, 0.66, 1.0], ["low third", "middle", "top third"])
    table(t, "lower_wick", [-0.01, 0.2, 0.5, 1.0], ["<20%", "20-50%", ">50% (hammer)"])
    table(t, "vol_ratio", [0, 1, 1.5, 2.5, 1000], ["<1x", "1-1.5x", "1.5-2.5x", ">2.5x"])
    table(t, "above200")
    table(t, "risk_pct", [0, 2, 4, 8, 12], ["<2%", "2-4%", "4-8%", "8-12%"])
    t["year"] = pd.to_datetime(t["date"]).dt.year
    table(t, "year")
    print("\n--- simple filter combinations ---")
    for name, m in [("cnt>=2", t.cnt >= 2), ("cnt>=3", t.cnt >= 3), ("bull candle", t.bull == 1),
                    ("close in top half", t.close_pos >= 0.5), ("cnt>=2 and bull", (t.cnt >= 2) & (t.bull == 1)),
                    ("hammer wick>=30%", t.lower_wick >= 0.3), ("vol>=1.5x", t.vol_ratio >= 1.5)]:
        d = t[m]
        if len(d):
            w2, l2 = d.loc[d.r > 0, "r"].sum(), -d.loc[d.r < 0, "r"].sum()
            print(f"{name:22s} n {len(d):5d} ({100 * len(d) / len(t):.0f}% kept)  win {100 * (d.r > 0).mean():.1f}%  "
                  f"PF {w2 / l2 if l2 else 99:.2f}  avg R {d.r.mean():.2f}")


if __name__ == "__main__":
    main()

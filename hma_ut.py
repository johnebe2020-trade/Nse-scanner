"""HMA + UT Bot strategy, one-year backtest on all NSE EQ stocks.
Entry : HMA trend line turns green AND volume surge (signal at the close,
        buy-stop above that day's high next session, same as the scanner).
Stop  : UT Bot ATR trailing stop value on the signal day.
Exits tested side by side:
   FIXED  - half at 1.5R, half at 3R, 20 bars (same as before)
   UT     - stop trails up with the UT Bot line, no target
   HMA    - sell at next open after the HMA turns red, UT stop as hard stop
Uses simple_backtest.py only for the data download and cost settings."""
import sys
from collections import defaultdict
import numpy as np
import pandas as pd
import simple_backtest as sb

# ---------------- SETTINGS ----------------
HMA_LEN = 55                 # your TradingView HMA length
HMA_LAG = 2                  # green when HMA > HMA two bars ago
VOL_MULT = 1.5               # volume surge = volume / 20-day average
MIN_PRICE = 20
MIN_AVG_VOL = 100000
UT_KEY, UT_ATR = 1.0, 10     # UT Bot defaults (key value, ATR period)
MAX_SL_PCT = 10.0            # skip if the stop is further than this
ENTRY_BUFFER = 0.002
GAP_LIMIT = 0.03
T1_R, T2_R = 1.5, 3.0
TP1_PART = 0.5
FIXED_BARS = 20
TREND_BARS = 60              # time exit for the two trend exits
CAPITAL = 500000
TARGET_PROFIT = 2000         # rupees if 1.5R is reached (sets quantity)
MAX_POSITION_PCT = 0.20
MIN_N_HALF = 100


def tick(x):
    return round(round(x / 0.05) * 0.05, 2)


def wma(a, n):
    out = np.full(len(a), np.nan)
    if len(a) < n:
        return out
    w = np.arange(1, n + 1, dtype=float)
    win = np.lib.stride_tricks.sliding_window_view(a, n)
    out[n - 1:] = (win @ w) / w.sum()
    return out


def hma(c, n):
    h = int(n / 2)
    s = int(round(np.sqrt(n)))
    raw = 2 * wma(c, h) - wma(c, n)
    return wma(raw, s)


def ut_bot(c, atr, key):
    """UT Bot Alerts trailing stop (same recursion as the Pine script)."""
    n = len(c)
    stop = np.zeros(n)
    nloss = key * atr
    stop[0] = c[0] - nloss[0] if nloss[0] == nloss[0] else c[0]
    for i in range(1, n):
        p = stop[i - 1]
        if c[i] > p and c[i - 1] > p:
            stop[i] = max(p, c[i] - nloss[i])
        elif c[i] < p and c[i - 1] < p:
            stop[i] = min(p, c[i] + nloss[i])
        elif c[i] > p:
            stop[i] = c[i] - nloss[i]
        else:
            stop[i] = c[i] + nloss[i]
    return stop


def prep(d):
    o, h, l, c, v = (d["Open"].values, d["High"].values, d["Low"].values,
                     d["Close"].values, d["Volume"].values)
    cs = d["Close"]
    pc = cs.shift(1)
    tr = pd.concat([d["High"] - d["Low"], (d["High"] - pc).abs(),
                    (d["Low"] - pc).abs()], axis=1).max(axis=1)
    atr = tr.ewm(alpha=1 / UT_ATR, adjust=False).mean().values
    hm = hma(c.astype(float), HMA_LEN)
    green = np.zeros(len(c), dtype=bool)
    for i in range(HMA_LAG, len(c)):
        if hm[i] == hm[i] and hm[i - HMA_LAG] == hm[i - HMA_LAG]:
            green[i] = hm[i] > hm[i - HMA_LAG]
    avgv = d["Volume"].rolling(20).mean().values
    return dict(o=o, h=h, l=l, c=c, v=v, hma=hm, green=green,
                ut=ut_bot(c.astype(float), atr, UT_KEY), avgv=avgv,
                dates=d.index)


def plan_at(S, i):
    if i < 80:
        return None
    if not (S["green"][i] and not S["green"][i - 1]):
        return None
    c0 = S["c"][i]
    if c0 < MIN_PRICE or not (S["avgv"][i] >= MIN_AVG_VOL):
        return None
    vol_x = S["v"][i] / S["avgv"][i]
    if vol_x < VOL_MULT:
        return None
    ut = S["ut"][i]
    sl_raw = ut if c0 > ut else S["l"][i] * 0.998
    entry = tick(S["h"][i] * (1 + ENTRY_BUFFER))
    sl = tick(sl_raw)
    risk = entry - sl
    if risk <= 0:
        return None
    risk_pct = risk / entry * 100
    if risk_pct > MAX_SL_PCT:
        return None
    q = max(1, int(round(TARGET_PROFIT / (T1_R * risk))))
    return dict(entry=entry, sl=sl, risk_pct=risk_pct, vol_x=vol_x,
                t1=tick(entry + T1_R * risk), t2=tick(entry + T2_R * risk),
                skip=tick(entry * (1 + GAP_LIMIT)), qty=q)


# ---------------- exits ----------------
def fixed_step(p, i, o, h, l, c, first):
    done = [(TP1_PART, p["t1"])] if p["half"] else []
    rem = 1 - TP1_PART if p["half"] else 1.0
    if l[i] <= p["sl"]:
        px = p["sl"] if first else min(o[i], p["sl"])
        return done + [(rem, px)], "SL2" if p["half"] else "SL"
    if not p["half"] and h[i] >= p["t1"]:
        p["half"] = True
        p["t1"] = p["t1"] if first else max(o[i], p["t1"])
        done = [(TP1_PART, p["t1"])]
        rem = 1 - TP1_PART
    if p["half"] and h[i] >= p["t2"]:
        px = p["t2"] if first else max(o[i], p["t2"])
        return done + [(rem, px)], "T2"
    if p["days"] >= FIXED_BARS:
        return done + [(rem, c[i])], "TIME"
    return None


def run_exit(model, S, pl, j, fill):
    o, h, l, c, ut, green = S["o"], S["h"], S["l"], S["c"], S["ut"], S["green"]
    n = len(c)
    if model == "FIXED":
        pos = dict(sl=pl["sl"], t1=pl["t1"], t2=pl["t2"], days=1, half=False)
        k = j
        r = fixed_step(pos, j, o, h, l, c, True)
        while r is None and k < n - 1:
            k += 1
            pos["days"] += 1
            r = fixed_step(pos, k, o, h, l, c, False)
        if r is None:
            rem = 1 - TP1_PART if pos["half"] else 1.0
            legs = ([(TP1_PART, pos["t1"])] if pos["half"] else []) + [(rem, c[n - 1])]
            return legs, "OPEN", k
        return r[0], r[1], k
    stop = pl["sl"]
    k = j
    while True:
        if k > j and model == "UT" and c[k - 1] > ut[k - 1]:
            stop = max(stop, ut[k - 1])
        if l[k] <= stop:
            px = stop if k == j else min(o[k], stop)
            return [(1.0, px)], "SL" if stop == pl["sl"] else "UT", k
        if k - j + 1 >= TREND_BARS:
            return [(1.0, c[k])], "TIME", k
        if model == "HMA" and not green[k]:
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
        pl = plan_at(S, i)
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
        legs, why, k = run_exit(model, S, pl, j, fill)
        q = min(pl["qty"], int(CAPITAL * MAX_POSITION_PCT / fill))
        if q < 1:
            continue
        e = fill * (1 + sb.SLIP_PCT)
        risk = fill - pl["sl"]
        if risk <= 0:
            risk = E - pl["sl"]
        gross = sum(f * (px * (1 - sb.SLIP_PCT) - e) for f, px in legs) * q
        cost = sb.COST_PCT * e * q + sb.DP_CHARGE * len(legs)
        pnl = gross - cost
        out.append(dict(sym=sym, entry_date=dates[j], why=why, pnl=pnl,
                        Rn=pnl / (q * risk), risk_pct=pl["risk_pct"],
                        vol_x=pl["vol_x"], days=k - j + 1, value=e * q))
        busy = k
    return out


# ---------------- reporting ----------------
def stat(rows):
    if not rows:
        return None
    r = np.array([x["Rn"] for x in rows])
    pos, neg = r[r > 0].sum(), -r[r <= 0].sum()
    return dict(n=len(r), win=(r > 0).mean() * 100, R=r.mean(),
                pf=(pos / neg) if neg > 0 else float("inf"),
                pnl=sum(x["pnl"] for x in rows))


def line(lab, rows, mid):
    s = stat(rows)
    if not s:
        print(f"  {lab:<14}     0")
        return
    a = stat([t for t in rows if t["entry_date"] <= mid])
    b = stat([t for t in rows if t["entry_date"] > mid])
    fa = f"{a['n']:>4} {a['R']:>5.2f}" if a else "   0    --"
    fb = f"{b['n']:>4} {b['R']:>5.2f}" if b else "   0    --"
    ok = (a and b and a["n"] >= MIN_N_HALF and b["n"] >= MIN_N_HALF
          and a["R"] > 0 and b["R"] > 0)
    print(f"  {lab:<14} {s['n']:>5} {s['win']:>4.0f}% {s['R']:>6.2f} "
          f"{sb.fmt_pf(s['pf']):>5} | {fa} | {fb} | {'YES' if ok else ''}")


def report(name, rows, mid):
    print(f"\n=== {name} ===")
    if not rows:
        print("  no trades")
        return
    print("  group             N  win%   NetR    PF |  H1 N  H1 R |  H2 N  H2 R | HOLDS")
    line("ALL", rows, mid)
    for lab, lo, hi in [("vol 1.5-2.5x", 1.5, 2.5), ("vol 2.5-4x", 2.5, 4),
                        ("vol 4x+", 4, 1e9)]:
        line(lab, [t for t in rows if lo <= t["vol_x"] < hi], mid)
    for lab, lo, hi in [("risk <3%", 0, 3), ("risk 3-6%", 3, 6),
                        ("risk 6-10%", 6, 10.01)]:
        line(lab, [t for t in rows if lo <= t["risk_pct"] < hi], mid)
    s = stat(rows)
    print(f"  total P&L at the paper sizing: Rs {s['pnl']:.0f}  avg per "
          f"trade Rs {s['pnl'] / s['n']:.0f}  avg days held "
          f"{np.mean([t['days'] for t in rows]):.1f}  avg position "
          f"Rs {np.mean([t['value'] for t in rows]):.0f}")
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
    res = {"FIXED": [], "UT": [], "HMA": []}
    for s, d in data.items():
        if len(d) < 150:
            continue
        S = prep(d)
        first_i = max(80, int(np.searchsorted(d.index.values,
                                              np.datetime64(start))))
        if first_i >= len(d) - 1:
            continue
        for m in res:
            res[m] += simulate(s, S, first_i, m)
    print({m: len(v) for m, v in res.items()}, "trades")
    report("EXIT FIXED: half at 1.5R, half at 3R, 20 bars", res["FIXED"], mid)
    report("EXIT UT: stop trails with UT Bot line, no target", res["UT"], mid)
    report("EXIT HMA: sell at next open after HMA turns red", res["HMA"], mid)


if __name__ == "__main__":
    main()

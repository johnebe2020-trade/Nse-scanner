"""Relative Strength + Supertrend swing backtest, all NSE EQ stocks, 2 years.
Standalone (no other imports).
RS-55 = (stock close / Nifty close) / same ratio 55 bars ago - 1  (your
TradingView 'Relative Strength' indicator: close, NSE:NIFTY, period 55).
Supertrend = 10, 3 (same as your chart and the scanner).

Two entry types x three filter sets x two exits = 12 fixed variants:
 ENTRY  FLIP : Supertrend turns green today
        PULL : Supertrend green for 5+ bars, the day's low touched the 20 EMA,
               close back above the 20 EMA on a green candle
 FILTER F0   : none (only liquidity, volume >= 1.2x, not stretched)
        F1   : F0 + RS-55 above zero and higher than 5 bars ago
        F2   : F1 + Nifty closes above its own 50 EMA (market regime)
 EXIT   TRAIL: stop = Supertrend line, trails up daily; sell on a stop hit or
               at the next open after Supertrend turns red; max 60 bars
        FIXED: initial stop = Supertrend line; half at 1.5R, half at 3R,
               20 bars (stop stays)
Entry order: buy-stop above the signal day's high next session (skip if it
opens 3% above). Quantity so that 1.5R is about Rs 2000; capital Rs 5 lakh."""
import sys
from collections import defaultdict
import numpy as np
import pandas as pd

# ---------------- SETTINGS ----------------
FILE = "EQUITY_L.csv"
CAPITAL = 500000
TARGET_PROFIT = 2000
MAX_POSITION_PCT = 0.20
MIN_PRICE = 20
MIN_AVG_VOL = 100000
VOL_MIN = 1.2                 # volume today / 20-day average
ST_PERIOD, ST_MULT = 10, 3.0
RS_LEN = 55
RS_RISE = 5                   # RS must be higher than this many bars ago
EMA_PULL = 20
ST_BARS = 5                   # PULL: Supertrend green for at least this long
NIFTY_EMA = 50
MAX_STRETCH_PCT = 8.0         # stop distance limit (close vs Supertrend line)
MIN_RISK_PCT = 0.5
ENTRY_BUFFER = 0.002
GAP_LIMIT = 0.03
T1_R, T2_R = 1.5, 3.0
TP1_PART = 0.5
FIXED_BARS = 20
TRAIL_BARS = 60
TEST_DAYS = 730               # two years
HISTORY = "5y"                # download length (warm-up for indicators)
SLIP_PCT = 0.0005
COST_PCT = 0.0025
DP_CHARGE = 15
MIN_N_HALF = 100
ENTRIES = ["FLIP", "PULL"]
FILTERS = ["F0", "F1", "F2"]
EXITS = ["TRAIL", "FIXED"]


def tick(x):
    return round(round(x / 0.05) * 0.05, 2)


def fmt_pf(x):
    return "inf" if x == float("inf") else f"{x:.2f}"


# ---------------- DATA ----------------
def extract(data, t):
    try:
        d = data[t]
    except KeyError:
        return None
    try:
        d = d.dropna(subset=["Open", "High", "Low", "Close"]).copy()
        d = d[(d["Low"] > 0) & (d["High"] >= d["Low"])]
        if len(d) < 200:
            return None
        d.index = pd.to_datetime(d.index).tz_localize(None).normalize()
        d["Volume"] = d["Volume"].fillna(0)
        return d
    except Exception:
        return None


def download_all(symbols):
    import yfinance as yf
    out = {}
    for i in range(0, len(symbols), 100):
        chunk = symbols[i:i + 100]
        tk = [s + ".NS" for s in chunk]
        try:
            data = yf.download(tk, period=HISTORY, interval="1d",
                               group_by="ticker", auto_adjust=True,
                               threads=True, progress=False)
        except Exception as e:
            print("chunk failed", i, e, flush=True)
            continue
        for s, t in zip(chunk, tk):
            d = extract(data, t)
            if d is not None:
                out[s] = d
        print(f"downloaded {min(i + 100, len(symbols))}/{len(symbols)}",
              flush=True)
    return out


def download_nifty():
    import yfinance as yf
    df = yf.download("^NSEI", period=HISTORY, interval="1d",
                     auto_adjust=True, progress=False)
    if isinstance(df.columns, pd.MultiIndex):
        df.columns = df.columns.get_level_values(0)
    s = df["Close"].dropna()
    s.index = pd.to_datetime(s.index).tz_localize(None).normalize()
    return s


# ---------------- INDICATORS ----------------
def supertrend(high, low, close, period=10, mult=3.0):
    hl2 = (high + low) / 2
    pc = close.shift(1)
    tr = pd.concat([high - low, (high - pc).abs(), (low - pc).abs()],
                   axis=1).max(axis=1)
    atr = tr.ewm(alpha=1 / period, adjust=False).mean()
    ub = (hl2 + mult * atr).values
    lb = (hl2 - mult * atr).values
    c = close.values
    n = len(c)
    fu, fl = ub.copy(), lb.copy()
    st = np.zeros(n)
    up = np.ones(n, dtype=bool)
    st[0] = fl[0]
    for i in range(1, n):
        fu[i] = ub[i] if (ub[i] < fu[i - 1] or c[i - 1] > fu[i - 1]) else fu[i - 1]
        fl[i] = lb[i] if (lb[i] > fl[i - 1] or c[i - 1] < fl[i - 1]) else fl[i - 1]
        if up[i - 1]:
            if c[i] < fl[i]:
                up[i], st[i] = False, fu[i]
            else:
                up[i], st[i] = True, fl[i]
        else:
            if c[i] > fu[i]:
                up[i], st[i] = True, fl[i]
            else:
                up[i], st[i] = False, fu[i]
    return st, up


def prep(d, nifty, regime):
    c = d["Close"]
    st, up = supertrend(d["High"], d["Low"], c, ST_PERIOD, ST_MULT)
    nf = nifty.reindex(d.index).ffill()
    ratio = (c / nf).values
    rs = np.full(len(c), np.nan)
    rs[RS_LEN:] = ratio[RS_LEN:] / ratio[:-RS_LEN] - 1
    reg = regime.reindex(d.index).ffill().fillna(False).values.astype(bool)
    run = np.zeros(len(c), dtype=int)            # bars Supertrend has been up
    for i in range(len(c)):
        run[i] = (run[i - 1] + 1 if i > 0 else 1) if up[i] else 0
    return dict(o=d["Open"].values, h=d["High"].values, l=d["Low"].values,
                c=c.values, v=d["Volume"].values,
                avgv=d["Volume"].rolling(20).mean().values,
                ema20=c.ewm(span=EMA_PULL, adjust=False).mean().values,
                st=st, up=up, run=run, rs=rs, reg=reg, dates=d.index)


# ---------------- SIGNAL ----------------
def plan_at(S, i, entry_kind, filt):
    if i < 120 or not S["up"][i]:
        return None
    c0 = S["c"][i]
    if c0 < MIN_PRICE or not (S["avgv"][i] >= MIN_AVG_VOL):
        return None
    if S["v"][i] / S["avgv"][i] < VOL_MIN:
        return None
    if entry_kind == "FLIP":
        if S["up"][i - 1]:
            return None
    else:
        if S["run"][i] < ST_BARS:
            return None
        if not (S["l"][i] <= S["ema20"][i] < c0 and c0 > S["o"][i]):
            return None
    if filt in ("F1", "F2"):
        r = S["rs"]
        if not (r[i] == r[i] and r[i - RS_RISE] == r[i - RS_RISE]
                and r[i] > 0 and r[i] > r[i - RS_RISE]):
            return None
    if filt == "F2" and not S["reg"][i]:
        return None
    entry = tick(S["h"][i] * (1 + ENTRY_BUFFER))
    sl = tick(S["st"][i])
    risk = entry - sl
    if risk <= 0:
        return None
    risk_pct = risk / entry * 100
    if risk_pct < MIN_RISK_PCT or risk_pct > MAX_STRETCH_PCT:
        return None
    q = max(1, int(round(TARGET_PROFIT / (T1_R * risk))))
    return dict(entry=entry, sl=sl, risk_pct=risk_pct, qty=q,
                t1=tick(entry + T1_R * risk), t2=tick(entry + T2_R * risk),
                skip=tick(entry * (1 + GAP_LIMIT)))


# ---------------- EXITS ----------------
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


def run_exit(kind, S, pl, j):
    o, h, l, c, st, up = S["o"], S["h"], S["l"], S["c"], S["st"], S["up"]
    n = len(c)
    if kind == "FIXED":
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
        if k > j:
            if not up[k - 1]:                      # Supertrend turned red
                return [(1.0, o[k])], "STFLIP", k
            stop = max(stop, st[k - 1])
        if l[k] <= stop:
            px = stop if k == j else min(o[k], stop)
            return [(1.0, px)], "STOP", k
        if k - j + 1 >= TRAIL_BARS:
            return [(1.0, c[k])], "TIME", k
        if k >= n - 1:
            return [(1.0, c[k])], "OPEN", k
        k += 1


def simulate(sym, S, first_i, entry_kind, filt, exit_kind):
    o, h, dates = S["o"], S["h"], S["dates"]
    n = len(o)
    out = []
    busy = -1
    for i in range(max(first_i, 120), n - 1):
        if i <= busy:
            continue
        pl = plan_at(S, i, entry_kind, filt)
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
        legs, why, k = run_exit(exit_kind, S, pl, j)
        q = min(pl["qty"], int(CAPITAL * MAX_POSITION_PCT / fill))
        if q < 1:
            continue
        e = fill * (1 + SLIP_PCT)
        risk = fill - pl["sl"]
        if risk <= 0:
            risk = E - pl["sl"]
        gross = sum(f * (px * (1 - SLIP_PCT) - e) for f, px in legs) * q
        cost = COST_PCT * e * q + DP_CHARGE * len(legs)
        pnl = gross - cost
        out.append(dict(sym=sym, entry_date=dates[j], exit_date=dates[min(k, n - 1)],
                        why=why, pnl=pnl, Rn=pnl / (q * risk),
                        risk_pct=pl["risk_pct"], days=k - j + 1, value=e * q))
        busy = k
    return out


# ---------------- REPORT ----------------
def stat(rows):
    if not rows:
        return None
    r = np.array([x["Rn"] for x in rows])
    pos, neg = r[r > 0].sum(), -r[r <= 0].sum()
    return dict(n=len(r), win=(r > 0).mean() * 100, R=r.mean(),
                pf=(pos / neg) if neg > 0 else float("inf"),
                pnl=sum(x["pnl"] for x in rows))


def summary_line(lab, rows, mid):
    s = stat(rows)
    if not s:
        print(f"  {lab:<16}     0")
        return None
    a = stat([t for t in rows if t["entry_date"] <= mid])
    b = stat([t for t in rows if t["entry_date"] > mid])
    fa = f"{a['n']:>4} {a['R']:>5.2f}" if a else "   0    --"
    fb = f"{b['n']:>4} {b['R']:>5.2f}" if b else "   0    --"
    ok = bool(a and b and a["n"] >= MIN_N_HALF and b["n"] >= MIN_N_HALF
              and a["R"] > 0 and b["R"] > 0)
    print(f"  {lab:<16} {s['n']:>5} {s['win']:>4.0f}% {s['R']:>6.2f} "
          f"{fmt_pf(s['pf']):>5} | {fa} | {fb} | {s['pnl']:>8.0f} | "
          f"{'YES' if ok else ''}")
    return s, ok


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
        if cur > CAPITAL:
            over += 1
        cur -= ev[d][1]
    return peak, over


def detail(lab, rows, mid):
    print(f"\n=== DETAIL {lab} ===")
    print("  group             N  win%   NetR    PF |  H1 N  H1 R |  H2 N  H2 R |    P&L | HOLDS")
    summary_line("ALL", rows, mid)
    for nm, lo, hi in [("risk <3%", 0, 3), ("risk 3-6%", 3, 6),
                       ("risk 6-8%", 6, 8.01)]:
        sub = [t for t in rows if lo <= t["risk_pct"] < hi]
        if sub:
            summary_line(nm, sub, mid)
    peak, over = peak_money(rows)
    print(f"  avg days held {np.mean([t['days'] for t in rows]):.1f}  avg "
          f"position Rs {np.mean([t['value'] for t in rows]):.0f}  peak money "
          f"in open trades Rs {peak:.0f}; days above capital: {over}")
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
    df = pd.read_csv(FILE)
    df.columns = df.columns.str.strip()
    df = df[df["SERIES"].str.strip() == "EQ"]
    symbols = df["SYMBOL"].str.strip().str.upper().tolist()
    nifty = download_nifty()
    print(f"Nifty bars: {len(nifty)}, last {nifty.index[-1]:%d-%b-%Y}", flush=True)
    regime = nifty > nifty.ewm(span=NIFTY_EMA, adjust=False).mean()
    data = download_all(symbols)
    print(f"Stocks with data: {len(data)}", flush=True)
    if not data:
        sys.exit("No data downloaded.")
    end = max(d.index[-1] for d in data.values())
    start = end - pd.Timedelta(days=TEST_DAYS)
    mid = start + (end - start) / 2
    print(f"Window {start:%d-%b-%Y} to {end:%d-%b-%Y}; H1 up to "
          f"{mid:%d-%b-%Y}, H2 after", flush=True)
    combos = [(e, f, x) for e in ENTRIES for f in FILTERS for x in EXITS]
    res = {c: [] for c in combos}
    for s, d in data.items():
        S = prep(d, nifty, regime)
        first_i = max(120, int(np.searchsorted(d.index.values,
                                               np.datetime64(start))))
        if first_i >= len(d) - 1:
            continue
        for c in combos:
            res[c] += simulate(s, S, first_i, *c)
    print("\nSUMMARY OF ALL 12 VARIANTS (both halves, after costs)")
    print("  variant              N  win%   NetR    PF |  H1 N  H1 R |  H2 N  H2 R |    P&L | HOLDS")
    scored = []
    for c in combos:
        r = summary_line(" ".join(c), res[c], mid)
        if r:
            scored.append((r[1], r[0]["R"] if r[0]["n"] >= 50 else -9, c))
    scored.sort(key=lambda t: (t[0], t[1]), reverse=True)
    for ok, R, c in scored[:2]:
        detail(" ".join(c), res[c], mid)


if __name__ == "__main__":
    main()

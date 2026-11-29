"""ATH breakout backtest, all NSE EQ stocks (standalone, no other imports).
Rules (your setup):
 1. The stock has tested its all-time high several times: counted as days in
    the last 250 bars whose high came within TOUCH_PCT of the ATH (the ATH day
    itself counts as one). Results are shown for 1, 2 and 3+ touches.
 2. Breakout: the close is above the previous all-time high, and the day
    before was not itself a breakout close.
 3. Volume between VOL_LO and VOL_HI times the 20-day average.
 4. Buy-stop above the breakout day's high next session (skip if it opens
    more than 3% above). Sell the whole position at +10% from the buy price.
    Stop loss tested three ways: breakout candle low (CANDLE), lowest low of
    the last 10 bars (SWING10), just under the old ATH level (LEVEL).
Quantity: Rs 2000 / (10% of price) = about Rs 20,000 per trade. Capital Rs 5
lakh. Same costs as the other backtests. Needs a long price history, so the
download is period=max and only stocks with 3+ years of data are used."""
import sys
from collections import defaultdict
import numpy as np
import pandas as pd

# ---------------- SETTINGS ----------------
FILE = "EQUITY_L.csv"
CAPITAL = 500000
TARGET_PROFIT = 2000          # rupees when the 10% target is hit
TARGET_PCT = 0.10
MAX_POSITION_PCT = 0.20
MIN_HISTORY = 750             # bars of history needed (about 3 years)
TOUCH_PCT = 0.02              # a touch = high within 2% of the ATH
TOUCH_LOOK = 250              # look back one year for touches
TOUCH_GAP = 5                 # touches closer than 5 bars count as one
VOL_LO, VOL_HI = 2.0, 4.0
MIN_PRICE = 20
MIN_AVG_VOL = 100000
MIN_RISK_PCT = 0.5            # skip if the stop is closer than this
MAX_SL_PCT = 10.0             # skip if the stop is further than this
ENTRY_BUFFER = 0.002
GAP_LIMIT = 0.03
MAX_BARS = 40                 # time exit if neither target nor stop is hit
TEST_DAYS = 730               # two years, so there are enough trades
SLIP_PCT = 0.0005
COST_PCT = 0.0025
DP_CHARGE = 15
MIN_N_HALF = 100
STOPS = ["CANDLE", "SWING10", "LEVEL"]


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
        if len(d) < MIN_HISTORY:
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
            data = yf.download(tk, period="max", interval="1d",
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


# ---------------- SIGNAL ----------------
def prep(d):
    h = d["High"].values
    ath_prev = np.full(len(h), np.nan)
    ath_prev[1:] = np.maximum.accumulate(h)[:-1]
    return dict(o=d["Open"].values, h=h, l=d["Low"].values,
                c=d["Close"].values, v=d["Volume"].values,
                avgv=d["Volume"].rolling(20).mean().values,
                ath=ath_prev, dates=d.index)


def count_touches(S, i):
    """Distinct tests of the ATH in the last TOUCH_LOOK bars before day i."""
    lvl = S["ath"][i]
    lo = max(0, i - TOUCH_LOOK)
    hs = S["h"][lo:i]
    idx = np.nonzero(hs >= lvl * (1 - TOUCH_PCT))[0] + lo
    if len(idx) == 0:
        return 0
    n, last = 1, idx[0]
    for t in idx[1:]:
        if t - last >= TOUCH_GAP:
            n += 1
        last = t
    return n


def plan_at(S, i, stop_kind):
    if i < MIN_HISTORY:
        return None
    a = S["ath"]
    c = S["c"]
    if not (c[i] > a[i]):
        return None
    if c[i - 1] > a[i - 1]:                 # yesterday was already a breakout
        return None
    if c[i] < MIN_PRICE or not (S["avgv"][i] >= MIN_AVG_VOL):
        return None
    vol_x = S["v"][i] / S["avgv"][i]
    if not (VOL_LO <= vol_x <= VOL_HI):
        return None
    entry = tick(S["h"][i] * (1 + ENTRY_BUFFER))
    if stop_kind == "CANDLE":
        sl = tick(S["l"][i] * 0.998)
    elif stop_kind == "SWING10":
        sl = tick(S["l"][i - 9:i + 1].min() * 0.998)
    else:
        sl = tick(a[i] * 0.99)
    risk = entry - sl
    if risk <= 0:
        return None
    risk_pct = risk / entry * 100
    if risk_pct < MIN_RISK_PCT or risk_pct > MAX_SL_PCT:
        return None
    q = max(1, int(round(TARGET_PROFIT / (TARGET_PCT * entry))))
    return dict(entry=entry, sl=sl, risk_pct=risk_pct, vol_x=vol_x, qty=q,
                skip=tick(entry * (1 + GAP_LIMIT)),
                touches=count_touches(S, i))


def step(p, i, o, h, l, c, first):
    if l[i] <= p["sl"]:                      # stop first inside a bar
        return (p["sl"] if first else min(o[i], p["sl"])), "SL"
    if h[i] >= p["tgt"]:
        return (p["tgt"] if first else max(o[i], p["tgt"])), "TARGET"
    if p["days"] >= MAX_BARS:
        return c[i], "TIME"
    return None


def simulate(sym, S, first_i, stop_kind):
    o, h, l, c, dates = S["o"], S["h"], S["l"], S["c"], S["dates"]
    n = len(c)
    out = []
    busy = -1
    for i in range(max(first_i, MIN_HISTORY), n - 1):
        if i <= busy:
            continue
        pl = plan_at(S, i, stop_kind)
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
        pos = dict(sl=pl["sl"], tgt=fill * (1 + TARGET_PCT), days=1)
        k = j
        r = step(pos, j, o, h, l, c, True)
        while r is None and k < n - 1:
            k += 1
            pos["days"] += 1
            r = step(pos, k, o, h, l, c, False)
        if r is None:
            r = (c[n - 1], "OPEN")
        px, why = r
        q = min(pl["qty"], int(CAPITAL * MAX_POSITION_PCT / fill))
        if q < 1:
            continue
        e = fill * (1 + SLIP_PCT)
        risk = fill - pl["sl"]
        if risk <= 0:
            risk = E - pl["sl"]
        gross = q * (px * (1 - SLIP_PCT) - e)
        cost = COST_PCT * e * q + DP_CHARGE
        pnl = gross - cost
        out.append(dict(sym=sym, entry_date=dates[j], exit_date=dates[k],
                        why=why, pnl=pnl, Rn=pnl / (q * risk),
                        risk_pct=pl["risk_pct"], vol_x=pl["vol_x"],
                        touches=pl["touches"], days=k - j + 1, value=e * q))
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
          f"{fmt_pf(s['pf']):>5} | {fa} | {fb} | {'YES' if ok else ''}")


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


def report(name, rows, mid):
    print(f"\n=== {name} ===")
    if not rows:
        print("  no trades")
        return
    print("  group             N  win%   NetR    PF |  H1 N  H1 R |  H2 N  H2 R | HOLDS")
    line("ALL touches", rows, mid)
    line("touches 1", [t for t in rows if t["touches"] == 1], mid)
    line("touches 2", [t for t in rows if t["touches"] == 2], mid)
    line("touches 3+", [t for t in rows if t["touches"] >= 3], mid)
    line("YOUR RULE 2+", [t for t in rows if t["touches"] >= 2], mid)
    line("vol 2-3x", [t for t in rows if t["vol_x"] < 3], mid)
    line("vol 3-4x", [t for t in rows if t["vol_x"] >= 3], mid)
    for lab, lo, hi in [("risk <3%", 0, 3), ("risk 3-6%", 3, 6),
                        ("risk 6-10%", 6, 10.01)]:
        line(lab, [t for t in rows if lo <= t["risk_pct"] < hi], mid)
    s = stat(rows)
    peak, over = peak_money(rows)
    print(f"  total P&L Rs {s['pnl']:.0f}  avg per trade Rs {s['pnl'] / s['n']:.0f}"
          f"  avg days held {np.mean([t['days'] for t in rows]):.1f}  "
          f"avg position Rs {np.mean([t['value'] for t in rows]):.0f}")
    print(f"  peak money in open trades Rs {peak:.0f} (capital Rs {CAPITAL}); "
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
    df = pd.read_csv(FILE)
    df.columns = df.columns.str.strip()
    df = df[df["SERIES"].str.strip() == "EQ"]
    symbols = df["SYMBOL"].str.strip().str.upper().tolist()
    data = download_all(symbols)
    print(f"Stocks with {MIN_HISTORY}+ bars of history: {len(data)}", flush=True)
    if not data:
        sys.exit("No data downloaded.")
    end = max(d.index[-1] for d in data.values())
    start = end - pd.Timedelta(days=TEST_DAYS)
    mid = start + (end - start) / 2
    print(f"Window {start:%d-%b-%Y} to {end:%d-%b-%Y}; H1 up to "
          f"{mid:%d-%b-%Y}, H2 after", flush=True)
    res = {k: [] for k in STOPS}
    for s, d in data.items():
        S = prep(d)
        first_i = max(MIN_HISTORY, int(np.searchsorted(
            d.index.values, np.datetime64(start))))
        if first_i >= len(d) - 1:
            continue
        for k in STOPS:
            res[k] += simulate(s, S, first_i, k)
    print({k: len(v) for k, v in res.items()}, "trades")
    report("STOP = breakout candle low", res["CANDLE"], mid)
    report("STOP = lowest low of last 10 bars", res["SWING10"], mid)
    report("STOP = just under the old ATH level (1% below)", res["LEVEL"], mid)


if __name__ == "__main__":
    main()

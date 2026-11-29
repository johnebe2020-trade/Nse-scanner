"""Resistance breakout + RS-55 turns green, exit on RS below zero, Supertrend trail.
Needs rs_supertrend.py in the same folder (uses its data download and helpers).
ENTRY: close breaks above the highest high of the previous 40 bars (that level
       was touched 2+ times within 1%), big green candle (body >= 1.5%), volume
       >= 1.5x its 20-day average; first close above (yesterday closed below).
       RS55 (stock/Nifty) was <= 0 in the last 3 days and is > 0 today.
       Buy-stop next session at signal high +0.2%, skip if opens 3% above.
STOP   (hard, for sizing): LOW = breakout candle low, RES = 1% under resistance
EXIT   RS-55 closes at or below 0 -> sell next open   (RSX on / off)
       Supertrend turns red -> sell next open; stop ratchets up to the
       Supertrend line daily; 60 bars max.
8 variants = RS turn required or not (RSREQ/NORS) x stop LOW/RES x RS exit on/off."""
import sys
from collections import defaultdict
import numpy as np
import pandas as pd
import rs_supertrend as B

LOOK = 40
TOUCH_PCT = 0.01
MIN_TOUCHES = 2
BODY_MIN = 0.015
VOL_BREAK = 1.5
RS_RECENT = 3
MAX_BARS = 60
MAX_RISK_PCT = 8.0
MIN_RISK_PCT = 0.5
STOPS = ["LOW", "RES"]
RSXS = ["RSX", "NORSX"]
REQS = ["RSREQ", "NORS"]


def touches(S, i, res):
    h = S["h"]
    n = 0
    last = -99
    for k in range(i - LOOK, i):
        if h[k] >= res * (1 - TOUCH_PCT) and k - last >= 5:
            n += 1
            last = k
    return n


def plan_at(S, i, req, stop_kind):
    if i < 120 or S["c"][i] < B.MIN_PRICE or not (S["avgv"][i] >= B.MIN_AVG_VOL):
        return None
    c, o, h, l = S["c"], S["o"], S["h"], S["l"]
    res = h[i - LOOK:i].max()
    if not (c[i] > res and c[i - 1] <= res and c[i] > o[i]):
        return None
    if (c[i] - o[i]) / o[i] < BODY_MIN or S["v"][i] / S["avgv"][i] < VOL_BREAK:
        return None
    if touches(S, i, res) < MIN_TOUCHES:
        return None
    if req == "RSREQ":
        r = S["rs"]
        if not (r[i] == r[i] and r[i] > 0):
            return None
        prev = r[i - RS_RECENT:i]
        if not (np.nanmin(prev) <= 0 if not np.isnan(prev).all() else False):
            return None
    entry = B.tick(h[i] * (1 + B.ENTRY_BUFFER))
    sl = B.tick(l[i] if stop_kind == "LOW" else res * 0.99)
    risk = entry - sl
    if risk <= 0:
        return None
    rp = risk / entry * 100
    if rp < MIN_RISK_PCT or rp > MAX_RISK_PCT:
        return None
    q = max(1, int(round(B.TARGET_PROFIT / (B.T1_R * risk))))
    return dict(entry=entry, sl=sl, risk_pct=rp, qty=q, res=res,
                skip=B.tick(entry * (1 + B.GAP_LIMIT)))


def run_exit(S, pl, j, rsx):
    o, l, c, st, up, rs = S["o"], S["l"], S["c"], S["st"], S["up"], S["rs"]
    n = len(c)
    stop = pl["sl"]
    k = j
    while True:
        if k > j:
            if rsx and rs[k - 1] == rs[k - 1] and rs[k - 1] <= 0:
                return o[k], "RSEXIT", k
            if not up[k - 1]:
                return o[k], "STFLIP", k
            stop = max(stop, st[k - 1])
        if l[k] <= stop:
            return (stop if k == j else min(o[k], stop)), "STOP", k
        if k - j + 1 >= MAX_BARS:
            return c[k], "TIME", k
        if k >= n - 1:
            return c[k], "OPEN", k
        k += 1


def simulate(sym, S, first_i, req, stop_kind, rsx_kind):
    o, h, dates = S["o"], S["h"], S["dates"]
    n = len(o)
    out = []
    busy = -1
    for i in range(max(first_i, 120), n - 1):
        if i <= busy:
            continue
        pl = plan_at(S, i, req, stop_kind)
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
        px, why, k = run_exit(S, pl, j, rsx_kind == "RSX")
        q = min(pl["qty"], int(B.CAPITAL * B.MAX_POSITION_PCT / fill))
        if q < 1:
            continue
        e = fill * (1 + B.SLIP_PCT)
        risk = fill - pl["sl"]
        if risk <= 0:
            risk = E - pl["sl"]
        pnl = (px * (1 - B.SLIP_PCT) - e) * q - B.COST_PCT * e * q - B.DP_CHARGE
        out.append(dict(sym=sym, entry_date=dates[j], exit_date=dates[min(k, n - 1)],
                        why=why, pnl=pnl, Rn=pnl / (q * risk), risk_pct=pl["risk_pct"],
                        days=k - j + 1, value=e * q))
        busy = k
    return out


def main():
    df = pd.read_csv(B.FILE)
    df.columns = df.columns.str.strip()
    df = df[df["SERIES"].str.strip() == "EQ"]
    symbols = df["SYMBOL"].str.strip().str.upper().tolist()
    nifty = B.download_nifty()
    regime = nifty > nifty.ewm(span=B.NIFTY_EMA, adjust=False).mean()
    data = B.download_all(symbols)
    print(f"Stocks with data: {len(data)}", flush=True)
    if not data:
        sys.exit("No data downloaded.")
    end = max(d.index[-1] for d in data.values())
    start = end - pd.Timedelta(days=B.TEST_DAYS)
    mid = start + (end - start) / 2
    print(f"Window {start:%d-%b-%Y} to {end:%d-%b-%Y}; H1 up to {mid:%d-%b-%Y}", flush=True)
    combos = [(r, s, x) for r in REQS for s in STOPS for x in RSXS]
    res = {c: [] for c in combos}
    for sym, d in data.items():
        S = B.prep(d, nifty, regime)
        first_i = max(120, int(np.searchsorted(d.index.values, np.datetime64(start))))
        if first_i >= len(d) - 1:
            continue
        for c in combos:
            res[c] += simulate(sym, S, first_i, *c)
    print("\nSUMMARY OF 8 VARIANTS (both halves, after costs)")
    print("  variant              N  win%   NetR    PF |  H1 N  H1 R |  H2 N  H2 R |    P&L | HOLDS")
    scored = []
    for c in combos:
        r = B.summary_line(" ".join(c), res[c], mid)
        if r:
            scored.append((r[1], r[0]["R"] if r[0]["n"] >= 30 else -9, c))
    scored.sort(key=lambda t: (t[0], t[1]), reverse=True)
    for ok, R, c in scored[:2]:
        B.detail(" ".join(c), res[c], mid)


if __name__ == "__main__":
    main()

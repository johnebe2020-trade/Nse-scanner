"""PDH breakout (equity) BACK-TEST on 1-minute candles of all F&O stocks.
Entry : a 5-minute candle CLOSES above the previous day high (strict, fresh cross, one trade per stock per day).
Exit  : stop loss, target, optional "move stop to entry" after a gain, optional hold limit (overnight carry).
Runs one base setup and then changes ONE thing at a time, so each rule can be judged on its own.
Writes pdh_eq_backtest_summary.txt and pdh_eq_backtest_trades.csv (base setup trades)."""
import os, csv, time, heapq, datetime as dt
from collections import defaultdict
import pdh_paper as base
from pdh_paper import post, log, IST

CAPITAL = 500000
TARGET_RS = 2000                 # planned gross profit per trade (sizes the quantity, like the live script)
SLIP = 0.0002                    # each side
COST_INTRA = 0.0006              # round trip, intraday
COST_DELIV = 0.0023              # round trip, delivery (any trade that may be carried overnight)
MIN_FILL = 0.5
DAYS = int(os.getenv("BT_DAYS") or 85)
LIMIT = int(os.getenv("BT_LIMIT") or 0)
SQUARE_OFF = dt.time(15, 15)
LAST_ENTRY = dt.time(14, 45)

T = dt.time
BASE = dict(earliest=T(9, 20), cap=0.003, sl=0.01, tg=0.02, be=0.01, hold=None)
VARIANTS = [
    ("BASE  earliest 9:20, cap 0.3%, SL 1% / T 2%, stop->entry at +1%, carry (no limit)", {}),
    ("entry from 9:45", dict(earliest=T(9, 45))),
    ("entry from 10:00", dict(earliest=T(10, 0))),
    ("chase cap 0.6%", dict(cap=0.006)),
    ("no chase cap", dict(cap=1.0)),
    ("SL 0.8% / T 1.6%", dict(sl=0.008, tg=0.016)),
    ("SL 0.6% / T 1.2%", dict(sl=0.006, tg=0.012)),
    ("SL 1.5% / T 3%", dict(sl=0.015, tg=0.03)),
    ("no stop->entry move", dict(be=None)),
    ("stop->entry at +0.7%", dict(be=0.007)),
    ("exit 3:15 same day", dict(hold=1)),
    ("max hold 2 days", dict(hold=2)),
    ("max hold 3 days", dict(hold=3)),
    ("max hold 5 days", dict(hold=5)),
    ("OLD-LIKE: 3:15 exit, SL 0.8% / T 1.6%, no move", dict(hold=1, sl=0.008, tg=0.016, be=None)),
]


class Stock:
    pass


def fetch(secid, d0, d1):
    rows, cur = [], d0
    while cur <= d1:
        end = min(cur + dt.timedelta(days=29), d1)
        d = post("/charts/intraday", {
            "securityId": str(secid), "exchangeSegment": "NSE_EQ", "instrument": "EQUITY",
            "interval": "1", "oi": False,
            "fromDate": f"{cur} 09:00:00", "toDate": f"{end} 23:59:59"})
        for t, o, h, l, c in zip(d.get("timestamp") or [], d.get("open") or [], d.get("high") or [],
                                 d.get("low") or [], d.get("close") or []):
            ts = dt.datetime.fromtimestamp(float(t), IST).replace(tzinfo=None)
            if dt.time(9, 15) <= ts.time() <= dt.time(15, 30):          # regular session only
                rows.append((ts, float(o), float(h), float(l), float(c)))
        time.sleep(0.25)
        cur = end + dt.timedelta(days=1)
    rows = sorted(set(rows))
    return rows


def build(rows):
    S = Stock()
    S.T = [r[0] for r in rows]
    S.O = [r[1] for r in rows]
    S.H = [r[2] for r in rows]
    S.L = [r[3] for r in rows]
    S.C = [r[4] for r in rows]
    S.D, S.day_start, S.days = [], [], []
    last = None
    for i, t in enumerate(S.T):
        if t.date() != last:
            last = t.date()
            S.days.append(last)
            S.day_start.append(i)
        S.D.append(len(S.days) - 1)
    S.day_start.append(len(S.T))
    S.bars = []                                   # per day: list of (end_idx, high, low, close, end_time)
    for di in range(len(S.days)):
        a, b = S.day_start[di], S.day_start[di + 1]
        blocks = {}
        for i in range(a, b):
            m = (S.T[i].hour * 60 + S.T[i].minute) - (9 * 60 + 15)
            if m < 0:
                continue
            blocks.setdefault(m // 5, []).append(i)
        bars = []
        for k in sorted(blocks):
            ix = blocks[k]
            bars.append((ix[-1], max(S.H[i] for i in ix), min(S.L[i] for i in ix), S.C[ix[-1]],
                         S.T[ix[-1]] + dt.timedelta(minutes=1)))
        S.bars.append(bars)
    S.pdh = [None] + [max(S.H[S.day_start[d]:S.day_start[d + 1]]) for d in range(len(S.days) - 1)]
    return S


def find_signal(S, di, earliest, cap):
    """first fresh 5-min close above PDH at/after `earliest`, within `cap` -> (entry_idx, close, end_time)"""
    pdh = S.pdh[di]
    if pdh is None:
        return None
    prev_close = None
    for (idx, hi, lo, cl, et) in S.bars[di]:
        cross = cl > pdh and ((lo <= pdh) if prev_close is None else (prev_close <= pdh))
        prev_close = cl
        if not cross:
            continue
        if et.time() < earliest or et.time() > LAST_ENTRY:
            continue
        if cl > pdh * (1 + cap):
            continue
        return idx, cl, et
    return None


def simulate(S, ei, fill, sl, tg, be, hold):
    stop, target = fill * (1 - sl), fill * (1 + tg)
    trig = fill * (1 + be) if be else None
    moved = False
    d0 = S.D[ei]
    n = len(S.T)
    for j in range(ei + 1, n):
        if S.D[j] != S.D[j - 1] and S.O[j] <= stop:                       # gap down through the stop
            return j, S.O[j], "BREAKEVEN" if moved else "STOP (gap)"
        if S.D[j] != S.D[j - 1] and S.O[j] >= target:
            return j, S.O[j], "TARGET (gap)"
        if S.L[j] <= stop:
            return j, stop, "BREAKEVEN" if moved else "STOP LOSS"
        if S.H[j] >= target:
            return j, target, "TARGET"
        if trig and not moved and S.H[j] >= trig:
            stop, moved = fill, True                                       # applies from the next candle
        last_of_day = (j == n - 1) or S.D[j + 1] != S.D[j]
        if hold == 1:
            if S.D[j] == d0 and (S.T[j].time() >= SQUARE_OFF or last_of_day):
                return j, S.C[j], "3:15 EXIT"
        elif hold and S.D[j] >= d0 + hold - 1 and last_of_day:
            return j, S.C[j], "MAX HOLD"
    return n - 1, S.C[n - 1], "OPEN"


def trades_for(S, name, v):
    out = []
    for di in range(1, len(S.days)):
        sg = find_signal(S, di, v["earliest"], v["cap"])
        if not sg:
            continue
        idx, close, et = sg
        fill = close * (1 + SLIP)
        j, px, reason = simulate(S, idx, fill, v["sl"], v["tg"], v["be"], v["hold"])
        px = px * (1 - SLIP)
        cost = COST_INTRA if v["hold"] == 1 else COST_DELIV
        net_ps = px - fill - cost * fill
        qty = max(1, round(TARGET_RS / (fill * v["tg"])))
        out.append(dict(stock=name, date=str(S.days[di]), entry_dt=et, exit_dt=S.T[j],
                        fill=round(fill, 2), exit=round(px, 2), reason=reason, qty=qty, net_ps=net_ps,
                        r=net_ps / (fill * v["sl"]), days=S.D[j] - S.D[idx]))
    return out


def portfolio(trs):
    trs = sorted(trs, key=lambda t: (t["entry_dt"], t["stock"]))
    cash, heap, taken, skipped = CAPITAL, [], [], 0
    for k, t in enumerate(trs):
        while heap and heap[0][0] <= t["entry_dt"]:
            _, _, back = heapq.heappop(heap)
            cash += back
        q = min(t["qty"], int(cash // t["fill"]))
        if q < 1 or q < t["qty"] * MIN_FILL:
            skipped += 1
            continue
        cash -= q * t["fill"]
        heapq.heappush(heap, (t["exit_dt"], k, q * t["fill"] + q * t["net_ps"]))
        taken.append((t, q))
    return taken, skipped


def stats(pairs):
    n = len(pairs)
    if not n:
        return dict(n=0, win=0, tgt=0, stop=0, be=0, opn=0, net=0, pf=0, dd=0, hold=0)
    net = [q * t["net_ps"] for t, q in pairs]
    gw = sum(x for x in net if x > 0)
    gl = -sum(x for x in net if x < 0)
    cum = peak = dd = 0
    for t, q in sorted(pairs, key=lambda p: p[0]["exit_dt"]):
        cum += q * t["net_ps"]
        peak = max(peak, cum)
        dd = max(dd, peak - cum)
    rs = [t["reason"] for t, q in pairs]
    return dict(n=n, win=100 * sum(1 for x in net if x > 0) / n,
                tgt=100 * sum(1 for r in rs if r.startswith("TARGET")) / n,
                stop=100 * sum(1 for r in rs if r.startswith("STOP")) / n,
                be=100 * sum(1 for r in rs if r == "BREAKEVEN") / n,
                opn=sum(1 for r in rs if r == "OPEN"), net=sum(net),
                pf=(gw / gl if gl else 9.99), dd=dd, hold=sum(t["days"] for t, q in pairs) / n)


def main():
    base.setup_symbols()
    ids = base.security_ids()
    syms = list(base.SYMBOLS)
    if LIMIT:
        syms = syms[:LIMIT]
    today = base.now().date()
    d0 = today - dt.timedelta(days=DAYS)
    res = {name: [] for name, _ in VARIANTS}
    done = 0
    for s in syms:
        try:
            rows = fetch(ids[s], d0, today)
        except Exception as e:
            if "HTTP 401" in str(e) or "HTTP 403" in str(e):
                raise
            print(f"{s}: no candles ({e})", flush=True)
            continue
        if len(rows) < 2000:
            print(f"{s}: too few candles ({len(rows)})", flush=True)
            continue
        S = build(rows)
        for name, ch in VARIANTS:
            v = dict(BASE, **ch)
            res[name] += trades_for(S, s, v)
        done += 1
        if done % 20 == 0:
            log(f"{done}/{len(syms)} stocks done")
    suf = "_test" if LIMIT else ""
    lines = [f"PDH equity back-test | {done} stocks | {d0} to {today} | cash-limited = Rs {CAPITAL:,} like the live paper",
             "unlimited = every signal taken at planned size; cash-limited = earliest signals get the cash (alphabetical on ties)", "",
             f"{'variant':<78}{'sig':>5} | {'win%':>5}{'tgt%':>5}{'stp%':>5}{'be%':>5}{'open':>5}{'PF':>6}{'days':>5}{'UNLIMITED Rs':>14} | {'taken':>5}{'CASH-LTD Rs':>13}{'maxDD Rs':>10}"]
    base_taken = None
    for name, ch in VARIANTS:
        allp = [(t, t["qty"]) for t in res[name]]
        u = stats(allp)
        taken, skipped = portfolio(res[name])
        c = stats(taken)
        if base_taken is None:
            base_taken = taken
        lines.append(f"{name:<78}{u['n']:>5} | {u['win']:>5.0f}{u['tgt']:>5.0f}{u['stop']:>5.0f}{u['be']:>5.0f}{u['opn']:>5}{u['pf']:>6.2f}{u['hold']:>5.1f}{u['net']:>14,.0f} | {c['n']:>5}{c['net']:>13,.0f}{c['dd']:>10,.0f}")
    wk = defaultdict(float)
    for t, q in base_taken:
        y, w, _ = t["exit_dt"].isocalendar()
        wk[f"{y}-W{w:02d}"] += q * t["net_ps"]
    lines += ["", "BASE setup, cash-limited, net Rs by week of exit:"] + [f"  {k}: {v:>10,.0f}" for k, v in sorted(wk.items())]
    txt = "\n".join(lines)
    print(txt, flush=True)
    with open(f"pdh_eq_backtest_summary{suf}.txt", "w") as f:
        f.write(txt + "\n")
    with open(f"pdh_eq_backtest_trades{suf}.csv", "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["stock", "date", "entry_time", "exit_time", "fill", "exit", "reason", "qty", "net_rs", "r", "days"])
        for t in sorted(res[VARIANTS[0][0]], key=lambda x: (x["entry_dt"], x["stock"])):
            w.writerow([t["stock"], t["date"], f"{t['entry_dt']:%H:%M}", f"{t['exit_dt']:%Y-%m-%d %H:%M}", t["fill"],
                        t["exit"], t["reason"], t["qty"], round(t["qty"] * t["net_ps"], 2), round(t["r"], 2), t["days"]])
    if os.getenv("GITHUB_ACTIONS") == "true":
        print("done", flush=True)


if __name__ == "__main__":
    main()

"""PDH breakout (equity) back-test WITH DIRECTION FILTERS. Needs pdh_eq_backtest.py in the same folder.
Takes the same strict 5-minute-close breakouts, then keeps only the ones that pass a filter:
  Nifty up on the day | Nifty above its 20-day average | stock above its 50 EMA |
  relative volume >= 1.5 (volume since the open vs the last 10 days at the same time) |
  top 20 gainers at 9:30 (same-day rank, so only entries from 9:30).
Also shows each result for the first and the second half of the period, to see if it is stable.
Writes pdh_eq_filters_summary.txt."""
import os, time, bisect, datetime as dt
import pdh_paper as base
from pdh_paper import post, log, IST
import pdh_eq_backtest as bt
from pdh_eq_backtest import T

DAYS = int(os.getenv("BT_DAYS") or 120)
LIMIT = int(os.getenv("BT_LIMIT") or 0)
TOPN = 20
RVOL_MIN = 1.5

SETS = [
    ("A  carry overnight, SL 1% / T 2%, stop->entry +1.2%, from 9:20", dict(bt.BASE, be=0.012)),
    ("B  3:15 exit, SL 0.8% / T 1.6%, no move, from 9:20", dict(bt.BASE, hold=1, sl=0.008, tg=0.016, be=None)),
    ("C  3:15 exit, SL 1% / T 2%, stop->entry +1.2%, from 9:20", dict(bt.BASE, hold=1, be=0.012)),
    ("D  carry overnight, SL 1% / T 2%, stop->entry +1.2%, from 9:30", dict(bt.BASE, earliest=T(9, 30), be=0.012)),
    ("E  3:15 exit, SL 0.8% / T 1.6%, no move, from 9:30", dict(bt.BASE, earliest=T(9, 30), hold=1, sl=0.008, tg=0.016, be=None)),
]
FILTERS = [
    ("no filter", lambda t: True, "ABCDE"),
    ("Nifty up on the day", lambda t: bool(t["nifty_up"]), "ABCDE"),
    ("Nifty above 20-day avg", lambda t: bool(t["nifty_trend"]), "ABCDE"),
    ("stock above 50 EMA", lambda t: bool(t["ema_ok"]), "ABCDE"),
    ("rel volume >= 1.5", lambda t: (t["rvol"] or 0) >= RVOL_MIN, "ABCDE"),
    ("50 EMA + rel volume", lambda t: bool(t["ema_ok"]) and (t["rvol"] or 0) >= RVOL_MIN, "ABCDE"),
    ("Nifty trend + 50 EMA + rel volume", lambda t: bool(t["nifty_trend"]) and bool(t["ema_ok"]) and (t["rvol"] or 0) >= RVOL_MIN, "ABCDE"),
    (f"top {TOPN} gainers at 9:30", lambda t: t["rank"] is not None and t["rank"] <= TOPN, "DE"),
    (f"top {TOPN} + 50 EMA", lambda t: t["rank"] is not None and t["rank"] <= TOPN and bool(t["ema_ok"]), "DE"),
    (f"top {TOPN} + rel volume", lambda t: t["rank"] is not None and t["rank"] <= TOPN and (t["rvol"] or 0) >= RVOL_MIN, "DE"),
    (f"top {TOPN} + 50 EMA + rel volume", lambda t: t["rank"] is not None and t["rank"] <= TOPN and bool(t["ema_ok"]) and (t["rvol"] or 0) >= RVOL_MIN, "DE"),
]


def fetch(secid, seg, inst, d0, d1):
    rows, cur = [], d0
    while cur <= d1:
        end = min(cur + dt.timedelta(days=29), d1)
        d = post("/charts/intraday", {
            "securityId": str(secid), "exchangeSegment": seg, "instrument": inst,
            "interval": "1", "oi": False,
            "fromDate": f"{cur} 09:00:00", "toDate": f"{end} 23:59:59"})
        n = len(d.get("timestamp") or [])
        vols = d.get("volume") or [0] * n
        for t, o, h, l, c, v in zip(d.get("timestamp") or [], d.get("open") or [], d.get("high") or [],
                                    d.get("low") or [], d.get("close") or [], vols):
            ts = dt.datetime.fromtimestamp(float(t), IST).replace(tzinfo=None)
            if dt.time(9, 15) <= ts.time() <= dt.time(15, 30):
                rows.append((ts, float(o), float(h), float(l), float(c), float(v or 0)))
        time.sleep(0.25)
        cur = end + dt.timedelta(days=1)
    return sorted(set(rows))


def daily_closes(secid, today):
    d = post("/charts/historical", {
        "securityId": str(secid), "exchangeSegment": "NSE_EQ", "instrument": "EQUITY",
        "expiryCode": 0, "oi": False,
        "fromDate": str(today - dt.timedelta(days=420)), "toDate": str(today)})
    out = sorted((dt.datetime.fromtimestamp(float(t), IST).date(), float(c))
                 for t, c in zip(d["timestamp"], d["close"]))
    return [x for x in out if x[0] < today]


def ema_table(daily, n=50):
    """date -> (close, ema) for each daily candle (ema only from the n-th candle)"""
    closes = [c for _, c in daily]
    out, ema = {}, None
    for i, (d, c) in enumerate(daily):
        if i == n - 1:
            ema = sum(closes[:n]) / n
        elif i >= n:
            ema = ema + (c - ema) * 2 / (n + 1)
        out[d] = (c, ema)
    return out


class Nifty:
    def __init__(self, rows):
        self.T = [r[0] for r in rows]
        self.C = [r[4] for r in rows]
        self.dclose = {}
        for r in rows:
            self.dclose[r[0].date()] = r[4]
        self.dates = sorted(self.dclose)

    def flags(self, entry_dt):
        i = bisect.bisect_left(self.dates, entry_dt.date()) - 1
        if i < 19:
            return None, None
        prev = self.dclose[self.dates[i]]
        sma = sum(self.dclose[self.dates[k]] for k in range(i - 19, i + 1)) / 20
        j = bisect.bisect_right(self.T, entry_dt - dt.timedelta(minutes=1)) - 1
        up = self.C[j] > prev if j >= 0 else None
        return up, prev > sma


def add_extras(S, rows, em):
    S.V = [r[5] for r in rows]
    S.em = em
    S.emd = sorted(em)
    S.cum = []                                     # per day: cumulative volume by minute offset
    for di in range(len(S.days)):
        vol = [0.0] * 376
        for i in range(S.day_start[di], S.day_start[di + 1]):
            m = (S.T[i].hour * 60 + S.T[i].minute) - (9 * 60 + 15)
            if 0 <= m < 376:
                vol[m] += S.V[i]
        run, c = 0.0, []
        for x in vol:
            run += x
            c.append(run)
        S.cum.append(c)
    S.chg = {}                                      # date -> % change at 9:30 vs previous close
    for di in range(1, len(S.days)):
        prev = S.C[S.day_start[di] - 1]
        idx = None
        for i in range(S.day_start[di], S.day_start[di + 1]):
            if S.T[i].time() <= dt.time(9, 29):
                idx = i
            else:
                break
        if idx is not None and prev > 0:
            S.chg[S.days[di]] = S.C[idx] / prev - 1


def rvol(S, di, m):
    prev = [S.cum[k][m] for k in range(max(0, di - 10), di) if S.cum[k][m] > 0]
    if len(prev) < 5:
        return None
    return S.cum[di][m] / (sum(prev) / len(prev))


def make_trades(S, name, v, N):
    out = []
    for di in range(1, len(S.days)):
        sg = bt.find_signal(S, di, v["earliest"], v["cap"])
        if not sg:
            continue
        idx, close, et = sg
        fill = close * (1 + bt.SLIP)
        j, px, reason = bt.simulate(S, idx, fill, v["sl"], v["tg"], v["be"], v["hold"])
        px = px * (1 - bt.SLIP)
        cost = bt.COST_INTRA if v["hold"] == 1 else bt.COST_DELIV
        net_ps = px - fill - cost * fill
        d = S.days[di]
        k = bisect.bisect_left(S.emd, d) - 1
        pc, em = S.em[S.emd[k]] if k >= 0 else (None, None)
        nu, nt = N.flags(et)
        m = (S.T[idx].hour * 60 + S.T[idx].minute) - (9 * 60 + 15)
        out.append(dict(stock=name, date=d, entry_dt=et, exit_dt=S.T[j], fill=round(fill, 2), reason=reason,
                        qty=max(1, round(bt.TARGET_RS / (fill * v["tg"]))), net_ps=net_ps, days=S.D[j] - S.D[idx],
                        nifty_up=nu, nifty_trend=nt, ema_ok=(pc is not None and em is not None and pc > em),
                        rvol=rvol(S, di, m), chg=S.chg.get(d), rank=None))
    return out


def main():
    base.setup_symbols()
    ids = base.security_ids()
    syms = list(base.SYMBOLS)
    if LIMIT:
        syms = syms[:LIMIT]
    today = base.now().date()
    d0 = today - dt.timedelta(days=DAYS)
    N = Nifty(fetch(13, "IDX_I", "INDEX", d0, today))
    log(f"Nifty candles: {len(N.T)}, days {len(N.dates)}")
    res = {name: [] for name, _ in SETS}
    allchg = {}                                      # date -> {stock: % change at 9:30}, ALL stocks (for the rank)
    done = 0
    for s in syms:
        try:
            rows = fetch(ids[s], "NSE_EQ", "EQUITY", d0, today)
            em = ema_table(daily_closes(ids[s], today))
            time.sleep(0.25)
        except Exception as e:
            if "HTTP 401" in str(e) or "HTTP 403" in str(e):
                raise
            print(f"{s}: no data ({e})", flush=True)
            continue
        if len(rows) < 2000:
            print(f"{s}: too few candles ({len(rows)})", flush=True)
            continue
        S = bt.build(rows)
        add_extras(S, rows, em)
        for d, x in S.chg.items():
            allchg.setdefault(d, {})[s] = x
        for name, v in SETS:
            res[name] += make_trades(S, s, v, N)
        done += 1
        if done % 20 == 0:
            log(f"{done}/{len(syms)} stocks done")
    rank = {}
    for d, m in allchg.items():
        for i, (stk, _) in enumerate(sorted(m.items(), key=lambda kv: -kv[1]), 1):
            rank[(d, stk)] = i
    for name, _ in SETS:
        for t in res[name]:
            t["rank"] = rank.get((t["date"], t["stock"]))
    suf = "_test" if LIMIT else ""
    all_dates = sorted({t["date"] for name, _ in SETS for t in res[name]})
    mid = all_dates[len(all_dates) // 2] if all_dates else None
    lines = [f"PDH equity filters | {done} stocks | {d0} to {today} | planned profit per trade Rs {bt.TARGET_RS:,} | cash = Rs {bt.CAPITAL:,}",
             f"H1 = trades before {mid}, H2 = from {mid}. Rs columns are net after costs.", ""]
    for key, (name, _) in zip("ABCDE", SETS):
        lines.append(name)
        lines.append(f"  {'filter':<36}{'sig':>5}{'win%':>5}{'PF':>6}{'UNLIM Rs':>11}{'H1':>10}{'H2':>10} | {'taken':>5}{'CASH Rs':>10}{'maxDD':>9}")
        for fname, fn, allow in FILTERS:
            if key not in allow:
                continue
            sub = [t for t in res[name] if fn(t)]
            pairs = [(t, t["qty"]) for t in sub]
            u = bt.stats(pairs)
            h1 = sum(t["qty"] * t["net_ps"] for t in sub if t["date"] < mid)
            h2 = sum(t["qty"] * t["net_ps"] for t in sub if t["date"] >= mid)
            taken, _ = bt.portfolio(sub)
            c = bt.stats(taken)
            lines.append(f"  {fname:<36}{u['n']:>5}{u['win']:>5.0f}{u['pf']:>6.2f}{u['net']:>11,.0f}{h1:>10,.0f}{h2:>10,.0f} | {c['n']:>5}{c['net']:>10,.0f}{c['dd']:>9,.0f}")
        lines.append("")
    txt = "\n".join(lines)
    print(txt, flush=True)
    with open(f"pdh_eq_filters_summary{suf}.txt", "w") as f:
        f.write(txt + "\n")


if __name__ == "__main__":
    main()

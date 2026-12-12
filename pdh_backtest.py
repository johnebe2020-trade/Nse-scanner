"""Back-test of the proposed PDH Options changes on the recorded PAPER trades (nothing is ordered).

For every trade in pdh_opt_trades.csv it downloads Dhan 1-minute candles (option, ITM option, stock) and
5-minute futures candles, then replays the trade under different rule sets with the SAME candle engine:
  base     = old rules (SL 500, T1 500, T2 1000, trail 250), same strike, same entry time
  exits    = SL 650, T1 1000, T2 1500, trail 500
  confirm  = wait 40 seconds, enter only if the stock is still beyond the level (and within 0.5%)
  futures  = stock future HMA-Gann(34) on 5-minute candles must agree (CE: up, PE: down)
  itm      = one strike in the money instead of ATM
Needs DHAN_CLIENT_ID and DHAN_TOKEN. Results: pdh_backtest_trades.csv and pdh_backtest_summary.txt.
Limits: 1-minute candles hide the seconds-level path, so exits are approximate. Only trades the old
rule actually took are replayed (a stock that fails the 40 s check and breaks again later is not added)."""
import os, io, csv, sys, bisect, time, datetime as dt
from zoneinfo import ZoneInfo
import requests

IST = ZoneInfo("Asia/Kolkata")
API = "https://api.dhan.co/v2"
MASTER = "https://images.dhan.co/api-data/api-scrip-master.csv"
GAP = float(os.getenv("BT_GAP", "0.25"))             # seconds between Dhan calls (limit is 5 a second)
LIMIT = int(os.getenv("BT_LIMIT", "0") or 0)          # 0 = all trades; a small number for a quick test
FROM_DATE = os.getenv("BT_FROM", "2026-11-30")
SLIP = 0.003
CHARGES = 60
OLD = dict(sl=500, t1=500, t2=1000, trail=250)
NEW = dict(sl=650, t1=1000, t2=1500, trail=500)
CONFIRM_SECS = 40
CONFIRM_CHASE = 0.005
HMA_LEN = 34
BAR_MIN = 5
BAR_DELAY = 8
SQUARE_OFF = dt.time(15, 15)
MAX_CARRY = dt.timedelta(minutes=15)                  # an option with no candle for 15 min has no price

VARIANTS = [                                          # name, new exits, confirm seconds, futures, itm
    ("base", 0, 0, 0, 0),
    ("exits", 1, 0, 0, 0),
    ("confirm10", 0, 10, 0, 0),
    ("confirm20", 0, 20, 0, 0),
    ("confirm40", 0, 40, 0, 0),
    ("futures", 0, 0, 1, 0),
    ("itm", 0, 0, 0, 1),
    ("itm+exits", 1, 0, 0, 1),
    ("itm+confirm10", 0, 10, 0, 1),
    ("itm+exits+confirm10", 1, 10, 0, 1),
    ("all_four", 1, 40, 1, 1),
]

_last = [0.0]
FAILS = [0]


def api(path, body):
    hdr = {"access-token": os.environ["DHAN_TOKEN"].strip(), "client-id": os.environ["DHAN_CLIENT_ID"].strip(),
           "Content-Type": "application/json", "Accept": "application/json"}
    for i in range(6):
        wait = GAP - (time.time() - _last[0])
        if wait > 0:
            time.sleep(wait)
        _last[0] = time.time()
        try:
            r = requests.post(API + path, headers=hdr, json=body, timeout=40)
        except Exception as e:
            time.sleep(3 * (i + 1))
            continue
        if r.status_code == 200:
            return r.json()
        if r.status_code in (401, 403):
            raise SystemExit(f"Dhan auth failed (HTTP {r.status_code}). Renew the token secrets.")
        time.sleep(3 * (i + 1))                        # 429 or a server error: wait, then try again
    FAILS[0] += 1
    return None


class Series:
    """candles of one instrument: rows of (start, open, high, low, close)"""
    def __init__(self, rows, step):
        self.rows = rows
        self.step = dt.timedelta(minutes=step)
        self.starts = [r[0] for r in rows]

    def idx(self, t):
        return bisect.bisect_right(self.starts, t) - 1

    def price_at(self, t):
        k = self.idx(t)
        if k < 0:
            return None
        st, o, h, l, c = self.rows[k]
        if t < st + self.step:                          # inside the candle: straight line open -> close
            return o + (c - o) * ((t - st) / self.step)
        if t - (st + self.step) > MAX_CARRY:
            return None
        return c                                        # no trade for a while: last close


def get_series(secid, seg, inst, interval, d0, d1):
    d = api("/charts/intraday", {"securityId": str(secid), "exchangeSegment": seg, "instrument": inst,
                                 "interval": str(interval), "oi": False,
                                 "fromDate": f"{d0} 09:00:00", "toDate": f"{d1} 23:59:59"})
    rows = []
    if d:
        for t, o, h, l, c in zip(d.get("timestamp") or [], d.get("open") or [], d.get("high") or [],
                                 d.get("low") or [], d.get("close") or []):
            rows.append((dt.datetime.fromtimestamp(float(t), IST).replace(tzinfo=None),
                         float(o), float(h), float(l), float(c)))
    rows.sort()
    return Series(rows, interval)


# ---------- HMA-Gann (same as the live script) ----------
def wma(v, n):
    out = [None] * len(v)
    w = n * (n + 1) / 2
    for i in range(n - 1, len(v)):
        seg = v[i - n + 1:i + 1]
        if any(x is None for x in seg):
            continue
        out[i] = sum((k + 1) * x for k, x in enumerate(seg)) / w
    return out


def hma(v, n):
    half, root = max(1, n // 2), max(1, int(round(n ** 0.5)))
    a, b = wma(v, half), wma(v, n)
    raw = [None if x is None or y is None else 2 * x - y for x, y in zip(a, b)]
    return wma(raw, root)


def trend_by_bar(rows, n=HMA_LEN):
    hi = hma([r[2] for r in rows], n)
    lo = hma([r[3] for r in rows], n)
    cl = [r[4] for r in rows]
    out, cur = [], 0
    for i in range(len(rows)):
        if i >= 1 and hi[i - 1] is not None and lo[i - 1] is not None:
            if cl[i] > hi[i - 1]:
                cur = 1
            elif cl[i] < lo[i - 1]:
                cur = -1
        out.append(cur)
    return out


def trend_at(fut, t):
    """trend from candles finished at time t (same cut as the live script)"""
    if not fut or not fut.rows:
        return 0
    cut = t - dt.timedelta(seconds=BAR_DELAY) - dt.timedelta(minutes=BAR_MIN)
    k = bisect.bisect_right(fut.starts, cut) - 1
    return fut.trend[k] if k >= 0 else 0


# ---------- the trade engine ----------
def simulate(ser, t, p0, qty, rules):
    """Replay one long option trade from time t at option price p0. -> (exit time, raw exit price, reason)"""
    fill = p0 * (1 + SLIP)
    sl = fill - rules["sl"] / qty
    t1p = fill + rules["t1"] / qty
    t2p = fill + rules["t2"] / qty
    best = p0
    k = ser.idx(t)
    seq = []
    if k >= 0 and t < ser.rows[k][0] + ser.step:        # rest of the entry candle: only its close is known
        c = ser.rows[k][4]
        seq.append((ser.rows[k][0] + ser.step - dt.timedelta(seconds=1), c, c, c, c))
    seq += ser.rows[k + 1:]
    last = (t, p0)
    for st, o, h, l, c in seq:
        if st.date() != t.date():
            break
        if st.time() >= SQUARE_OFF:
            return st, o, "3:15 EXIT"
        if l <= sl:
            reason = "TRAIL STOP" if sl > fill else "STOP LOSS"
            return st + dt.timedelta(seconds=30), min(sl, o), reason
        if h >= t2p:
            return st + dt.timedelta(seconds=30), max(t2p, o), "T2 TARGET"
        best = max(best, h)
        if best >= t1p:
            new = best - rules["trail"] / qty
            if new > sl:
                sl = new
        last = (st, c)
    return last[0], last[1], "NO DATA EXIT"


def net_pnl(p0, raw_exit, qty):
    fill = p0 * (1 + SLIP)
    return (raw_exit * (1 - SLIP) - fill) * qty - CHARGES


# ---------- master ----------
def load_master():
    txt = requests.get(MASTER, timeout=120).text
    eq, opts, futs = {}, {}, {}
    for r in csv.DictReader(io.StringIO(txt)):
        if r.get("SEM_EXM_EXCH_ID") != "NSE":
            continue
        inst, sym = r.get("SEM_INSTRUMENT_NAME"), r.get("SEM_TRADING_SYMBOL", "")
        sid = r.get("SEM_SMST_SECURITY_ID")
        try:
            if r.get("SEM_SEGMENT") == "E" and r.get("SEM_SERIES") == "EQ":
                eq[sym] = int(sid)
            elif inst == "OPTSTK":
                parts = sym.split("-")
                name = "-".join(parts[:-3]) if len(parts) >= 4 else parts[0]
                opts.setdefault((name, r["SEM_EXPIRY_DATE"][:10], r["SEM_OPTION_TYPE"]), []).append(
                    (float(r["SEM_STRIKE_PRICE"]), int(sid), int(float(r["SEM_LOT_UNITS"]))))
            elif inst == "FUTSTK":
                parts = sym.split("-")
                if len(parts) >= 3:
                    futs.setdefault("-".join(parts[:-2]), []).append((r["SEM_EXPIRY_DATE"][:10], int(sid)))
        except Exception:
            continue
    for v in opts.values():
        v.sort()
    return eq, opts, futs


def chain(opts, stock, side, date):
    """strike list (sorted) of the nearest expiry on or after date"""
    exps = sorted(e for (n, e, sd) in opts if n == stock and sd == side and e >= date)
    return opts[(stock, exps[0], side)] if exps else []


# ---------- main ----------
def main():
    eq, opts, futs = load_master()
    rows = [r for r in csv.DictReader(open("pdh_opt_trades.csv")) if r["entry_date"] >= FROM_DATE]
    rows.sort(key=lambda r: (r["entry_date"], r["entry_time"]))
    if LIMIT:
        rows = rows[:LIMIT]
    today = str(dt.datetime.now(IST).date())
    stocks = sorted({r["stock"] for r in rows})
    first = min(r["entry_date"] for r in rows)
    d0 = (dt.date.fromisoformat(first) - dt.timedelta(days=8)).isoformat()
    print(f"{len(rows)} trades, {len(stocks)} stocks, candles from {d0}", flush=True)

    eqs, futser, optcache = {}, {}, {}
    for i, s in enumerate(stocks):
        if s in eq:
            eqs[s] = get_series(eq[s], "NSE_EQ", "EQUITY", 1, d0, today)
        fl = sorted(futs.get(s, []))
        fl = [f for f in fl if f[0] >= first]
        if fl:
            fs = get_series(fl[0][1], "NSE_FNO", "FUTSTK", BAR_MIN, (dt.date.fromisoformat(first) - dt.timedelta(days=20)).isoformat(), today)
            fs.trend = trend_by_bar(fs.rows)
            futser[s] = fs
        if (i + 1) % 20 == 0:
            print(f"  stocks loaded {i + 1}/{len(stocks)}", flush=True)

    def levels(s, date):
        ser = eqs.get(s)
        if not ser:
            return None
        days = sorted({r[0].date() for r in ser.rows if str(r[0].date()) < date})
        if not days:
            return None
        pd = [r for r in ser.rows if r[0].date() == days[-1]]
        return max(r[2] for r in pd), min(r[3] for r in pd)

    def opt_series(secid, date):
        key = (secid, date)
        if key not in optcache:
            optcache[key] = get_series(secid, "NSE_FNO", "OPTSTK", 1, date, date)
        return optcache[key]

    out, stat = [], {"no_candles": 0, "no_level": 0, "level_mismatch": 0, "spike_entries": 0}
    for n, r in enumerate(rows):
        date, stock = r["entry_date"], r["stock"]
        parts = r["symbol"].split(" ")
        strike, side = float(parts[-2]), parts[-1]
        qty = int(r["qty"])
        ts = dt.datetime.fromisoformat(f"{date} {r['entry_time']}")
        ch = chain(opts, stock, side, date)
        idxs = [i for i, c in enumerate(ch) if c[0] == strike]
        if not ch or not idxs:
            stat["no_candles"] += 1
            continue
        i0 = idxs[0]
        traded = opt_series(ch[i0][1], date)
        j = i0 - 1 if side == "CE" else i0 + 1
        itm_ser, itm_lot = None, None
        if 0 <= j < len(ch):
            itm_ser, itm_lot = opt_series(ch[j][1], date), ch[j][2]
        lv = levels(stock, date)
        stock_ser = eqs.get(stock)
        if lv is None:
            stat["no_level"] += 1
        else:
            k = stock_ser.idx(ts)
            if k >= 0:
                c = stock_ser.rows[k]
                beyond = (c[2] > lv[0]) if side == "CE" else (c[3] < lv[1])
                stat["level_mismatch"] += 0 if beyond else 1
        p_rec = float(r["entry_price"]) / (1 + SLIP)
        p_c = traded.price_at(ts)
        if p_c and abs(p_rec / p_c - 1) >= 0.01:
            stat["spike_entries"] += 1
        row = dict(trade_id=r["trade_id"], stock=stock, symbol=r["symbol"], date=date,
                   entry_time=r["entry_time"], actual_net=r["net_pnl"], actual_reason=r["exit_reason"])
        for name, ex, cf, fu, itm in VARIANTS:
            ser = itm_ser if itm else traded
            lot = itm_lot if itm else qty
            res = ("", "", "skip: no data")
            if ser is not None and ser.rows and lot:
                t = ts + dt.timedelta(seconds=cf)
                ok, why = True, ""
                if cf:
                    if lv is None or stock_ser is None:
                        ok, why = False, "no stock data"
                    else:
                        px = stock_ser.price_at(t)
                        kk = stock_ser.idx(ts)
                        if px is None:
                            ok, why = False, "no stock price"
                        else:
                            if side == "CE":
                                ok = lv[0] < px <= lv[0] * (1 + CONFIRM_CHASE)
                                if kk >= 0 and stock_ser.idx(t) != kk:
                                    ok = ok and stock_ser.rows[kk][4] > lv[0]
                            else:
                                ok = lv[1] > px >= lv[1] * (1 - CONFIRM_CHASE)
                                if kk >= 0 and stock_ser.idx(t) != kk:
                                    ok = ok and stock_ser.rows[kk][4] < lv[1]
                            why = "" if ok else "skip: not confirmed"
                if ok and fu:
                    want = 1 if side == "CE" else -1
                    if trend_at(futser.get(stock), t) != want:
                        ok, why = False, "skip: futures trend"
                p = ser.price_at(t) if ok else None
                if ok and not p:
                    ok, why = False, "skip: no option price"
                if ok:
                    et, raw, reason = simulate(ser, t, p, lot, NEW if ex else OLD)
                    res = (round(net_pnl(p, raw, lot), 2), reason, f"{p:.2f}")
                else:
                    res = ("", why, "")
            row[f"{name}_net"], row[f"{name}_reason"], row[f"{name}_entry"] = res
        out.append(row)
        if (n + 1) % 100 == 0:
            print(f"  trades replayed {n + 1}/{len(rows)}", flush=True)

    cols = list(out[0].keys()) if out else []
    with open("pdh_backtest_trades.csv", "w", newline="") as f:
        w = csv.DictWriter(f, cols)
        w.writeheader()
        w.writerows(out)
    summary(out, stat, len(rows))


def summary(out, stat, total):
    lines = []
    P = lines.append
    P(f"PDH Options back-test, trades from {FROM_DATE}: {len(out)} of {total} replayed")
    P(f"Data notes: no contract/candles {stat['no_candles']}, no stock level {stat['no_level']}, "
      f"entry minute without a break of the level {stat['level_mismatch']}, "
      f"recorded entry 1% or more away from the candle price {stat['spike_entries']}, "
      f"Dhan call failures {FAILS[0]}")
    act = sum(float(r["actual_net"]) for r in out)
    P(f"Recorded (actual paper) net on these trades: {act:,.0f}")
    P("")
    P(f"{'variant':24}{'taken':>7}{'skip':>6}{'win%':>6}{'net':>10}{'avg win':>9}{'avg loss':>9}{'SL':>5}{'T2':>5}{'trail':>6}{'PF':>6}")
    days = sorted({r["date"] for r in out})
    per_day = {}
    for name, *_ in VARIANTS:
        taken = [r for r in out if r[f"{name}_net"] != ""]
        pn = [float(r[f"{name}_net"]) for r in taken]
        wins = [x for x in pn if x > 0]
        loss = [x for x in pn if x <= 0]
        reasons = [r[f"{name}_reason"] for r in taken]
        pf = (sum(wins) / -sum(loss)) if loss and sum(loss) < 0 else 0
        P(f"{name:24}{len(taken):>7}{len(out) - len(taken):>6}{100 * len(wins) / max(len(pn), 1):>6.0f}"
          f"{sum(pn):>10,.0f}{(sum(wins) / len(wins) if wins else 0):>9,.0f}"
          f"{(sum(loss) / len(loss) if loss else 0):>9,.0f}{reasons.count('STOP LOSS'):>5}"
          f"{reasons.count('T2 TARGET'):>5}{reasons.count('TRAIL STOP'):>6}{pf:>6.2f}")
        for d in days:
            per_day.setdefault(name, {})[d] = sum(float(r[f"{name}_net"]) for r in taken if r["date"] == d)
    P("")
    P("Net by day")
    P(f"{'variant':24}" + "".join(f"{d[5:]:>9}" for d in days))
    for name, *_ in VARIANTS:
        P(f"{name:24}" + "".join(f"{per_day[name][d]:>9,.0f}" for d in days))
    P(f"{'actual (recorded)':24}" + "".join(f"{sum(float(r['actual_net']) for r in out if r['date'] == d):>9,.0f}" for d in days))
    P("")
    P("Net by entry time (base vs all_four)")
    for lo, hi, lab in (("09:00", "09:20", "before 9:20"), ("09:20", "09:30", "9:20-9:30"), ("09:30", "10:00", "9:30-10:00"),
                        ("10:00", "11:00", "10-11"), ("11:00", "13:00", "11-13"), ("13:00", "16:00", "after 13:00")):
        sel = [r for r in out if lo <= r["entry_time"][:5] < hi]
        a = sum(float(r["base_net"]) for r in sel if r["base_net"] != "")
        b = sum(float(r["all_four_net"]) for r in sel if r["all_four_net"] != "")
        P(f"{lab:24} trades {len(sel):>4}   base {a:>9,.0f}   all four {b:>9,.0f}")
    text = "\n".join(lines)
    print(text, flush=True)
    open("pdh_backtest_summary.txt", "w").write(text + "\n")


if __name__ == "__main__":
    main()

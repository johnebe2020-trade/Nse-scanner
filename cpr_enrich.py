"""CPR study: enriches the CPR V1 / V2 trades and replays the V3 ideas (study only, no orders).

For every F&O stock it reads Dhan daily + 5-minute candles, for every trade the option's 1-minute candles.
Writes cpr_enrich_trades.csv and cpr_enrich_summary.txt (and commits them when run in GitHub Actions).

Part 1  FLAGS   each trade: was the entry beyond the daily CPR / weekly CPR / PDH(PDL) / R1(S1), minutes since the
                first full break, retest before entry, candle strength, volume ratio, move from the day's open.
                Summary of results by flag.
Part 2  LOCK    replay "stop to entry once the option is +5% / +8% / +10%" on the real option 1-minute path.
Part 3  RETEST  stock-level replay in R (V2 ladder: +1R stop to entry ... +5R exit) of
                CHASE (enter on the break candle) vs RETEST (wait for the pullback, enter on resumption, 10:15-12:15)
                vs LATE (12:15-14:00 strong move beyond the 10:15-12:15 range).
"""
import os, csv, io, sys, time, subprocess, datetime as dt
from collections import defaultdict
from zoneinfo import ZoneInfo
import requests

IST = ZoneInfo("Asia/Kolkata")
API = "https://api.dhan.co/v2"
MASTER = "https://images.dhan.co/api-data/api-scrip-master.csv"
HDR = {}

FIRM = 0.0015            # a break = 5m close this far beyond the level
RETEST_TOL = 0.0025      # pullback counts when it comes within this of the broken level
FAIL = 0.0015            # a close this far back through the level = failed break
SL_MIN, SL_MAX = 0.003, 0.010
T_WATCH_END = dt.time(10, 15)
T_ENTRY_END = dt.time(12, 15)
T_LATE_END = dt.time(14, 0)
T_SQ = dt.time(15, 0)
LOCKS = [0.05, 0.08, 0.10]
LATE_BODY, LATE_VOL = 0.7, 1.5
FILES = {"V1": "cpr_trades.csv", "V2": "cpr2_trades.csv"}
OUT_CSV, OUT_TXT = "cpr_enrich_trades.csv", "cpr_enrich_summary.txt"
FIVE = dt.timedelta(minutes=5)


# ---------------------------------------------------------------- Dhan
def post(path, body, tries=5):
    err = ""
    for i in range(tries):
        try:
            r = requests.post(API + path, headers=HDR, json=body, timeout=30)
            if r.status_code == 200:
                return r.json()
            err = f"HTTP {r.status_code} {r.text[:150]}"
            if r.status_code in (401, 403):
                break
            if r.status_code == 429:
                time.sleep(3 * (i + 1))
                continue
        except Exception as e:
            err = str(e)
        time.sleep(2 * (i + 1))
    raise RuntimeError(f"Dhan {path}: {err}")


def load_master():
    txt = requests.get(MASTER, timeout=120).text
    eq, opt = {}, defaultdict(list)
    for r in csv.DictReader(io.StringIO(txt)):
        if r.get("SEM_EXM_EXCH_ID") != "NSE":
            continue
        if r.get("SEM_SEGMENT") == "E" and r.get("SEM_SERIES") == "EQ":
            eq[r["SEM_TRADING_SYMBOL"]] = int(r["SEM_SMST_SECURITY_ID"])
        elif r.get("SEM_INSTRUMENT_NAME") == "OPTSTK":
            parts = r["SEM_TRADING_SYMBOL"].split("-")
            if len(parts) >= 4:
                s = "-".join(parts[:-3])
                opt[(s, float(r["SEM_STRIKE_PRICE"]), r["SEM_OPTION_TYPE"])].append(
                    (r["SEM_EXPIRY_DATE"][:10], int(r["SEM_SMST_SECURITY_ID"])))
    return eq, opt


def to_dt(t):
    return dt.datetime.fromtimestamp(float(t), IST).replace(tzinfo=None)


def fetch_daily(sid, last_day):
    d = post("/charts/historical", {
        "securityId": str(sid), "exchangeSegment": "NSE_EQ", "instrument": "EQUITY",
        "expiryCode": 0, "oi": False,
        "fromDate": str(last_day - dt.timedelta(days=40)), "toDate": str(last_day + dt.timedelta(days=1))})
    return sorted((to_dt(t).date(), float(h), float(l), float(c))
                  for t, h, l, c in zip(d["timestamp"], d["high"], d["low"], d["close"]))


def fetch_5m(sid, first_day, last_day):
    d = post("/charts/intraday", {
        "securityId": str(sid), "exchangeSegment": "NSE_EQ", "instrument": "EQUITY",
        "interval": "5", "oi": False,
        "fromDate": f"{first_day - dt.timedelta(days=9)} 09:15:00", "toDate": f"{last_day} 15:30:00"})
    vols = d.get("volume") or [0] * len(d.get("timestamp") or [])
    rows = [(to_dt(t), float(o), float(h), float(l), float(c), float(v or 0))
            for t, o, h, l, c, v in zip(d.get("timestamp") or [], d.get("open") or [], d.get("high") or [],
                                        d.get("low") or [], d.get("close") or [], vols)]
    return sorted(rows)


def fetch_opt_1m(secid, day):
    d = post("/charts/intraday", {
        "securityId": str(secid), "exchangeSegment": "NSE_FNO", "instrument": "OPTSTK",
        "interval": "1", "oi": False,
        "fromDate": f"{day} 09:15:00", "toDate": f"{day} 15:30:00"})
    return sorted((to_dt(t), float(h), float(l), float(c))
                  for t, h, l, c in zip(d.get("timestamp") or [], d.get("high") or [],
                                        d.get("low") or [], d.get("close") or []))


# ---------------------------------------------------------------- levels
def piv(h, l, c):
    p = (h + l + c) / 3
    bc = (h + l) / 2
    tc = 2 * p - bc
    return min(bc, tc), max(bc, tc), 2 * p - l, 2 * p - h       # bottom, top, R1, S1


def levels(days, today):
    """days: sorted [(date, h, l, c)]. Uses only days before `today`."""
    past = [d for d in days if d[0] < today]
    if not past:
        return None
    pd_ = past[-1]
    wk = today.isocalendar()[:2]
    weeks = {}
    for d in past:
        k = d[0].isocalendar()[:2]
        if k < wk:
            weeks.setdefault(k, []).append(d)
    if not weeks:
        return None
    w = weeks[max(weeks)]
    wb, wt, _, _ = piv(max(x[1] for x in w), min(x[2] for x in w), w[-1][3])
    db, dtp, r1, s1 = piv(pd_[1], pd_[2], pd_[3])
    return dict(dBot=db, dTop=dtp, wBot=wb, wTop=wt, pdh=pd_[1], pdl=pd_[2], r1=r1, s1=s1)


def up_level(s, lv):
    return max(lv["dTop"], lv["wTop"], lv["pdh"], lv["r1"]) if s > 0 else min(lv["dBot"], lv["wBot"], lv["pdl"], lv["s1"])


def beyond(s, c, lvl, f=0.0):
    return c >= lvl * (1 + f) if s > 0 else c <= lvl * (1 - f)


# ---------------------------------------------------------------- the V2 R-ladder on a stock path
def clamp_stop(s, entry, raw):
    dist = min(max(abs(entry - raw) / entry, SL_MIN), SL_MAX)
    return entry - s * dist * entry


def ladder(s, entry, stop, bars):
    """bars: [(h, l, c)] after the entry candle. Returns R. Stop checked before the candle's best (conservative)."""
    risk = abs(entry - stop)
    if risk <= 0 or not bars:
        return None
    stop_r, best = -1.0, 0.0
    last_c = entry
    for h, l, c in bars:
        fav = (h - entry) / risk if s > 0 else (entry - l) / risk
        adv = (l - entry) / risk if s > 0 else (entry - h) / risk
        if adv <= stop_r:
            return stop_r
        best = max(best, fav)
        if best >= 5:
            return 5.0
        for need, new in ((4, 3.0), (3, 2.0), (2, 1.0), (1, 0.0)):
            if best >= need:
                stop_r = max(stop_r, new)
                break
        last_c = c
    return (last_c - entry) * s / risk


# ---------------------------------------------------------------- stock-day replay (chase / retest / late)
def sim_day(s, cs, lv, volratio):
    """cs: [(start, o, h, l, c, v)] for one day. Returns dict of results."""
    up = up_level(s, lv)
    out = {}
    b = next((i for i, x in enumerate(cs) if beyond(s, x[4], up, FIRM)), None)
    if b is None:
        return out
    after = lambda i: [(x[2], x[3], x[4]) for x in cs[i + 1:] if x[0].time() < T_SQ]
    cb = cs[b]
    entry = cb[4]
    out["chase"] = dict(t=cb[0] + FIVE, R=ladder(s, entry, clamp_stop(s, entry, cb[3] if s > 0 else cb[2]), after(b)))
    # RETEST
    touched, kt, pb, why = False, None, None, "no pullback"
    for k in range(b + 1, len(cs)):
        st, o, h, l, c, v = cs[k]
        tclose = st + FIVE
        if tclose.time() > T_ENTRY_END:
            break
        if c < up * (1 - FAIL) if s > 0 else c > up * (1 + FAIL):
            why = "failed break"
            break
        near = l <= up * (1 + RETEST_TOL) if s > 0 else h >= up * (1 - RETEST_TOL)
        if not touched:
            if near:
                touched, kt, pb, why = True, k, (l if s > 0 else h), "pullback, no resumption"
            continue
        prev = cs[k - 1]
        resumed = (c > prev[2]) if s > 0 else (c < prev[3])
        if tclose.time() >= T_WATCH_END and resumed and (c >= up if s > 0 else c <= up):
            out["retest"] = dict(t=tclose, R=ladder(s, c, clamp_stop(s, c, pb), after(k)))
            why = "entered"
            break
        pb = min(pb, l) if s > 0 else max(pb, h)
    out["retest_why"] = why
    # LATE: 12:15-14:00, close beyond the 10:15-12:15 range, strong candle, volume, still beyond the level
    win = [x for x in cs if T_WATCH_END < (x[0] + FIVE).time() <= T_ENTRY_END]
    if win:
        hi, lo = max(x[2] for x in win), min(x[3] for x in win)
        for k, x in enumerate(cs):
            tclose = x[0] + FIVE
            if not (T_ENTRY_END < tclose.time() <= T_LATE_END):
                continue
            rng = x[2] - x[3]
            if rng <= 0:
                continue
            body = abs(x[4] - x[1]) / rng
            ok = (x[4] > hi and x[4] >= up) if s > 0 else (x[4] < lo and x[4] <= up)
            if ok and body >= LATE_BODY and volratio(k) >= LATE_VOL:
                out["late"] = dict(t=tclose, R=ladder(s, x[4], clamp_stop(s, x[4], x[3] if s > 0 else x[2]), after(k)))
                break
    return out


# ---------------------------------------------------------------- one trade
def win_name(t):
    if t < T_WATCH_END:
        return "a before 10:15"
    if t <= T_ENTRY_END:
        return "b 10:15-12:15"
    if t <= T_LATE_END:
        return "c 12:15-14:00"
    return "d after 14:00"


def make_volratio(cs_all, day):
    """volume of candle i vs the average of the same clock slot on up to 5 earlier days."""
    by = defaultdict(dict)
    for x in cs_all:
        by[x[0].date()][x[0].time()] = x[5]
    days = sorted(d for d in by if d < day)[-5:]
    today = [x for x in cs_all if x[0].date() == day]

    def f(i):
        t = today[i][0].time()
        hist = [by[d][t] for d in days if t in by[d] and by[d][t] > 0]
        return today[i][5] / (sum(hist) / len(hist)) if hist else 0.0
    return f, today


def enrich_trade(tr, cs_all, lv):
    side = tr["symbol"].split()[-1]
    s = 1 if side == "CE" else -1
    day = dt.date.fromisoformat(tr["entry_date"])
    et = dt.datetime.fromisoformat(f"{tr['entry_date']} {tr['entry_time'][:8]}")
    vr, cs = make_volratio(cs_all, day)
    row = dict(side=side)
    sig = None
    for i, x in enumerate(cs):
        if x[0] + FIVE <= et:
            sig = i
    if sig is None or lv is None:
        return row
    x = cs[sig]
    c = x[4]
    up = up_level(s, lv)
    dtop, wtop, pdh, r1 = (lv["dTop"], lv["wTop"], lv["pdh"], lv["r1"]) if s > 0 else (lv["dBot"], lv["wBot"], lv["pdl"], lv["s1"])
    row.update(
        u_close=round(c, 2),
        b_daily=beyond(s, c, dtop), b_weekly=beyond(s, c, wtop), b_pdh=beyond(s, c, pdh), b_r1=beyond(s, c, r1),
        room_to_r1_pct=round(((r1 - c) / c if s > 0 else (c - r1) / c) * 100, 2),
        move_from_open_pct=round((c - cs[0][1]) / cs[0][1] * 100 * s, 2),
        vol_ratio=round(vr(sig), 2))
    row["all4"] = row["b_daily"] and row["b_weekly"] and row["b_pdh"] and row["b_r1"]
    rng = x[2] - x[3]
    row["body_ratio"] = round(abs(x[4] - x[1]) / rng, 2) if rng > 0 else 0
    bi = next((i for i in range(sig + 1) if beyond(s, cs[i][4], up, FIRM)), None)
    if bi is None:
        row["since_break_min"], row["since_break"] = "", "never beyond all 4"
    else:
        m = int(((cs[sig][0] + FIVE) - (cs[bi][0] + FIVE)).total_seconds() / 60)
        row["since_break_min"] = m
        row["since_break"] = "0-5 min" if m <= 5 else ("5-30 min" if m <= 30 else "30+ min")
        row["retest_before_entry"] = any((cs[j][3] <= up * (1 + RETEST_TOL)) if s > 0 else (cs[j][2] >= up * (1 - RETEST_TOL))
                                         for j in range(bi + 1, sig + 1))
    row["window"] = win_name(et.time())
    return row


def lock_overlay(tr, bars):
    """bars: option 1-minute [(start, h, l, c)]. Returns {lockX: net pnl with stop-to-entry after +X%}."""
    entry, qty, costs = float(tr["entry_price"]), float(tr["qty"]), float(tr["costs"])
    et = dt.datetime.fromisoformat(f"{tr['entry_date']} {tr['entry_time'][:8]}").replace(second=0)
    xt = dt.datetime.fromisoformat(f"{tr['exit_date']} {tr['exit_time'][:8]}").replace(second=0)
    out = {}
    path = [b for b in bars if et < b[0] <= xt]
    for X in LOCKS:
        res = float(tr["net_pnl"])
        trig = next((i for i, b in enumerate(path) if b[1] >= entry * (1 + X)), None)
        if trig is not None:
            hit = next((b for b in path[trig + 1:] if b[2] <= entry), None)
            if hit is not None:
                res = -costs
        out[f"lock{int(X * 100)}"] = round(res, 2)
    return out


# ---------------------------------------------------------------- reporting
def stat(vals):
    vals = [v for v in vals if v is not None]
    if not vals:
        return "n=0"
    w = sum(1 for v in vals if v > 0)
    return f"n={len(vals):4d} win={w * 100 // len(vals):3d}% sumR={sum(vals):7.1f} avgR={sum(vals) / len(vals):6.2f}"


def bucket_table(rows, key, title, lines):
    g = defaultdict(list)
    for r in rows:
        v = r.get(key, "")
        if v == "":
            v = "n/a"
        g[str(v)].append(float(r["net_pnl"]))
    lines.append(f"  {title}")
    for k in sorted(g):
        x = g[k]
        lines.append(f"     {k:22s} n={len(x):4d} win={sum(1 for v in x if v > 0) * 100 // len(x):3d}% "
                     f"net={sum(x):9.0f} losers={sum(v for v in x if v < 0):9.0f}")


def vol_band(v):
    if v == "" or v is None:
        return ""
    v = float(v)
    return "a <1x" if v < 1 else "b 1-1.5x" if v < 1.5 else "c 1.5-2x" if v < 2 else "d 2-3x" if v < 3 else "e 3x+"


def room_band(v):
    if v == "" or v is None:
        return ""
    v = float(v)
    return "a already beyond R1/S1" if v < 0 else "b <0.5% to R1/S1" if v < 0.5 else "c 0.5-1%" if v < 1 else "d 1%+"


def report(rows, day_res):
    L = []
    for ver in ("V1", "V2"):
        rs = [r for r in rows if r["ver"] == ver]
        L.append(f"=== {ver}: {len(rs)} trades, net {sum(float(r['net_pnl']) for r in rs):.0f} ===")
        L.append("PART 1  results by flag (net = actual paper P&L)")
        for r in rs:
            r["vol_band"] = vol_band(r.get("vol_ratio", ""))
            r["room_band"] = room_band(r.get("room_to_r1_pct", ""))
        for key, title in (("window", "entry window"), ("b_pdh", "entry beyond PDH/PDL"), ("b_r1", "entry beyond R1/S1"),
                           ("all4", "beyond all four (daily, weekly, PDH, R1)"), ("since_break", "time since first full break"),
                           ("retest_before_entry", "a retest happened before entry"), ("vol_band", "signal candle volume"),
                           ("room_band", "room left to R1/S1")):
            bucket_table(rs, key, title, L)
        L.append("PART 2  stop-to-entry lock replay on the option 1-minute path")
        ok = [r for r in rs if r.get("lock5", "") != ""]
        base = sum(float(r["net_pnl"]) for r in ok)
        L.append(f"     trades replayed {len(ok)} of {len(rs)}, actual net {base:.0f}")
        for X in LOCKS:
            k = f"lock{int(X * 100)}"
            new = sum(float(r[k]) for r in ok)
            ch = [r for r in ok if abs(float(r[k]) - float(r["net_pnl"])) > 0.01]
            los = sum(float(r[k]) - float(r["net_pnl"]) for r in ch if float(r["net_pnl"]) < 0)
            wins = sum(float(r[k]) - float(r["net_pnl"]) for r in ch if float(r["net_pnl"]) >= 0)
            L.append(f"     lock at +{int(X * 100):2d}%: net {new:9.0f} (change {new - base:+9.0f}); trades changed {len(ch)}; "
                     f"losers improved {los:+9.0f}, winners cut {wins:+9.0f}")
        L.append("")
    L.append("PART 3  stock-level replay in R, all F&O stocks, all days in the trade files (R ladder as V2)")
    for name in ("chase", "retest", "late"):
        L.append(f"  {name.upper()}")
        g = defaultdict(list)
        for (_, _, _), res in day_res.items():
            if name in res:
                g[win_name(res[name]["t"].time())].append(res[name]["R"])
        for k in sorted(g):
            L.append(f"     entry {k:16s} {stat(g[k])}")
        allv = [v for k in g for v in g[k]]
        L.append(f"     all                  {stat(allv)}")
    why = defaultdict(int)
    for (_, _, _), res in day_res.items():
        if "retest_why" in res:
            why[res["retest_why"]] += 1
    L.append("  What happened after the break: " + ", ".join(f"{k} {v}" for k, v in sorted(why.items())))
    L.append("Note: R results use the stock path only (no option costs); 5m candles, stop checked before target in a candle.")
    return "\n".join(L)


# ---------------------------------------------------------------- main
def main():
    global HDR
    HDR = {"access-token": os.environ["DHAN_TOKEN"].strip(), "client-id": os.environ["DHAN_CLIENT_ID"].strip(),
           "Content-Type": "application/json", "Accept": "application/json"}
    trades = []
    for ver, f in FILES.items():
        for r in csv.DictReader(open(f)):
            if r["entry_date"] == r["exit_date"]:
                r["ver"] = ver
                trades.append(r)
    days = sorted({r["entry_date"] for r in trades})
    first, last = dt.date.fromisoformat(days[0]), dt.date.fromisoformat(days[-1])
    print(f"{len(trades)} trades on {days}", flush=True)
    eq, opt = load_master()
    fno = sorted({k[0] for k in opt})
    stocks = [s for s in fno if s in eq]
    print(f"{len(stocks)} F&O stocks", flush=True)
    c5, dly = {}, {}
    for n, s in enumerate(stocks):
        try:
            dly[s] = fetch_daily(eq[s], last)
            time.sleep(0.4)
            c5[s] = fetch_5m(eq[s], first, last)
            time.sleep(0.4)
        except Exception as e:
            print(f"{s}: skipped ({e})", flush=True)
            if "HTTP 401" in str(e) or "HTTP 403" in str(e):
                raise
        if n % 40 == 0:
            print(f"  candles {n}/{len(stocks)}", flush=True)
    # part 3: stock-day replay
    day_res = {}
    for s in c5:
        for d in days:
            dd = dt.date.fromisoformat(d)
            lv = levels(dly.get(s, []), dd)
            vr, cs = make_volratio(c5[s], dd)
            if lv is None or len(cs) < 30:
                continue
            for side in (1, -1):
                res = sim_day(side, cs, lv, vr)
                if res:
                    day_res[(s, d, side)] = res
    # parts 1 and 2: the trades
    cache = {}
    rows = []
    for n, tr in enumerate(trades):
        stock = tr["stock"]
        row = dict(ver=tr["ver"], trade_id=tr["trade_id"], stock=stock, symbol=tr["symbol"], entry_date=tr["entry_date"],
                   entry_time=tr["entry_time"], exit_time=tr["exit_time"], exit_reason=tr["exit_reason"],
                   net_pnl=tr["net_pnl"])
        if stock in c5:
            row.update(enrich_trade(tr, c5[stock], levels(dly.get(stock, []), dt.date.fromisoformat(tr["entry_date"]))))
        try:
            parts = tr["symbol"].split()
            key = (parts[0], float(parts[1]), parts[2])
            exps = sorted(e for e in opt.get(key, []) if e[0] > tr["entry_date"])
            if exps:
                ck = (exps[0][1], tr["entry_date"])
                if ck not in cache:
                    cache[ck] = fetch_opt_1m(*ck)
                    time.sleep(0.4)
                row.update(lock_overlay(tr, cache[ck]))
        except Exception as e:
            print(f"trade {tr['trade_id']} {tr['symbol']}: option path skipped ({e})", flush=True)
        rows.append(row)
        if n % 50 == 0:
            print(f"  trades {n}/{len(trades)}", flush=True)
    cols = []
    for r in rows:
        for k in r:
            if k not in cols:
                cols.append(k)
    with open(OUT_CSV, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=cols)
        w.writeheader()
        w.writerows(rows)
    text = report(rows, day_res)
    open(OUT_TXT, "w").write(text)
    print(text, flush=True)
    if os.getenv("GITHUB_ACTIONS") == "true":
        run = lambda *c: subprocess.run(c, capture_output=True, text=True)
        run("git", "add", OUT_CSV, OUT_TXT)
        run("git", "commit", "-m", "cpr enrich study")
        run("git", "pull", "--rebase", "--autostash")
        p = run("git", "push")
        if p.returncode:
            print("git push failed:", p.stderr, flush=True)


if __name__ == "__main__":
    main()

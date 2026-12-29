"""GAP STUDY (study only, no orders). Question: when an F&O stock gaps hard at the open, is a PDH / PDL break
in the first minutes a trap, and does waiting for the stock to settle help?

For every F&O stock and every trading day of the last ~20 days it reads Dhan daily + 5-minute candles and records
the gap (open vs previous close), whether the stock opened beyond yesterday's high/low, how far it went by 10:30,
12:00 and the close, and whether the gap was filled. Then it replays the PDH / PDL break three ways on the stock
(entry on a 5-minute close 0.15% beyond the level, V2 R-ladder exits):
   CHASE    enter on the first such close at any time (what a tick-break bot does, roughly)
   WAIT45   enter only on a close at or after 9:45 that is still 0.15% beyond the level
   RANGE45  enter only after 9:45 on a close beyond both the level and the 9:15-9:45 range
All entries before 14:00. Results are grouped by gap size, and by 'with the gap' (a gap up and a PDH break, a gap
down and a PDL break) or 'against the gap'. It also tags the real PDH Options / PDH 1L trades with the stock's gap.
Writes gap_study_days.csv and gap_study_summary.txt (and commits them when run in GitHub Actions)."""
import os, csv, sys, time, glob, subprocess, datetime as dt
from collections import defaultdict
import cpr_enrich as ce

DAYS_BACK = 29                      # calendar days of 5-minute history (about 20 trading days)
BANDS = [(0, 0.3, "0 flat <0.3%"), (0.3, 0.7, "1 small 0.3-0.7%"), (0.7, 1.5, "2 big 0.7-1.5%"), (1.5, 99, "3 huge >1.5%")]
FIRM = 0.0015
ENTRY_END = dt.time(14, 0)
SQ = dt.time(15, 0)
WAIT_FROM = dt.time(9, 45)
FIVE = dt.timedelta(minutes=5)
TRADE_FILES = ["pdh_opt_trades.csv", "pdh1l_trades.csv", "archive/week_2026-12-27/pdh_opt_trades.csv",
               "archive/week_2026-12-27/pdh1l_trades.csv"]


def band(ag):
    for lo, hi, name in BANDS:
        if lo <= ag < hi:
            return name
    return BANDS[-1][2]


def after(cs, i):
    return [(x[2], x[3], x[4]) for x in cs[i + 1:] if x[0].time() < SQ]


def first_entry(s, cs, ok):
    """index of the first candle where ok(i, candle) is true and the candle closes by 14:00"""
    for i, x in enumerate(cs):
        if (x[0] + FIVE).time() > ENTRY_END:
            return None
        if ok(i, x):
            return i
    return None


def replay(s, cs, level):
    """returns {'chase': R or None, 'wait45': R or None, 'range45': R or None}"""
    firm = level * (1 + FIRM) if s > 0 else level * (1 - FIRM)
    beyond = (lambda c: c >= firm) if s > 0 else (lambda c: c <= firm)
    r30 = [x for x in cs if x[0].time() < WAIT_FROM]
    rng = (max(x[2] for x in r30), min(x[3] for x in r30)) if r30 else None
    res = {}
    for name, ok in (
        ("chase", lambda i, x: beyond(x[4])),
        ("wait45", lambda i, x: x[0].time() >= WAIT_FROM and beyond(x[4])),
        ("range45", lambda i, x: x[0].time() >= WAIT_FROM and beyond(x[4]) and rng is not None and
                                   (x[4] > rng[0] if s > 0 else x[4] < rng[1])),
    ):
        i = first_entry(s, cs, ok)
        if i is None:
            res[name] = None
            continue
        x = cs[i]
        entry = x[4]
        stop = ce.clamp_stop(s, entry, x[3] if s > 0 else x[2])
        res[name] = ce.ladder(s, entry, stop, after(cs, i))
    return res


def day_row(sym, day, cs, pd_):
    """pd_ = (date, high, low, close) of the previous trading day"""
    if len(cs) < 12 or cs[0][0].time() != dt.time(9, 15):
        return None
    o = cs[0][1]
    gap = o / pd_[3] - 1
    d = 1 if gap > 0 else -1
    def ret_at(t):
        bars = [x for x in cs if (x[0] + FIVE).time() <= t]
        return (bars[-1][4] / o - 1) * d * 100 if bars else None
    early = [x for x in cs if (x[0] + FIVE).time() <= dt.time(10, 30)]
    if d > 0:
        fill1030 = any(x[3] <= pd_[3] for x in early)
        fill_day = any(x[3] <= pd_[3] for x in cs)
    else:
        fill1030 = any(x[2] >= pd_[3] for x in early)
        fill_day = any(x[2] >= pd_[3] for x in cs)
    return dict(stock=sym, date=str(day), gap_pct=round(gap * 100, 2), band=band(abs(gap) * 100),
                beyond=int(o > pd_[1] or o < pd_[2]), dirn=d,
                r1030=round(ret_at(dt.time(10, 30)), 2) if ret_at(dt.time(10, 30)) is not None else "",
                r1200=round(ret_at(dt.time(12, 0)), 2) if ret_at(dt.time(12, 0)) is not None else "",
                rclose=round(ret_at(dt.time(15, 30)), 2) if ret_at(dt.time(15, 30)) is not None else "",
                fill1030=int(fill1030), fill_day=int(fill_day))


def analyse(c5, dly, last_day):
    """c5 {stock: [(start,o,h,l,c,v)]}, dly {stock: [(date,h,l,c)]}. Returns (day rows, break rows)"""
    rows, brk = [], []
    for s, allc in c5.items():
        bydate = defaultdict(list)
        for x in allc:
            bydate[x[0].date()].append(x)
        for day, cs in sorted(bydate.items()):
            past = [x for x in dly.get(s, []) if x[0] < day]
            if not past:
                continue
            r = day_row(s, day, sorted(cs), past[-1])
            if r is None:
                continue
            rows.append(r)
            cs = sorted(cs)
            for side, level in ((1, past[-1][1]), (-1, past[-1][2])):
                res = replay(side, cs, level)
                if all(v is None for v in res.values()):
                    continue
                brk.append(dict(stock=s, date=str(day), side="PDH" if side > 0 else "PDL", band=r["band"],
                                with_gap="with gap" if side == r["dirn"] else "against gap",
                                beyond=r["beyond"], **{k: ("" if v is None else round(v, 2)) for k, v in res.items()}))
    return rows, brk


def stat(vals):
    v = [float(x) for x in vals if x != ""]
    if not v:
        return "n 0"
    w = sum(1 for x in v if x > 0)
    return f"n {len(v):4d}  win {100 * w / len(v):3.0f}%  meanR {sum(v) / len(v):5.2f}  totalR {sum(v):6.1f}"


def report(rows, brk, trades):
    out = ["GAP STUDY: stock gaps, PDH/PDL break replay (CHASE vs WAIT45 vs RANGE45), real trades by gap", ""]
    days = sorted({r["date"] for r in rows})
    out.append(f"{len(rows)} stock-days, {len(days)} trading days ({days[0]} to {days[-1]})")
    out.append("")
    out.append("== 1. WHAT GAP DAYS DO (move measured in the direction of the gap, % of open) ==")
    for _, _, b in BANDS[1:]:
        g = [r for r in rows if r["band"] == b]
        if not g:
            continue
        r1030 = [r["r1030"] for r in g if r["r1030"] != ""]
        r1200 = [r["r1200"] for r in g if r["r1200"] != ""]
        rcl = [r["rclose"] for r in g if r["rclose"] != ""]
        out.append(f"{b:18s} n {len(g):4d} | gap filled by 10:30 {100 * sum(r['fill1030'] for r in g) / len(g):3.0f}% "
                   f"| by close {100 * sum(r['fill_day'] for r in g) / len(g):3.0f}% | avg move to 10:30 "
                   f"{sum(r1030) / len(r1030):5.2f}% | to 12:00 {sum(r1200) / len(r1200):5.2f}% | to close {sum(rcl) / len(rcl):5.2f}%")
        up = [r for r in g if r["dirn"] > 0]
        dn = [r for r in g if r["dirn"] < 0]
        out.append(f"{'':18s} gap up {len(up)} (filled by 10:30 {100 * sum(r['fill1030'] for r in up) / max(len(up), 1):.0f}%), "
                   f"gap down {len(dn)} (filled by 10:30 {100 * sum(r['fill1030'] for r in dn) / max(len(dn), 1):.0f}%), "
                   f"opened beyond PDH/PDL {sum(r['beyond'] for r in g)}")
    out.append("")
    out.append("== 2. PDH/PDL BREAK REPLAY IN R (entry on a 5m close 0.15% beyond the level, before 14:00) ==")
    out.append("   CHASE = first such close any time | WAIT45 = only from 9:45 | RANGE45 = from 9:45 and beyond the 9:15-9:45 range")
    for _, _, b in BANDS:
        for wg in ("with gap", "against gap"):
            g = [r for r in brk if r["band"] == b and r["with_gap"] == wg]
            if not g or (b == BANDS[0][2] and wg == "against gap"):
                continue
            out.append(f"{b} / {wg}  ({len(g)} stock-days with a break)")
            for k in ("chase", "wait45", "range45"):
                out.append(f"     {k:8s} {stat([r[k] for r in g])}")
    g = [r for r in brk if r["band"] == BANDS[0][2]]
    out.append("")
    out.append("   all flat-open days (both sides) for reference:")
    for k in ("chase", "wait45", "range45"):
        out.append(f"     {k:8s} {stat([r[k] for r in g])}")
    g = [r for r in brk if r["beyond"]]
    out.append("   opened BEYOND the level (gap through PDH/PDL), any size:")
    for k in ("chase", "wait45", "range45"):
        out.append(f"     {k:8s} {stat([r[k] for r in g])}")
    out.append("")
    out.append("== 3. REAL BOT TRADES (PDH Options + PDH 1L, last week and this week) BY GAP ==")
    gi = {(r["stock"], r["date"]): r for r in rows}
    by = defaultdict(list)
    for t in trades:
        r = gi.get((t["stock"], t["entry_date"]))
        if not r:
            continue
        s = 1 if t["symbol"].split()[-1] == "CE" else -1
        by[(r["band"], "with gap" if s == r["dirn"] else "against gap")].append(float(t["net_pnl"]))
    for k in sorted(by):
        v = by[k]
        w = sum(x for x in v if x > 0)
        l = -sum(x for x in v if x < 0)
        out.append(f"{k[0]:18s} {k[1]:12s} n {len(v):4d}  win {100 * sum(1 for x in v if x > 0) / len(v):3.0f}%  "
                   f"net Rs {sum(v):8.0f}  PF {w / l if l else 99:4.2f}")
    out.append("")
    out.append("Reading it: if gap days fill the gap or fade by 10:30 and CHASE loses while WAIT45/RANGE45 do better,")
    out.append("the settle rule has support. If WAIT45 just misses the move (fewer entries, lower totalR), it does not.")
    return "\n".join(out)


def main():
    ce.HDR = {"access-token": os.environ["DHAN_TOKEN"].strip(), "client-id": os.environ["DHAN_CLIENT_ID"].strip(),
              "Content-Type": "application/json", "Accept": "application/json"}
    last = dt.date.today()
    first = last - dt.timedelta(days=DAYS_BACK)
    eq, opt = ce.load_master()
    stocks = [s for s in sorted({k[0] for k in opt}) if s in eq]
    print(f"{len(stocks)} F&O stocks, 5-minute candles {first} to {last}", flush=True)
    c5, dly = {}, {}
    for n, s in enumerate(stocks):
        try:
            dly[s] = ce.fetch_daily(eq[s], last)
            time.sleep(0.4)
            c5[s] = [x for x in ce.fetch_5m(eq[s], first + dt.timedelta(days=9), last) if x[0].date() >= first]
            time.sleep(0.4)
        except Exception as e:
            print(f"{s}: skipped ({e})", flush=True)
            if "HTTP 401" in str(e) or "HTTP 403" in str(e):
                raise
        if n % 40 == 0:
            print(f"  candles {n}/{len(stocks)}", flush=True)
    rows, brk = analyse(c5, dly, last)
    if not rows:
        print("STOP: no candles read.")
        sys.exit(1)
    trades = []
    for f in TRADE_FILES:
        if os.path.exists(f):
            trades += list(csv.DictReader(open(f)))
    txt = report(rows, brk, trades)
    print(txt, flush=True)
    open("gap_study_summary.txt", "w").write(txt + "\n")
    with open("gap_study_days.csv", "w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)
    if os.getenv("GITHUB_ACTIONS") == "true":
        for cmd in (["git", "add", "gap_study_summary.txt", "gap_study_days.csv"],
                    ["git", "commit", "-m", "gap study results"]):
            subprocess.run(cmd)
        for _ in range(4):
            subprocess.run(["git", "pull", "--rebase", "--autostash"])
            if subprocess.run(["git", "push"]).returncode == 0:
                break
            time.sleep(5)


if __name__ == "__main__":
    main()

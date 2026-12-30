"""NIFTY GATE STUDY (study only, no orders). Question: most stocks follow the Nifty and many PDH entries fail when
the Nifty spikes at the open and reverses. Which rule would have kept the good entries and dropped the bad ones?

It reads the real PDH Options (V1) and PDH Options 1L trades since 1 Dec (current + archive files), reads the Nifty
5-minute candles from Dhan (index 13, one call), and tags every trade with the Nifty state at the entry time:
   - Nifty move since its day open, and over the last 15 minutes (aligned = same direction as the trade)
   - 'settled' = the last 3 candles span only a small range
   - Nifty versus its first 30 minutes range (needs entry at 9:45 or later)
   - how far the Nifty moved AGAINST the trade while it was open (adverse excursion)
Then it replays the rules on the trades that were actually taken (a rule can only remove trades, never add):
   A0 start later (9:45 / 9:50 / 10:00 / 10:15)       A  Nifty settled at entry
   B  aligned with the Nifty (open / last 15 min / both / first-30-min range break)
   C  how often the Nifty reversed against losing trades (the benefit a Nifty-reversal exit could have)
   D  V1 with the Monday setup: max 5 open + lot cost cap 40,000, then max 3 on the same side, and combinations
Results are split 1-10 Dec versus 11-30 Dec (the month changed character on 11 Dec).
Writes nifty_gate_summary.txt and nifty_gate_trades.csv (and commits them when run in GitHub Actions)."""
import os, csv, sys, glob, time, subprocess, datetime as dt
from collections import defaultdict
import cpr_enrich as ce

FIVE = dt.timedelta(minutes=5)
FIRST_DAY = "2026-12-01"
SPLIT_DAY = "2026-12-10"                 # period 1 = up to this day, period 2 = after it
NIFTY = {"securityId": "13", "exchangeSegment": "IDX_I", "instrument": "INDEX"}
FILES = {"V1": ("pdh_opt_trades.csv", "archive/*/pdh_opt_trades.csv"),
         "1L": ("pdh1l_trades.csv", "archive/*/pdh1l_trades.csv")}
THR_OPEN = 0.0005                        # Nifty must be 0.05% from its open to count as aligned / counter
SETTLE_BANDS = (0.0015, 0.0025)          # last 3 candles' range (high-low) / price
LOT_CAP, MAX_OPEN, SIDE_CAP = 40000, 5, 3
SYNC_HI = 0.4                            # 5-minute correlation with the Nifty: top quarter of the 218 stocks
OUT_TXT, OUT_CSV = "nifty_gate_summary.txt", "nifty_gate_trades.csv"


# ------------------------------------------------------------------ data
def to_t(s):
    return dt.datetime.strptime(s[:8], "%H:%M:%S").time()


def load_trades():
    out = {}
    for strat, (cur, pat) in FILES.items():
        seen, rows = set(), []
        for f in [cur] + sorted(glob.glob(pat)):
            if not os.path.exists(f):
                continue
            for r in csv.DictReader(open(f)):
                try:
                    d = r["entry_date"]
                    if d < FIRST_DAY:
                        continue
                    key = (d, r["entry_time"], r["symbol"])
                    if key in seen:
                        continue
                    seen.add(key)
                    t0 = dt.datetime.combine(dt.date.fromisoformat(d), to_t(r["entry_time"]))
                    xd = r.get("exit_date") or d
                    t1 = dt.datetime.combine(dt.date.fromisoformat(xd), to_t(r.get("exit_time") or "15:15:00"))
                    rows.append(dict(strat=strat, date=d, stock=r.get("stock", ""), symbol=r["symbol"], t0=t0, t1=t1,
                                     dir=1 if r["symbol"].strip().endswith("CE") else -1,
                                     net=float(r["net_pnl"]), reason=r.get("exit_reason", ""),
                                     value=float(r.get("entry_price") or 0) * float(r.get("qty") or 0)))
                except Exception:
                    continue
        out[strat] = sorted(rows, key=lambda x: x["t0"])
    return out


def load_sync():
    d = {}
    if os.path.exists("nifty_sync.csv"):
        for r in csv.DictReader(open("nifty_sync.csv")):
            try:
                d[r["stock"]] = float(r["m5_corr"])
            except Exception:
                pass
    return d


def fetch_nifty(first, last):
    d = ce.post("/charts/intraday", dict(NIFTY, interval="5", oi=False,
                fromDate=f"{first - dt.timedelta(days=7)} 09:15:00", toDate=f"{last} 15:30:00"))
    rows = sorted((ce.to_dt(t), float(o), float(h), float(l), float(c))
                  for t, o, h, l, c in zip(d.get("timestamp") or [], d.get("open") or [], d.get("high") or [],
                                           d.get("low") or [], d.get("close") or []))
    days = defaultdict(list)
    for r in rows:
        days[r[0].date().isoformat()].append(r)
    return days


# ------------------------------------------------------------------ tags
def tag(tr, days, sync):
    cs = days.get(tr["date"])
    ft = dict(has=False)
    if not cs:
        return ft
    done = [c for c in cs if c[0] + FIVE <= tr["t0"]]
    if not done:
        return ft
    op, last = cs[0][1], done[-1][4]
    ref = done[-4][4] if len(done) >= 4 else op
    ft.update(has=True, mv_open=last / op - 1, mv15=last / ref - 1, n=len(done))
    ft["rng3"] = ((max(c[2] for c in done[-3:]) - min(c[3] for c in done[-3:])) / last) if len(done) >= 3 else None
    if len(done) >= 6:
        h30 = max(c[2] for c in cs[:6])
        l30 = min(c[3] for c in cs[:6])
        ft["b30"] = 1 if last > h30 else (-1 if last < l30 else 0)
    else:
        ft["b30"] = None
    win = [c for c in cs if c[0] + FIVE > tr["t0"] and c[0] <= tr["t1"]]
    if win:
        ft["adv"] = max(0.0, (last - min(c[3] for c in win)) / last) if tr["dir"] > 0 else \
            max(0.0, (max(c[2] for c in win) - last) / last)
    else:
        ft["adv"] = 0.0
    ft["corr"] = sync.get(tr["stock"])
    return ft


# ------------------------------------------------------------------ stats
def stats(sel):
    n = len(sel)
    net = sum(t["net"] for t in sel)
    w = sum(t["net"] for t in sel if t["net"] > 0)
    l = -sum(t["net"] for t in sel if t["net"] <= 0)
    win = 100.0 * sum(1 for t in sel if t["net"] > 0) / n if n else 0
    return n, net, (w / l if l else 0.0), win


def row(name, sel):
    p1 = [t for t in sel if t["date"] <= SPLIT_DAY]
    p2 = [t for t in sel if t["date"] > SPLIT_DAY]
    a, b, c = stats(sel), stats(p1), stats(p2)
    return (f"{name:34}{a[0]:5d}{a[1]:9.0f} PF{a[2]:5.2f} w{a[3]:3.0f}% |"
            f"{b[0]:4d}{b[1]:8.0f} |{c[0]:4d}{c[1]:8.0f} PF{c[2]:5.2f}")


HEAD = f"{'rule':34}{'n':>5}{'net':>9}{'':>5}{'':>5}{'':>5} |{'1-10 Dec':>13} |{'11-30 Dec':>21}"


def has(t):
    return t["ft"]["has"]


def rules():
    R = [("BASELINE (all trades)", lambda t: True)]
    for h, m in ((9, 45), (9, 50), (10, 0), (10, 15)):
        tm = dt.time(h, m)
        R.append((f"A0 entries from {h}:{m:02d}", lambda t, tm=tm: t["t0"].time() >= tm))
    for band in SETTLE_BANDS:
        R.append((f"A  Nifty settled (3-candle range <= {band * 100:.2f}%)",
                  lambda t, band=band: has(t) and t["ft"]["rng3"] is not None and t["ft"]["rng3"] <= band
                  and t["t0"].time() >= dt.time(9, 30)))
    R += [
        ("B1 aligned with Nifty since open", lambda t: has(t) and t["dir"] * t["ft"]["mv_open"] >= THR_OPEN),
        ("B2 aligned with Nifty last 15 min", lambda t: has(t) and t["dir"] * t["ft"]["mv15"] > 0),
        ("B3 aligned both (B1 and B2)", lambda t: has(t) and t["dir"] * t["ft"]["mv_open"] >= THR_OPEN
         and t["dir"] * t["ft"]["mv15"] > 0),
        ("B4 Nifty broke its 30-min range our way", lambda t: has(t) and t["ft"]["b30"] == t["dir"]),
        ("B5 high-sync stock + B1", lambda t: has(t) and (t["ft"]["corr"] or 0) >= SYNC_HI
         and t["dir"] * t["ft"]["mv_open"] >= THR_OPEN),
        ("B6 B1 only for high-sync stocks", lambda t: has(t) and ((t["ft"]["corr"] or 0) < SYNC_HI
         or t["dir"] * t["ft"]["mv_open"] >= THR_OPEN)),
        ("   (info) AGAINST Nifty since open", lambda t: has(t) and t["dir"] * t["ft"]["mv_open"] <= -THR_OPEN),
        ("   (info) no Nifty data (before 9:20)", lambda t: not has(t)),
    ]
    return R


def capacity(trades, keep=lambda t: True, lot=None, max_open=None, side=None):
    kept = []
    for t in trades:
        if not keep(t):
            continue
        if lot and t["value"] > lot:
            continue
        op = [k for k in kept if k["t1"] > t["t0"] and k["date"] == t["date"]]
        if max_open and len(op) >= max_open:
            continue
        if side and sum(1 for k in op if k["dir"] == t["dir"]) >= side:
            continue
        kept.append(t)
    return kept


def adverse_table(trades, out):
    out.append(f"{'Nifty move AGAINST the trade while open':42}{'n':>5}{'net':>9}{'SL%':>6}{'win%':>6}")
    for lo, hi, nm in ((0, 0.001, "under 0.10%"), (0.001, 0.002, "0.10 - 0.20%"),
                       (0.002, 0.0035, "0.20 - 0.35%"), (0.0035, 9, "0.35% or more")):
        sel = [t for t in trades if has(t) and lo <= t["ft"]["adv"] < hi]
        if not sel:
            continue
        n, net, pf, win = stats(sel)
        sl = 100.0 * sum(1 for t in sel if "STOP" in t["reason"]) / n
        out.append(f"{nm:42}{n:5d}{net:9.0f}{sl:6.0f}{win:6.0f}")


def day_table(trades, days, out):
    out.append(f"{'date':11}{'gap%':>6}{'1st30m%':>8}{'to11:30%':>9}{'close%':>7} | "
               f"{'n<9:50':>6}{'net':>8} | {'n>=9:50':>7}{'net':>8} | {'CE net':>8}{'PE net':>8}")
    dates = sorted({t["date"] for t in trades})
    prev_close = None
    for d in sorted(days):
        cs = days[d]
        if d not in dates:
            prev_close = cs[-1][4]
            continue
        op = cs[0][1]
        gap = (op / prev_close - 1) * 100 if prev_close else 0
        c30 = [c for c in cs if c[0].time() < dt.time(9, 45)]
        m30 = (c30[-1][4] / op - 1) * 100 if c30 else 0
        c1130 = [c for c in cs if c[0].time() < dt.time(11, 30)]
        a = (c1130[-1][4] / c30[-1][4] - 1) * 100 if c30 and c1130 else 0
        cl = (cs[-1][4] / op - 1) * 100
        sel = [t for t in trades if t["date"] == d]
        e = [t for t in sel if t["t0"].time() < dt.time(9, 50)]
        l = [t for t in sel if t["t0"].time() >= dt.time(9, 50)]
        ce_ = sum(t["net"] for t in sel if t["dir"] > 0)
        pe_ = sum(t["net"] for t in sel if t["dir"] < 0)
        out.append(f"{d[5:]:11}{gap:6.2f}{m30:8.2f}{a:9.2f}{cl:7.2f} | {len(e):6d}{sum(t['net'] for t in e):8.0f} | "
                   f"{len(l):7d}{sum(t['net'] for t in l):8.0f} | {ce_:8.0f}{pe_:8.0f}")
        prev_close = cs[-1][4]


def report(by, days):
    out = [f"NIFTY GATE STUDY  trades since {FIRST_DAY}  (rule versions changed during the month, read as a guide)", ""]
    for strat, trades in by.items():
        if not trades:
            continue
        out += [f"=== {strat}: {len(trades)} trades", HEAD]
        for name, fn in rules():
            out.append(row(name, [t for t in trades if fn(t)]))
        out.append("")
        adverse_table(trades, out)
        out.append("")
        if strat == "V1":
            out += ["D  Monday setup replay (V1): max 5 open, lot cost cap 40,000, same-side cap 3", HEAD]
            base = capacity(trades, lot=LOT_CAP, max_open=MAX_OPEN)
            out.append(row("D0 all trades (no limits)", trades))
            out.append(row("D1 max 5 open + lot cap", base))
            out.append(row("D2 D1 + max 3 same side", capacity(trades, lot=LOT_CAP, max_open=MAX_OPEN, side=SIDE_CAP)))
            out.append(row("D3 D2 + entries from 9:50", capacity(trades, keep=lambda t: t["t0"].time() >= dt.time(9, 50),
                                                              lot=LOT_CAP, max_open=MAX_OPEN, side=SIDE_CAP)))
            out.append(row("D4 D1 + aligned both (B3)", capacity(trades, keep=rules()[9][1], lot=LOT_CAP, max_open=MAX_OPEN)))
            out.append(row("D5 D2 + Nifty settled 0.25%", capacity(trades, keep=rules()[6][1], lot=LOT_CAP,
                                                                 max_open=MAX_OPEN, side=SIDE_CAP)))
            out.append("")
        out += ["Day by day (Nifty and this strategy)", ]
        day_table(trades, days, out)
        out.append("")
    out += ["Reading it: a rule helps if it raises net in BOTH periods (or at least does not wreck 1-10 Dec while",
            "fixing 11-30 Dec). A rule that only helps one period is a regime bet. C: if the losing/stop trades",
            "cluster where Nifty moved 0.20% or more against them, a Nifty-reversal exit has room to help."]
    return "\n".join(out)


def main():
    ce.HDR = {"access-token": os.environ["DHAN_TOKEN"].strip(), "client-id": os.environ["DHAN_CLIENT_ID"].strip(),
              "Content-Type": "application/json", "Accept": "application/json"}
    by = load_trades()
    total = sum(len(v) for v in by.values())
    if not total:
        print("STOP: no trades found.")
        sys.exit(1)
    first = dt.date.fromisoformat(FIRST_DAY)
    days = fetch_nifty(first, dt.date.today())
    if not days:
        print("STOP: no Nifty candles read.")
        sys.exit(1)
    print(f"{total} trades, Nifty candles for {len(days)} days", flush=True)
    sync = load_sync()
    for trades in by.values():
        for t in trades:
            t["ft"] = tag(t, days, sync)
    txt = report(by, days)
    print(txt, flush=True)
    open(OUT_TXT, "w").write(txt + "\n")
    with open(OUT_CSV, "w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["strategy", "date", "entry", "symbol", "dir", "net", "reason", "mv_open", "mv15", "rng3",
                    "b30", "adverse", "corr"])
        for strat, trades in by.items():
            for t in trades:
                f = t["ft"]
                w.writerow([strat, t["date"], t["t0"].strftime("%H:%M:%S"), t["symbol"], t["dir"], t["net"],
                            t["reason"]] + ([round(f["mv_open"], 5), round(f["mv15"], 5),
                                             "" if f["rng3"] is None else round(f["rng3"], 5), f["b30"],
                                             round(f["adv"], 5), f["corr"]] if f["has"] else [""] * 6))
    if os.getenv("GITHUB_ACTIONS") == "true":
        for cmd in (["git", "add", OUT_TXT, OUT_CSV], ["git", "commit", "-m", "nifty gate study results"]):
            subprocess.run(cmd)
        for _ in range(4):
            subprocess.run(["git", "pull", "--rebase", "--autostash"])
            if subprocess.run(["git", "push"]).returncode == 0:
                break
            time.sleep(5)


if __name__ == "__main__":
    main()

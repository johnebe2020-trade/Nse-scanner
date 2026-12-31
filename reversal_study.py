"""REVERSAL STUDY (study only, no orders) for PDH Options V1.
Questions: how many trades reversed, how many got to T1 first, where was the resistance / support, and what can tell us
BEFORE entry that the break will reverse?

Reads the real V1 trades since 1 Dec (current + archive files) and the stock's Dhan daily + 5-minute candles.
  Part 1  OUTCOMES  by exit reason, how far the option got before the stop (T1 = Rs 1,000 gain on the lot), and how
                    many stops also saw the stock close back beyond the level (fakeout) or fall 0.5% against us.
  Part 2  FEATURES  every trade is tagged at entry with what was visible then: room to the nearest daily resistance
                    (support for a PE), earlier daily highs/lows clustered at the level, where the level sits in the
                    25-day range, how the previous day closed, the break candle (rejection wick, body, volume vs the
                    same time on earlier days), side of the day VWAP, chop around the level, earlier closes beyond the
                    level today, a high/low already made beyond the level today, time of day.
                    Each feature is a table: trades, net, average, stop-loss %, reached-T1 %.
  Part 3  SKIP RULES the worst bucket of each feature as a skip rule: trades removed, their net, and the net split
                    1-10 Dec versus 11-30 Dec (a rule is believable only when the removed trades lose in BOTH periods).
Writes reversal_summary.txt and reversal_trades.csv (and commits them when run in GitHub Actions)."""
import os, csv, sys, glob, time, subprocess, datetime as dt
from collections import defaultdict
import cpr_enrich as ce

FIVE = dt.timedelta(minutes=5)
FIRST_DAY = "2026-12-01"
SPLIT_DAY = "2026-12-10"
T1_RS = 1000.0
MIN_BUCKET = 40                          # smallest bucket used for a skip rule
OUT_TXT, OUT_CSV = "reversal_summary.txt", "reversal_trades.csv"
FILES = ("pdh_opt_trades.csv", "archive/*/pdh_opt_trades.csv")


# ------------------------------------------------------------------ trades
def to_t(s):
    return dt.datetime.strptime(s[:8], "%H:%M:%S").time()


def load_trades():
    seen, rows = set(), []
    for f in [FILES[0]] + sorted(glob.glob(FILES[1])):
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
                t1 = dt.datetime.combine(dt.date.fromisoformat(r.get("exit_date") or d),
                                         to_t(r.get("exit_time") or "15:15:00"))
                ep, qty, best = float(r["entry_price"]), float(r["qty"]), float(r["best"])
                rows.append(dict(date=d, stock=r["stock"], symbol=r["symbol"], t0=t0, t1=t1,
                                 dir=1 if r["symbol"].strip().endswith("CE") else -1,
                                 net=float(r["net_pnl"]), reason=r.get("exit_reason", ""),
                                 gain=(best - ep) * qty))
            except Exception:
                continue
    return sorted(rows, key=lambda x: x["t0"])


# ------------------------------------------------------------------ tags
def sign(x):
    return 1 if x > 0 else (-1 if x < 0 else 0)


def tag(tr, dly, c5):
    s, d = tr["stock"], dt.date.fromisoformat(tr["date"])
    past = [x for x in dly.get(s, []) if x[0] < d]
    cs = [x for x in c5.get(s, []) if x[0].date() == d]
    if len(past) < 3 or not cs:
        return None
    dr = tr["dir"]
    prev = past[-1]
    L = prev[1] if dr > 0 else prev[2]
    i0 = next((i for i, x in enumerate(cs) if x[0] <= tr["t0"] < x[0] + FIVE), None)
    if i0 is None:
        return None
    F = dict(level=L, i0=i0)
    # ---- daily structure (what was visible before the open)
    if dr > 0:
        above = [x[1] for x in past if x[1] > L * 1.0005]
        F["room"] = (min(above) / L - 1) * 100 if above else None
        F["cluster"] = sum(1 for x in past[:-1][-15:] if abs(x[1] / L - 1) <= 0.005)
        hi20, lo20 = max(x[1] for x in past[-20:]), min(x[2] for x in past[-20:])
        F["rangepos"] = (L - lo20) / (hi20 - lo20) if hi20 > lo20 else 0.5
        rg = prev[1] - prev[2]
        F["prevrej"] = (prev[1] - prev[3]) / rg if rg > 0 else 0.0
    else:
        below = [x[2] for x in past if x[2] < L * 0.9995]
        F["room"] = (1 - max(below) / L) * 100 if below else None
        F["cluster"] = sum(1 for x in past[:-1][-15:] if abs(x[2] / L - 1) <= 0.005)
        hi20, lo20 = max(x[1] for x in past[-20:]), min(x[2] for x in past[-20:])
        F["rangepos"] = (hi20 - L) / (hi20 - lo20) if hi20 > lo20 else 0.5
        rg = prev[1] - prev[2]
        F["prevrej"] = (prev[3] - prev[2]) / rg if rg > 0 else 0.0
    # ---- today before entry
    fin = cs[:i0]
    if fin:
        o, h, l, c, v = fin[-1][1:6]
        rng = h - l
        F["wick"] = ((h - max(o, c)) if dr > 0 else (min(o, c) - l)) / rng if rng > 0 else 0.0
        F["body"] = dr * (c - o) / rng if rng > 0 else 0.0
        vr, _ = ce.make_volratio(c5[s], d)
        try:
            F["volr"] = vr(i0 - 1)
        except Exception:
            F["volr"] = 0.0
        tv = sum(x[5] for x in fin)
        vw = sum((x[2] + x[3] + x[4]) / 3 * x[5] for x in fin) / tv if tv > 0 else None
        F["vwap"] = dr * (c / vw - 1) * 100 if vw else None
        sg = [sign(x[4] - L) for x in fin[-12:]]
        F["chop"] = sum(1 for a, b in zip(sg, sg[1:]) if a and b and a != b)
        F["beyond"] = sum(1 for x in fin if dr * (x[4] - L) > 0)
        F["dayext"] = max(0.0, (max(x[2] for x in fin) / L - 1) * 100) if dr > 0 else \
            max(0.0, (1 - min(x[3] for x in fin) / L) * 100)
    hh = tr["t0"].hour + tr["t0"].minute / 60
    F["slot"] = ("9:15-9:45" if hh < 9.75 else "9:45-10:30" if hh < 10.5 else "10:30-12:00" if hh < 12
                 else "12:00-14:00" if hh < 14 else "14:00+")
    # ---- what the stock did after entry (outcome side)
    path = [x for x in cs[i0:] if x[0] < tr["t1"]] or cs[i0:i0 + 1]
    fake = any(dr * (x[4] - L) < 0 for x in path)
    F["fake"] = fake
    F["mfe"] = ((max(x[2] for x in path) / L - 1) if dr > 0 else (1 - min(x[3] for x in path) / L)) * 100
    F["mae"] = ((1 - min(x[3] for x in path) / L) if dr > 0 else (max(x[2] for x in path) / L - 1)) * 100
    return F


# ------------------------------------------------------------------ buckets
def band(v, edges, labels):
    for e, lab in zip(edges, labels):
        if v < e:
            return lab
    return labels[-1]


def buckets(F):
    b = {}
    r = F.get("room")
    b["Room to nearest daily resistance/support"] = "none in 25 days (new extreme)" if r is None else \
        band(r, (0.5, 1, 2, 1e9), ("a  under 0.5%", "b  0.5-1%", "c  1-2%", "d  over 2%"))
    b["Earlier daily highs/lows within 0.5% of the level"] = band(F["cluster"], (1, 2, 1e9), ("0", "1", "2 or more"))
    b["Level position in the 25-day range"] = band(F["rangepos"], (0.6, 0.85, 1.0, 1e9),
                                                   ("a  under 0.6 (mid-range)", "b  0.6-0.85", "c  0.85-1.0", "d  at/over the extreme"))
    b["Previous day close vs its extreme (0 = closed on it)"] = band(F["prevrej"], (0.25, 0.6, 1e9),
                                                                    ("a  under 0.25 (closed strong)", "b  0.25-0.6", "c  over 0.6 (rejected)"))
    b["Time of entry"] = F["slot"]
    if "wick" in F:
        b["Rejection wick on the last finished 5m candle"] = band(F["wick"], (0.15, 0.35, 1e9), ("a  under 0.15", "b  0.15-0.35", "c  over 0.35"))
        b["Body of that candle (+ = with our side)"] = band(F["body"], (0, 0.5, 1e9), ("a  against us", "b  0-0.5 weak", "c  over 0.5 strong"))
        b["Volume of that candle vs same time earlier days"] = band(F["volr"], (0.8, 1.5, 3, 1e9),
                                                                   ("a  under 0.8x", "b  0.8-1.5x", "c  1.5-3x", "d  over 3x"))
        if F.get("vwap") is not None:
            b["Price vs day VWAP (+ = with our side)"] = band(F["vwap"], (-0.2, 0.2, 1e9), ("a  against (below -0.2%)", "b  near VWAP", "c  with us (over 0.2%)"))
        b["Crossings of the level in the last hour"] = band(F["chop"], (1, 3, 1e9), ("a  0", "b  1-2", "c  3 or more"))
        b["5m closes beyond the level earlier today"] = band(F["beyond"], (1, 4, 1e9), ("a  0 (first break)", "b  1-3", "c  4 or more"))
        b["High/low already made beyond the level today"] = band(F["dayext"], (0.01, 0.3, 1e9), ("a  none", "b  under 0.3%", "c  0.3% or more"))
    return b


# ------------------------------------------------------------------ stats
def st(sel):
    n = len(sel)
    if not n:
        return 0, 0.0, 0.0, 0.0, 0.0
    net = sum(t["net"] for t in sel)
    sl = 100.0 * sum(1 for t in sel if t["reason"] == "STOP LOSS") / n
    t1 = 100.0 * sum(1 for t in sel if t["gain"] >= T1_RS) / n
    return n, net, net / n, sl, t1


def tline(name, sel):
    n, net, avg, sl, t1 = st(sel)
    return f"  {name:38}{n:5d}{net:10.0f}{avg:7.0f}{sl:7.0f}{t1:7.0f}"


THEAD = f"  {'':38}{'n':>5}{'net':>10}{'avg':>7}{'SL%':>7}{'T1%':>7}"


def report(tr):
    out = [f"REVERSAL STUDY  PDH Options V1  {len(tr)} trades since {FIRST_DAY}  (T1 = Rs {T1_RS:.0f} gain on the lot)", ""]
    out += ["PART 1  HOW THE TRADES ENDED", THEAD]
    for rs in ("STOP LOSS", "TRAIL STOP", "T2 TARGET", "3:15 EXIT"):
        out.append(tline(rs, [t for t in tr if t["reason"].startswith(rs[:4])]))
    out.append(tline("ALL", tr))
    sl = [t for t in tr if t["reason"] == "STOP LOSS"]
    out += ["", f"STOP LOSS trades by the best gain the option showed before the stop ({len(sl)} trades)", THEAD]
    for lo, hi, nm in ((-1e9, 250, "never worked (under Rs 250)"), (250, 500, "Rs 250-500"),
                       (500, T1_RS, "Rs 500-1000 (almost T1)"), (T1_RS, 1e9, "reached T1 then stopped")):
        out.append(tline(nm, [t for t in sl if lo <= t["gain"] < hi]))
    got = [t for t in tr if t["gain"] >= T1_RS]
    out += ["", f"Trades that reached T1 at all: {len(got)} of {len(tr)}; how they ended", THEAD]
    for rs in ("T2 TARGET", "TRAIL STOP", "STOP LOSS", "3:15 EXIT"):
        out.append(tline(rs, [t for t in got if t["reason"].startswith(rs[:4])]))
    tg = [t for t in tr if t.get("F")]
    sg = [t for t in sl if t.get("F")]
    if sg:
        fk = [t for t in sg if t["F"]["fake"]]
        big = [t for t in sg if t["F"]["mae"] >= 0.5]
        out += ["", f"Of {len(sg)} stop-loss trades with stock candles: {len(fk)} ({100 * len(fk) / len(sg):.0f}%) saw a 5m close back "
                    f"beyond the level before the stop (fakeout), {len(big)} ({100 * len(big) / len(sg):.0f}%) saw the stock fall 0.5% or more against us."]
    out += ["", "PART 2  WHAT WAS VISIBLE AT ENTRY (each table: trades, net Rs, average Rs, stop-loss %, reached-T1 %)"]
    feats = defaultdict(lambda: defaultdict(list))
    for t in tg:
        for f, lab in buckets(t["F"]).items():
            feats[f][lab].append(t)
    for f, labs in feats.items():
        out += ["", f, THEAD]
        for lab in sorted(labs):
            out.append(tline(lab, labs[lab]))
    out += ["", "PART 3  SKIP-RULE CANDIDATES (worst bucket of each feature, buckets of 40+ trades)",
            f"  {'rule: skip when ...':62}{'removed':>8}{'net':>9}{'1-10Dec':>9}{'11-30Dec':>9}"]
    cands = []
    for f, labs in feats.items():
        ok = [(lab, v) for lab, v in labs.items() if len(v) >= MIN_BUCKET]
        if len(ok) < 2:
            continue
        lab, v = min(ok, key=lambda x: st(x[1])[2])
        p1 = sum(t["net"] for t in v if t["date"] <= SPLIT_DAY)
        p2 = sum(t["net"] for t in v if t["date"] > SPLIT_DAY)
        cands.append((sum(t["net"] for t in v), f"{f[:34]}: {lab.strip()}", len(v), p1, p2))
    for net, nm, n, p1, p2 in sorted(cands):
        flag = "  <-- loses in both periods" if p1 < 0 and p2 < 0 else ""
        out.append(f"  {nm[:62]:62}{n:8d}{net:9.0f}{p1:9.0f}{p2:9.0f}{flag}")
    out += ["", "Reading it: a skip rule is believable when the removed trades lose in BOTH periods and the bucket is not tiny.",
            "'removed net' is what the bot would NOT have lost (negative = good to remove). Rules overlap, so do not add them up."]
    return "\n".join(out)


def main():
    ce.HDR = {"access-token": os.environ["DHAN_TOKEN"].strip(), "client-id": os.environ["DHAN_CLIENT_ID"].strip(),
              "Content-Type": "application/json", "Accept": "application/json"}
    tr = load_trades()
    if not tr:
        print("STOP: no trades found.")
        sys.exit(1)
    last = dt.date.today()
    first = dt.date.fromisoformat(FIRST_DAY)
    eq, _ = ce.load_master()
    stocks = sorted({t["stock"] for t in tr if t["stock"] in eq})
    print(f"{len(tr)} trades, {len(stocks)} stocks to read", flush=True)
    dly, c5 = {}, {}
    for n, s in enumerate(stocks):
        try:
            dly[s] = ce.fetch_daily(eq[s], last)
            time.sleep(0.4)
            c5[s] = [x for x in ce.fetch_5m(eq[s], first, last)]
            time.sleep(0.4)
        except Exception as e:
            print(f"{s}: skipped ({e})", flush=True)
            if "HTTP 401" in str(e) or "HTTP 403" in str(e):
                raise
        if n % 40 == 0:
            print(f"  candles {n}/{len(stocks)}", flush=True)
    for t in tr:
        try:
            t["F"] = tag(t, dly, c5)
        except Exception as e:
            t["F"] = None
    txt = report(tr)
    print(txt, flush=True)
    open(OUT_TXT, "w").write(txt + "\n")
    cols = ["date", "entry", "stock", "symbol", "dir", "net", "reason", "gain", "level", "room", "cluster", "rangepos",
            "prevrej", "wick", "body", "volr", "vwap", "chop", "beyond", "dayext", "fake", "mfe", "mae"]
    with open(OUT_CSV, "w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(cols)
        for t in tr:
            F = t.get("F") or {}
            w.writerow([t["date"], t["t0"].strftime("%H:%M:%S"), t["stock"], t["symbol"], t["dir"], t["net"], t["reason"],
                        round(t["gain"])] + [("" if F.get(k) is None else (round(F[k], 4) if isinstance(F.get(k), float) else F.get(k)))
                                              for k in cols[8:]])
    if os.getenv("GITHUB_ACTIONS") == "true":
        for cmd in (["git", "add", OUT_TXT, OUT_CSV], ["git", "commit", "-m", "reversal study results"]):
            subprocess.run(cmd)
        for _ in range(4):
            subprocess.run(["git", "pull", "--rebase", "--autostash"])
            if subprocess.run(["git", "push"]).returncode == 0:
                break
            time.sleep(5)


if __name__ == "__main__":
    main()

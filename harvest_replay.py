"""Profit-harvest replay (study only, no orders).

Rule tested: when the day's total (closed trades + open trades marked to market, after costs) of a strategy reaches a target
(Rs 3,000 .. 8,000), CLOSE the open trades that are in profit, let the open trades that are in loss run to their normal exit
(their own stop), and take NO new trades for the rest of the day. Also tested on all strategies pooled together, and the
"halt only" version (stop new trades, close nothing).

Needs cpr_enrich.py in the same folder (reuses its Dhan helpers). Uses the option 1-minute path of every trade.
Output: harvest_summary.txt (committed when run in GitHub Actions).
"""
import os, csv, sys, time, subprocess, datetime as dt
from collections import defaultdict
import cpr_enrich as ce

STRATS = ["cpr", "cpr2", "pdh_opt", "pdh_opt2", "pdh1l", "pdh1l2", "orb", "orb2", "rank_a","pdh_opt2h","pdh_opt3"]
TARGETS = [3000, 4000, 5000, 6000, 8000]
POOLED = [8000, 10000, 12000]
SLIP = 0.003
M0, M1 = 9 * 60 + 16, 15 * 60 + 15        # minutes simulated
OUT_TXT = "harvest_summary.txt"


def mn(t):
    return t.hour * 60 + t.minute


def tmin(s):
    h, m = s.split(":")[:2]
    return int(h) * 60 + int(m)


def load_trades():
    out = []
    for s in STRATS:
        f = f"{s}_trades.csv"
        if not os.path.exists(f):
            continue
        for r in csv.DictReader(open(f)):
            if r["entry_date"] != r["exit_date"]:
                continue
            try:
                out.append(dict(strat=s, day=r["entry_date"], symbol=r["symbol"], em=tmin(r["entry_time"]), xm=tmin(r["exit_time"]),
                                entry=float(r["entry_price"]), qty=float(r["qty"]), costs=float(r["costs"]), net=float(r["net_pnl"]),
                                bars=None))
            except Exception:
                pass
    return out


def attach_paths(trades, opt):
    """forward-filled option price for every minute em..xm (entry price until the first bar)."""
    cache, missing = {}, 0
    for n, t in enumerate(trades):
        try:
            p = t["symbol"].split()
            exps = sorted(e for e in opt.get((p[0], float(p[1]), p[2]), []) if e[0] > t["day"])
            if not exps:
                raise KeyError("contract not in master")
            ck = (exps[0][1], t["day"])
            if ck not in cache:
                cache[ck] = {mn(b[0]): b[3] for b in ce.fetch_opt_1m(*ck)}
                time.sleep(0.4)
            raw = cache[ck]
            last, px = t["entry"], {}
            for m in range(t["em"], t["xm"] + 1):
                if m in raw:
                    last = raw[m]
                px[m] = last
            t["px"] = px
        except Exception as e:
            t["px"] = None
            missing += 1
        if n % 100 == 0:
            print(f"  paths {n}/{len(trades)}", flush=True)
    return missing


def curve(group):
    """total P&L (closed + open marked to market, after costs) for each minute."""
    c = {}
    for m in range(M0, M1 + 1):
        tot = 0.0
        for t in group:
            if t["xm"] <= m:
                tot += t["net"]
            elif t["em"] <= m and t["px"]:
                tot += (t["px"].get(m, t["entry"]) - t["entry"]) * t["qty"] - t["costs"]
        c[m] = tot
    return c


def apply(group, cv, target, harvest, earliest=M0, delay=0, slip=SLIP):
    tm = next((m for m in range(max(M0, earliest), M1 + 1) if cv[m] >= target), None)
    if tm is None:
        return sum(t["net"] for t in group), None
    xm_ = min(tm + delay, M1)                         # minute when the closing order really fills
    tot = 0.0
    for t in group:
        if t["em"] > tm:
            continue                                  # halted: no new trades
        if t["xm"] <= xm_:
            tot += t["net"]                           # closed on its own before our order fills
        elif harvest and t["px"] and (t["px"].get(tm, t["entry"]) - t["entry"]) * t["qty"] > t["costs"]:
            tot += (t["px"].get(xm_, t["entry"]) * (1 - slip) - t["entry"]) * t["qty"] - t["costs"]   # in profit: close
        else:
            tot += t["net"]                           # in loss: wait for its normal exit
    return tot, tm


def hhmm(m):
    return f"{m // 60}:{m % 60:02d}"


def report(trades):
    L = []
    ok = [t for t in trades if t["px"]]
    L.append(f"{len(trades)} trades, option path found for {len(ok)}. Trades without a path are left out.")
    trades = ok
    days = sorted({t["day"] for t in trades})
    groups = defaultdict(list)
    for t in trades:
        groups[(t["strat"], t["day"])].append(t)
    cvs = {k: curve(g) for k, g in groups.items()}
    L.append("")
    L.append("PER STRATEGY (own target each day), net over " + ", ".join(days))
    head = f"{'strategy':10s} {'actual':>9s} | " + " ".join(f"H{T // 1000}k".rjust(8) for T in TARGETS) + " | " + " ".join(f"halt{T // 1000}k".rjust(8) for T in TARGETS)
    L.append(head)
    tot = defaultdict(float)
    byday = defaultdict(lambda: defaultdict(float))
    for s in STRATS:
        keys = [k for k in groups if k[0] == s]
        if not keys:
            continue
        act = sum(sum(t["net"] for t in groups[k]) for k in keys)
        row = [act]
        tot["actual"] += act
        for harvest in (True, False):
            for T in TARGETS:
                v = sum(apply(groups[k], cvs[k], T, harvest)[0] for k in keys)
                row.append(v)
                tot[(harvest, T)] += v
                if T == 5000 and harvest:
                    for k in keys:
                        byday[k[1]]["H5k"] += apply(groups[k], cvs[k], T, True)[0]
        for k in keys:
            byday[k[1]]["actual"] += sum(t["net"] for t in groups[k])
        L.append(f"{s:10s} {row[0]:9.0f} | " + " ".join(f"{v:8.0f}" for v in row[1:1 + len(TARGETS)]) + " | "
                 + " ".join(f"{v:8.0f}" for v in row[1 + len(TARGETS):]))
    L.append(f"{'ALL':10s} {tot['actual']:9.0f} | " + " ".join(f"{tot[(True, T)]:8.0f}" for T in TARGETS) + " | "
             + " ".join(f"{tot[(False, T)]:8.0f}" for T in TARGETS))
    L.append("   (H = close the open trades that are in profit at the target, let losers wait, no new trades; halt = only stop new trades)")
    L.append("")
    L.append("BY DAY, all strategies, own target Rs 5,000 per strategy")
    for d in days:
        L.append(f"  {d}: actual {byday[d]['actual']:9.0f}   harvest {byday[d]['H5k']:9.0f}")
    L.append("")
    L.append("POOLED: all strategies together, one target per day")
    pg = defaultdict(list)
    for t in trades:
        pg[t["day"]].append(t)
    pc = {d: curve(g) for d, g in pg.items()}
    act = sum(t["net"] for t in trades)
    L.append(f"  actual {act:.0f}")
    for T in POOLED:
        res = {d: apply(pg[d], pc[d], T, True) for d in days}
        L.append(f"  target {T:6d}: harvest {sum(v[0] for v in res.values()):9.0f}   (triggered " +
                 ", ".join(f"{d[5:]} {hhmm(v[1])}" for d, v in res.items() if v[1]) + ")")
        res2 = {d: apply(pg[d], pc[d], T, False) for d in days}
        L.append(f"  target {T:6d}: halt only {sum(v[0] for v in res2.values()):9.0f}")
    L.append("")
    L.append("TRIGGER TIMES per strategy at Rs 5,000 (day: time)")
    for s in STRATS:
        ks = sorted(k for k in groups if k[0] == s)
        z = [f"{k[1][5:]} {hhmm(apply(groups[k], cvs[k], 5000, True)[1])}" for k in ks if apply(groups[k], cvs[k], 5000, True)[1]]
        if z:
            L.append(f"  {s:9s} " + ", ".join(z))
    L.append("Note: 1-minute closes, closing price less 0.3% slippage, actual paper P&L used for trades that are not harvested.")
    return "\n".join(L)
    
SETTINGS = [("0.3% slip, instant, from 9:16 (as before)", M0, 0, 0.003),
            ("1% slip, fills 1 min later", M0, 1, 0.01),
            ("1% slip, 1 min later, rule starts 9:45", 9 * 60 + 45, 1, 0.01),
            ("1% slip, 1 min later, rule starts 10:15", 10 * 60 + 15, 1, 0.01)]


def robust(trades):
    trades = [t for t in trades if t["px"]]
    days = sorted({t["day"] for t in trades})
    groups = defaultdict(list)
    for t in trades:
        groups[(t["strat"], t["day"])].append(t)
    cvs = {k: curve(g) for k, g in groups.items()}
    act = sum(t["net"] for t in trades)
    L = ["ROBUSTNESS: per-strategy target, all strategies, net (actual " + f"{act:.0f})"]
    for name, early, delay, slip in SETTINGS:
        row = []
        for T in (4000, 5000, 6000):
            row.append(sum(apply(g, cvs[k], T, True, early, delay, slip)[0] for k, g in groups.items()))
        h5 = sum(apply(g, cvs[k], 5000, False, early, delay, slip)[0] for k, g in groups.items())
        byd = {d: sum(apply(g, cvs[k], 5000, True, early, delay, slip)[0] for k, g in groups.items() if k[1] == d) for d in days}
        L.append(f"  {name}")
        L.append(f"     harvest 4k {row[0]:9.0f}  5k {row[1]:9.0f}  6k {row[2]:9.0f}   halt-only 5k {h5:9.0f}")
        L.append("     5k by day: " + ", ".join(f"{d[5:]} {v:.0f}" for d, v in byd.items()))
    L.append("  actual by day: " + ", ".join(f"{d[5:]} {sum(t['net'] for t in trades if t['day'] == d):.0f}" for d in days))
    return "\n".join(L)

def main():
    ce.HDR = {"access-token": os.environ["DHAN_TOKEN"].strip(), "client-id": os.environ["DHAN_CLIENT_ID"].strip(),
              "Content-Type": "application/json", "Accept": "application/json"}
    trades = load_trades()
    print(f"{len(trades)} trades", flush=True)
    eq, opt = ce.load_master()
    miss = attach_paths(trades, opt)
    print(f"paths missing for {miss}", flush=True)
    text = report(trades) + "\n\n" + robust(trades)
    open(OUT_TXT, "w").write(text)
    print(text, flush=True)
    if os.getenv("GITHUB_ACTIONS") == "true":
        run = lambda *c: subprocess.run(c, capture_output=True, text=True)
        run("git", "add", OUT_TXT)
        run("git", "commit", "-m", "harvest replay study")
        run("git", "pull", "--rebase", "--autostash")
        p = run("git", "push")
        if p.returncode:
            print("git push failed:", p.stderr, flush=True)


if __name__ == "__main__":
    main()

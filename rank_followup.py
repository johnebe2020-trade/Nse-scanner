"""RANK SNAPSHOT FOLLOW-UP STUDY - reads rank_snapshot.csv, then Dhan 5-minute candles of the same day.
For the top / bottom TOPN stocks of each morning snapshot it measures what the price did AFTER the snapshot:
  return at 10:00 ... 15:15, best / worst point reached, spike flag (one candle made most of the move),
  persistence (still in the same top / bottom group at 9:45) and a simple stop / trail simulation on the stock.
Writes rank_followup.csv and rank_followup_summary.txt. NO trading. Run after 3:35 PM IST."""
import os, csv, time, subprocess, datetime as dt
import pdh_paper as base
from pdh_paper import now, log, post, IST

SNAP = "rank_snapshot.csv"
OUT_CSV, OUT_TXT = "rank_followup.csv", "rank_followup_summary.txt"
TOPN = 10
SNAP_FROM, SNAP_TO = dt.time(9, 25), dt.time(9, 40)      # only morning snapshots count
PERSIST_AT = dt.time(9, 45)
SPIKE_RATIO = 0.6                 # one 5-min candle made 60 percent or more of the move = spike
HORIZONS = [dt.time(10, 0), dt.time(10, 30), dt.time(11, 0), dt.time(12, 0),
            dt.time(13, 0), dt.time(14, 0), dt.time(15, 15)]
CLOSE_AT = dt.time(15, 15)
SL_PCT, T1_PCT, TRAIL_PCT = 0.6, 0.8, 0.4      # stock-% simulation: stop 0.6, after +0.8 trail 0.4 from the best
GAP = dt.timedelta(minutes=5)


def hm(t):
    return t.strftime("%H:%M")


def ceil5(t0):
    base_dt = dt.datetime.combine(t0.date(), dt.time(t0.hour, t0.minute - t0.minute % 5))
    return base_dt if (base_dt == t0.replace(second=0, microsecond=0) and t0.second == 0) else base_dt + GAP


def candles(sid, day):
    """sorted [(bar_start, o, h, l, c)] of the 5-minute candles of one day"""
    d = post("/charts/intraday", {
        "securityId": str(sid), "exchangeSegment": "NSE_EQ", "instrument": "EQUITY",
        "interval": "5", "oi": False,
        "fromDate": f"{day} 09:15:00", "toDate": f"{day} 15:30:00"})
    rows = []
    for t, o, h, l, c in zip(d.get("timestamp") or [], d.get("open") or [], d.get("high") or [],
                             d.get("low") or [], d.get("close") or []):
        ts = dt.datetime.fromtimestamp(float(t), IST).replace(tzinfo=None)
        if ts.date() == day:
            rows.append((ts, float(o), float(h), float(l), float(c)))
    rows.sort()
    return rows


def price_at(cs, when):
    """close of the last candle that ended at or before 'when'"""
    last = None
    for ts, o, h, l, c in cs:
        if ts + GAP <= when:
            last = c
    return last


def simulate(cs, start, entry, side):
    """stock-% result of: stop SL_PCT, after +T1_PCT trail TRAIL_PCT from the best, square off 15:15.
    Inside one candle the stop is checked before the new best (cautious)."""
    sl = -SL_PCT
    best = 0.0
    for ts, o, h, l, c in cs:
        if ts < start:
            continue
        if ts.time() >= CLOSE_AT:
            ret = side * (o / entry - 1) * 100
            return round(ret, 3), "3:15 EXIT"
        lo = side * (((l if side > 0 else h) / entry) - 1) * 100       # worst point of the candle
        hi = side * (((h if side > 0 else l) / entry) - 1) * 100       # best point of the candle
        if lo <= sl:
            return round(sl, 3), "TRAIL STOP" if sl > 0 else "STOP LOSS"
        best = max(best, hi)
        if best >= T1_PCT:
            sl = max(sl, best - TRAIL_PCT)
    ret = side * (cs[-1][4] / entry - 1) * 100 if cs else 0.0
    return round(ret, 3), "DAY END"


def load_snapshots():
    snaps = {}
    for r in csv.DictReader(open(SNAP)):
        t = dt.time.fromisoformat(r["time"])
        if SNAP_FROM <= t <= SNAP_TO:
            snaps.setdefault((r["date"], r["time"]), []).append(r)
    return snaps


def study_day(date_s, time_s, rows, ids):
    day = dt.date.fromisoformat(date_s)
    t0 = dt.datetime.combine(day, dt.time.fromisoformat(time_s))
    start = ceil5(t0)
    log(f"{date_s} snapshot {time_s}: loading 5-minute candles of {len(rows)} stocks")
    cs = {}
    for r in rows:
        s = r["stock"]
        try:
            cs[s] = candles(ids[s], day)
        except Exception as e:
            if "HTTP 401" in str(e) or "HTTP 403" in str(e):
                raise
            print(f"{s}: candles error {e}", flush=True)
        time.sleep(0.35)
    t945 = dt.datetime.combine(day, PERSIST_AT)
    chg945 = {}
    for r in rows:
        p = price_at(cs.get(r["stock"], []), t945)
        if p and float(r["prev_close"]) > 0:
            chg945[r["stock"]] = (p / float(r["prev_close"]) - 1) * 100
    by_up = sorted(chg945, key=lambda s: -chg945[s])
    rank_up = {s: i + 1 for i, s in enumerate(by_up)}
    out = []
    for r in rows:
        gain, loss = int(r["rank_gain"]), int(r["rank_loss"])
        if gain <= TOPN:
            side, rank = 1, gain
        elif loss <= TOPN:
            side, rank = -1, loss
        else:
            continue
        s = r["stock"]
        c = cs.get(s)
        if not c:
            continue
        pc, p0, chg = float(r["prev_close"]), float(r["ltp"]), float(r["chg_pct"])
        # spike: biggest single candle before the snapshot as a share of the whole move
        before = [x for x in c if x[0] + GAP <= t0]
        big = max((abs(x[4] - x[1]) / pc * 100 for x in before), default=0.0)
        ratio = round(big / abs(chg), 2) if chg else 0.0
        p945 = price_at(c, t945)
        rk945 = rank_up.get(s, 999)
        persistent = (rk945 <= TOPN) if side > 0 else (len(by_up) + 1 - rk945 <= TOPN)
        row = dict(date=date_s, snap_time=time_s, stock=s, side="UP" if side > 0 else "DOWN", rank=rank,
                   chg_pct=chg, price0=p0, spike_ratio=ratio, spike=int(ratio >= SPIKE_RATIO),
                   persistent=int(persistent), p945=round(p945, 2) if p945 else "")
        for h in HORIZONS:
            ph = price_at(c, dt.datetime.combine(day, h))
            row[f"ret_{h:%H%M}"] = round(side * (ph / p0 - 1) * 100, 3) if ph else ""
        after = [x for x in c if x[0] >= start and x[0].time() < CLOSE_AT]
        if after:
            mfe = max(side * (((x[2] if side > 0 else x[3]) / p0) - 1) * 100 for x in after)
            mae = min(side * (((x[3] if side > 0 else x[2]) / p0) - 1) * 100 for x in after)
            row["mfe"], row["mae"] = round(mfe, 3), round(mae, 3)
        else:
            row["mfe"] = row["mae"] = ""
        row["sim_snap"], row["sim_snap_exit"] = simulate(c, start, p0, side)
        if persistent and p945:
            row["sim_945"], row["sim_945_exit"] = simulate(c, t945, p945, side)
        else:
            row["sim_945"], row["sim_945_exit"] = "", ""
        out.append(row)
    return out


def avg(v):
    v = [x for x in v if x != ""]
    return sum(v) / len(v) if v else 0.0


def block(title, rows, key):
    rows = [r for r in rows if r[key] != ""]
    if not rows:
        return f"{title}: no trades\n"
    v = [float(r[key]) for r in rows]
    w = [x for x in v if x > 0]
    gl = -sum(x for x in v if x < 0)
    pf = (sum(w) / gl) if gl > 0 else float("inf")
    return (f"{title}: {len(v)} trades, win {100 * len(w) / len(v):.0f}%, avg {sum(v) / len(v):+.2f}%, "
            f"total {sum(v):+.1f}%, PF {pf:.2f}\n")


def summary(all_rows):
    t = [f"RANK SNAPSHOT FOLLOW-UP (top and bottom {TOPN}, snapshot days: "
         f"{sorted({r['date'] for r in all_rows})})\n",
         f"Stock simulation: stop {SL_PCT}%, after +{T1_PCT}% trail {TRAIL_PCT}% from the best, square off 15:15. "
         "Percent of the STOCK price, before costs.\n\n"]
    for side in ("UP", "DOWN", "BOTH"):
        g = [r for r in all_rows if side == "BOTH" or r["side"] == side]
        t.append(f"--- {side} ---\n")
        t.append(f"stocks {len(g)}, spikes {sum(r['spike'] for r in g)}, persistent {sum(r['persistent'] for r in g)}\n")
        t.append("direction held (avg % move in the ranked direction):  " + "  ".join(
            f"{h:%H:%M} {avg([r[f'ret_{h:%H%M}'] for r in g]):+.2f}" for h in HORIZONS) + "\n")
        t.append(f"close: {100 * len([r for r in g if r['ret_1515'] != '' and r['ret_1515'] > 0]) / max(len(g), 1):.0f}% "
                 f"finished in the ranked direction; avg best {avg([r['mfe'] for r in g]):+.2f}%, avg worst {avg([r['mae'] for r in g]):+.2f}%\n")
        t.append(block("A all, enter at snapshot       ", g, "sim_snap"))
        t.append(block("B no spikes, enter at snapshot ", [r for r in g if not r["spike"]], "sim_snap"))
        t.append(block("C persistent, enter at 9:45    ", g, "sim_945"))
        t.append(block("D persistent + no spike, 9:45  ", [r for r in g if not r["spike"]], "sim_945"))
        t.append(block("   spikes only (snapshot)      ", [r for r in g if r["spike"]], "sim_snap"))
        t.append("\n")
    return "".join(t)


def main():
    if not os.path.exists(SNAP):
        raise SystemExit("rank_snapshot.csv not found")
    base.setup_symbols()
    ids = base.security_ids()
    snaps = load_snapshots()
    log(f"Morning snapshots found: {sorted(snaps)}")
    all_rows = []
    for (d, t), rows in sorted(snaps.items()):
        if d == str(now().date()) and now().time() < dt.time(15, 35):
            log(f"{d}: today is not finished yet, run after 3:35 PM. Skipped.")
            continue
        all_rows += study_day(d, t, rows, ids)
    if not all_rows:
        log("Nothing to study.")
        return
    cols = list(all_rows[0].keys())
    with open(OUT_CSV, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=cols)
        w.writeheader()
        w.writerows(all_rows)
    text = summary(all_rows)
    open(OUT_TXT, "w").write(text)
    print(text, flush=True)
    if os.getenv("GITHUB_ACTIONS") == "true":
        run = lambda *c: subprocess.run(c, capture_output=True, text=True)
        run("git", "add", OUT_CSV, OUT_TXT)
        run("git", "commit", "-m", "rank follow-up study")
        run("git", "pull", "--rebase", "--autostash")
        p = run("git", "push")
        if p.returncode:
            print("git push failed:", p.stderr, flush=True)


if __name__ == "__main__":
    main()

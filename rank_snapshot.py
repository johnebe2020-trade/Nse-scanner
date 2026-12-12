"""9:30 gainers / losers snapshot of the F&O stocks - LOG ONLY, no trading.
Reads the live price and previous close of every F&O stock from Dhan once at 9:30,
ranks them by % change and appends one row per stock to rank_snapshot.csv.
Later the trade CSVs are joined with this file to study whether top gainers / losers trade better."""
import os, csv, time, subprocess, datetime as dt
import pdh_paper as base
from pdh_paper import now, log, post

OUT = "rank_snapshot.csv"
AT = dt.time(9, 30, 5)
COLS = ["date", "time", "stock", "prev_close", "ltp", "chg_pct", "rank_gain", "rank_loss"]


def main():
    if now().weekday() >= 5:
        log("Weekend. Exit.")
        return
    base.setup_symbols()
    ids = base.security_ids()
    syms = list(base.SYMBOLS)
    while now().time() < AT:
        if now().time() >= dt.time(10, 30):
            log("Too late for the 9:30 snapshot. Exit.")
            return
        time.sleep(1)
    data = None
    for i in range(6):                                    # 429 etc: wait and retry
        try:
            data = post("/marketfeed/ohlc", {"NSE_EQ": [ids[s] for s in syms]})["data"]
            break
        except Exception as e:
            print("price error:", e, flush=True)
            time.sleep(5)
    if not data:
        raise RuntimeError("No prices for the snapshot")
    q = {int(k): v for seg in data.values() for k, v in seg.items()}
    rows = []
    for s in syms:
        v = q.get(ids[s])
        if not v:
            continue
        ltp = float(v["last_price"])
        prev = float((v.get("ohlc") or {}).get("close", 0) or 0)   # previous day close
        if ltp <= 0 or prev <= 0:
            continue
        rows.append(dict(stock=s, prev_close=prev, ltp=ltp,
                         chg_pct=round((ltp / prev - 1) * 100, 2)))
    if len(rows) < 50:
        raise RuntimeError(f"Only {len(rows)} stocks had price and previous close")
    by = sorted(rows, key=lambda r: -r["chg_pct"])
    for i, r in enumerate(by, 1):
        r["rank_gain"], r["rank_loss"] = i, len(by) + 1 - i
    d, t = str(now().date()), f"{now():%H:%M:%S}"
    new = not os.path.exists(OUT)
    with open(OUT, "a", newline="") as f:
        w = csv.DictWriter(f, fieldnames=COLS)
        if new:
            w.writeheader()
        for r in by:
            w.writerow(dict(r, date=d, time=t))
    log(f"Snapshot saved for {len(by)} stocks")
    log("Top gainers: " + ", ".join(f"{r['stock']} {r['chg_pct']:+.2f}%" for r in by[:5]))
    log("Top losers: " + ", ".join(f"{r['stock']} {r['chg_pct']:+.2f}%" for r in by[-5:][::-1]))
    if os.getenv("GITHUB_ACTIONS") == "true":
        run = lambda *c: subprocess.run(c, capture_output=True, text=True)
        run("git", "add", OUT)
        run("git", "commit", "-m", "rank snapshot")
        run("git", "pull", "--rebase", "--autostash")
        p = run("git", "push")
        if p.returncode:
            print("git push failed:", p.stderr, flush=True)


if __name__ == "__main__":
    main()

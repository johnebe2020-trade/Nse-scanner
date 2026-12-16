"""Why does PDH Options make money when the same PDH breakout on the plain stock does not?
For every recorded PDH Options paper trade (pdh_opt_trades.csv) this downloads the STOCK's 1-minute candles and the
traded OPTION's 1-minute candles and answers three questions:
  1. Does the stock move in our direction after the entry? (direction-adjusted move after 5/15/30/60 minutes)
  2. Did the option make money only when the stock moved with us, or also when it did not?
  3. Are the recorded option fills possible? (entry/exit price against the high-low of that minute's option candle)
Needs pdh_backtest.py in the same folder. Results: pdh_opt_vs_stock_summary.txt and pdh_opt_vs_stock_trades.csv."""
import os, csv, statistics, datetime as dt
from collections import defaultdict
import pdh_backtest as pb

FROM_DATE = os.getenv("BT_FROM", "2026-11-30")
LIMIT = int(os.getenv("BT_LIMIT", "0") or 0)
HORIZONS = [5, 15, 30, 60]
BUCKETS = [("stock moved against us (< -0.3%)", -99, -0.3), ("slightly against (-0.3% .. 0)", -0.3, 0),
           ("slightly with us (0 .. +0.3%)", 0, 0.3), ("with us (> +0.3%)", 0.3, 99)]
TIME_BUCKETS = [("9:15-9:30", "09:15", "09:30"), ("9:30-10:00", "09:30", "10:00"),
                ("10:00-12:00", "10:00", "12:00"), ("12:00-15:15", "12:00", "15:30")]


def mv(ser, t0, p0, t1, d):
    p = ser.price_at(t1)
    return None if p is None or not p0 else d * (p / p0 - 1) * 100


def avg(x):
    x = [v for v in x if v is not None]
    return sum(x) / len(x) if x else 0.0


def main():
    eq, opts, futs = pb.load_master()
    rows = [r for r in csv.DictReader(open("pdh_opt_trades.csv")) if r["entry_date"] >= FROM_DATE]
    rows.sort(key=lambda r: (r["entry_date"], r["entry_time"]))
    if LIMIT:
        rows = rows[:LIMIT]
    today = str(dt.datetime.now(pb.IST).date())
    stocks = sorted({r["stock"] for r in rows})
    d0 = (dt.date.fromisoformat(min(r["entry_date"] for r in rows)) - dt.timedelta(days=2)).isoformat()
    print(f"{len(rows)} trades, {len(stocks)} stocks", flush=True)
    eqs = {}
    for i, s in enumerate(stocks):
        if s in eq:
            eqs[s] = pb.get_series(eq[s], "NSE_EQ", "EQUITY", 1, d0, today)
        if (i + 1) % 20 == 0:
            print(f"  stocks loaded {i + 1}/{len(stocks)}", flush=True)
    optcache, out = {}, []
    for n, r in enumerate(rows):
        try:
            date, stock = r["entry_date"], r["stock"]
            parts = r["symbol"].split(" ")
            strike, side = float(parts[-2]), parts[-1]
            d = 1 if side == "CE" else -1
            tin = dt.datetime.fromisoformat(f"{date} {r['entry_time']}")
            tout = dt.datetime.fromisoformat(f"{r['exit_date']} {r['exit_time']}")
            ep, xp, net = float(r["entry_price"]), float(r["exit_price"]), float(r["net_pnl"])
            S = eqs.get(stock)
            row = dict(trade_id=r["trade_id"], stock=stock, symbol=r["symbol"], date=date, entry_time=r["entry_time"],
                       exit_reason=r["exit_reason"], net=net, opt_ret=round((xp / ep - 1) * 100, 2))
            if S is not None and S.rows:
                p0 = S.price_at(tin)
                row["hold_move"] = mv(S, tin, p0, tout, d)
                for h in HORIZONS:
                    row[f"m{h}"] = mv(S, tin, p0, tin + dt.timedelta(minutes=h), d) if tin + dt.timedelta(minutes=h) <= tout.replace(hour=15, minute=30) else None
                win = [c for c in S.rows if tin <= c[0] <= tout]
                if win and p0:
                    hi, lo = max(c[2] for c in win), min(c[3] for c in win)
                    row["mfe"] = d * ((hi if d > 0 else lo) / p0 - 1) * 100
                    row["mae"] = d * ((lo if d > 0 else hi) / p0 - 1) * 100
            ch = pb.chain(opts, stock, side, date)
            idx = [c for c in ch if c[0] == strike]
            if idx:
                key = (idx[0][1], date)
                if key not in optcache:
                    optcache[key] = pb.get_series(idx[0][1], "NSE_FNO", "OPTSTK", 1, date, date)
                O = optcache[key]
                for tag, t, px in (("entry", tin, ep), ("exit", tout, xp)):
                    k = O.idx(t)
                    if k >= 0 and t < O.rows[k][0] + O.step:
                        _, o, h, l, c = O.rows[k]
                        row[f"{tag}_in_range"] = int(l * 0.999 <= px <= h * 1.001)
                        row[f"{tag}_vs_close"] = (px / c - 1) * 100
            out.append(row)
        except Exception as e:
            print("trade", r.get("trade_id"), "skipped:", e, flush=True)
        if (n + 1) % 100 == 0:
            print(f"  trades done {n + 1}/{len(rows)}", flush=True)
    L = []
    tot = sum(x["net"] for x in out)
    L += [f"PDH Options vs the stock | {len(out)} trades | {FROM_DATE} to {today} | total net Rs {tot:,.0f} | win {100 * sum(1 for x in out if x['net'] > 0) / max(1, len(out)):.0f}%", ""]
    L += ["1) DOES THE STOCK MOVE IN OUR DIRECTION AFTER THE ENTRY? (direction-adjusted, % of stock price)",
          "   a real edge needs a clearly positive average and more than 50% positive"]
    for h in HORIZONS:
        v = [x.get(f"m{h}") for x in out if x.get(f"m{h}") is not None]
        L.append(f"   after {h:>2} min: average {avg(v):+.3f}%   positive in {100 * sum(1 for a in v if a > 0) / max(1, len(v)):.0f}% of {len(v)} trades")
    v = [x["hold_move"] for x in out if x.get("hold_move") is not None]
    L.append(f"   over the holding period: average {avg(v):+.3f}%   positive in {100 * sum(1 for a in v if a > 0) / max(1, len(v)):.0f}% of {len(v)} trades")
    pairs = [(x["hold_move"], x["opt_ret"]) for x in out if x.get("hold_move") is not None]
    if len(pairs) > 5:
        L.append(f"   correlation of stock move vs option return: {statistics.correlation([a for a, b in pairs], [b for a, b in pairs]):+.2f}")
    L += ["", "2) OPTION RESULT BY WHAT THE STOCK DID DURING THE TRADE", f"   {'bucket':<38}{'trades':>7}{'win%':>6}{'avg Rs':>9}{'total Rs':>11}"]
    for name, a, b in BUCKETS:
        s = [x for x in out if x.get("hold_move") is not None and a <= x["hold_move"] < b]
        if s:
            L.append(f"   {name:<38}{len(s):>7}{100 * sum(1 for x in s if x['net'] > 0) / len(s):>6.0f}{sum(x['net'] for x in s) / len(s):>9.0f}{sum(x['net'] for x in s):>11,.0f}")
    L += ["   (if the option earns money while the stock moves against us or sideways, the profit is not from the stock's direction)", "",
          "3) BY ENTRY TIME", f"   {'window':<14}{'trades':>7}{'win%':>6}{'total Rs':>11}{'avg stock move +15m':>22}"]
    for name, a, b in TIME_BUCKETS:
        s = [x for x in out if a <= x["entry_time"][:5] < b]
        if s:
            L.append(f"   {name:<14}{len(s):>7}{100 * sum(1 for x in s if x['net'] > 0) / len(s):>6.0f}{sum(x['net'] for x in s):>11,.0f}{avg([x.get('m15') for x in s]):>21.3f}%")
    L += ["", "4) BY EXIT REASON", f"   {'reason':<16}{'trades':>7}{'total Rs':>11}{'avg Rs':>9}"]
    g = defaultdict(list)
    for x in out:
        g[x["exit_reason"]].append(x["net"])
    for k, v in sorted(g.items(), key=lambda kv: -sum(kv[1])):
        L.append(f"   {k:<16}{len(v):>7}{sum(v):>11,.0f}{sum(v) / len(v):>9.0f}")
    L += ["", "5) BY DAY", f"   {'date':<12}{'trades':>7}{'net Rs':>10}{'avg stock move +15m':>22}"]
    g = defaultdict(list)
    for x in out:
        g[x["date"]].append(x)
    for k in sorted(g):
        L.append(f"   {k:<12}{len(g[k]):>7}{sum(x['net'] for x in g[k]):>10,.0f}{avg([x.get('m15') for x in g[k]]):>21.3f}%")
    L += ["", "6) ARE THE RECORDED FILLS POSSIBLE? (against the high-low of that minute's option candle)"]
    for tag in ("entry", "exit"):
        v = [x[f"{tag}_in_range"] for x in out if f"{tag}_in_range" in x]
        vc = [x[f"{tag}_vs_close"] for x in out if f"{tag}_vs_close" in x]
        if v:
            L.append(f"   {tag}: inside the minute's range in {100 * sum(v) / len(v):.0f}% of {len(v)} trades; "
                     f"average vs that minute's close {avg(vc):+.2f}%")
    L += ["   an entry far below the minute's low, or an exit far above its high, would be a fill nobody could get"]
    txt = "\n".join(L)
    print(txt, flush=True)
    suf = "_test" if LIMIT else ""
    with open(f"pdh_opt_vs_stock_summary{suf}.txt", "w") as f:
        f.write(txt + "\n")
    cols = sorted({k for x in out for k in x})
    with open(f"pdh_opt_vs_stock_trades{suf}.csv", "w", newline="") as f:
        w = csv.DictWriter(f, cols)
        w.writeheader()
        w.writerows(out)


if __name__ == "__main__":
    main()

"""Which F&O stocks move most in sync with the Nifty? Research only, no trading.
Daily: ~110 calendar days of daily candles. Intraday: last 25 days of 5-minute candles.
Per stock: correlation, beta, direction agreement (same up/down as Nifty), up-day and down-day capture.
Writes nifty_sync.csv (all stocks) and nifty_sync_summary.txt."""
import os, csv, math, time, datetime as dt
import pdh_paper as base
from pdh_paper import now, post, IST

LIMIT = int(os.getenv("BT_LIMIT") or 0)
SUF = "_test" if LIMIT else ""
NIFTY = {"securityId": "13", "exchangeSegment": "IDX_I", "instrument": "INDEX"}


def mean(x): return sum(x) / len(x)


def stats(a, b):
    """a = stock returns, b = nifty returns (same length). Returns corr, beta, agree, upcap, downcap."""
    n = len(a)
    ma, mb = mean(a), mean(b)
    va = sum((x - ma) ** 2 for x in a)
    vb = sum((y - mb) ** 2 for y in b)
    cov = sum((x - ma) * (y - mb) for x, y in zip(a, b))
    if va <= 0 or vb <= 0:
        return None
    corr = cov / math.sqrt(va * vb)
    beta = cov / vb
    agree = sum(1 for x, y in zip(a, b) if (x > 0) == (y > 0)) / n
    up = [(x, y) for x, y in zip(a, b) if y > 0]
    dn = [(x, y) for x, y in zip(a, b) if y < 0]
    upcap = mean([x for x, _ in up]) / mean([y for _, y in up]) if up else float("nan")
    dncap = mean([x for x, _ in dn]) / mean([y for _, y in dn]) if dn else float("nan")
    return corr, beta, agree, upcap, dncap


def rets(closes):
    """closes: dict key -> close, sorted by key. Returns dict key -> return vs previous key."""
    k = sorted(closes)
    return {k[i]: closes[k[i]] / closes[k[i - 1]] - 1 for i in range(1, len(k)) if closes[k[i - 1]] > 0}


def align(r1, r2):
    ks = sorted(set(r1) & set(r2))
    return [r1[k] for k in ks], [r2[k] for k in ks]


def daily(body, d0, d1):
    d = post("/charts/historical", dict(body, expiryCode=0, oi=False, fromDate=str(d0), toDate=str(d1)))
    return {dt.datetime.fromtimestamp(float(t), IST).date(): float(c)
            for t, c in zip(d.get("timestamp") or [], d.get("close") or [])}


def intra(body, d0, d1):
    d = post("/charts/intraday", dict(body, interval="5", oi=False,
             fromDate=f"{d0} 09:00:00", toDate=f"{d1} 23:59:59"))
    out = {}
    for t, c in zip(d.get("timestamp") or [], d.get("close") or []):
        x = dt.datetime.fromtimestamp(float(t), IST).replace(tzinfo=None)
        out[x] = float(c)
    return out


def intra_rets(closes):
    """5-minute returns inside each day only (no overnight gap)."""
    r = {}
    ks = sorted(closes)
    for i in range(1, len(ks)):
        if ks[i].date() == ks[i - 1].date() and closes[ks[i - 1]] > 0:
            r[ks[i]] = closes[ks[i]] / closes[ks[i - 1]] - 1
    return r


def main():
    base.setup_symbols()
    ids = base.security_ids()
    syms = list(base.SYMBOLS)[:LIMIT] if LIMIT else list(base.SYMBOLS)
    today = now().date()
    dd0, dd1 = today - dt.timedelta(days=110), today
    id0 = today - dt.timedelta(days=25)
    nd = rets(daily(NIFTY, dd0, dd1))
    time.sleep(0.4)
    ni = intra_rets(intra(NIFTY, id0, dd1))
    print(f"Nifty: {len(nd)} daily and {len(ni)} five-minute returns", flush=True)
    rows = []
    for s in syms:
        body = {"securityId": str(ids[s]), "exchangeSegment": "NSE_EQ", "instrument": "EQUITY"}
        try:
            a, b = align(rets(daily(body, dd0, dd1)), nd)
            time.sleep(0.4)
            c, e = align(intra_rets(intra(body, id0, dd1)), ni)
            time.sleep(0.4)
        except Exception as ex:
            if "HTTP 401" in str(ex) or "HTTP 403" in str(ex):
                raise
            print(f"{s}: skipped ({ex})", flush=True)
            continue
        if len(a) < 30 or len(c) < 200:
            print(f"{s}: too little data", flush=True)
            continue
        sd, si = stats(a, b), stats(c, e)
        if not sd or not si:
            continue
        rows.append(dict(stock=s, d_corr=round(sd[0], 3), d_beta=round(sd[1], 2), d_agree=round(100 * sd[2], 1),
                         d_upcap=round(sd[3], 2), d_dncap=round(sd[4], 2), d_days=len(a),
                         m5_corr=round(si[0], 3), m5_beta=round(si[1], 2), m5_agree=round(100 * si[2], 1),
                         m5_bars=len(c)))
    rows.sort(key=lambda r: -(r["d_corr"] + r["m5_corr"]))
    with open(f"nifty_sync{SUF}.csv", "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        w.writeheader(); w.writerows(rows)
    L = [f"NIFTY SYNC STUDY {today}  stocks {len(rows)}",
         "corr = correlation with Nifty, beta = move per 1% Nifty move, agree = % of periods moving the same direction",
         "upcap / dncap = stock move per 1 unit of Nifty move on Nifty-up / Nifty-down days", ""]
    def block(title, rs):
        L.append(title)
        L.append(f"{'stock':12}{'d_corr':>7}{'d_beta':>7}{'d_agree':>8}{'upcap':>7}{'dncap':>7}{'m5corr':>8}{'m5beta':>7}{'m5agree':>8}")
        for r in rs:
            L.append(f"{r['stock']:12}{r['d_corr']:>7}{r['d_beta']:>7}{r['d_agree']:>8}{r['d_upcap']:>7}{r['d_dncap']:>7}"
                     f"{r['m5_corr']:>8}{r['m5_beta']:>7}{r['m5_agree']:>8}")
        L.append("")
    block("TOP 20 - most in sync with Nifty (daily + 5-minute correlation)", rows[:20])
    block("BOTTOM 20 - least in sync (move on their own)", rows[-20:])
    block("HIGHEST BETA (daily) - move most per 1% of Nifty", sorted(rows, key=lambda r: -r["d_beta"])[:15])
    block("LOWEST BETA (daily)", sorted(rows, key=lambda r: r["d_beta"])[:15])
    open(f"nifty_sync_summary{SUF}.txt", "w").write("\n".join(L))
    print("\n".join(L[:30]))


if __name__ == "__main__":
    main()

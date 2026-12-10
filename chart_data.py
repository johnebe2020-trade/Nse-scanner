"""Candle data for the dashboard trade charts (PAPER trading only, nothing is ordered).
For every intraday paper trade of TODAY (open or closed) it downloads the 1-minute Dhan candles of the
stock / option / MCX option and saves them as charts_out/<symbol>_<date>.json. The workflow publishes that
folder to the 'chart-data' branch and the dashboard picks it up. Charts of the last 3 days are kept.
Needs DHAN_CLIENT_ID and DHAN_TOKEN. Data API limit is 5 calls per second, so calls are spaced 0.5s apart."""
import os, re, io, csv, sys, json, time
import datetime as dt
from zoneinfo import ZoneInfo
import requests

IST = ZoneInfo("Asia/Kolkata")
API = "https://api.dhan.co/v2"
MASTER = "https://images.dhan.co/api-data/api-scrip-master.csv"
OUT = os.environ.get("CHART_OUT", "charts_out")
KEEP_DAYS = 3
GAP = 0.5                    # seconds between Dhan calls
REFRESH_AFTER_EXIT = 25 * 60  # a closed trade is refreshed until its chart has 25 minutes after the exit
# trades file, positions file, kind
SOURCES = [("pdh_trades.csv", "pdh_positions.csv", "EQ"),
           ("pdh_opt_trades.csv", "pdh_opt_positions.csv", "OPT"),
           ("pdh1l_trades.csv", "pdh1l_positions.csv", "OPT"),
           ("orb_trades.csv", "orb_positions.csv", "OPT"),
           ("mcx_opt_trades.csv", "mcx_opt_positions.csv", "MCX")]


def slug(symbol, date):
    return re.sub(r"[^A-Za-z0-9]+", "_", f"{symbol}|{date}").strip("_")


def read_rows(path):
    if not os.path.exists(path):
        return []
    with open(path, newline="") as f:
        return list(csv.DictReader(f))


def epoch(date, hms):
    hms = (hms or "00:00:00").strip()
    if len(hms) == 5:
        hms += ":00"
    return dt.datetime.fromisoformat(f"{date} {hms}").replace(tzinfo=IST).timestamp()


def wanted(today):
    """{(symbol, date): {"kind", "open": bool, "last_exit": epoch or 0}} for trades that started today"""
    out = {}
    for tf, pf, kind in SOURCES:
        for r in read_rows(tf):
            if r.get("entry_date") != today:
                continue
            w = out.setdefault((r["symbol"], today), dict(kind=kind, open=False, last_exit=0))
            if r.get("exit_date") == today:
                w["last_exit"] = max(w["last_exit"], epoch(today, r.get("exit_time")))
        for r in read_rows(pf):
            if r.get("entry_date") != today:
                continue
            w = out.setdefault((r["symbol"], today), dict(kind=kind, open=False, last_exit=0))
            w["open"] = True
    return out


def load_master():
    txt = requests.get(MASTER, timeout=90).text
    eq, opt = {}, {}
    for r in csv.DictReader(io.StringIO(txt)):
        ex, inst = r.get("SEM_EXM_EXCH_ID"), r.get("SEM_INSTRUMENT_NAME")
        sym = r.get("SEM_TRADING_SYMBOL", "")
        sid = r.get("SEM_SMST_SECURITY_ID")
        if ex == "NSE" and r.get("SEM_SEGMENT") == "E" and r.get("SEM_SERIES") == "EQ":
            eq[sym] = int(sid)
        elif (ex == "NSE" and inst == "OPTSTK") or (ex == "MCX" and inst == "OPTFUT"):
            parts = sym.split("-")
            name = parts[0] if ex == "NSE" else "-".join(parts[:-3])
            try:
                key = (ex, name, float(r["SEM_STRIKE_PRICE"]), r["SEM_OPTION_TYPE"])
                opt.setdefault(key, []).append((r["SEM_EXPIRY_DATE"][:10], int(sid)))
            except Exception:
                continue
    return eq, opt


def resolve(symbol, kind, date, eq, opt):
    """-> (securityId, exchangeSegment, instrument) or None"""
    if kind == "EQ":
        sid = eq.get(symbol)
        return (sid, "NSE_EQ", "EQUITY") if sid else None
    parts = symbol.split(" ")
    if len(parts) < 3:
        return None
    name, strike, side = " ".join(parts[:-2]), float(parts[-2]), parts[-1]
    ex = "MCX" if kind == "MCX" else "NSE"
    cands = sorted(c for c in opt.get((ex, name, strike, side), []) if c[0] >= date)
    if not cands:
        return None
    return (cands[0][1], "MCX_COMM" if kind == "MCX" else "NSE_FNO", "OPTFUT" if kind == "MCX" else "OPTSTK")


def candles(sid, seg, inst, date, hdr):
    body = {"securityId": str(sid), "exchangeSegment": seg, "instrument": inst, "interval": "1",
            "oi": False, "fromDate": f"{date} 09:00:00", "toDate": f"{date} 23:59:59"}
    for i in range(5):
        r = requests.post(API + "/charts/intraday", headers=hdr, json=body, timeout=30)
        if r.status_code == 429 or r.status_code >= 500:
            time.sleep(3 * (i + 1))
            continue
        if r.status_code in (401, 403):
            raise SystemExit(f"Dhan auth failed (HTTP {r.status_code}). Renew the token secrets.")
        r.raise_for_status()
        return r.json()
    raise RuntimeError("Dhan kept refusing (rate limit)")


def prune(today):
    cut = (dt.date.fromisoformat(today) - dt.timedelta(days=KEEP_DAYS)).isoformat()
    for f in os.listdir(OUT):
        if not f.endswith(".json"):
            continue
        try:
            with open(os.path.join(OUT, f)) as fh:
                if json.load(fh).get("date", "9999") < cut:
                    os.remove(os.path.join(OUT, f))
        except Exception:
            os.remove(os.path.join(OUT, f))


def main():
    today = dt.datetime.now(IST).date().isoformat()
    if dt.datetime.now(IST).weekday() >= 5:
        print("weekend")
        return
    os.makedirs(OUT, exist_ok=True)
    want = wanted(today)
    print("instruments today:", len(want))
    hdr = {"access-token": os.environ["DHAN_TOKEN"].strip(), "client-id": os.environ["DHAN_CLIENT_ID"].strip(),
           "Content-Type": "application/json", "Accept": "application/json"}
    todo = []
    for (sym, date), w in want.items():
        path = os.path.join(OUT, slug(sym, date) + ".json")
        if os.path.exists(path) and not w["open"]:
            try:
                with open(path) as f:
                    if json.load(f).get("fetched", 0) >= w["last_exit"] + REFRESH_AFTER_EXIT:
                        continue
            except Exception:
                pass
        todo.append((sym, date, w, path))
    print("to fetch:", len(todo))
    if todo:
        eq, opt = load_master()
        for sym, date, w, path in todo:
            tgt = resolve(sym, w["kind"], date, eq, opt)
            if not tgt:
                print("no contract found for", sym)
                continue
            try:
                d = candles(*tgt, date, hdr)
            except SystemExit:
                raise
            except Exception as e:
                print("candles failed", sym, e)
                continue
            t = d.get("timestamp") or []
            if not t:
                print("no candles yet for", sym)
                continue
            r2 = lambda k: [round(float(x), 2) for x in (d.get(k) or [])]
            with open(path, "w") as f:
                json.dump({"symbol": sym, "date": date, "fetched": int(time.time()),
                           "t": [int(float(x)) for x in t], "o": r2("open"), "h": r2("high"),
                           "l": r2("low"), "c": r2("close")}, f, separators=(",", ":"))
            time.sleep(GAP)
    prune(today)
    print("files:", len([f for f in os.listdir(OUT) if f.endswith('.json')]))


if __name__ == "__main__":
    main()

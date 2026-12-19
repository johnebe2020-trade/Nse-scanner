"""PDH breakout V2 - LIVE PAPER trade (no real orders).

Rules (Hey, 19 Dec 2026):
 1. Entries only from 9:45 and only on a candle that closed at or before 14:25 (no trade after 2:30).
 2. A 5-minute candle must CLOSE above the previous day high (PDH).
 3. That candle's volume must be >= 1.5x the average of the previous 20 five-minute candles.
 4. Stock must be in an uptrend: last daily close above the 20-day EMA and the EMA higher than 3 days ago.
 5. No chasing: the signal candle's close must be within 0.5% above PDH.
 6. Room to run: skip if the 10-day high sits above the entry by less than the stop distance.
 7. Stop 0.8% / target 1.6% (same as the old PDH Paper), 3:15 square-off.
 8. After 2:30 an open trade is closed as soon as its profit covers the costs.
 Nifty (above/below its previous-day high) is only LOGGED for the study, it does not block trades.
Own files: pdh2_*.csv, pdh2_levels.json. The old PDH Paper keeps running as the baseline."""
import os, csv, io, json, time, subprocess, datetime as dt
from zoneinfo import ZoneInfo
import requests

# ---------- SETTINGS ----------
FALLBACK = ["HDFCBANK", "RELIANCE", "APOLLOHOSP", "BRITANNIA"]
SYMBOLS = list(FALLBACK)
NEAR = 0.01                       # dashboard waiting list: stocks within 1% of PDH
MIN_FILL = 0.5
CAPITAL = 500000
TARGET_RS = 2000
SL_PCT = 0.008
TGT_PCT = 0.016
SLIP = 0.0002
COST = 0.0006
POLL = 5

START = dt.time(9, 15)
FIRST_SIGNAL_CLOSE = dt.time(9, 45)    # first candle close that may trigger a buy
LAST_SIGNAL_CLOSE = dt.time(14, 25)    # last candle close that may trigger a buy (every entry is before 2:30)
PROFIT_LOCK_FROM = dt.time(14, 30)     # from here an open trade is closed once profit covers the costs
SQUARE_OFF = dt.time(15, 15)

VOL_MULT = 1.5                    # signal candle volume vs average of the previous VOL_BARS candles
VOL_BARS = 20
MIN_PRIOR = 10                    # need at least this many earlier candles for the average
MAX_ABOVE = 0.005                 # signal candle close must be within 0.5% above PDH
LIVE_MAX_ABOVE = 0.007            # live price at entry must still be within 0.7% above PDH
EMA_N = 20
EMA_SLOPE_DAYS = 3
ROOM_DAYS = 10
CAND_DELAY = 3                    # seconds after a 5-minute boundary before fetching the candle
MAX_LATE = 90                     # skip the scan if we are later than this after the boundary
SYNC_EVERY = 2 * 60

IST = ZoneInfo("Asia/Kolkata")
API = "https://api.dhan.co/v2"
MASTER = "https://images.dhan.co/api-data/api-scrip-master.csv"
CID = os.environ["DHAN_CLIENT_ID"].strip()
HDR = {"access-token": os.environ["DHAN_TOKEN"].strip(), "client-id": CID,
       "Content-Type": "application/json", "Accept": "application/json"}

LEVELS_FILE = "pdh2_levels.json"
EXTRA_FILES = [LEVELS_FILE]
SIGFILE = "pdh2_signals.csv"

COLS = {
    "pdh2_positions.csv": ["id", "symbol", "setup", "entry_date", "entry_time",
                           "fill", "qty", "sl", "t1p", "t2", "days", "ltp"],
    "pdh2_trades.csv": ["trade_id", "symbol", "entry_date", "entry_time",
                        "entry_price", "qty", "exit_date", "exit_time",
                        "exit_price", "exit_reason", "gross_pnl", "costs",
                        "net_pnl", "r_multiple"],
    "pdh2_pending.csv": ["symbol", "setup", "entry", "sl", "t1", "t2", "qty",
                         "ltp"],
    "pdh2_account.csv": ["date", "cash", "invested_at_cost", "open_positions",
                         "market_value", "equity", "realized_pnl_total",
                         "closed_trades", "pending_orders"],
    SIGFILE: ["date", "close_time", "symbol", "pdh", "close", "vol_ratio",
              "uptrend", "nifty", "decision", "reason"],
}


def now():
    return dt.datetime.now(IST)


def log(msg):
    print(f"[{now():%H:%M:%S}] {msg}", flush=True)
    tok, chat = os.getenv("TG_TOKEN"), os.getenv("TG_CHAT")
    if tok and chat:
        try:
            requests.post(f"https://api.telegram.org/bot{tok}/sendMessage",
                          data={"chat_id": chat, "text": "PDH v2: " + msg},
                          timeout=10)
        except Exception:
            pass


def load(name):
    if not os.path.exists(name):
        return []
    with open(name, newline="") as f:
        return list(csv.DictReader(f))


def save(name, rows):
    with open(name, "w", newline="") as f:
        w = csv.DictWriter(f, COLS[name], extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)


def post(path, body, tries=4):
    err = ""
    for i in range(tries):
        try:
            r = requests.post(API + path, headers=HDR, json=body, timeout=15)
            if r.status_code == 200:
                return r.json()
            err = f"HTTP {r.status_code} {r.text[:200]}"
            if r.status_code in (401, 403):
                break
        except Exception as e:
            err = str(e)
        time.sleep(2 * (i + 1))
    raise RuntimeError(f"Dhan {path}: {err}")


_MASTER = {}


def master_text():
    if "t" not in _MASTER:
        _MASTER["t"] = requests.get(MASTER, timeout=120).text
    return _MASTER["t"]


def fno_symbols():
    names = set()
    for r in csv.DictReader(io.StringIO(master_text())):
        if (r.get("SEM_EXM_EXCH_ID") == "NSE"
                and r.get("SEM_INSTRUMENT_NAME") == "OPTSTK"):
            parts = r.get("SEM_TRADING_SYMBOL", "").split("-")
            if len(parts) >= 4:
                names.add("-".join(parts[:-3]))
    return sorted(names)


def setup_symbols():
    env = os.getenv("PDH_SYMBOLS")
    if env:
        syms = [x.strip().upper() for x in env.split(",") if x.strip()]
    else:
        syms = fno_symbols()
        if len(syms) < 50:
            log(f"F&O list looks wrong ({len(syms)} found). Using the original 4 stocks.")
            syms = list(FALLBACK)
    SYMBOLS[:] = syms
    print(f"Universe: {len(SYMBOLS)} stocks", flush=True)


def security_ids():
    ids = {}
    want = set(SYMBOLS)
    for r in csv.DictReader(io.StringIO(master_text())):
        if (r.get("SEM_EXM_EXCH_ID") == "NSE" and r.get("SEM_SEGMENT") == "E"
                and r.get("SEM_SERIES") == "EQ"
                and r.get("SEM_TRADING_SYMBOL") in want):
            ids[r["SEM_TRADING_SYMBOL"]] = int(r["SEM_SMST_SECURITY_ID"])
    missing = sorted(want - set(ids))
    if missing:
        print(f"No equity security id for {len(missing)} stocks, skipped: {missing}", flush=True)
    SYMBOLS[:] = [s for s in SYMBOLS if s in ids]
    if not SYMBOLS:
        raise RuntimeError("No stocks left to trade")
    return ids


# ---------- daily data: PDH, 20-day EMA trend, 10-day high ----------
def ema_series(vals, n):
    k = 2.0 / (n + 1)
    e = sum(vals[:n]) / n
    out = [e]
    for v in vals[n:]:
        e = v * k + e * (1 - k)
        out.append(e)
    return out


def daily_info(sec_id):
    """Levels from the completed daily candles (everything before today)."""
    today = now().date()
    d = post("/charts/historical", {
        "securityId": str(sec_id), "exchangeSegment": "NSE_EQ",
        "instrument": "EQUITY", "expiryCode": 0, "oi": False,
        "fromDate": str(today - dt.timedelta(days=100)), "toDate": str(today)})
    rows = sorted((dt.datetime.fromtimestamp(t, IST).date(), float(h), float(l), float(c))
                  for t, h, l, c in zip(d["timestamp"], d["high"], d["low"], d["close"]))
    rows = [r for r in rows if r[0] < today]
    if not rows:
        raise RuntimeError(f"No daily candles for {sec_id}")
    d0, pdh, pdl, last_close = rows[-1]
    closes = [r[3] for r in rows]
    ema_ok, ema = False, None
    if len(closes) >= EMA_N + EMA_SLOPE_DAYS + 1:
        es = ema_series(closes, EMA_N)
        ema = es[-1]
        ema_ok = bool(last_close > ema and ema > es[-1 - EMA_SLOPE_DAYS])
    hi10 = max(r[1] for r in rows[-ROOM_DAYS:])
    return dict(date=str(d0), pdh=pdh, pdl=pdl, close=last_close,
                ema=ema, ema_ok=ema_ok, hi10=hi10)


def prev_weekday():
    d = now().date() - dt.timedelta(days=1)
    while d.weekday() >= 5:
        d -= dt.timedelta(days=1)
    return d


def get_levels(ids):
    """{symbol: info}. Cached per day so the 2nd job starts instantly."""
    today = str(now().date())
    old = {}
    if os.path.exists(LEVELS_FILE):
        try:
            with open(LEVELS_FILE) as f:
                j = json.load(f)
            if j.get("date") == today:
                old = j.get("levels", {})
        except Exception:
            old = {}
    out = {}
    for s in list(SYMBOLS):
        if s in old:
            out[s] = old[s]
            continue
        try:
            while True:
                info = daily_info(ids[s])
                if (dt.date.fromisoformat(info["date"]) >= prev_weekday()
                        or now().time() >= dt.time(9, 10)):
                    break
                print(f"{s}: latest candle {info['date']} is older than {prev_weekday()}, waiting for data", flush=True)
                time.sleep(60)
            out[s] = info
        except Exception as e:
            if "HTTP 401" in str(e) or "HTTP 403" in str(e):
                raise
            print(f"{s}: no levels ({e}). Skipped.", flush=True)
        time.sleep(0.35)
    if not out:
        raise RuntimeError("No levels fetched for any stock")
    SYMBOLS[:] = [s for s in SYMBOLS if s in out]
    with open(LEVELS_FILE, "w") as f:
        json.dump(dict(date=today, levels=out), f)
    up = sum(1 for v in out.values() if v["ema_ok"])
    log(f"Levels ready for {len(SYMBOLS)} stocks, {up} in uptrend (EMA{EMA_N})")
    return out


# ---------- live data ----------
def live_prices(ids):
    r = post("/marketfeed/ohlc", {"NSE_EQ": list(ids.values())})
    data = r["data"]["NSE_EQ"]
    return {s: float(data[str(i)]["last_price"])
            for s, i in ids.items() if str(i) in data}


def candles5(sec_id):
    """sorted [(start, o, h, l, c, volume)] 5-minute candles, last 6 days (naive IST times)."""
    today = now().date()
    d = post("/charts/intraday", {
        "securityId": str(sec_id), "exchangeSegment": "NSE_EQ", "instrument": "EQUITY",
        "interval": "5", "oi": False,
        "fromDate": f"{today - dt.timedelta(days=6)} 09:15:00",
        "toDate": f"{today} 15:30:00"})
    rows = []
    vols = d.get("volume") or [0] * len(d.get("timestamp") or [])
    for t, o, h, l, c, v in zip(d.get("timestamp") or [], d.get("open") or [], d.get("high") or [],
                                d.get("low") or [], d.get("close") or [], vols):
        rows.append((dt.datetime.fromtimestamp(float(t), IST).replace(tzinfo=None),
                     float(o), float(h), float(l), float(c), float(v or 0)))
    rows.sort()
    return rows


def nifty_prev_high():
    try:
        today = now().date()
        d = post("/charts/historical", {
            "securityId": "13", "exchangeSegment": "IDX_I", "instrument": "INDEX",
            "expiryCode": 0, "oi": False,
            "fromDate": str(today - dt.timedelta(days=12)), "toDate": str(today)})
        days = [(dt.datetime.fromtimestamp(t, IST).date(), float(h))
                for t, h in zip(d["timestamp"], d["high"])]
        days = [x for x in days if x[0] < today]
        return max(days)[1] if days else None
    except Exception as e:
        print("nifty prev high failed:", e, flush=True)
        return None


def nifty_state(prev_high):
    if not prev_high:
        return "NA"
    try:
        r = post("/marketfeed/ohlc", {"IDX_I": [13]})
        ltp = float(r["data"]["IDX_I"]["13"]["last_price"])
        return "ABOVE PDH" if ltp > prev_high else "BELOW PDH"
    except Exception:
        return "NA"


# ---------- the entry rule ----------
def check_signal(rows, lvl, cand_end):
    """rows: 5-min candles, cand_end: the time the signal candle closed.
    Returns (decision, reason, close, vol_ratio). decision is BUY or SKIP; NONE = candle not closed above PDH."""
    want = cand_end - dt.timedelta(minutes=5)
    idx = next((i for i, r in enumerate(rows) if r[0] == want), None)
    if idx is None:
        return "SKIP", "NO CANDLE", 0.0, 0.0
    close, vol = rows[idx][4], rows[idx][5]
    pdh = lvl["pdh"]
    if close <= pdh:
        return "NONE", "CLOSE NOT ABOVE PDH", close, 0.0
    prior = [r[5] for r in rows[max(0, idx - VOL_BARS):idx]]
    ratio = 0.0
    if len(prior) >= MIN_PRIOR and sum(prior) > 0:
        ratio = vol / (sum(prior) / len(prior))
    if close > pdh * (1 + MAX_ABOVE):
        return "SKIP", "CLOSE TOO FAR ABOVE PDH", close, ratio
    if len(prior) < MIN_PRIOR or sum(prior) <= 0:
        return "SKIP", "NO VOLUME DATA", close, ratio
    if ratio < VOL_MULT:
        return "SKIP", "LOW VOLUME", close, ratio
    if not lvl["ema_ok"]:
        return "SKIP", "NOT UPTREND", close, ratio
    if lvl["hi10"] > close and (lvl["hi10"] - close) < SL_PCT * close:
        return "SKIP", "NO ROOM (10-DAY HIGH CLOSE ABOVE)", close, ratio
    return "BUY", "OK", close, ratio


class Book:
    def __init__(self):
        self.pos = load("pdh2_positions.csv")
        for p in self.pos:
            for k in ("fill", "sl", "t1p", "t2", "ltp"):
                p[k] = float(p[k])
            p["id"], p["qty"] = int(p["id"]), int(p["qty"])
        self.trades = load("pdh2_trades.csv")
        self.account = load("pdh2_account.csv")
        self.signals = load(SIGFILE)
        self.watch = []
        self.blocked = {}

    def realized(self):
        return sum(float(t["net_pnl"]) for t in self.trades)

    def cost_basis(self):
        return sum(p["fill"] * p["qty"] for p in self.pos)

    def cash(self):
        return CAPITAL + self.realized() - self.cost_basis()

    def traded_today(self, sym):
        d = str(now().date())
        return any(r["symbol"] == sym and r["entry_date"] == d
                   for r in self.pos + self.trades)

    def can_try(self, sym):
        return sym not in self.blocked or self.cash() > self.blocked[sym] + 1

    def buy(self, sym, price, pdh):
        fill = round(price * (1 + SLIP), 2)
        want = max(1, round(TARGET_RS / (fill * TGT_PCT)))
        qty = min(want, int(self.cash() // fill))
        if qty < 1 or qty < want * MIN_FILL:
            if sym not in self.blocked:
                log(f"{sym} skipped, not enough cash")
            self.blocked[sym] = self.cash()
            return False
        self.blocked.pop(sym, None)
        nid = 1 + max([int(t["trade_id"]) for t in self.trades] +
                      [p["id"] for p in self.pos] + [0])
        tgt = round(fill * (1 + TGT_PCT), 2)
        p = dict(id=nid, symbol=sym, setup="PDH V2",
                 entry_date=str(now().date()), entry_time=f"{now():%H:%M:%S}",
                 fill=fill, qty=qty, sl=round(fill * (1 - SL_PCT), 2),
                 t1p=tgt, t2=tgt, days=0, ltp=price)
        self.pos.append(p)
        log(f"BUY {sym} {qty} @ {fill} (PDH {pdh}) SL {p['sl']} TGT {tgt}")
        return True

    def net_if_sold(self, p, price):
        px = price * (1 - SLIP)
        return (px - p["fill"]) * p["qty"] - COST * p["fill"] * p["qty"]

    def sell(self, p, price, reason):
        px = round(price * (1 - SLIP), 2)
        gross = (px - p["fill"]) * p["qty"]
        costs = COST * p["fill"] * p["qty"]
        net = gross - costs
        risk = (p["fill"] - p["sl"]) * p["qty"]
        self.trades.append(dict(
            trade_id=p["id"], symbol=p["symbol"], entry_date=p["entry_date"],
            entry_time=p["entry_time"], entry_price=p["fill"], qty=p["qty"],
            exit_date=str(now().date()), exit_time=f"{now():%H:%M:%S}",
            exit_price=px, exit_reason=reason, gross_pnl=round(gross, 2),
            costs=round(costs, 2), net_pnl=round(net, 2),
            r_multiple=round(net / risk, 2) if risk else 0))
        self.pos.remove(p)
        log(f"SELL {p['symbol']} @ {px} [{reason}] net Rs {net:.0f}")

    def write(self):
        mv = sum(p["ltp"] * p["qty"] for p in self.pos)
        row = dict(date=str(now().date()), cash=round(self.cash(), 2),
                   invested_at_cost=round(self.cost_basis(), 2),
                   open_positions=len(self.pos), market_value=round(mv, 2),
                   equity=round(self.cash() + mv, 2),
                   realized_pnl_total=round(self.realized(), 2),
                   closed_trades=len(self.trades),
                   pending_orders=len(self.watch))
        self.account = [a for a in self.account if a["date"] != row["date"]]
        self.account.append(row)
        save("pdh2_positions.csv", self.pos)
        save("pdh2_trades.csv", self.trades)
        save("pdh2_pending.csv", self.watch)
        save("pdh2_account.csv", self.account)
        save(SIGFILE, self.signals)


def sync():
    """Push CSVs and redeploy the dashboard (only inside GitHub Actions)."""
    if os.getenv("GITHUB_ACTIONS") != "true":
        return

    def run(*cmd):
        return subprocess.run(cmd, capture_output=True, text=True)

    run("git", "add", *COLS, *[f for f in EXTRA_FILES if os.path.exists(f)])
    if run("git", "diff", "--cached", "--quiet").returncode == 0:
        return
    run("git", "commit", "-m", "pdh v2 update")
    pull = run("git", "pull", "--rebase", "--autostash")
    if pull.returncode or run("git", "diff", "--name-only", "--diff-filter=U").stdout.strip():
        run("git", "rebase", "--abort")
        run("git", "merge", "--abort")
        run("git", "reset", "--hard", "HEAD")
        pull = run("git", "pull", "--rebase")
    push = run("git", "push")
    if pull.returncode or push.returncode:
        print("git sync failed:", pull.stderr, push.stderr, flush=True)
        return
    d = run("gh", "workflow", "run", "dashboard.yml",
            "--ref", os.getenv("GITHUB_REF_NAME", "main"))
    if d.returncode:
        print("dashboard trigger failed:", d.stderr, flush=True)


def boundary(n):
    """the latest 5-minute boundary at or before n (naive IST datetime)"""
    return n.replace(minute=n.minute - n.minute % 5, second=0, microsecond=0)


def scan(book, ids, lv, b, nifty_hi):
    """Run the entry rule for the candle that closed at boundary b."""
    px = live_prices(ids)
    cands = []
    for s in SYMBOLS:
        price = px.get(s)
        if price is None or book.traded_today(s) or not book.can_try(s):
            continue
        pdh = lv[s]["pdh"]
        if pdh * 0.998 <= price <= pdh * (1 + MAX_ABOVE + 0.003):
            cands.append(s)
    if not cands:
        return
    nstate = nifty_state(nifty_hi)
    good = []
    for s in cands:
        try:
            rows = candles5(ids[s])
        except Exception as e:
            print(f"{s}: candle fetch failed ({e})", flush=True)
            continue
        finally:
            time.sleep(0.3)
        decision, reason, close, ratio = check_signal(rows, lv[s], b)
        if decision == "NONE":
            continue
        seen = any(x["date"] == str(b.date()) and x["symbol"] == s and x["reason"] == reason
                   for x in book.signals)
        if decision == "BUY" or not seen:              # a repeated skip for the same reason is logged once a day
            book.signals.append(dict(
                date=str(b.date()), close_time=f"{b:%H:%M}", symbol=s, pdh=round(lv[s]["pdh"], 2),
                close=round(close, 2), vol_ratio=round(ratio, 2), uptrend=lv[s]["ema_ok"],
                nifty=nstate, decision=decision, reason=reason))
        if decision == "BUY":
            good.append((ratio, s))
    if not good:
        return
    good.sort(reverse=True)                      # strongest volume first when cash is short
    fresh = live_prices(ids)
    for ratio, s in good:
        price = fresh.get(s)
        pdh = lv[s]["pdh"]
        if price is None or price < pdh or price > pdh * (1 + LIVE_MAX_ABOVE):
            log(f"{s} signal but live price {price} is outside the entry zone, skipped")
            for sg in reversed(book.signals):
                if sg["symbol"] == s and sg["decision"] == "BUY":
                    sg["decision"], sg["reason"] = "SKIP", "LIVE PRICE OUTSIDE ZONE"
                    break
            continue
        if book.buy(s, price, round(pdh, 2)):
            log(f"{s} volume x{ratio:.1f}, Nifty {nstate}")


def main():
    stop_at = os.getenv("STOP_AT")
    stop_at = dt.time.fromisoformat(stop_at) if stop_at else None
    if now().weekday() >= 5:
        log("Weekend. Exit.")
        return
    if now().time() >= dt.time(15, 30):
        log("Market closed. Run again before 3:15 PM on a trading day.")
        return

    setup_symbols()
    ids = security_ids()
    lv = get_levels(ids)
    nifty_hi = nifty_prev_high()

    book = Book()
    book.write()
    sync()
    while now().time() < START:
        time.sleep(5)
    log("Watching live prices")

    last_b = boundary(now().replace(tzinfo=None))
    last_sync = last_beat = time.time()
    fails = 0
    while True:
        t = now().time()
        if stop_at and t >= stop_at:
            log("Handing over to next job")
            break
        try:
            px = live_prices(ids)
            fails = 0
        except Exception as e:
            fails += 1
            print("price error:", e, flush=True)
            if fails >= 40:
                log("Dhan prices failing continuously. Stopping.")
                sync()
                raise
            time.sleep(10)
            continue
        if t >= dt.time(15, 30):
            for p in list(book.pos):
                if p["symbol"] in px:
                    book.sell(p, px[p["symbol"]], "LATE SQUARE OFF")
            break

        event = False
        for p in list(book.pos):                       # exits
            price = px.get(p["symbol"])
            if price is None:
                continue
            p["ltp"] = price
            reason = None
            if p["entry_date"] < str(now().date()):
                reason = "OLD POSITION"
            elif price <= p["sl"]:
                reason = "STOP LOSS"
            elif price >= p["t2"]:
                reason = "TARGET"
            elif t >= SQUARE_OFF:
                reason = "3:15 EXIT"
            elif t >= PROFIT_LOCK_FROM and book.net_if_sold(p, price) > 0:
                reason = "PROFIT AFTER 2:30"
            if reason:
                book.sell(p, price, reason)
                event = True

        n = now().replace(tzinfo=None)                 # entries, once per closed 5-minute candle
        b = boundary(n)
        if b > last_b and (n - b).total_seconds() >= CAND_DELAY:
            last_b = b
            if FIRST_SIGNAL_CLOSE <= b.time() <= LAST_SIGNAL_CLOSE:
                if (n - b).total_seconds() > MAX_LATE:
                    log(f"Candle scan for {b:%H:%M} skipped, too late")
                else:
                    try:
                        before = len(book.pos)
                        scan(book, ids, lv, b, nifty_hi)
                        if len(book.pos) != before:
                            event = True
                    except Exception as e:
                        print("scan error:", e, flush=True)

        book.watch = []
        if t < LAST_SIGNAL_CLOSE:                      # dashboard waiting list: uptrend stocks near PDH
            for s in SYMBOLS:
                price = px.get(s)
                if price is None or book.traded_today(s) or not lv[s]["ema_ok"]:
                    continue
                level = lv[s]["pdh"]
                if price < level * (1 - NEAR) or price > level * (1 + MAX_ABOVE):
                    continue
                tgt = level * (1 + TGT_PCT)
                book.watch.append(dict(
                    symbol=s, setup="ABOVE PDH" if price > level else "NEAR PDH",
                    entry=level, sl=round(level * (1 - SL_PCT), 2),
                    t1=round(tgt, 2), t2=round(tgt, 2),
                    qty=round(TARGET_RS / (level * TGT_PCT)), ltp=price))

        book.write()
        if time.time() - last_beat >= 300:
            last_beat = time.time()
            print(f"[{now():%H:%M}] watching {len(SYMBOLS)} | open {len(book.pos)} | "
                  f"waiting list {len(book.watch)} | signals today "
                  f"{sum(1 for x in book.signals if x['date'] == str(now().date()))}", flush=True)
        if event or time.time() - last_sync >= SYNC_EVERY:
            sync()
            last_sync = time.time()
        if t >= SQUARE_OFF and not book.pos:
            break
        time.sleep(POLL)

    book.write()
    sync()
    log(f"Done. Total realised net Rs {book.realized():.0f}")


if __name__ == "__main__":
    main()

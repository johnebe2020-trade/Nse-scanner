"""PDH breakout - LIVE PAPER trade (no real orders)."""
import os, csv, io, time, subprocess, datetime as dt
from zoneinfo import ZoneInfo
import requests

# ---------- SETTINGS ----------
SYMBOLS = ["HDFCBANK", "RELIANCE", "APOLLOHOSP", "BRITANNIA"]
CAPITAL = 500000
TARGET_RS = 2000                  # approx gross profit at target
SL_PCT = 0.008                    # stop 0.8% below entry
TGT_PCT = 0.016                   # target 1.6% above entry
MAX_CHASE = 0.003                 # skip if price is >0.3% above PDH
SLIP = 0.0002                     # slippage each side
COST = 0.0006                     # intraday charges, round trip (approx)
POLL = 3                          # seconds
START = dt.time(9, 15)
LAST_ENTRY = dt.time(14, 45)
SQUARE_OFF = dt.time(15, 15)
SYNC_EVERY = 15 * 60              # dashboard refresh when no trade event

IST = ZoneInfo("Asia/Kolkata")
API = "https://api.dhan.co/v2"
MASTER = "https://images.dhan.co/api-data/api-scrip-master.csv"
CID = os.environ["DHAN_CLIENT_ID"].strip()
HDR = {"access-token": os.environ["DHAN_TOKEN"].strip(), "client-id": CID,
       "Content-Type": "application/json", "Accept": "application/json"}

COLS = {
    "pdh_positions.csv": ["id", "symbol", "setup", "entry_date", "entry_time",
                          "fill", "qty", "sl", "t1p", "t2", "days", "ltp"],
    "pdh_trades.csv": ["trade_id", "symbol", "entry_date", "entry_time",
                       "entry_price", "qty", "exit_date", "exit_time",
                       "exit_price", "exit_reason", "gross_pnl", "costs",
                       "net_pnl", "r_multiple"],
    "pdh_pending.csv": ["symbol", "setup", "entry", "sl", "t1", "t2", "qty",
                        "ltp"],
    "pdh_account.csv": ["date", "cash", "invested_at_cost", "open_positions",
                        "market_value", "equity", "realized_pnl_total",
                        "closed_trades", "pending_orders"],
}


def now():
    return dt.datetime.now(IST)


def log(msg):
    print(f"[{now():%H:%M:%S}] {msg}", flush=True)
    tok, chat = os.getenv("TG_TOKEN"), os.getenv("TG_CHAT")
    if tok and chat:
        try:
            requests.post(f"https://api.telegram.org/bot{tok}/sendMessage",
                          data={"chat_id": chat, "text": "PDH paper: " + msg},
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


def security_ids():
    txt = requests.get(MASTER, timeout=90).text
    ids = {}
    for r in csv.DictReader(io.StringIO(txt)):
        if (r.get("SEM_EXM_EXCH_ID") == "NSE" and r.get("SEM_SEGMENT") == "E"
                and r.get("SEM_SERIES") == "EQ"
                and r.get("SEM_TRADING_SYMBOL") in SYMBOLS):
            ids[r["SEM_TRADING_SYMBOL"]] = int(r["SEM_SMST_SECURITY_ID"])
    missing = set(SYMBOLS) - set(ids)
    if missing:
        raise RuntimeError(f"Security ID not found: {missing}")
    return ids


def previous_day(sec_id):
    """(date, high) of the last completed daily candle."""
    today = now().date()
    d = post("/charts/historical", {
        "securityId": str(sec_id), "exchangeSegment": "NSE_EQ",
        "instrument": "EQUITY", "expiryCode": 0, "oi": False,
        "fromDate": str(today - dt.timedelta(days=15)),
        "toDate": str(today)})
    days = [(dt.datetime.fromtimestamp(t, IST).date(), float(h))
            for t, h in zip(d["timestamp"], d["high"])]
    days = [x for x in days if x[0] < today]
    if not days:
        raise RuntimeError(f"No daily candles for {sec_id}")
    return max(days)


def live_prices(ids):
    r = post("/marketfeed/ohlc", {"NSE_EQ": list(ids.values())})
    data = r["data"]["NSE_EQ"]
    return {s: float(data[str(i)]["last_price"])
            for s, i in ids.items() if str(i) in data}


def sync():
    """Push CSVs and redeploy the dashboard (only inside GitHub Actions)."""
    if os.getenv("GITHUB_ACTIONS") != "true":
        return

    def run(*cmd):
        return subprocess.run(cmd, capture_output=True, text=True)

    run("git", "add", *COLS)
    if run("git", "diff", "--cached", "--quiet").returncode == 0:
        return
    run("git", "commit", "-m", "pdh paper update")
    pull = run("git", "pull", "--rebase", "--autostash")
    push = run("git", "push")
    if pull.returncode or push.returncode:
        print("git sync failed:", pull.stderr, push.stderr, flush=True)
        return
    d = run("gh", "workflow", "run", "dashboard.yml",
            "--ref", os.getenv("GITHUB_REF_NAME", "main"))
    if d.returncode:
        print("dashboard trigger failed:", d.stderr, flush=True)


class Book:
    def __init__(self):
        self.pos = load("pdh_positions.csv")
        for p in self.pos:
            for k in ("fill", "sl", "t1p", "t2", "ltp"):
                p[k] = float(p[k])
            p["id"], p["qty"] = int(p["id"]), int(p["qty"])
        self.trades = load("pdh_trades.csv")
        self.account = load("pdh_account.csv")
        self.watch = []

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

    def buy(self, sym, price, pdh):
        fill = round(price * (1 + SLIP), 2)
        qty = min(max(1, round(TARGET_RS / (fill * TGT_PCT))),
                  int(self.cash() // fill))
        if qty < 1:
            log(f"{sym} skipped, not enough cash")
            return False
        nid = 1 + max([int(t["trade_id"]) for t in self.trades] +
                      [p["id"] for p in self.pos] + [0])
        tgt = round(fill * (1 + TGT_PCT), 2)
        p = dict(id=nid, symbol=sym, setup="PDH BREAK",
                 entry_date=str(now().date()), entry_time=f"{now():%H:%M:%S}",
                 fill=fill, qty=qty, sl=round(fill * (1 - SL_PCT), 2),
                 t1p=tgt, t2=tgt, days=0, ltp=price)
        self.pos.append(p)
        log(f"BUY {sym} {qty} @ {fill} (PDH {pdh}) SL {p['sl']} TGT {tgt}")
        return True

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
        save("pdh_positions.csv", self.pos)
        save("pdh_trades.csv", self.trades)
        save("pdh_pending.csv", self.watch)
        save("pdh_account.csv", self.account)


def main():
    stop_at = os.getenv("STOP_AT")          # e.g. 12:20 (first workflow job)
    stop_at = dt.time.fromisoformat(stop_at) if stop_at else None
    if now().weekday() >= 5:
        log("Weekend. Exit.")
        return
    if now().time() >= dt.time(15, 30):
        log("Market closed. Run again before 3:15 PM on a trading day.")
        return

    ids = security_ids()
    pdh = {}
    for s in SYMBOLS:
        day, high = previous_day(ids[s])
        pdh[s] = high
        log(f"{s}: PDH {high} ({day})")
        time.sleep(0.5)

    book = Book()
    book.write()
    sync()
    while now().time() < START:
        time.sleep(5)
    log("Watching live prices")

    armed = set()         # seen at/below PDH, so a fresh break is possible
    noted = set()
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
            if reason:
                book.sell(p, price, reason)
                event = True

        book.watch = []
        for s in SYMBOLS:                              # entries
            price = px.get(s)
            if price is None or book.traded_today(s) or t >= LAST_ENTRY:
                continue
            level = pdh[s]
            if price <= level:
                armed.add(s)
            elif s in armed:
                if price <= level * (1 + MAX_CHASE):
                    if book.buy(s, price, level):
                        event = True
                        continue
                else:
                    armed.discard(s)
                    log(f"{s} jumped too far above PDH ({price}). Waiting.")
            elif s not in noted:
                noted.add(s)
                log(f"{s} already above PDH ({price}). No chase.")
            tgt = level * (1 + TGT_PCT)
            book.watch.append(dict(
                symbol=s, setup="WAIT" if s in armed else "ABOVE PDH",
                entry=level, sl=round(level * (1 - SL_PCT), 2),
                t1=round(tgt, 2), t2=round(tgt, 2),
                qty=round(TARGET_RS / (level * TGT_PCT)), ltp=price))

        book.write()
        if time.time() - last_beat >= 300:
            last_beat = time.time()
            print(f"[{now():%H:%M}] " + " | ".join(
                f"{s} {px.get(s)}/{pdh[s]}" for s in SYMBOLS), flush=True)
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

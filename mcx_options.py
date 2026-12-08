"""PDH/PDL breakout on MCX CRUDEOIL and NATURALGAS OPTIONS - LIVE PAPER (no real orders).
Same rules as PDH Options, with T3, T4 and a trailing stop that widens:
  BUY CALL when the futures price was at or below the previous day's high, then breaks above it
       (not more than 0.3% above it). BUY PUT on the mirror move below the previous day's low.
  ATM strike (nearest to the futures price), nearest option expiry. One trade per commodity per day.
  Money rules per trade (rupees, on the whole lot):
     STOP LOSS   : premium falls so the loss is Rs 1000
     T1  +Rs 1000: trailing stop switches on (stop = best profit - Rs 500)
     T2  +Rs 2000: the trail widens (stop = best profit - Rs 750)
     T3  +Rs 3000: the trail widens again (stop = best profit - Rs 1000)
     T4  +Rs 5000: full exit
  The trail gets wider as profit grows, so a trending day is not stopped out by a small pullback;
  T4 caps the trade.
  Square off at 23:25. Last entry 22:45. The job starts at once, so it can be started at any time.
Uses prices from Dhan (secrets DHAN_CLIENT_ID, DHAN_TOKEN). Reuses pdh_paper.py for Dhan calls and git sync."""
import os, csv, io, json, time, datetime as dt
import pdh_paper as base
from pdh_paper import now, log, load, save, post, IST

# ---------- SETTINGS ----------
COMMODITIES = ["CRUDEOIL", "NATURALGAS"]
NEAR = base.NEAR
base.EXTRA_FILES.append("mcx_opt_levels.json")
CAPITAL = 100000
LOTS = 1
LOT_SIZE = {"CRUDEOIL": 100, "NATURALGAS": 1250}
SL_RS = 1000
T1_RS = 1000                      # trailing starts here
T2_RS = 2000                      # trail widens here
T3_RS = 3000                      # trail widens again here
T4_RS = 5000                      # full exit here (trending day)
TRAIL_RS = 500                    # stop stays this far below best profit after T1
TRAIL2_RS = 750                   # ... after T2
TRAIL3_RS = 1000                  # ... after T3
MAX_CHASE = 0.003
SLIP = 0.003                      # 0.3% of premium each side
CHARGES = 80                      # approx rupees per round trip (brokerage, CTT, exchange, GST)
MIN_DTE = 1                       # option expiry must be at least this many days away (same as PDH: not the expiry day)
REQUIRE_TRADED = True             # ignore an option that has not traded today (stale price)
POLL = 5
SYNC_EVERY = 2 * 60
START = dt.time(9, 0)
LAST_ENTRY = dt.time(22, 45)
SQUARE_OFF = dt.time(23, 25)
END = dt.time(23, 30)
SEG = "MCX_COMM"

base.COLS = COLS = {
    "mcx_opt_positions.csv": ["id", "stock", "symbol", "secid", "setup",
                              "entry_date", "entry_time", "fill", "qty", "sl",
                              "t1p", "t2", "t3", "t4", "days", "ltp", "best", "worst",
                              "best_time"],
    "mcx_opt_trades.csv": ["trade_id", "stock", "symbol", "entry_date",
                           "entry_time", "entry_price", "qty", "exit_date",
                           "exit_time", "exit_price", "exit_reason",
                           "gross_pnl", "costs", "net_pnl", "r_multiple",
                           "best", "worst", "mfe_pct", "mae_pct", "best_time"],
    "mcx_opt_pending.csv": ["symbol", "setup", "entry", "sl", "t1", "t2",
                            "qty", "ltp"],
    "mcx_opt_account.csv": base.COLS["pdh_account.csv"],
}


# ---------- CONTRACTS ----------
def load_contracts():
    """-> ids {commodity: futures secid}, options {commodity: [option dicts of the nearest expiry]}"""
    today = now().date()
    futs = {c: [] for c in COMMODITIES}
    opts = {c: [] for c in COMMODITIES}
    seen = {}
    for r in csv.DictReader(io.StringIO(base.master_text())):
        if r.get("SEM_EXM_EXCH_ID") != "MCX":
            continue
        kind = r.get("SEM_INSTRUMENT_NAME", "")
        sym = r.get("SEM_TRADING_SYMBOL", "")
        parts = sym.split("-")
        if len(seen) < 8 and kind not in seen:
            seen[kind] = sym
        exp = r.get("SEM_EXPIRY_DATE", "")[:10]
        if kind == "FUTCOM" and len(parts) >= 3:
            name = "-".join(parts[:-2])
            if name in futs and exp >= str(today):
                futs[name].append((exp, int(r["SEM_SMST_SECURITY_ID"])))
        elif kind == "OPTFUT" and len(parts) >= 4:
            name = "-".join(parts[:-3])
            if name in opts and exp:
                days = (dt.date.fromisoformat(exp) - today).days
                if days >= MIN_DTE:
                    opts[name].append(dict(
                        secid=int(r["SEM_SMST_SECURITY_ID"]), expiry=exp,
                        strike=float(r["SEM_STRIKE_PRICE"]),
                        side=r["SEM_OPTION_TYPE"],
                        lot=LOT_SIZE[name]))
    ids, options = {}, {}
    for c in COMMODITIES:
        if not opts[c] or not futs[c]:
            print(f"{c}: contracts not found (futures {len(futs[c])}, options {len(opts[c])}). "
                  f"MCX instrument names seen in master: {seen}", flush=True)
            continue
        near = min(o["expiry"] for o in opts[c])
        chosen = [o for o in opts[c] if o["expiry"] == near]
        later = sorted(f for f in futs[c] if f[0] >= near)     # the future the option sits on
        if not later:
            print(f"{c}: no futures contract on or after option expiry {near}", flush=True)
            continue
        ids[c] = later[0][1]
        options[c] = chosen
        log(f"{c}: futures id {ids[c]} (exp {later[0][0]}), {len(chosen)} options expiring {near}, "
            f"lot {chosen[0]['lot']}")
    if not ids:
        raise RuntimeError("No MCX contracts found in the Dhan master")
    return ids, options


def quotes(sec_ids):
    data = post("/marketfeed/ohlc", {SEG: [int(i) for i in sec_ids]})["data"]
    return {int(k): float(v["last_price"]) for seg in data.values() for k, v in seg.items()}


def fresh_price(opt, spot):
    """Option price only if it has really traded today and is not below its intrinsic value."""
    data = post("/marketfeed/ohlc", {SEG: [opt["secid"]]})["data"]
    v = {int(k): x for seg in data.values() for k, x in seg.items()}.get(opt["secid"])
    if not v:
        return 0
    ltp = float(v["last_price"])
    o = v.get("ohlc") or {}
    if REQUIRE_TRADED and (float(o.get("open", 0) or 0) <= 0 or float(o.get("high", 0) or 0) <= 0):
        print(f"  {opt['strike']:g} {opt['side']}: no trade today, price {ltp} ignored", flush=True)
        return 0
    intrinsic = max(0.0, spot - opt["strike"]) if opt["side"] == "CE" else max(0.0, opt["strike"] - spot)
    if ltp < 0.8 * intrinsic:
        print(f"  {opt['strike']:g} {opt['side']}: price {ltp} is below intrinsic {intrinsic:.2f}, ignored", flush=True)
        return 0
    return ltp


def previous_day(secid):
    """(date, high, low) of the last completed MCX session, from hourly candles of the futures."""
    today = now().date()
    d = post("/charts/intraday", {
        "securityId": str(secid), "exchangeSegment": SEG, "instrument": "FUTCOM",
        "interval": "60", "oi": False,
        "fromDate": f"{today - dt.timedelta(days=8)} 09:00:00",
        "toDate": f"{today} 23:59:59"})
    days = {}
    for t, h, l in zip(d["timestamp"], d["high"], d["low"]):
        day = dt.datetime.fromtimestamp(t, IST).date()
        if day < today:
            hi, lo = days.get(day, (0.0, 1e18))
            days[day] = (max(hi, float(h)), min(lo, float(l)))
    if not days:
        raise RuntimeError(f"No candles for {secid}")
    day = max(days)
    return day, days[day][0], days[day][1]


def get_levels(ids):
    """{commodity: (PDH, PDL)}, cached per day so the next job starts at once."""
    today = str(now().date())
    old = {}
    if os.path.exists("mcx_opt_levels.json"):
        try:
            with open("mcx_opt_levels.json") as f:
                j = json.load(f)
            if j.get("date") == today:
                old = j.get("levels", {})
        except Exception:
            old = {}
    out = {}
    for c, sid in ids.items():
        if c in old:
            out[c] = tuple(old[c])
            continue
        try:
            day, high, low = previous_day(sid)
            out[c] = (high, low)
            log(f"{c} previous session {day}: high {high} low {low}")
        except Exception as e:
            if "HTTP 401" in str(e) or "HTTP 403" in str(e):
                raise
            print(f"{c}: no levels ({e}). Skipped.", flush=True)
        time.sleep(0.4)
    if not out:
        raise RuntimeError("No levels fetched for any commodity")
    with open("mcx_opt_levels.json", "w") as f:
        json.dump(dict(date=today, levels={k: list(v) for k, v in out.items()}), f)
    return out


# ---------- BOOK ----------
class Book:
    def __init__(self):
        self.pos = load("mcx_opt_positions.csv")
        for p in self.pos:
            for k in ("fill", "sl", "t1p", "t2", "ltp", "best"):
                p[k] = float(p[k])
            p["t3"] = float(p.get("t3") or p["fill"] + T3_RS / int(p["qty"]))
            p["t4"] = float(p.get("t4") or p["fill"] + T4_RS / int(p["qty"]))
            p["worst"] = float(p.get("worst") or p["ltp"])
            p["best_time"] = p.get("best_time") or ""
            for k in ("id", "qty", "secid"):
                p[k] = int(p[k])
        self.trades = load("mcx_opt_trades.csv")
        self.account = load("mcx_opt_account.csv")
        self.watch = []
        self.blocked = {}

    def realized(self):
        return sum(float(t["net_pnl"]) for t in self.trades)

    def used(self):
        return sum(p["fill"] * p["qty"] for p in self.pos)

    def cash(self):
        return CAPITAL + self.realized() - self.used()

    def traded_today(self, stock):
        d = str(now().date())
        return any(r["stock"] == stock and r["entry_date"] == d
                   for r in self.pos + self.trades)

    def can_try(self, stock):
        return stock not in self.blocked or self.cash() > self.blocked[stock] + 1

    def buy(self, stock, opt, price):
        fill = round(price * (1 + SLIP), 2)
        qty = opt["lot"] * LOTS
        if fill * qty > self.cash():
            if stock not in self.blocked:
                log(f"{stock} skipped, not enough cash")
            self.blocked[stock] = self.cash()
            return False
        self.blocked.pop(stock, None)
        name = f"{stock} {opt['strike']:g} {opt['side']}"
        nid = 1 + max([int(t["trade_id"]) for t in self.trades] +
                      [p["id"] for p in self.pos] + [0])
        p = dict(id=nid, stock=stock, symbol=name, secid=opt["secid"],
                 setup="PDH BREAK" if opt["side"] == "CE" else "PDL BREAK",
                 entry_date=str(now().date()), entry_time=f"{now():%H:%M:%S}",
                 fill=fill, qty=qty, sl=round(fill - SL_RS / qty, 2),
                 t1p=round(fill + T1_RS / qty, 2),
                 t2=round(fill + T2_RS / qty, 2),
                 t3=round(fill + T3_RS / qty, 2),
                 t4=round(fill + T4_RS / qty, 2),
                 days=0, ltp=price, best=price, worst=price,
                 best_time=f"{now():%H:%M:%S}")
        self.pos.append(p)
        log(f"MCX BUY {name} {qty} @ {fill} (value Rs {fill * qty:.0f}) "
            f"SL {p['sl']} T1 {p['t1p']} T2 {p['t2']} T3 {p['t3']} T4 {p['t4']}")
        return True

    def manage(self, p, price, t):
        """Returns True if the position was closed."""
        p["ltp"] = price
        if price > p["best"]:
            p["best"], p["best_time"] = price, f"{now():%H:%M:%S}"
        p["worst"] = min(p["worst"], price)
        reason = None
        if p["entry_date"] < str(now().date()):
            reason = "OLD POSITION"
        elif price <= p["sl"]:
            reason = "TRAIL STOP" if p["sl"] > p["fill"] else "STOP LOSS"
        elif price >= p["t4"]:
            reason = "T4 TARGET"
        elif t >= SQUARE_OFF:
            reason = "11:25 EXIT"
        if reason:
            self.sell(p, price, reason)
            return True
        if p["best"] >= p["t1p"]:
            trail = TRAIL3_RS if p["best"] >= p["t3"] else (TRAIL2_RS if p["best"] >= p["t2"] else TRAIL_RS)
            new = round(p["best"] - trail / p["qty"], 2)
            if new > p["sl"]:
                if p["sl"] <= p["fill"]:
                    log(f"{p['symbol']} T1 reached, trailing on. SL {new}")
                p["sl"] = new
        return False

    def sell(self, p, price, reason):
        px = round(price * (1 - SLIP), 2)
        gross = (px - p["fill"]) * p["qty"]
        net = gross - CHARGES
        self.trades.append(dict(
            trade_id=p["id"], stock=p["stock"], symbol=p["symbol"],
            entry_date=p["entry_date"], entry_time=p["entry_time"],
            entry_price=p["fill"], qty=p["qty"],
            exit_date=str(now().date()), exit_time=f"{now():%H:%M:%S}",
            exit_price=px, exit_reason=reason, gross_pnl=round(gross, 2),
            costs=CHARGES, net_pnl=round(net, 2),
            r_multiple=round(net / SL_RS, 2),
            best=p["best"], worst=p["worst"],
            mfe_pct=round(p["best"] / p["fill"] - 1, 4),
            mae_pct=round(p["worst"] / p["fill"] - 1, 4),
            best_time=p["best_time"]))
        self.pos.remove(p)
        log(f"MCX SELL {p['symbol']} @ {px} [{reason}] net Rs {net:.0f}")

    def write(self):
        mv = sum(p["ltp"] * p["qty"] for p in self.pos)
        row = dict(date=str(now().date()), cash=round(self.cash(), 2),
                   invested_at_cost=round(self.used(), 2),
                   open_positions=len(self.pos), market_value=round(mv, 2),
                   equity=round(self.cash() + mv, 2),
                   realized_pnl_total=round(self.realized(), 2),
                   closed_trades=len(self.trades),
                   pending_orders=len(self.watch))
        self.account = [a for a in self.account if a["date"] != row["date"]]
        self.account.append(row)
        save("mcx_opt_positions.csv", self.pos)
        save("mcx_opt_trades.csv", self.trades)
        save("mcx_opt_pending.csv", self.watch)
        save("mcx_opt_account.csv", self.account)


# ---------- ONE PASS ----------
def step(book, px, t, ids, options, lv, up, down):
    """exits, then entries. px: {secid: price}. Returns True if something was bought or sold."""
    event = False
    for p in list(book.pos):
        if px.get(p["secid"], 0) > 0:
            event |= book.manage(p, px[p["secid"]], t)
    book.watch = []
    for c in ids:
        spot = px.get(ids[c])
        if not spot or c not in lv or book.traded_today(c) or t >= LAST_ENTRY:
            continue
        high, low = lv[c]
        side = None
        if spot <= high:
            up.add(c)
        elif c in up:
            if spot <= high * (1 + MAX_CHASE):
                side = "CE"
            else:
                up.discard(c)
        if spot >= low:
            down.add(c)
        elif c in down:
            if spot >= low * (1 - MAX_CHASE):
                side = "PE"
            else:
                down.discard(c)
        if side and not book.can_try(c):
            side = None
        if side:
            opt = min((o for o in options[c] if o["side"] == side),
                      key=lambda o: abs(o["strike"] - spot))
            try:
                time.sleep(1.2)
                price = fresh_price(opt, spot)
            except Exception as e:
                print("option price error:", e, flush=True)
                price = 0
            if price > 0 and book.buy(c, opt, price):
                event = True
                continue
        for ok, tag, level in ((c in up, "CE above PDH", high),
                               (c in down, "PE below PDL", low)):
            if abs(spot / level - 1) > NEAR:
                continue
            book.watch.append(dict(
                symbol=c, setup=tag if ok else tag + " (no chase)",
                entry=level, sl="-", t1="-", t2="-",
                qty=options[c][0]["lot"] * LOTS, ltp=spot))
    return event


def main():
    stop_at = os.getenv("STOP_AT")
    stop_at = dt.time.fromisoformat(stop_at) if stop_at else None
    if now().weekday() >= 5 or now().time() >= END:
        log("MCX closed. Exit.")
        return
    if stop_at and now().time() >= stop_at:
        log("Past STOP_AT, the next job takes over.")
        return

    ids, options = load_contracts()
    lv = get_levels(ids)
    ids = {c: i for c, i in ids.items() if c in lv}

    book = Book()
    book.write()
    base.sync()
    while now().time() < START:
        time.sleep(5)
    log("MCX options watcher started")

    up, down = set(), set()
    last_sync = last_beat = time.time()
    fails = 0
    while True:
        t = now().time()
        if stop_at and t >= stop_at:
            log("Handing over to next job")
            break
        if t >= END:
            break
        try:
            px = quotes(list(ids.values()) + [p["secid"] for p in book.pos])
            fails = 0
        except Exception as e:
            fails += 1
            print("price error:", e, flush=True)
            if fails >= 30:
                log("Dhan prices failing continuously. Stopping.")
                base.sync()
                raise
            time.sleep(10)
            continue
        event = step(book, px, t, ids, options, lv, up, down)
        book.write()
        if time.time() - last_beat >= 300:
            last_beat = time.time()
            print(f"[{now():%H:%M}] " + " | ".join(f"{c} {px.get(i, 0):g} (PDH {lv[c][0]:g}, PDL {lv[c][1]:g})"
                                                   for c, i in ids.items()) +
                  f" | open {len(book.pos)}", flush=True)
        if event or time.time() - last_sync >= SYNC_EVERY:
            base.sync()
            last_sync = time.time()
        if t >= SQUARE_OFF and not book.pos:
            break
        time.sleep(POLL)

    book.write()
    base.sync()
    log(f"Done. Total realised net Rs {book.realized():.0f}")


if __name__ == "__main__":
    main()

"""ORB (opening range breakout / breakdown) on stock OPTIONS, Rs 1 lakh - LIVE PAPER (no real orders).
Stocks: the same F&O stocks as the PDH options strategies.
  RANGE : high and low of the 5-minute candles from 9:15 to 9:45. Trades start after 9:45.
  ENTRY : a 5-minute candle must CLOSE outside the range, and the candle must show that the side
          is in control:
            breakout  (buy CALL): green candle, body >= 60% of the candle, close in the top 25% of the
                                  candle (small upper wick), volume >= 1.2 x the median range candle.
            breakdown (buy PUT) : red candle, body >= 60%, close in the bottom 25% (small lower wick),
                                  volume >= 1.2 x the median range candle.
          A weak candle is skipped and logged. The stock can try again only after a candle closes back
          inside the range and then breaks out again.
  Not chased: the candle close must be within 0.6% of the range edge, and the live price must still be
  outside the range when the order is placed.
  OPTION: ATM strike, nearest expiry (not expiry day). Price guard against stale quotes.
  MONEY (same as PDH Options 1L): capital Rs 1,00,000 | 1 lot | max 3 open | one lot costs at most Rs 30,000
          stop loss Rs 500 | T1 +Rs 500 starts the trail (Rs 250 below the best) | T2 +Rs 1,000 exit
          square off 15:15 | last entry 14:45
  Every candle that closed outside the range is written to orb_signals.csv with its numbers (taken or
  rejected), so the rules can be tuned from real data.
Files: orb_positions.csv orb_trades.csv orb_pending.csv orb_account.csv orb_signals.csv"""
import os, csv, io, time, statistics, datetime as dt
import requests
import pdh_paper as base          # reuses stocks list, Dhan calls, sync
from pdh_paper import now, log, load, save, post, IST

base.EXTRA_FILES.append("orb_signals.csv")

# ---------- SETTINGS ----------
SYMBOLS = base.SYMBOLS            # all F&O stocks, built in pdh_paper.py
NEAR = base.NEAR
CAPITAL = 100000
LOTS = 1
MAX_OPEN = 3
MAX_LOT_VALUE = 30000
SL_RS = 500
T1_RS = 500
T2_RS = 1000
TRAIL_RS = 250
SLIP = 0.003
CHARGES = 60
BAR_MIN = 5
RANGE_START = dt.time(9, 15)
RANGE_END = dt.time(9, 45)
BODY_MIN = 0.60                   # candle body as a share of the whole candle
CLOSE_LOC = 0.75                  # close must sit in the top (bottom) 25% of the candle
VOL_MULT = 1.2                    # candle volume vs the median volume of the range candles
MAX_EXT = 0.006                   # candle close at most 0.6% beyond the range edge
MIN_RANGE = 0.003                 # skip a stock whose range is under 0.3% of price
MAX_RANGE = 0.03                  # ... or over 3%
BAR_DELAY = 8                     # seconds to wait after a candle ends before reading it
CALL_GAP = 0.25                   # seconds between candle requests (Dhan limit about 5 per second)
POLL = 10
SYNC_EVERY = 2 * 60
LAST_ENTRY = dt.time(14, 45)
SQUARE_OFF = dt.time(15, 15)

base.COLS = COLS = {
    "orb_positions.csv": ["id", "stock", "symbol", "secid", "setup",
                          "entry_date", "entry_time", "fill", "qty", "sl",
                          "t1p", "t2", "days", "ltp", "best", "worst",
                          "best_time"],
    "orb_trades.csv": ["trade_id", "stock", "symbol", "entry_date",
                       "entry_time", "entry_price", "qty", "exit_date",
                       "exit_time", "exit_price", "exit_reason",
                       "gross_pnl", "costs", "net_pnl", "r_multiple",
                       "best", "worst", "mfe_pct", "mae_pct", "best_time"],
    "orb_pending.csv": ["symbol", "setup", "entry", "sl", "t1", "t2",
                        "qty", "ltp"],
    "orb_account.csv": base.COLS["pdh_account.csv"],
}
SIGNAL_COLS = ["date", "bar_start", "stock", "side", "open", "high", "low", "close", "volume",
               "range_high", "range_low", "body", "close_pos", "vol_x", "ext_pct", "result", "reason"]


# ---------- CONTRACTS AND PRICES ----------
def load_options():
    today = str(now().date())
    out = {s: [] for s in SYMBOLS}
    for r in csv.DictReader(io.StringIO(base.master_text())):
        if (r.get("SEM_EXM_EXCH_ID") != "NSE"
                or r.get("SEM_INSTRUMENT_NAME") != "OPTSTK"):
            continue
        parts = r["SEM_TRADING_SYMBOL"].split("-")
        s = "-".join(parts[:-3]) if len(parts) >= 4 else parts[0]
        exp = r["SEM_EXPIRY_DATE"][:10]
        if s in out and exp > today:
            out[s].append(dict(
                secid=int(r["SEM_SMST_SECURITY_ID"]), expiry=exp,
                strike=float(r["SEM_STRIKE_PRICE"]),
                side=r["SEM_OPTION_TYPE"],
                lot=int(float(r["SEM_LOT_UNITS"]))))
    res = {}
    for s, rows in out.items():
        if not rows:
            print(f"{s}: no options found. Skipped.", flush=True)
            continue
        near = min(r["expiry"] for r in rows)
        res[s] = [r for r in rows if r["expiry"] == near]
    log(f"Options loaded for {len(res)} stocks")
    return res


def quotes(eq_ids, opt_ids):
    body = {}
    if eq_ids:
        body["NSE_EQ"] = list(eq_ids)
    if opt_ids:
        body["NSE_FNO"] = list(opt_ids)
    data = post("/marketfeed/ohlc", body)["data"]
    return {int(k): float(v["last_price"])
            for seg in data.values() for k, v in seg.items()}


def fresh_price(opt, spot):
    """Option price only if it has traded today, sits inside today's range and is not below intrinsic."""
    data = post("/marketfeed/ohlc", {"NSE_FNO": [opt["secid"]]})["data"]
    v = {int(k): x for seg in data.values() for k, x in seg.items()}.get(opt["secid"])
    if not v:
        return 0
    ltp = float(v["last_price"])
    o = v.get("ohlc") or {}
    if float(o.get("open", 0) or 0) <= 0 or float(o.get("high", 0) or 0) <= 0:
        print(f"  {opt['strike']:g} {opt['side']}: no trade today, price {ltp} ignored", flush=True)
        return 0
    day_low = float(o.get("low", 0) or 0)
    day_high = float(o.get("high", 0) or 0)
    if day_low > 0 and not (day_low * 0.99 <= ltp <= day_high * 1.01):
        print(f"  {opt['strike']:g} {opt['side']}: price {ltp} outside today's range {day_low}-{day_high}, stale, ignored", flush=True)
        return 0
    intrinsic = max(0.0, spot - opt["strike"]) if opt["side"] == "CE" else max(0.0, opt["strike"] - spot)
    if ltp < 0.8 * intrinsic:
        print(f"  {opt['strike']:g} {opt['side']}: price {ltp} is below intrinsic {intrinsic:.2f}, ignored", flush=True)
        return 0
    return ltp


# ---------- CANDLES ----------
def fetch_bars(sec_id, today):
    """5-minute candles of the stock for today: list of dicts (start is a naive IST datetime)."""
    d = post("/charts/intraday", {
        "securityId": str(int(sec_id)), "exchangeSegment": "NSE_EQ", "instrument": "EQUITY",
        "interval": str(BAR_MIN), "oi": False,
        "fromDate": f"{today} 09:15:00", "toDate": f"{today} 15:30:00"})
    ts = d.get("timestamp") or []
    if not ts:
        return []
    n = len(ts)
    vols = d.get("volume") or [0] * n
    out = []
    for i in range(n):
        out.append(dict(
            start=dt.datetime.fromtimestamp(float(ts[i]), IST).replace(tzinfo=None),
            open=float(d["open"][i]), high=float(d["high"][i]),
            low=float(d["low"][i]), close=float(d["close"][i]),
            vol=float(vols[i] or 0)))
    return out


def last_bar_start(n):
    """start of the most recent candle that has finished (n: naive IST datetime)"""
    t = n - dt.timedelta(seconds=BAR_DELAY)
    floor = t.replace(minute=t.minute - t.minute % BAR_MIN, second=0, microsecond=0)
    return floor - dt.timedelta(minutes=BAR_MIN)


def judge(c, side, vmed):
    """Who controls this candle? -> (ok, reason, numbers)"""
    rng = c["high"] - c["low"]
    if rng <= 0:
        return False, "flat candle", dict(body=0, loc=0, vol_x=0)
    body = abs(c["close"] - c["open"]) / rng
    if side == "CE":
        loc = (c["close"] - c["low"]) / rng
        right_colour = c["close"] > c["open"]
    else:
        loc = (c["high"] - c["close"]) / rng
        right_colour = c["close"] < c["open"]
    vx = c["vol"] / vmed if vmed > 0 else 0.0
    m = dict(body=round(body, 2), loc=round(loc, 2), vol_x=round(vx, 2))
    why = []
    if not right_colour:
        why.append("wrong colour")
    if body < BODY_MIN:
        why.append(f"body {body:.2f} < {BODY_MIN}")
    if loc < CLOSE_LOC:
        why.append(f"close position {loc:.2f} < {CLOSE_LOC}")
    if vmed > 0 and vx < VOL_MULT:
        why.append(f"volume {vx:.2f}x < {VOL_MULT}x")
    return (not why), ", ".join(why), m


def add_signal(row):
    new = not os.path.exists("orb_signals.csv")
    with open("orb_signals.csv", "a", newline="") as f:
        w = csv.DictWriter(f, fieldnames=SIGNAL_COLS)
        if new:
            w.writeheader()
        w.writerow({k: row.get(k, "") for k in SIGNAL_COLS})


# ---------- BOOK ----------
class Book:
    def __init__(self):
        self.pos = load("orb_positions.csv")
        for p in self.pos:
            for k in ("fill", "sl", "t1p", "t2", "ltp", "best"):
                p[k] = float(p[k])
            p["worst"] = float(p.get("worst") or p["ltp"])
            p["best_time"] = p.get("best_time") or ""
            for k in ("id", "qty", "secid"):
                p[k] = int(p[k])
        self.trades = load("orb_trades.csv")
        self.account = load("orb_account.csv")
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

    def buy(self, stock, opt, price, setup):
        fill = round(price * (1 + SLIP), 2)
        qty = opt["lot"] * LOTS
        if fill * qty > MAX_LOT_VALUE:
            if stock not in self.blocked:
                log(f"{stock} skipped, 1 lot costs Rs {fill * qty:.0f} (limit Rs {MAX_LOT_VALUE})")
            self.blocked[stock] = float("inf")
            return False
        if fill * qty > self.cash():
            if stock not in self.blocked:
                log(f"{stock} skipped, not enough cash")
            self.blocked[stock] = self.cash()
            return False
        self.blocked.pop(stock, None)
        name = f"{stock} {opt['strike']:g} {opt['side']}"
        nid = 1 + max([int(t["trade_id"]) for t in self.trades] +
                      [p["id"] for p in self.pos] + [0])
        p = dict(id=nid, stock=stock, symbol=name, secid=opt["secid"], setup=setup,
                 entry_date=str(now().date()), entry_time=f"{now():%H:%M:%S}",
                 fill=fill, qty=qty, sl=round(fill - SL_RS / qty, 2),
                 t1p=round(fill + T1_RS / qty, 2),
                 t2=round(fill + T2_RS / qty, 2),
                 days=0, ltp=price, best=price, worst=price,
                 best_time=f"{now():%H:%M:%S}")
        self.pos.append(p)
        log(f"BUY {name} {qty} @ {fill} (value Rs {fill * qty:.0f}) [{setup}] "
            f"SL {p['sl']} T1 {p['t1p']} T2 {p['t2']}")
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
        elif price >= p["t2"]:
            reason = "T2 TARGET"
        elif t >= SQUARE_OFF:
            reason = "3:15 EXIT"
        if reason:
            self.sell(p, price, reason)
            return True
        if price >= p["t1p"] or p["best"] >= p["t1p"]:
            new = round(p["best"] - TRAIL_RS / p["qty"], 2)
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
        log(f"SELL {p['symbol']} @ {px} [{reason}] net Rs {net:.0f}")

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
        save("orb_positions.csv", self.pos)
        save("orb_trades.csv", self.trades)
        save("orb_pending.csv", self.watch)
        save("orb_account.csv", self.account)


# ---------- OPENING RANGES ----------
def build_ranges(ids, today, tick):
    """-> rng {stock: (high, low, median range volume)}, armed_up, armed_dn, last finished candle start.
    Works at any time after 9:45, so a restarted job simply rebuilds the state from today's candles."""
    rng, up, dn = {}, set(), set()
    naive_now = now().replace(tzinfo=None)
    done = last_bar_start(naive_now)
    skipped = {"no data": 0, "range too small": 0, "range too wide": 0}
    for i, s in enumerate(list(SYMBOLS)):
        if i and i % 20 == 0:
            tick()
        try:
            bars = fetch_bars(ids[s], today)
        except Exception as e:
            if "HTTP 401" in str(e) or "HTTP 403" in str(e):
                raise
            skipped["no data"] += 1
            time.sleep(CALL_GAP)
            continue
        time.sleep(CALL_GAP)
        rb = [b for b in bars if RANGE_START <= b["start"].time() < RANGE_END]
        if len(rb) < 4:
            skipped["no data"] += 1
            continue
        hi = max(b["high"] for b in rb)
        lo = min(b["low"] for b in rb)
        width = hi / lo - 1
        if width < MIN_RANGE:
            skipped["range too small"] += 1
            continue
        if width > MAX_RANGE:
            skipped["range too wide"] += 1
            continue
        rng[s] = (hi, lo, statistics.median(b["vol"] for b in rb))
        after = [b for b in bars if b["start"].time() >= RANGE_END and b["start"] <= done]
        last = after[-1]["close"] if after else None
        if last is None or last <= hi:
            up.add(s)
        if last is None or last >= lo:
            dn.add(s)
    log(f"Opening ranges ready for {len(rng)} of {len(SYMBOLS)} stocks. Skipped: {skipped}")
    return rng, up, dn, done


# ---------- MAIN ----------
def main():
    stop_at = os.getenv("STOP_AT")
    stop_at = dt.time.fromisoformat(stop_at) if stop_at else None
    if now().weekday() >= 5 or now().time() >= dt.time(15, 30):
        log("Market closed. Exit.")
        return
    if stop_at and now().time() >= stop_at:
        log("Past STOP_AT, the next job takes over.")
        return

    base.setup_symbols()
    ids = base.security_ids()
    options = load_options()
    SYMBOLS[:] = [s for s in SYMBOLS if s in options]

    book = Book()
    book.write()
    base.sync()
    today = str(now().date())

    def tick():
        """keep open trades managed while the long setup loops run"""
        if not book.pos:
            return
        try:
            px = quotes([], [p["secid"] for p in book.pos])
            for p in list(book.pos):
                if px.get(p["secid"], 0) > 0:
                    book.manage(p, px[p["secid"]], now().time())
            book.write()
        except Exception as e:
            print("tick error:", e, flush=True)

    wait_until = dt.datetime.combine(now().date(), RANGE_END) + dt.timedelta(seconds=BAR_DELAY + 2)
    while now().replace(tzinfo=None) < wait_until:
        if stop_at and now().time() >= stop_at:
            log("Handing over to next job")
            base.sync()
            return
        tick()
        time.sleep(POLL)
    log("Opening range complete, reading candles")
    rng, armed_up, armed_dn, processed = build_ranges(ids, today, tick)
    if not rng:
        raise RuntimeError("No opening ranges could be built")
    log("ORB watcher started")

    todo, todo_bar, tries = set(), None, 0
    touched = set()
    last_sync = last_beat = time.time()
    fails = 0
    n_eval = n_taken = 0
    while True:
        t = now().time()
        if stop_at and t >= stop_at:
            log("Handing over to next job")
            break
        if t >= dt.time(15, 30) and not book.pos:
            break
        try:
            px = quotes([ids[s] for s in rng], [p["secid"] for p in book.pos])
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

        event = False
        for p in list(book.pos):                                   # exits
            if px.get(p["secid"], 0) > 0:
                event |= book.manage(p, px[p["secid"]], t)
        if t >= dt.time(15, 30):
            break

        spot = {s: px.get(ids[s], 0) for s in rng}
        for s, (hi, lo, _) in rng.items():                         # who has been outside the range
            if spot[s] > hi or (spot[s] and spot[s] < lo):
                touched.add(s)

        bar = last_bar_start(now().replace(tzinfo=None))
        if bar > processed and not todo:                           # a new candle has finished
            processed, todo_bar, tries = bar, bar, 0
            todo = set(touched)
            touched = set()
            for s in rng:                                          # back inside the range: arm again
                if s not in todo and rng[s][1] <= spot[s] <= rng[s][0]:
                    armed_up.add(s)
                    armed_dn.add(s)
        if todo and todo_bar is not None:
            tries += 1
            for s in list(todo):
                try:
                    bars = fetch_bars(ids[s], today)
                except Exception as e:
                    if "HTTP 401" in str(e) or "HTTP 403" in str(e):
                        raise
                    continue
                finally:
                    time.sleep(CALL_GAP)
                c = next((b for b in bars if b["start"] == todo_bar), None)
                if c is None:
                    continue                                       # not published yet, retry next loop
                todo.discard(s)
                hi, lo, vmed = rng[s]
                for side in ("CE", "PE"):
                    if side == "CE":
                        outside, edge, armed = c["close"] > hi, hi, armed_up
                        ext = c["close"] / hi - 1
                    else:
                        outside, edge, armed = c["close"] < lo, lo, armed_dn
                        ext = lo / c["close"] - 1
                    if not outside:
                        armed.add(s)                               # closed inside: ready for a new break
                        continue
                    if s not in armed:
                        continue                                   # same break as before, already judged
                    armed.discard(s)
                    n_eval += 1
                    ok, why, m = judge(c, side, vmed)
                    result = "REJECT"
                    if ok and ext > MAX_EXT:
                        ok, why = False, f"already {ext * 100:.2f}% beyond the range edge"
                    if ok:
                        live = spot.get(s, 0)
                        beyond = live > hi if side == "CE" else (0 < live < lo)
                        if t >= LAST_ENTRY:
                            ok, why = False, "after the last entry time"
                        elif book.traded_today(s):
                            ok, why = False, "already traded today"
                        elif len(book.pos) >= MAX_OPEN:
                            ok, why = False, "3 positions already open"
                        elif not book.can_try(s):
                            ok, why = False, "no cash / lot too big"
                        elif not beyond:
                            ok, why = False, f"price {live} is back inside the range"
                    if ok:
                        opt = min((o for o in options[s] if o["side"] == side),
                                  key=lambda o: abs(o["strike"] - live))
                        try:
                            time.sleep(1.2)
                            price = fresh_price(opt, live)
                        except Exception as e:
                            print("option price error:", e, flush=True)
                            price = 0
                        setup = "ORB BREAKOUT" if side == "CE" else "ORB BREAKDOWN"
                        if price > 0 and book.buy(s, opt, price, setup):
                            result, why = "TAKEN", ""
                            n_taken += 1
                            event = True
                        else:
                            why = "no fresh option price or no cash"
                    add_signal(dict(
                        date=today, bar_start=f"{todo_bar:%H:%M}", stock=s, side=side,
                        open=c["open"], high=c["high"], low=c["low"], close=c["close"],
                        volume=int(c["vol"]), range_high=hi, range_low=lo,
                        body=m["body"], close_pos=m["loc"], vol_x=m["vol_x"],
                        ext_pct=round(ext * 100, 2), result=result, reason=why))
                    log(f"ORB {s} {'breakout' if side == 'CE' else 'breakdown'} candle {todo_bar:%H:%M} "
                        f"close {c['close']} (range {lo}-{hi}): body {m['body']} pos {m['loc']} "
                        f"vol {m['vol_x']}x -> {result} {why}")
            if todo and tries >= 8:                                # candle never appeared, give up
                print(f"candle {todo_bar:%H:%M} missing for {sorted(todo)}, skipped", flush=True)
                todo = set()
            if not todo:
                todo_bar = None

        book.watch = []                                            # dashboard waiting list
        for s, (hi, lo, _) in rng.items():
            sp = spot[s]
            if not sp or book.traded_today(s):
                continue
            for armed, tag, level in ((armed_up, "CE above ORH", hi), (armed_dn, "PE below ORL", lo)):
                if s in armed and abs(sp / level - 1) <= NEAR:
                    book.watch.append(dict(
                        symbol=s, setup=tag, entry=level, sl="-", t1="-", t2="-",
                        qty=options[s][0]["lot"] * LOTS, ltp=sp))

        book.write()
        if time.time() - last_beat >= 300:
            last_beat = time.time()
            print(f"[{now():%H:%M}] ranges {len(rng)} | candles judged {n_eval} | taken {n_taken} | "
                  f"open {len(book.pos)} | near trigger {len(book.watch)}", flush=True)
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

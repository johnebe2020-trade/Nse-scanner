"""PDH/PDL breakout on stock OPTIONS, Rs 1 lakh version - LIVE PAPER (no real orders).
Same rules, stops and targets as pdh_options.py, but with a small account:
  capital Rs 1,00,000 | 1 lot only | max 3 open positions | one lot must cost at most Rs 37,500
  (a stock whose 1 lot costs more is skipped for the day) | own files pdh1l_*.csv
  DAILY TARGET: when the day's net profit (closed + open, after slippage and charges) reaches
  Rs 3,000, no new trade is taken for the rest of the day. Trades already open are NOT closed:
  they keep their stop loss / trail and exit at the stop, at T2, or at 3:15.
  Entry price guard: an option price is used only if the contract has traded today, the price lies
  inside today's low-high range, and it is not below intrinsic value (stale quotes are ignored)."""
import os, csv, io, time, datetime as dt
import requests
import pdh_paper as base          # reuses stocks list, Dhan calls, sync
from pdh_paper import now, log, load, save, post
base.EXTRA_FILES.append("pdh1l_halt.txt")      # remembers that the daily target was hit
base.EXTRA_FILES.append("pdh1l_levels.json")   # own levels file (was shared with PDH Options = git conflict)

# ---------- SETTINGS ----------
SYMBOLS = base.SYMBOLS            # all F&O stocks, built in pdh_paper.py
NEAR = base.NEAR
CAPITAL = 100000
LOTS = 1
MAX_OPEN = 3                      # max open positions at a time
MAX_LOT_VALUE = 37500             # 1 lot (premium x lot size) must cost at most this (was 30000, ITM costs more)
DAILY_TARGET = 3000               # net Rs for the day, then no new trades (open ones keep running)
LIFT_HALT = False                 # True = resume trading if the day falls back below the target with nothing open
SL_RS = 500                       # first stop: loss in rupees
T1_RS = 500                       # trailing starts here
T2_RS = 1000                      # full exit here
TRAIL_RS = 250                    # stop stays this far below best profit
MAX_CHASE = 0.003
ITM_STEPS = 1                     # strike: ATM moved this many steps in the money (CE lower, PE higher)
SLIP = 0.003                      # 0.3% of premium each side
CHARGES = 60                      # approx rupees per round trip
POLL = 8
SYNC_EVERY = 2 * 60
START = dt.time(9, 20)
LAST_ENTRY = dt.time(14, 45)
ENTRY_FROM = dt.time(9, 20)
SQUARE_OFF = dt.time(15, 15)

base.COLS = COLS = {
    "pdh1l_positions.csv": ["id", "stock", "symbol", "secid", "setup",
                              "entry_date", "entry_time", "fill", "qty", "sl",
                              "t1p", "t2", "days", "ltp", "best", "worst",
                              "best_time"],
    "pdh1l_trades.csv": ["trade_id", "stock", "symbol", "entry_date",
                           "entry_time", "entry_price", "qty", "exit_date",
                           "exit_time", "exit_price", "exit_reason",
                           "gross_pnl", "costs", "net_pnl", "r_multiple",
                           "best", "worst", "mfe_pct", "mae_pct", "best_time"],
    "pdh1l_pending.csv": ["symbol", "setup", "entry", "sl", "t1", "t2",
                            "qty", "ltp"],
    "pdh1l_account.csv": base.COLS["pdh_account.csv"],
}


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


def pick_option(rows, side, spot):
    """ATM strike, then ITM_STEPS strikes in the money (CE: lower strike, PE: higher strike)."""
    strikes = sorted({o["strike"] for o in rows if o["side"] == side})
    atm = min(range(len(strikes)), key=lambda i: abs(strikes[i] - spot))
    i = atm - ITM_STEPS if side == "CE" else atm + ITM_STEPS
    i = max(0, min(len(strikes) - 1, i))
    return next(o for o in rows if o["side"] == side and o["strike"] == strikes[i])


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


class Book:
    def __init__(self):
        self.pos = load("pdh1l_positions.csv")
        for p in self.pos:
            for k in ("fill", "sl", "t1p", "t2", "ltp", "best"):
                p[k] = float(p[k])
            p["worst"] = float(p.get("worst") or p["ltp"])    # old rows had no worst
            p["best_time"] = p.get("best_time") or ""
            for k in ("id", "qty", "secid"):
                p[k] = int(p[k])
        self.trades = load("pdh1l_trades.csv")
        self.account = load("pdh1l_account.csv")
        self.watch = []
        self.blocked = {}      # stock -> cash when it was skipped
        d = str(now().date())
        marker = open("pdh1l_halt.txt").read().strip() if os.path.exists("pdh1l_halt.txt") else ""
        self.halted = (marker == d) or any(
            t["exit_date"] == d and t["exit_reason"] == "DAILY TARGET" for t in self.trades)

    def realized(self):
        return sum(float(t["net_pnl"]) for t in self.trades)

    def used(self):
        return sum(p["fill"] * p["qty"] for p in self.pos)

    def cash(self):
        return CAPITAL + self.realized() - self.used()

    def day_net(self):
        """today's profit after slippage and charges: closed trades + open trades marked at exit price"""
        d = str(now().date())
        closed = sum(float(t["net_pnl"]) for t in self.trades if t["exit_date"] == d)
        open_ = sum((p["ltp"] * (1 - SLIP) - p["fill"]) * p["qty"] - CHARGES for p in self.pos)
        return closed + open_

    def check_daily_target(self):
        """Target hit -> no new entries, open trades keep running. If the open trades then fall back
        and the day ends flat below the target, trading resumes. True when something changed."""
        d = str(now().date())
        if self.halted:
            old_style = any(t["exit_date"] == d and t["exit_reason"] == "DAILY TARGET" for t in self.trades)
            if LIFT_HALT and not self.pos and not old_style and self.day_net() < DAILY_TARGET:
                self.halted = False
                if os.path.exists("pdh1l_halt.txt"):
                    os.remove("pdh1l_halt.txt")
                log(f"Target not secured (day net Rs {self.day_net():.0f}). Trading resumes.")
                return True
            return False
        if self.day_net() < DAILY_TARGET:
            return False
        net = self.day_net()
        self.halted = True
        with open("pdh1l_halt.txt", "w") as f:
            f.write(str(now().date()))
        log(f"DAILY TARGET reached (net about Rs {net:.0f}). No new trades today. "
            f"{len(self.pos)} open trade(s) keep running to stop loss or T2.")
        return True

    def traded_today(self, stock):
        d = str(now().date())
        return any(r["stock"] == stock and r["entry_date"] == d
                   for r in self.pos + self.trades)

    def can_try(self, stock):
        return stock not in self.blocked or self.cash() > self.blocked[stock] + 1

    def buy(self, stock, opt, price):
        fill = round(price * (1 + SLIP), 2)
        qty = opt["lot"] * LOTS
        if fill * qty > MAX_LOT_VALUE:
            if stock not in self.blocked:
                log(f"{stock} skipped, 1 lot costs Rs {fill * qty:.0f} (limit Rs {MAX_LOT_VALUE})")
            self.blocked[stock] = float("inf")          # too big for this account, no retry today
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
        p = dict(id=nid, stock=stock, symbol=name, secid=opt["secid"],
                 setup="PDH BREAK" if opt["side"] == "CE" else "PDL BREAK",
                 entry_date=str(now().date()), entry_time=f"{now():%H:%M:%S}",
                 fill=fill, qty=qty, sl=round(fill - SL_RS / qty, 2),
                 t1p=round(fill + T1_RS / qty, 2),
                 t2=round(fill + T2_RS / qty, 2),
                 days=0, ltp=price, best=price, worst=price,
                 best_time=f"{now():%H:%M:%S}")
        self.pos.append(p)
        log(f"BUY {name} {qty} @ {fill} (value Rs {fill * qty:.0f}) "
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
        save("pdh1l_positions.csv", self.pos)
        save("pdh1l_trades.csv", self.trades)
        save("pdh1l_pending.csv", self.watch)
        save("pdh1l_account.csv", self.account)


OPEN_GATE = True                  # skip a stock for the day if its OPEN is already beyond PDH/PDL (gap trap)
OPEN_SKIP = {}
_OPEN_DONE = [False]


def load_open_skip(ids, lv, call):
    if _OPEN_DONE[0] or not OPEN_GATE:
        return
    try:
        data = call("/marketfeed/ohlc", {"NSE_EQ": [ids[s] for s in SYMBOLS]})["data"]
        opens = {int(k): float((v.get("ohlc") or {}).get("open", 0) or 0)
                 for seg in data.values() for k, v in seg.items()}
    except Exception as e:
        print("open gate: could not read day open, will retry:", e, flush=True)
        return
    _OPEN_DONE[0] = True
    for s in SYMBOLS:
        op = opens.get(ids[s], 0)
        high, low = lv[s]
        if op > high:
            OPEN_SKIP[s] = f"opened {op} above PDH {high}"
        elif 0 < op < low:
            OPEN_SKIP[s] = f"opened {op} below PDL {low}"
    log(f"Open gate: {len(OPEN_SKIP)} stocks skipped today (opened beyond PDH/PDL)")
    for s, why in sorted(OPEN_SKIP.items()):
        print("  OPEN-SKIP", s, why, flush=True)
      

def main():
    stop_at = os.getenv("STOP_AT")
    stop_at = dt.time.fromisoformat(stop_at) if stop_at else None
    if now().weekday() >= 5 or now().time() >= dt.time(15, 30):
        log("Market closed. Exit.")
        return

    base.setup_symbols()
    ids = base.security_ids()
    options = load_options()
    SYMBOLS[:] = [s for s in SYMBOLS if s in options]
    lv = base.get_levels(ids, "pdh1l_levels.json")

    book = Book()
    book.write()
    base.sync()
    while now().time() < START:
        time.sleep(5)
    log("Options watcher started")

    up, down = set(), set()      # stocks ready for a fresh break
    last_sync = last_beat = time.time()
    fails = 0
    while True:
        t = now().time()
        if stop_at and t >= stop_at:
            log("Handing over to next job")
            break
        if t >= dt.time(15, 30) and not book.pos:
            break
        if book.halted and not book.pos and not book.check_daily_target():
            log("Daily target hit earlier. Nothing more to do today.")
            break
        try:
            px = quotes([ids[s] for s in SYMBOLS],
                        [p["secid"] for p in book.pos])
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
        for p in list(book.pos):                       # exits
            if px.get(p["secid"], 0) > 0:
                event |= book.manage(p, px[p["secid"]], t)
        if t >= dt.time(15, 30):
            break
        event |= book.check_daily_target()

        load_open_skip(ids, lv, post)
        book.watch = []
        for s in SYMBOLS:                              # entries
            spot = px.get(ids[s])
            if not spot or book.traded_today(s) or t >= LAST_ENTRY or t < ENTRY_FROM or book.halted:
                continue
            high, low = lv[s]
            side = None
            if spot <= high:
                up.add(s)
            elif s in up:
                if spot <= high * (1 + MAX_CHASE):
                    side = "CE"
                else:
                    up.discard(s)
            if spot >= low:
                down.add(s)
            elif s in down:
                if spot >= low * (1 - MAX_CHASE):
                    side = "PE"
                else:
                    down.discard(s)
            if side and s in OPEN_SKIP:
                side = None
            if side and (len(book.pos) >= MAX_OPEN or not book.can_try(s)):
            if side and (len(book.pos) >= MAX_OPEN or not book.can_try(s)):
                side = None
            if side:
                opt = pick_option(options[s], side, spot)
                try:
                    time.sleep(1.2)
                    price = fresh_price(opt, spot)
                except Exception as e:
                    print("option price error:", e, flush=True)
                    price = 0
                if price > 0 and book.buy(s, opt, price):
                    event = True
                    continue
            for ok, tag, level in ((s in up, "CE above PDH", high),
                                   (s in down, "PE below PDL", low)):
                if abs(spot / level - 1) > NEAR:
                    continue
                book.watch.append(dict(
                    symbol=s, setup=tag if ok else tag + " (no chase)",
                    entry=level, sl="-", t1="-", t2="-",
                    qty=options[s][0]["lot"] * LOTS, ltp=spot))

        book.write()
        if time.time() - last_beat >= 300:
            last_beat = time.time()
            print(f"[{now():%H:%M}] watching {len(SYMBOLS)} | CE-ready {len(up)} | "
                  f"PE-ready {len(down)} | open {len(book.pos)} | "
                  f"near trigger {len(book.watch)}", flush=True)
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

"""Opening range breakout on MCX CRUDEOIL and NATURALGAS OPTIONS - LIVE PAPER (no real orders).
  ENTRY : BUY CALL when the HMA-Gann trend turns UP (green) on a finished 5-minute futures candle.
          BUY PUT when it turns DOWN (red). No range needed. (Set ENTRY_MODE = "ORB" to go back to
          the 9:15-9:20 range break + trend rule.)
  TREND : HMA-Gann on 5-minute candles (Hull MA of the highs and of the lows, Gann HiLo activator:
          UP when a candle closes above the HMA of highs, DOWN when it closes below the HMA of lows).
          The first trend read after the job starts is only a baseline, entries come from the next turn.
  20 EMA gate: CE only when the 5-minute close is above its 20 EMA, PE only when below. No entry before 9:30.
  Midday block: no new entries between 12:30 and 16:00.
  ATM strike (nearest to the futures price), nearest option expiry. One trade per commodity per day.
  Money rules per trade (rupees, on the whole lot):
     STOP LOSS   : premium falls so the loss is Rs 1000
     T1  +Rs 1000: trailing stop switches on (stop = best profit - Rs 500)
     T2  +Rs 2000: the trail widens (stop = best profit - Rs 750)
     T3  +Rs 3000: the trail widens again (stop = best profit - Rs 1000)
     T4  +Rs 5000: full exit
  Square off at 23:25. Last entry 22:45. Trading starts after the 9:20 range is complete; started later in
  the day, the job rebuilds the range and waits for a fresh break.
Uses prices from Dhan (secrets DHAN_CLIENT_ID, DHAN_TOKEN). Reuses pdh_paper.py for Dhan calls and git sync."""
import os, csv, io, json, time, datetime as dt
import pdh_paper as base
from pdh_paper import now, log, load, save, post, IST

# ---------- SETTINGS ----------
COMMODITIES = ["CRUDEOIL", "NATURALGAS"]
NEAR = base.NEAR
base.EXTRA_FILES.append("mcx_orb_levels.json")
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
POLL = 10
SYNC_EVERY = 2 * 60
ORB_START = dt.time(9, 15)        # opening range window
ORB_END = dt.time(9, 20)
ORB_DELAY = 10                    # seconds after the window ends before reading the candles
EMA_LEN = 20
EMA_SIDE = {}                      # secid -> 1 price above 20 EMA, -1 below, 0 unknown
FIRST_ENTRY = dt.time(9, 30)       # no entries before this
HMA_LEN = 34                      # HMA-Gann length (set it to the length in your indicator)
TREND_DAYS = 5                    # days of 5-minute candles used to warm up the HMA
BAR_MIN = 5
BAR_DELAY = 8
LAST_ENTRY = dt.time(22, 45)
NO_ENTRY_FROM = dt.time(12, 30)    # midday block: no new entries from 12:30 up to 16:00
NO_ENTRY_TO = dt.time(16, 0)
SQUARE_OFF = dt.time(23, 25)
END = dt.time(23, 30)
SEG = "MCX_COMM"
ENTRY_MODE = "HMA_FLIP"           # "HMA_FLIP": buy when the HMA turns green/red. "ORB": range break + trend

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


def opening_range(secid):
    """(high, low) of the futures between ORB_START and ORB_END today, from 1-minute candles."""
    today = now().date()
    d = post("/charts/intraday", {
        "securityId": str(secid), "exchangeSegment": SEG, "instrument": "FUTCOM",
        "interval": "1", "oi": False,
        "fromDate": f"{today} 09:00:00", "toDate": f"{today} 23:59:59"})
    hi, lo, n = 0.0, 1e18, 0
    for t, h, l in zip(d.get("timestamp") or [], d.get("high") or [], d.get("low") or []):
        if ORB_START <= dt.datetime.fromtimestamp(float(t), IST).time() < ORB_END:
            hi, lo, n = max(hi, float(h)), min(lo, float(l)), n + 1
    if n < 3:
        raise RuntimeError(f"opening range candles not available ({n} found)")
    return hi, lo


def get_levels(ids):
    """{commodity: (range high, range low)}, cached per day so the next job starts at once."""
    today = str(now().date())
    old = {}
    if os.path.exists("mcx_orb_levels.json"):
        try:
            with open("mcx_orb_levels.json") as f:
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
            high, low = opening_range(sid)
            out[c] = (high, low)
            log(f"{c} opening range {ORB_START:%H:%M}-{ORB_END:%H:%M}: high {high} low {low}")
        except Exception as e:
            if "HTTP 401" in str(e) or "HTTP 403" in str(e):
                raise
            print(f"{c}: no levels ({e}). Skipped.", flush=True)
        time.sleep(0.4)
    if not out:
        raise RuntimeError("No opening range for any commodity")
    with open("mcx_orb_levels.json", "w") as f:
        json.dump(dict(date=today, levels={k: list(v) for k, v in out.items()}), f)
    return out


# ---------- HMA-GANN TREND ----------
def wma(v, n):
    """weighted moving average; None until n valid values"""
    out = [None] * len(v)
    w = n * (n + 1) / 2
    for i in range(n - 1, len(v)):
        seg = v[i - n + 1:i + 1]
        if any(x is None for x in seg):
            continue
        out[i] = sum((k + 1) * x for k, x in enumerate(seg)) / w
    return out


def hma(v, n):
    """Hull moving average"""
    half, root = max(1, n // 2), max(1, int(round(n ** 0.5)))
    a, b = wma(v, half), wma(v, n)
    raw = [None if x is None or y is None else 2 * x - y for x, y in zip(a, b)]
    return wma(raw, root)


def gann_trend(highs, lows, closes, n=None):
    """HMA-Gann: 1 = up, -1 = down, 0 = not enough candles. Uses the last finished candle."""
    n = n or HMA_LEN
    hi, lo = hma(highs, n), hma(lows, n)
    trend = 0
    for i in range(1, len(closes)):
        if hi[i - 1] is None or lo[i - 1] is None:
            continue
        if closes[i] > hi[i - 1]:
            trend = 1
        elif closes[i] < lo[i - 1]:
            trend = -1
    return trend


def last_bar_start(n):
    """start of the most recent finished 5-minute candle (n: naive IST datetime)"""
    t = n - dt.timedelta(seconds=BAR_DELAY)
    floor = t.replace(minute=t.minute - t.minute % BAR_MIN, second=0, microsecond=0)
    return floor - dt.timedelta(minutes=BAR_MIN)


def ema_side(closes):
    """1 if the last close is above its 20 EMA, -1 if below, 0 if not enough candles"""
    if len(closes) < EMA_LEN:
        return 0
    k = 2 / (EMA_LEN + 1)
    e = sum(closes[:EMA_LEN]) / EMA_LEN
    for x in closes[EMA_LEN:]:
        e = x * k + e * (1 - k)
    return 1 if closes[-1] > e else (-1 if closes[-1] < e else 0)


def fetch_trend(secid):
    """HMA-Gann trend of the futures from finished 5-minute candles"""
    today = now().date()
    d = post("/charts/intraday", {
        "securityId": str(secid), "exchangeSegment": SEG, "instrument": "FUTCOM",
        "interval": str(BAR_MIN), "oi": False,
        "fromDate": f"{today - dt.timedelta(days=TREND_DAYS)} 09:00:00",
        "toDate": f"{today} 23:59:59"})
    cut = now().replace(tzinfo=None) - dt.timedelta(seconds=BAR_DELAY)
    highs, lows, closes = [], [], []
    for t, h, l, c in zip(d.get("timestamp") or [], d.get("high") or [], d.get("low") or [], d.get("close") or []):
        start = dt.datetime.fromtimestamp(float(t), IST).replace(tzinfo=None)
        if start + dt.timedelta(minutes=BAR_MIN) <= cut:          # finished candles only
            highs.append(float(h)); lows.append(float(l)); closes.append(float(c))
    EMA_SIDE[secid] = ema_side(closes)
    return gann_trend(highs, lows, closes), len(closes)


TREND_NAME = {1: "UP", -1: "DOWN", 0: "unknown"}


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
                 setup=(("HMA GREEN" if opt["side"] == "CE" else "HMA RED") if ENTRY_MODE == "HMA_FLIP"
                        else ("ORB BREAKOUT" if opt["side"] == "CE" else "ORB BREAKDOWN")),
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
NOTED = set()


def step(book, px, t, ids, options, lv, up, down, trend, flip=None):
    """exits, then entries. px: {secid: price}, trend: {commodity: 1/-1}. Returns True if something was bought or sold."""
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
        if ENTRY_MODE == "HMA_FLIP":
            side = {1: "CE", -1: "PE"}.get((flip or {}).get(c))
            if side and trend.get(c) != (1 if side == "CE" else -1):
                side = None
            if side and EMA_SIDE.get(ids[c]) != (1 if side == "CE" else -1):
                side = None                                  # price on the wrong side of the 20 EMA
            if side and t < FIRST_ENTRY:
                side = None
            if side and NO_ENTRY_FROM <= t < NO_ENTRY_TO:
                print(f"{c} entry skipped: midday block {NO_ENTRY_FROM:%H:%M}-{NO_ENTRY_TO:%H:%M}", flush=True)
                side = None                                  # midday block# nothing before 9:30
        if side and not book.can_try(c):
            side = None
        if ENTRY_MODE != "HMA_FLIP" and side and trend.get(c) != (1 if side == "CE" else -1):
            key = (str(now().date()), c, side, trend.get(c))
            if key not in NOTED:
                NOTED.add(key)
                print(f"{c} {'breakout' if side == 'CE' else 'breakdown'} skipped: HMA-Gann trend is "
                      f"{TREND_NAME.get(trend.get(c), 'unknown')}", flush=True)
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
        if ENTRY_MODE == "HMA_FLIP":
            continue
        for ok, tag, level in ((c in up, "CE above ORH", high),
                               (c in down, "PE below ORL", low)):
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
    book = Book()
    book.write()
    base.sync()
    wait_until = dt.datetime.combine(now().date(), ORB_END) + dt.timedelta(seconds=ORB_DELAY)
    while now().replace(tzinfo=None) < wait_until:
        if stop_at and now().time() >= stop_at:
            log("Handing over to next job")
            return
        time.sleep(5)
    lv = get_levels(ids)
    ids = {c: i for c, i in ids.items() if c in lv}
    log("MCX options watcher started")

    # started right after the range closed: a break in the first minutes counts as a fresh break
    fresh = now().time() < dt.time(9, 30)
    up, down = (set(ids), set(ids)) if fresh else (set(), set())
    trend, trend_bar, flip = {}, None, {}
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
        bar = last_bar_start(now().replace(tzinfo=None))
        if bar != trend_bar:                                       # a new 5-minute candle has finished
            trend_bar = bar
            for c, sid in ids.items():
                try:
                    tr, n_bars = fetch_trend(sid)
                    old = trend.get(c)
                    if old != tr:
                        log(f"{c} HMA-Gann trend {TREND_NAME[tr]} ({n_bars} candles)")
                    flip[c] = tr if (old in (1, -1) and tr != old and tr in (1, -1)) else None
                    trend[c] = tr
                except Exception as e:
                    if "HTTP 401" in str(e) or "HTTP 403" in str(e):
                        raise
                    print(f"{c}: trend error: {e}", flush=True)
                time.sleep(0.4)
        event = step(book, px, t, ids, options, lv, up, down, trend, flip)
        book.write()
        if time.time() - last_beat >= 300:
            last_beat = time.time()
            print(f"[{now():%H:%M}] " + " | ".join(f"{c} {px.get(i, 0):g} (ORH {lv[c][0]:g}, ORL {lv[c][1]:g}, trend {TREND_NAME[trend.get(c, 0)]})"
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

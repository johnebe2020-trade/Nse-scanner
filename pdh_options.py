"""PDH/PDL breakout on stock OPTIONS - LIVE PAPER (no real orders)."""
import os, csv, io, time, datetime as dt
import requests
import pdh_paper as base          # reuses stocks list, Dhan calls, sync
import day_target
from pdh_paper import now, log, load, save, post, IST
try:
    import feed as livefeed          # Dhan live websocket price feed (feed.py)
except Exception as _e:              # no feed.py: the script simply keeps using REST prices
    livefeed = None

# ---------- SETTINGS ----------
SYMBOLS = base.SYMBOLS            # all F&O stocks, built in pdh_paper.py
NEAR = base.NEAR
base.EXTRA_FILES.append("pdh_opt_levels.json")
base.EXTRA_FILES.append("pdh_opt_shadow.csv")
CAPITAL = 750000                  # was 500000 (ITM options cost about 24% more)
LOTS = 1
SL_RS = 650                       # first stop: loss in rupees (was 500)
T1_RS = 1000                      # trailing starts here (was 500)
T2_RS = 1500                      # full exit here (was 1000)
TRAIL_RS = 500                    # stop stays this far below best profit (was 250)
MAX_CHASE = 0.003                 # skip a fresh break if price is >0.3% beyond the level
CONFIRM_ON = False                # True = wait CONFIRM_SECS before buying (switched OFF)
CONFIRM_SECS = 40                 # price must stay beyond the level this long before we buy
CONFIRM_CHASE = 0.005             # while confirming, allow up to 0.5% beyond the level
ITM_STEPS = 1                     # strike: ATM moved this many steps in the money
FUT_FILTER = False                # True = futures trend must agree (CE: up, PE: down) (switched OFF)
SHADOW_FILE = "pdh_opt_shadow.csv"  # logs what the wait and the filter WOULD have said
HMA_LEN = 34                      # HMA-Gann length on futures 5-minute candles
TREND_DAYS = 5                    # days of candles used to warm up the HMA
BAR_MIN = 5
BAR_DELAY = 8
TREND_CACHE_SECS = 30             # reuse a stock's futures trend for this long
SLIP = 0.003                      # 0.3% of premium each side
CHARGES = 60                      # approx rupees per round trip
TARGET = day_target.DayTarget("pdh_opt", 5000, (8000,), SLIP, CHARGES, now=now, log=log)   # no new entries after Rs 5000; Rs 8000 only logged
base.EXTRA_FILES.extend(TARGET.files())
POLL = 5                          # seconds between price checks when the live feed is NOT working (REST)
FEED_ON = True                    # True = use the Dhan websocket feed, REST stays as the fallback
POLL_FEED = 1                     # seconds between checks while the live feed works
FILL_BIDASK = True                # buy at the best ask, sell at the best bid (live feed, small spread only)
MAX_SPREAD = 0.05                 # ignore bid/ask when the spread is wider than 5% of the price
EQ_COVER = 0.8                    # use the feed only if it has prices for 80% of the stocks
OPT_MAX_AGE = 10                  # option tick older than this many seconds -> ask REST for that option
OPT_REST_EVERY = 5                # ... at most once in this many seconds
REST_GAP = 1.1                    # Dhan quote API: 1 request per second
SYNC_EVERY = 2 * 60
START = dt.time(9, 20)
LAST_ENTRY = dt.time(14, 45)
ENTRY_FROM = dt.time(9, 20)
SQUARE_OFF = dt.time(15, 15)

base.COLS = COLS = {
    "pdh_opt_positions.csv": ["id", "stock", "symbol", "secid", "setup",
                              "entry_date", "entry_time", "fill", "qty", "sl",
                              "t1p", "t2", "days", "ltp", "best", "worst",
                              "best_time"],
    "pdh_opt_trades.csv": ["trade_id", "stock", "symbol", "entry_date",
                           "entry_time", "entry_price", "qty", "exit_date",
                           "exit_time", "exit_price", "exit_reason",
                           "gross_pnl", "costs", "net_pnl", "r_multiple",
                           "best", "worst", "mfe_pct", "mae_pct", "best_time"],
    "pdh_opt_pending.csv": ["symbol", "setup", "entry", "sl", "t1", "t2",
                            "qty", "ltp"],
    "pdh_opt_account.csv": base.COLS["pdh_account.csv"],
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


_LAST_REST = [0.0]


def rpost(path, body):
    """REST call to the quote API with at least REST_GAP seconds between calls (429 = wait and retry in post)."""
    wait = REST_GAP - (time.time() - _LAST_REST[0])
    if wait > 0:
        time.sleep(wait)
    try:
        return post(path, body)
    finally:
        _LAST_REST[0] = time.time()


def rest_quotes(eq_ids, opt_ids):
    body = {}
    if eq_ids:
        body["NSE_EQ"] = list(eq_ids)
    if opt_ids:
        body["NSE_FNO"] = list(opt_ids)
    data = rpost("/marketfeed/ohlc", body)["data"]
    return {int(k): float(v["last_price"])
            for seg in data.values() for k, v in seg.items()}


FEED = None                       # live websocket feed (set in main)
_OPT_REST = dict(t=0.0, px={})


def feed_ok():
    return bool(FEED and FEED.healthy())


def quotes(eq_ids, opt_ids):
    """Prices from the live feed when it works, otherwise from REST."""
    if feed_ok():
        out = {}
        for i in eq_ids:
            t = FEED.get("NSE_EQ", i)
            if t and t.get("ltp", 0) > 0:
                out[i] = float(t["ltp"])
        if len(out) >= EQ_COVER * len(eq_ids):
            miss = []
            for i in opt_ids:
                t = FEED.get("NSE_FNO", i, OPT_MAX_AGE)
                if t and t.get("ltp", 0) > 0:
                    out[i] = float(t["ltp"])
                else:
                    miss.append(i)
            if miss:                                   # quiet option: ask REST, but not too often
                if time.time() - _OPT_REST["t"] >= OPT_REST_EVERY:
                    _OPT_REST["t"] = time.time()
                    try:
                        _OPT_REST["px"] = rest_quotes([], miss)
                    except Exception as e:
                        print("option REST price error:", e, flush=True)
                for i in miss:
                    if i in _OPT_REST["px"]:
                        out[i] = _OPT_REST["px"][i]
            return out
    return rest_quotes(eq_ids, opt_ids)


def option_book(opt):
    """(best bid, best ask) of an option from the live feed, (0, 0) if not available."""
    if not (FILL_BIDASK and feed_ok()):
        return 0.0, 0.0
    try:
        FEED.subscribe([("NSE_FNO", opt["secid"])], "full")
        end = time.time() + 1.5
        while time.time() < end:
            t = FEED.get("NSE_FNO", opt["secid"], 5)
            if t and t.get("bid", 0) > 0 and t.get("ask", 0) > 0:
                return float(t["bid"]), float(t["ask"])
            time.sleep(0.1)
    except Exception as e:
        print("bid/ask error:", e, flush=True)
    return 0.0, 0.0


def best_bid(secid):
    if not (FILL_BIDASK and feed_ok()):
        return 0.0
    t = FEED.get("NSE_FNO", secid, OPT_MAX_AGE)
    return float(t.get("bid", 0) or 0) if t else 0.0


def load_futures():
    """{stock: secid, expiry} of the nearest stock future (NSE FUTSTK) from the Dhan master."""
    today = str(now().date())
    best = {}
    for r in csv.DictReader(io.StringIO(base.master_text())):
        if (r.get("SEM_EXM_EXCH_ID") != "NSE"
                or r.get("SEM_INSTRUMENT_NAME") != "FUTSTK"):
            continue
        parts = r["SEM_TRADING_SYMBOL"].split("-")       # NAME-Dec2026-FUT
        if len(parts) < 3:
            continue
        s = "-".join(parts[:-2])
        exp = r["SEM_EXPIRY_DATE"][:10]
        if s in SYMBOLS and exp >= today and (s not in best or exp < best[s]["expiry"]):
            best[s] = dict(secid=int(r["SEM_SMST_SECURITY_ID"]), expiry=exp)
    return best


def pick_option(rows, side, spot):
    """ATM strike, then ITM_STEPS strikes in the money (CE: lower strike, PE: higher strike)."""
    strikes = sorted({o["strike"] for o in rows if o["side"] == side})
    atm = min(range(len(strikes)), key=lambda i: abs(strikes[i] - spot))
    i = atm - ITM_STEPS if side == "CE" else atm + ITM_STEPS
    i = max(0, min(len(strikes) - 1, i))
    return next(o for o in rows if o["side"] == side and o["strike"] == strikes[i])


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
    """HMA-Gann: 1 = up, -1 = down, 0 = not enough candles. Uses finished candles."""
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


def fetch_trend(secid):
    """HMA-Gann trend of the stock future from finished 5-minute candles -> (trend, candles)"""
    today = now().date()
    d = post("/charts/intraday", {
        "securityId": str(secid), "exchangeSegment": "NSE_FNO", "instrument": "FUTSTK",
        "interval": str(BAR_MIN), "oi": False,
        "fromDate": f"{today - dt.timedelta(days=TREND_DAYS)} 09:00:00",
        "toDate": f"{today} 23:59:59"})
    cut = now().replace(tzinfo=None) - dt.timedelta(seconds=BAR_DELAY)
    highs, lows, closes = [], [], []
    for t, h, l, c in zip(d.get("timestamp") or [], d.get("high") or [],
                          d.get("low") or [], d.get("close") or []):
        start = dt.datetime.fromtimestamp(float(t), IST).replace(tzinfo=None)
        if start + dt.timedelta(minutes=BAR_MIN) <= cut:      # finished candles only
            highs.append(float(h)); lows.append(float(l)); closes.append(float(c))
    return gann_trend(highs, lows, closes), len(closes)


FUTS = {}                         # stock -> future contract
TREND = {}                        # stock -> (time, trend)
TREND_NAME = {1: "UP", -1: "DOWN", 0: "unknown"}


def get_trend(s):
    """Futures trend of a stock: 1 up, -1 down, 0 unknown (cached)."""
    fut = FUTS.get(s)
    if not fut:
        return 0
    c = TREND.get(s)
    if not c or (now() - c[0]).total_seconds() > TREND_CACHE_SECS:
        try:
            time.sleep(0.25)                              # data API: 5 calls a second
            tr, n = fetch_trend(fut["secid"])
        except Exception as e:
            print(f"  {s}: futures trend error: {e}", flush=True)
            tr, n = 0, 0
        TREND[s] = (now(), tr)
        print(f"  {s}: futures trend {TREND_NAME[tr]} ({n} candles)", flush=True)
    return TREND[s][1]


def trend_ok(s, side):
    """CE needs the stock future in an uptrend, PE needs it turned to a downtrend."""
    return get_trend(s) == (1 if side == "CE" else -1)


SHADOW_COLS = ["trade_id", "date", "symbol", "side", "entry_time", "entry_fill",
               "level", "spot_entry", "spot_after", "wait_would_confirm",
               "option_after", "futures_trend"]


def shadow_write(row):
    new = not os.path.exists(SHADOW_FILE)
    with open(SHADOW_FILE, "a", newline="") as f:
        w = csv.DictWriter(f, fieldnames=SHADOW_COLS)
        if new:
            w.writeheader()
        w.writerow(row)


def fresh_price(opt, spot):
    """Option price only if the contract has really traded today and is not below its intrinsic value."""
    data = rpost("/marketfeed/ohlc", {"NSE_FNO": [opt["secid"]]})["data"]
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
        self.pos = load("pdh_opt_positions.csv")
        for p in self.pos:
            for k in ("fill", "sl", "t1p", "t2", "ltp", "best"):
                p[k] = float(p[k])
            p["worst"] = float(p.get("worst") or p["ltp"])    # old rows had no worst
            p["best_time"] = p.get("best_time") or ""
            for k in ("id", "qty", "secid"):
                p[k] = int(p[k])
        self.trades = load("pdh_opt_trades.csv")
        self.account = load("pdh_opt_account.csv")
        self.watch = []
        self.blocked = {}      # stock -> cash when it was skipped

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

    def buy(self, stock, opt, price, bid=0.0, ask=0.0):
        basis = "ltp+slip"
        fill = round(price * (1 + SLIP), 2)
        if ask > 0 and bid > 0 and ask / bid - 1 <= MAX_SPREAD and abs(ask / price - 1) <= MAX_SPREAD:
            fill, basis = round(ask, 2), f"ask (bid {bid})"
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
                 days=0, ltp=price, best=price, worst=price,
                 best_time=f"{now():%H:%M:%S}")
        self.pos.append(p)
        log(f"BUY {name} {qty} @ {fill} [{basis}] (value Rs {fill * qty:.0f}) "
            f"SL {p['sl']} T1 {p['t1p']} T2 {p['t2']}")
        return True

    def manage(self, p, price, t, bid=0.0):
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
            self.sell(p, price, reason, bid)
            return True
        if price >= p["t1p"] or p["best"] >= p["t1p"]:
            new = round(p["best"] - TRAIL_RS / p["qty"], 2)
            if new > p["sl"]:
                if p["sl"] <= p["fill"]:
                    log(f"{p['symbol']} T1 reached, trailing on. SL {new}")
                p["sl"] = new
        return False

    def sell(self, p, price, reason, bid=0.0):
        px = round(price * (1 - SLIP), 2)
        if bid > 0 and 0.95 * price <= bid <= price * 1.05 and price / bid - 1 <= MAX_SPREAD:
            px = round(bid, 2)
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
        save("pdh_opt_positions.csv", self.pos)
        save("pdh_opt_trades.csv", self.trades)
        save("pdh_opt_pending.csv", self.watch)
        save("pdh_opt_account.csv", self.account)
OPEN_GATE = True                  # skip a stock for the day if its OPEN is already beyond PDH/PDL (gap trap)
OPEN_SKIP = {}
_OPEN_DONE = [False]
FIRST_BREAK = True                # enter only on the FIRST break of the day's PDH/PDL (a re-break after a failed one is a retest)
TOUCH_UP = set()                  # stocks that already traded above PDH today
TOUCH_DN = set()                  # stocks that already traded below PDL today
_FB_LOGGED = set()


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
    try:
        dayrng = {int(k): (float((v.get("ohlc") or {}).get("high", 0) or 0),
                           float((v.get("ohlc") or {}).get("low", 0) or 0))
                  for seg in data.values() for k, v in seg.items()}
    except Exception:
        dayrng = {}
    _OPEN_DONE[0] = True
    for s in SYMBOLS:
        op = opens.get(ids[s], 0)
        high, low = lv[s]
        if op > high:
            OPEN_SKIP[s] = f"opened {op} above PDH {high}"
        elif 0 < op < low:
            OPEN_SKIP[s] = f"opened {op} below PDL {low}"
        hi_d, lo_d = dayrng.get(ids[s], (0.0, 0.0))
        if hi_d > high:
            TOUCH_UP.add(s)
        if 0 < lo_d < low:
            TOUCH_DN.add(s)
    log(f"Open gate: {len(OPEN_SKIP)} stocks skipped today (opened beyond PDH/PDL)")
    for s, why in sorted(OPEN_SKIP.items()):
        print("  OPEN-SKIP", s, why, flush=True)

NIFTY_GATE = True                 # new entries only while the Nifty is calm (last 3 finished 5-min candles span <= NIFTY_CALM)
NIFTY_CALM = 0.0025               # 0.25% of the Nifty price (about 60 points)
NIFTY_EVERY = 60                  # seconds between Nifty candle reads
NIFTY_BODY = {"securityId": "13", "exchangeSegment": "IDX_I", "instrument": "INDEX"}
_NIFTY = dict(at=0.0, calm=None)

def nifty_refresh():
    if not NIFTY_GATE or time.time() - _NIFTY["at"] < NIFTY_EVERY:
        return
    _NIFTY["at"] = time.time()
    msg = ""
    try:
        today = now().date()
        d = post("/charts/intraday", dict(NIFTY_BODY, interval="5", oi=False,
                                          fromDate=f"{today} 09:15:00", toDate=f"{today} 23:59:59"))
        cut = now().replace(tzinfo=None) - dt.timedelta(seconds=BAR_DELAY)
        bars = []
        for t, h, l, c in zip(d.get("timestamp") or [], d.get("high") or [],
                              d.get("low") or [], d.get("close") or []):
            start = dt.datetime.fromtimestamp(float(t), IST).replace(tzinfo=None)
            if start + dt.timedelta(minutes=5) <= cut:             # finished candles only
                bars.append((float(h), float(l), float(c)))
        if len(bars) < 3:
            calm, msg = False, "Nifty: fewer than 3 finished candles, new entries paused"
        else:
            last3 = bars[-3:]
            rng = (max(b[0] for b in last3) - min(b[1] for b in last3)) / bars[-1][2]
            calm = rng <= NIFTY_CALM
            msg = (f"Nifty calm ({rng * 100:.2f}% over 15 min): new entries open" if calm else
                   f"Nifty choppy ({rng * 100:.2f}% over 15 min): new entries paused")
    except Exception as e:
        calm, msg = True, f"Nifty gate: could not read Nifty candles, trading as before ({e})"
    if calm != _NIFTY["calm"]:
        log(msg)
    _NIFTY["calm"] = calm


def nifty_calm_now():
    return (not NIFTY_GATE) or bool(_NIFTY["calm"])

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
    lv = base.get_levels(ids, "pdh_opt_levels.json")
    global FUT_FILTER
    try:
        FUTS.update(load_futures())          # needed for the filter and for shadow logging
    except Exception as e:
        print("futures load error:", e, flush=True)
    if len(FUTS) < 0.5 * len(SYMBOLS):
        log(f"Futures found for only {len(FUTS)} of {len(SYMBOLS)} stocks. "
            f"Futures filter switched OFF for today.")
        FUT_FILTER = False
    else:
        log(f"Futures loaded for {len(FUTS)} of {len(SYMBOLS)} stocks")
    log(f"Rules: SL Rs {SL_RS}, T1 Rs {T1_RS}, T2 Rs {T2_RS}, trail Rs {TRAIL_RS}, "
        f"{CONFIRM_SECS}s wait {'ON' if CONFIRM_ON else 'OFF'}, {ITM_STEPS} strike ITM, "
        f"futures filter {'ON' if FUT_FILTER else 'OFF'}")

    book = Book()
    book.write()
    base.sync()
    global FEED
    if FEED_ON and livefeed:
        try:
            FEED = livefeed.Feed(os.environ["DHAN_CLIENT_ID"], os.environ["DHAN_TOKEN"], log=log).start()
            FEED.subscribe([("NSE_EQ", ids[s]) for s in SYMBOLS], "quote")
            FEED.subscribe([("NSE_FNO", p["secid"]) for p in book.pos], "full")
        except Exception as e:
            log(f"Live feed could not start ({e}). Using REST prices.")
            FEED = None
    log(f"Prices: live websocket feed {'ON' if FEED else 'OFF (REST only)'}")
    while now().time() < START:
        time.sleep(5)
    log("Options watcher started")

    up, down = set(), set()      # stocks ready for a fresh break
    shadow = []                  # entries waiting for their 40 s look-back
    arm = {}                     # stock -> (side, time of first break) while confirming
    last_sync = last_beat = time.time()
    fails = 0
    while True:
        t = now().time()
        if stop_at and t >= stop_at:
            log("Handing over to next job")
            break
        if t >= dt.time(15, 30) and not book.pos:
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
                closed = book.manage(p, px[p["secid"]], t, best_bid(p["secid"]))
                event |= closed
                if closed and FEED:
                    FEED.unsubscribe([("NSE_FNO", p["secid"])])
        if t >= dt.time(15, 30):
            break

        for sh in list(shadow):                        # what would the 40 s wait have said?
            if (now() - sh["at"]).total_seconds() < CONFIRM_SECS:
                continue
            shadow.remove(sh)
            try:
                sp = px.get(ids[sh["s"]]) or 0
                lvl = sh["level"]
                if sp <= 0:
                    ok = ""
                elif sh["side"] == "CE":
                    ok = "YES" if lvl < sp <= lvl * (1 + CONFIRM_CHASE) else "NO"
                else:
                    ok = "YES" if lvl * (1 - CONFIRM_CHASE) <= sp < lvl else "NO"
                op = px.get(sh["secid"]) or ""
                shadow_write(dict(sh["row"], spot_after=sp or "",
                                  wait_would_confirm=ok, option_after=op))
            except Exception as e:
                print("shadow error:", e, flush=True)
                
        if TARGET.update(book):
            event = True
        nifty_refresh()
        load_open_skip(ids, lv, rpost)
        book.watch = []
        for s in SYMBOLS:                              # entries    
            spot = px.get(ids[s])
            if not spot or book.traded_today(s) or t >= LAST_ENTRY or t < ENTRY_FROM or TARGET.halted:
                continue
            high, low = lv[s]
                        was_up, was_dn = s in TOUCH_UP, s in TOUCH_DN
            if spot > high:
                TOUCH_UP.add(s)
            if spot < low:
                TOUCH_DN.add(s)
            side = None
            lim = CONFIRM_CHASE if (CONFIRM_ON and s in arm) else MAX_CHASE
            if spot <= high:
                up.add(s)
            elif s in up:
                if spot <= high * (1 + lim):
                    side = "CE"
                else:
                    up.discard(s)
            if spot >= low:
                down.add(s)
            elif s in down:
                if spot >= low * (1 - lim):
                    side = "PE"
                else:
                    down.discard(s)
            if not CONFIRM_ON:
                pass
            elif side:                                 # wait CONFIRM_SECS beyond the level
                a = arm.get(s)
                if not a or a[0] != side:
                    arm[s] = (side, now())
                    side = None
                elif (now() - a[1]).total_seconds() < CONFIRM_SECS:
                    side = None
            else:
                arm.pop(s, None)                       # fell back: start again next time
            if side and not nifty_calm_now():
                up.discard(s)
                down.discard(s)
                side = None
            if side and s in OPEN_SKIP:
                side = None
                if side and FIRST_BREAK and ((side == "CE" and was_up) or (side == "PE" and was_dn)):
                if (s, side) not in _FB_LOGGED:
                    _FB_LOGGED.add((s, side))
                    log(f"{s} {side} skipped, not the first break today")
                up.discard(s)
                down.discard(s)
                side = None
            if side and not book.can_try(s):
                up.discard(s)
                down.discard(s)
                side = None
            if side and FUT_FILTER and not trend_ok(s, side):
                side = None
            if side:
                opt = pick_option(options[s], side, spot)
                try:
                    price = fresh_price(opt, spot)
                except Exception as e:
                    print("option price error:", e, flush=True)
                    price = 0
                bid = ask = 0.0
                if price > 0:
                    bid, ask = option_book(opt)
                if price > 0 and book.buy(s, opt, price, bid, ask):
                    event = True
                    try:                               # shadow row, finished 40 s later
                        p = book.pos[-1]
                        lvl = high if side == "CE" else low
                        ft = TREND_NAME[get_trend(s)] if FUTS.get(s) else "n/a"
                        shadow.append(dict(
                            at=now(), s=s, side=side, level=lvl, secid=p["secid"],
                            row=dict(trade_id=p["id"], date=str(now().date()),
                                     symbol=p["symbol"], side=side,
                                     entry_time=p["entry_time"], entry_fill=p["fill"],
                                     level=lvl, spot_entry=spot, futures_trend=ft)))
                    except Exception as e:
                        print("shadow error:", e, flush=True)
                    continue
            for ok, tag, level in ((s in up, "CE above PDH", high),
                                   (s in down, "PE below PDL", low)):
                if abs(spot / level - 1) > NEAR:
                    continue
                book.watch.append(dict(
                    symbol=s,
                    setup=((tag + " (confirming)" if (CONFIRM_ON and s in arm) else tag)
                           if ok else tag + " (no chase)"),
                    entry=level, sl="-", t1="-", t2="-",
                    qty=options[s][0]["lot"] * LOTS, ltp=spot))

        book.write()
        if time.time() - last_beat >= 300:
            last_beat = time.time()
            print(f"[{now():%H:%M}] watching {len(SYMBOLS)} | CE-ready {len(up)} | "
                  f"PE-ready {len(down)} | open {len(book.pos)} | "
                  f"near trigger {len(book.watch)} | feed {'live' if feed_ok() else 'REST'}", flush=True)
            if FEED:
                print("  feed:", FEED.status(), flush=True)
        if event or time.time() - last_sync >= SYNC_EVERY:
            base.sync()
            last_sync = time.time()
        if t >= SQUARE_OFF and not book.pos:
            break
        time.sleep(POLL_FEED if feed_ok() else POLL)

    if FEED:
        FEED.stop()
    TARGET.finish(book)
    book.write()
    base.sync()
    log(f"Done. Total realised net Rs {book.realized():.0f}")


if __name__ == "__main__":
    main()

"""MCX CRUDEOIL + NATURALGAS OPTIONS on the SUPERTREND (10, 3) of the 3-minute futures chart - LIVE PAPER.
  Every colour change (after 9:30) is an entry: turns GREEN -> buy ATM CALL, turns RED -> buy ATM PUT.
  The old position of that commodity is closed on the flip (reason TREND FLIP). One position per commodity.
  Money rules per trade (rupees, on the whole lot):
     STOP LOSS   : premium falls so the loss is Rs 1000
     T1  +Rs 1000: trailing stop switches on (stop = best profit - Rs 500)
     T2  +Rs 2000: the trail widens (stop = best profit - Rs 750)
     T3  +Rs 3000: the trail widens again (stop = best profit - Rs 1000), kept there after T3
     T4 5000, T5 7000, T6 9000: only logged, NO fixed target. The trade rides until the trail stop,
     the opposite Supertrend flip or the 23:25 square off.
  Trading starts 9:30, last entry 22:45, square off 23:25. 3-minute candles are built from 1-minute candles
  (Dhan has no 3-minute interval). Only flips after 9:30 count; the first read after the job starts is a baseline.
  Midday block: no new entries 12:30-16:00. Cool-off: after a STOP LOSS no new entry in that commodity for 45 minutes.
  20 EMA gate: a GREEN flip is taken only if the price is above the 20 EMA (3-minute closes), a RED flip only if below.
  HMA gate: also the price must be above (green) / below (red) the Hull MA(75) of the 30-minute closes.
Uses prices from Dhan (secrets DHAN_CLIENT_ID, DHAN_TOKEN). Reuses pdh_paper.py for Dhan calls and git sync."""
import os, csv, io, json, time, datetime as dt
import pdh_paper as base
from pdh_paper import now, log, load, save, post, IST

# ---------- SETTINGS ----------
COMMODITIES = ["CRUDEOIL", "NATURALGAS"]
NEAR = base.NEAR
CAPITAL = 100000
LOTS = 1
LOT_SIZE = {"CRUDEOIL": 100, "NATURALGAS": 1250}
SL_RS = 1000
T1_RS = 1000                      # trailing starts here
T2_RS = 2000
T3_RS = 3000
MILESTONES = {4: 5000, 5: 7000, 6: 9000}      # logged only
TRAIL_RS = 500                    # after T1
TRAIL2_RS = 750                   # after T2
TRAIL3_RS = 1000                  # after T3 and beyond
SLIP = 0.003                      # 0.3% of premium each side
CHARGES = 80                      # approx rupees per round trip
MIN_DTE = 1                       # option expiry at least this many days away (not the expiry day)
REQUIRE_TRADED = True
POLL = 10
SYNC_EVERY = 2 * 60
ST_LEN, ST_MULT = 10, 3.0
BAR_MIN = 3
BAR_DELAY = 8
HIST_DAYS = 12                    # days of 1-minute candles used to warm up the Supertrend
START_TRADING = dt.time(9, 30)
EMA_LEN = 20
EMA_SIDE = {}                      # secid -> 1 price above 20 EMA, -1 below, 0 unknown
HMA_LEN = 75                       # Hull MA on 30-minute futures closes
HMA_BAR_MIN = 30
HMA_GATE = True                    # GREEN flip only if price is above the HMA, RED flip only if below
HMA_EXIT_BOTH = False              # True = exit on the Supertrend flip only if price is also on the wrong side of the HMA
HMA_SIDE = {}                      # secid -> 1 price above the HMA, -1 below, 0 not ready
SIDE_NAME = {1: "above", -1: "below", 0: "not ready"}
LAST_ENTRY = dt.time(22, 45)
NO_ENTRY_FROM = dt.time(12, 30)    # midday block: no new entries from 12:30 up to 16:00
NO_ENTRY_TO = dt.time(16, 0)
COOL_OFF_MIN = 45                  # after a STOP LOSS in a commodity, no new entry in it for 45 minutes
SQUARE_OFF = dt.time(23, 25)
END = dt.time(23, 30)
SEG = "MCX_COMM"

base.COLS = COLS = {
    "mcx_st_positions.csv": ["id", "stock", "symbol", "secid", "setup",
                             "entry_date", "entry_time", "fill", "qty", "sl",
                             "t1p", "t2", "t3", "t4", "days", "ltp", "best", "worst",
                             "best_time"],
    "mcx_st_trades.csv": ["trade_id", "stock", "symbol", "entry_date",
                          "entry_time", "entry_price", "qty", "exit_date",
                          "exit_time", "exit_price", "exit_reason",
                          "gross_pnl", "costs", "net_pnl", "r_multiple",
                          "best", "worst", "mfe_pct", "mae_pct", "best_time"],
    "mcx_st_pending.csv": ["symbol", "setup", "entry", "sl", "t1", "t2",
                           "qty", "ltp"],
    "mcx_st_account.csv": base.COLS["pdh_account.csv"],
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



# ---------- SUPERTREND ON 3-MINUTE CANDLES ----------
def supertrend(highs, lows, closes, n=ST_LEN, mult=ST_MULT):
    """Returns the direction list: 1 = green (up), -1 = red (down), 0 = not enough candles."""
    size = len(closes)
    dirs = [0] * size
    if size <= n:
        return dirs
    tr = [highs[0] - lows[0]] + [max(highs[i] - lows[i], abs(highs[i] - closes[i - 1]), abs(lows[i] - closes[i - 1]))
                                for i in range(1, size)]
    atr = [None] * size
    atr[n - 1] = sum(tr[:n]) / n
    for i in range(n, size):
        atr[i] = (atr[i - 1] * (n - 1) + tr[i]) / n
    fub = flb = None
    d = 1
    for i in range(n - 1, size):
        mid = (highs[i] + lows[i]) / 2
        ub, lb = mid + mult * atr[i], mid - mult * atr[i]
        if fub is None:
            fub, flb = ub, lb
        else:
            pub, plb, pc = fub, flb, closes[i - 1]
            fub = ub if (ub < pub or pc > pub) else pub
            flb = lb if (lb > plb or pc < plb) else plb
            if closes[i] > pub:
                d = 1
            elif closes[i] < plb:
                d = -1
        dirs[i] = d
    return dirs


def ema_side(closes):
    """1 if the last close is above its 20 EMA, -1 if below, 0 if not enough candles"""
    if len(closes) < EMA_LEN:
        return 0
    k = 2 / (EMA_LEN + 1)
    e = sum(closes[:EMA_LEN]) / EMA_LEN
    for x in closes[EMA_LEN:]:
        e = x * k + e * (1 - k)
    return 1 if closes[-1] > e else (-1 if closes[-1] < e else 0)


def wma(v, n):
    w = list(range(1, n + 1))
    d = sum(w)
    return [sum(x * y for x, y in zip(v[i - n + 1:i + 1], w)) / d for i in range(n - 1, len(v))]


def hma_side(closes, price):
    """1 if price is above the Hull MA of the closes, -1 if below, 0 if there are too few candles"""
    h, r = HMA_LEN // 2, int(HMA_LEN ** 0.5)
    if price is None or len(closes) < HMA_LEN + r:
        return 0
    a, b = wma(closes, h), wma(closes, HMA_LEN)
    raw = [2 * a[len(a) - len(b) + i] - b[i] for i in range(len(b))]
    v = wma(raw, r)[-1]
    return 1 if price > v else (-1 if price < v else 0)


def three_min(rows, cut, size=BAR_MIN):
    """rows: sorted (naive datetime, o, h, l, c) 1-minute candles -> finished 3-minute candles
    [(bar_end, high, low, close)], buckets aligned to 9:00."""
    buckets = {}
    for t, o, h, l, c in rows:
        k = (t.date(), ((t.hour * 60 + t.minute) - 540) // size)
        b = buckets.setdefault(k, [t, h, l, c, t])
        b[1], b[2] = max(b[1], h), min(b[2], l)
        if t >= b[4]:
            b[3], b[4] = c, t
        if t < b[0]:
            b[0] = t
    out = []
    for (d, k), b in sorted(buckets.items()):
        start = dt.datetime.combine(d, dt.time(9, 0)) + dt.timedelta(minutes=size * k)
        end = start + dt.timedelta(minutes=size)
        if end <= cut:
            out.append((end, b[1], b[2], b[3]))
    return out


def fetch_trend(secid):
    """-> (direction now, flipped on the latest finished candle?, end time of that candle, number of candles)"""
    today = now().date()
    d = post("/charts/intraday", {
        "securityId": str(secid), "exchangeSegment": SEG, "instrument": "FUTCOM",
        "interval": "1", "oi": False,
        "fromDate": f"{today - dt.timedelta(days=HIST_DAYS)} 09:00:00",
        "toDate": f"{today} 23:59:59"})
    rows = []
    for t, o, h, l, c in zip(d.get("timestamp") or [], d.get("open") or [], d.get("high") or [],
                             d.get("low") or [], d.get("close") or []):
        rows.append((dt.datetime.fromtimestamp(float(t), IST).replace(tzinfo=None),
                     float(o), float(h), float(l), float(c)))
    rows.sort()
    cut = now().replace(tzinfo=None) - dt.timedelta(seconds=BAR_DELAY)
    bars = three_min(rows, cut)
    dirs = supertrend([b[1] for b in bars], [b[2] for b in bars], [b[3] for b in bars])
    EMA_SIDE[secid] = ema_side([b[3] for b in bars])
    HMA_SIDE[secid] = hma_side([b[3] for b in three_min(rows, cut, HMA_BAR_MIN)], bars[-1][3] if bars else None)
    if len(dirs) < 2 or dirs[-1] == 0:
        return 0, False, None, len(bars)
    flipped = dirs[-2] in (1, -1) and dirs[-1] != dirs[-2]
    return dirs[-1], flipped, bars[-1][0], len(bars)


TREND_NAME = {1: "GREEN", -1: "RED", 0: "unknown"}

MS = {}                           # milestones already logged per position id


# ---------- BOOK ----------
class Book:
    def __init__(self):
        self.pos = load("mcx_st_positions.csv")
        for p in self.pos:
            for k in ("fill", "sl", "t1p", "t2", "ltp", "best"):
                p[k] = float(p[k])
            p["t3"] = float(p.get("t3") or p["fill"] + T3_RS / int(p["qty"]))
            p["t4"] = float(p.get("t4") or p["fill"] + MILESTONES[4] / int(p["qty"]))
            p["worst"] = float(p.get("worst") or p["ltp"])
            p["best_time"] = p.get("best_time") or ""
            for k in ("id", "qty", "secid"):
                p[k] = int(p[k])
        self.trades = load("mcx_st_trades.csv")
        self.account = load("mcx_st_account.csv")
        self.watch = []
        self.blocked = {}

    def realized(self):
        return sum(float(t["net_pnl"]) for t in self.trades)

    def used(self):
        return sum(p["fill"] * p["qty"] for p in self.pos)

    def cash(self):
        return CAPITAL + self.realized() - self.used()

    def open_for(self, stock):
        return [p for p in self.pos if p["stock"] == stock]

    def cooling(self, stock):
        """True if this commodity had a STOP LOSS exit in the last COOL_OFF_MIN minutes"""
        n = now().replace(tzinfo=None)
        for t in self.trades:
            if t["stock"] == stock and t["exit_reason"] == "STOP LOSS":
                try:
                    ex = dt.datetime.fromisoformat(f"{t['exit_date']} {t['exit_time']}")
                except Exception:
                    continue
                if 0 <= (n - ex).total_seconds() < COOL_OFF_MIN * 60:
                    return True
        return False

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
        name = f"{stock} {dt.date.fromisoformat(opt['expiry']).strftime('%d%b').upper()} {opt['strike']:g} {opt['side']}"
        nid = 1 + max([int(t["trade_id"]) for t in self.trades] +
                      [p["id"] for p in self.pos] + [0])
        p = dict(id=nid, stock=stock, symbol=name, secid=opt["secid"],
                 setup="ST GREEN" if opt["side"] == "CE" else "ST RED",
                 entry_date=str(now().date()), entry_time=f"{now():%H:%M:%S}",
                 fill=fill, qty=qty, sl=round(fill - SL_RS / qty, 2),
                 t1p=round(fill + T1_RS / qty, 2),
                 t2=round(fill + T2_RS / qty, 2),
                 t3=round(fill + T3_RS / qty, 2),
                 t4=round(fill + MILESTONES[4] / qty, 2),
                 days=0, ltp=price, best=price, worst=price,
                 best_time=f"{now():%H:%M:%S}")
        self.pos.append(p)
        log(f"MCX BUY {name} {qty} @ {fill} (value Rs {fill * qty:.0f}) "
            f"SL {p['sl']} T1 {p['t1p']} T2 {p['t2']} T3 {p['t3']} (no final target)")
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
        elif t >= SQUARE_OFF:
            reason = "11:25 EXIT"
        if reason:
            self.sell(p, price, reason)
            return True
        gain = (p["best"] - p["fill"]) * p["qty"]
        for k, rs in MILESTONES.items():
            if gain >= rs and k not in MS.setdefault(p["id"], set()):
                MS[p["id"]].add(k)
                log(f"{p['symbol']} reached T{k} (Rs {rs}), riding on")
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
        save("mcx_st_positions.csv", self.pos)
        save("mcx_st_trades.csv", self.trades)
        save("mcx_st_pending.csv", self.watch)
        save("mcx_st_account.csv", self.account)


# ---------- ONE PASS ----------
def step(book, px, t, ids, options, trend, flip):
    """exits, then entries. trend {commodity: 1/-1}, flip {commodity: 1/-1/None} (a fresh colour change).
    Returns True if something was bought or sold."""
    event = False
    for p in list(book.pos):
        if px.get(p["secid"], 0) > 0:
            event |= book.manage(p, px[p["secid"]], t)
    for c in ids:
        tr = trend.get(c, 0)
        for p in book.open_for(c):                       # colour changed against the open position
            against = (p["symbol"].endswith(" CE") and tr == -1) or (p["symbol"].endswith(" PE") and tr == 1)
            if against and HMA_EXIT_BOTH:                    # hold until the HMA also says exit
                hs = HMA_SIDE.get(ids[c], 0)
                against = (p["symbol"].endswith(" CE") and hs == -1) or (p["symbol"].endswith(" PE") and hs == 1)
            if against and px.get(p["secid"], 0) > 0:
                book.sell(p, px[p["secid"]], "TREND FLIP")
                event = True
        f = flip.get(c)
        if not f or book.open_for(c) or t < START_TRADING or t >= LAST_ENTRY or not book.can_try(c):
            continue
        if NO_ENTRY_FROM <= t < NO_ENTRY_TO:
            print(f"{c} entry skipped: midday block {NO_ENTRY_FROM:%H:%M}-{NO_ENTRY_TO:%H:%M}", flush=True)
            flip[c] = None
            continue
        if book.cooling(c):
            print(f"{c} entry skipped: cooling off after a stop loss ({COOL_OFF_MIN} min)", flush=True)
            flip[c] = None
            continue
        spot = px.get(ids[c])
        if not spot:
            continue
        side = "CE" if f == 1 else "PE"
        opt = min((o for o in options[c] if o["side"] == side), key=lambda o: abs(o["strike"] - spot))
        try:
            time.sleep(1.2)
            price = fresh_price(opt, spot)
        except Exception as e:
            print("option price error:", e, flush=True)
            price = 0
        if price > 0 and book.buy(c, opt, price):
            flip[c] = None
            event = True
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
    log("MCX Supertrend watcher started")
    trend, flip, last_bar = {}, {}, {}
    trend_slot = None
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
        n = now().replace(tzinfo=None)
        slot = ((n - dt.timedelta(seconds=BAR_DELAY)).hour * 60 + (n - dt.timedelta(seconds=BAR_DELAY)).minute - 540) // BAR_MIN
        if slot != trend_slot:                                     # a new 3-minute candle has finished
            trend_slot = slot
            for c, sid in ids.items():
                try:
                    tr, flipped, bar_end, n_bars = fetch_trend(sid)
                    if trend.get(c) != tr:
                        log(f"{c} Supertrend {TREND_NAME[tr]} ({n_bars} candles)")
                    trend[c] = tr
                    # a flip counts once, only when the flipping candle closed at or after 9:30
                    if flipped and bar_end and bar_end != last_bar.get(c) and bar_end.time() >= START_TRADING:
                        last_bar[c] = bar_end
                        ok_ema = EMA_SIDE.get(sid) == tr
                        ok_hma = (not HMA_GATE) or HMA_SIDE.get(sid) == tr
                        if ok_ema and ok_hma:
                            flip[c] = tr
                            log(f"{c} Supertrend turned {TREND_NAME[tr]} at {bar_end:%H:%M} (20 EMA and HMA agree)")
                        else:
                            flip[c] = None
                            log(f"{c} Supertrend turned {TREND_NAME[tr]} at {bar_end:%H:%M}, no entry "
                                f"(20 EMA {'agrees' if ok_ema else 'against'}, price {SIDE_NAME[HMA_SIDE.get(sid, 0)]} the HMA)")
                    elif bar_end and bar_end != last_bar.get(c):
                        flip[c] = None
                except Exception as e:
                    if "HTTP 401" in str(e) or "HTTP 403" in str(e):
                        raise
                    print(f"{c}: trend error: {e}", flush=True)
                time.sleep(0.4)
        event = step(book, px, t, ids, options, trend, flip)
        book.write()
        if time.time() - last_beat >= 300:
            last_beat = time.time()
            print(f"[{now():%H:%M}] " + " | ".join(f"{c} {px.get(i, 0):g} (ST {TREND_NAME[trend.get(c, 0)]})"
                                                   for c, i in ids.items()) + f" | open {len(book.pos)}", flush=True)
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

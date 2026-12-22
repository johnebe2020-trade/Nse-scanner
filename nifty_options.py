"""NIFTY OPTIONS, normal days (Wednesday to Monday, NOT the expiry day) - LIVE PAPER.
  Range: high and low of the 1-minute candles 9:15-9:30. Candles for decisions are 5-minute (built from 1-minute).
  ENTRY (a fresh signal on a finished 5-minute candle, from 9:35, last entry 14:30), ALL THREE must agree:
     1. the candle closes above the 9:15-9:30 high (CALL) or below the 9:15-9:30 low (PUT)
     2. Supertrend (10, 3) on the 5-minute chart is green (CALL) or red (PUT)
     3. the close is above (CALL) or below (PUT) the HMA(75) of the 30-minute chart
  "Fresh" = the candle before did not already show the same signal, so one trend gives one entry,
  not an entry on every candle. Maximum 3 trades a day, one position at a time.
  Strike: ATM (nearest to the Nifty price), nearest weekly expiry that is at least 1 day away. 2 lots, capital Rs 5 lakh.
  Money rules (R = 20% of the entry premium):
     STOP LOSS      premium falls by 1R
     +1R            stop moves to the entry price
     +2R, +3R, +4R stop moves to +1R, +2R, +3R
     +5R            final exit (T5)
  TREND EXIT: the Supertrend turns against the trade AND the candle closes on the other side of the HMA
  (both indicators agree) -> exit. Square off 15:15.
  Costs: Dhan brokerage Rs 20 per order, STT on the sell premium, exchange charge, stamp duty, SEBI fee, GST
  (check STT_RATE against your contract note). Slippage 0.3% of the premium each side.
  No trades on the expiry day (this strategy is for the other days).
Uses prices from Dhan (secrets DHAN_CLIENT_ID, DHAN_TOKEN). Reuses pdh_paper.py for Dhan calls and git sync."""
import os, csv, io, math, time, datetime as dt
import pdh_paper as base
from pdh_paper import now, log, load, save, post, IST

# ---------- SETTINGS ----------
CAPITAL = 500000
LOTS = 2
UNDER_ID, UNDER_SEG = 13, "IDX_I"
OPT_SEG = "NSE_FNO"
MIN_DTE = 1                       # option expiry at least this many days away
SL_PCT = 0.20                     # 1R = 20% of the entry premium
FINAL_R = 5
SLIP = 0.003                      # 0.3% of premium each side
STT_RATE = 0.0015                 # on the sell premium (0.15%): check your contract note
EXCH_RATE = 0.0003503             # NSE options, on buy and sell premium
STAMP_RATE = 0.00003              # buy side
POLL = 10
SYNC_EVERY = 2 * 60
BAR_MIN = 5
BAR_DELAY = 8
HIST_DAYS = 15                    # calendar days of 1-minute candles (about 10 sessions) for the 30-minute HMA
ST_LEN, ST_MULT = 10, 3.0
HMA_LEN = 75
HMA_BAR_MIN = 30
RANGE_START, RANGE_END = dt.time(9, 15), dt.time(9, 30)
FIRST_SIGNAL_END = dt.time(9, 35)
LAST_ENTRY = dt.time(14, 30)
SQUARE_OFF = dt.time(15, 15)
END = dt.time(15, 30)
MAX_TRADES = 3
TREND_EXIT = "BOTH"               # BOTH = Supertrend against AND close beyond the HMA; OFF = ladder and stop only

base.COLS = COLS = {
    "nopt_positions.csv": ["id", "stock", "symbol", "secid", "setup",
                           "entry_date", "entry_time", "fill", "qty", "sl",
                           "t1p", "t2", "t3", "t4", "t5", "stage", "days", "ltp", "best", "worst",
                           "best_time"],
    "nopt_trades.csv": ["trade_id", "stock", "symbol", "setup", "entry_date",
                        "entry_time", "entry_price", "qty", "exit_date",
                        "exit_time", "exit_price", "exit_reason",
                        "gross_pnl", "costs", "net_pnl", "r_multiple",
                        "best", "worst", "mfe_pct", "mae_pct", "best_time"],
    "nopt_pending.csv": ["symbol", "setup", "entry", "sl", "t1", "t2",
                         "qty", "ltp"],
    "nopt_account.csv": base.COLS["pdh_account.csv"],
}


# ---------- CONTRACTS AND PRICES ----------
def load_options():
    """-> (options of the chosen expiry, expiry is today?)"""
    today = now().date()
    rows, seen = [], set()
    for r in csv.DictReader(io.StringIO(base.master_text())):
        if r.get("SEM_EXM_EXCH_ID") != "NSE" or r.get("SEM_INSTRUMENT_NAME") != "OPTIDX":
            continue
        parts = r["SEM_TRADING_SYMBOL"].split("-")
        if len(parts) < 4 or "-".join(parts[:-3]) != "NIFTY":
            continue
        exp = r["SEM_EXPIRY_DATE"][:10]
        if not exp:
            continue
        seen.add(exp)
        rows.append(dict(secid=int(r["SEM_SMST_SECURITY_ID"]), expiry=exp,
                         strike=float(r["SEM_STRIKE_PRICE"]), side=r["SEM_OPTION_TYPE"],
                         lot=int(float(r["SEM_LOT_UNITS"]))))
    if not rows:
        raise RuntimeError("No NIFTY index options found in the Dhan master")
    expiry_today = str(today) in seen
    ok = [r for r in rows if (dt.date.fromisoformat(r["expiry"]) - today).days >= MIN_DTE]
    if not ok:
        return [], expiry_today
    near = min(r["expiry"] for r in ok)
    chosen = [r for r in ok if r["expiry"] == near]
    log(f"NIFTY options: {len(chosen)} contracts expiring {near}, lot {chosen[0]['lot']}")
    return chosen, expiry_today


def quotes(opt_ids):
    body = {UNDER_SEG: [UNDER_ID]}
    if opt_ids:
        body[OPT_SEG] = [int(i) for i in opt_ids]
    data = post("/marketfeed/ohlc", body)["data"]
    return {int(k): float(v["last_price"]) for seg in data.values() for k, v in seg.items()}


def fresh_price(opt, spot):
    data = post("/marketfeed/ohlc", {OPT_SEG: [opt["secid"]]})["data"]
    v = {int(k): x for seg in data.values() for k, x in seg.items()}.get(opt["secid"])
    if not v:
        return 0
    ltp = float(v["last_price"])
    intrinsic = max(0.0, spot - opt["strike"]) if opt["side"] == "CE" else max(0.0, opt["strike"] - spot)
    if ltp <= 0 or ltp < 0.8 * intrinsic:
        print(f"  {opt['strike']:g} {opt['side']}: price {ltp} not usable (intrinsic {intrinsic:.2f})", flush=True)
        return 0
    return ltp


def charges(buy_val, sell_val):
    brk = 40.0
    exch = EXCH_RATE * (buy_val + sell_val)
    sebi = 10 / 1e7 * (buy_val + sell_val)
    gst = 0.18 * (brk + exch + sebi)
    return round(brk + exch + sebi + gst + STT_RATE * sell_val + STAMP_RATE * buy_val, 2)


# ---------- INDICATORS ----------
def supertrend(highs, lows, closes, n=ST_LEN, mult=ST_MULT):
    """direction list: 1 = green, -1 = red, 0 = not enough candles"""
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


def wma(vals, n):
    w = vals[-n:]
    k = len(w)
    return sum((i + 1) * x for i, x in enumerate(w)) / (k * (k + 1) / 2)


def hma_series(closes, n=HMA_LEN):
    """HMA value for every candle (None until there are enough candles)"""
    half, root = max(1, n // 2), max(1, int(round(math.sqrt(n))))
    raw = [None] * len(closes)
    for i in range(n - 1, len(closes)):
        seg = closes[:i + 1]
        raw[i] = 2 * wma(seg, half) - wma(seg, n)
    out = [None] * len(closes)
    for i in range(n - 1 + root - 1, len(closes)):
        out[i] = wma([x for x in raw[:i + 1] if x is not None], root)
    return out


def build_bars(rows, cut, minutes):
    """rows: sorted (naive datetime, o, h, l, c) 1-minute candles -> finished candles
    [(bar_end, o, h, l, c)], buckets aligned to 9:15"""
    buckets = {}
    for t, o, h, l, c in rows:
        k = (t.date(), ((t.hour * 60 + t.minute) - 555) // minutes)
        b = buckets.get(k)
        if b is None:
            buckets[k] = [o, h, l, c]
        else:
            b[1], b[2], b[3] = max(b[1], h), min(b[2], l), c
    out = []
    for (d, k), b in sorted(buckets.items()):
        start = dt.datetime.combine(d, dt.time(9, 15)) + dt.timedelta(minutes=minutes * k)
        end = start + dt.timedelta(minutes=minutes)
        if end <= cut:
            out.append((end, b[0], b[1], b[2], b[3]))
    return out


def fetch_rows():
    today = now().date()
    d = post("/charts/intraday", {
        "securityId": str(UNDER_ID), "exchangeSegment": UNDER_SEG, "instrument": "INDEX",
        "interval": "1", "oi": False,
        "fromDate": f"{today - dt.timedelta(days=HIST_DAYS)} 09:00:00",
        "toDate": f"{today} 15:35:00"})
    rows = []
    for t, o, h, l, c in zip(d.get("timestamp") or [], d.get("open") or [], d.get("high") or [],
                             d.get("low") or [], d.get("close") or []):
        rows.append((dt.datetime.fromtimestamp(float(t), IST).replace(tzinfo=None),
                     float(o), float(h), float(l), float(c)))
    rows.sort()
    return rows


def analyse(rows, cut):
    """-> dict with the range, Supertrend, HMA and the signal of the last two finished 5-minute candles, or None"""
    today = cut.date()
    rng = [r for r in rows if r[0].date() == today and RANGE_START <= r[0].time() < RANGE_END]
    if len(rng) < 10:
        return None
    rh, rl = max(r[2] for r in rng), min(r[3] for r in rng)
    b5 = build_bars(rows, cut, BAR_MIN)
    b30 = build_bars(rows, cut, HMA_BAR_MIN)
    if len(b5) < 3:
        return None
    dirs = supertrend([b[2] for b in b5], [b[3] for b in b5], [b[4] for b in b5])
    hv = hma_series([b[4] for b in b30])
    h30 = [(b30[i][0], hv[i]) for i in range(len(b30)) if hv[i] is not None]

    def hma_at(end):
        v = None
        for e, x in h30:
            if e <= end:
                v = x
        return v

    def sig(i):
        end, o, h, l, c = b5[i]
        if end.date() != today or end.time() < FIRST_SIGNAL_END:
            return 0
        hm = hma_at(end)
        if hm is None or dirs[i] == 0:
            return 0
        if c > rh and dirs[i] == 1 and c > hm:
            return 1
        if c < rl and dirs[i] == -1 and c < hm:
            return -1
        return 0

    i = len(b5) - 1
    last = b5[i]
    hm = hma_at(last[0])
    return dict(rh=rh, rl=rl, end=last[0], close=last[4], dir=dirs[i], hma=hm,
                sig=sig(i), prev=sig(i - 1), n5=len(b5), n30=len(h30))


# ---------- BOOK ----------
class Book:
    def __init__(self):
        self.pos = load("nopt_positions.csv")
        for p in self.pos:
            for k in ("fill", "sl", "t1p", "t2", "t3", "t4", "t5", "ltp", "best", "worst"):
                p[k] = float(p[k])
            for k in ("id", "qty", "secid", "stage"):
                p[k] = int(float(p[k]))
            p["best_time"] = p.get("best_time") or ""
        self.trades = load("nopt_trades.csv")
        self.account = load("nopt_account.csv")
        self.watch = []

    def realized(self):
        return sum(float(t["net_pnl"]) for t in self.trades)

    def used(self):
        return sum(p["fill"] * p["qty"] for p in self.pos)

    def cash(self):
        return CAPITAL + self.realized() - self.used()

    def today_count(self):
        d = str(now().date())
        return sum(1 for t in self.trades if t["entry_date"] == d) + sum(1 for p in self.pos if p["entry_date"] == d)

    def buy(self, opt, price, setup):
        fill = round(price * (1 + SLIP), 2)
        qty = opt["lot"] * LOTS
        if fill * qty > self.cash():
            log("NIFTY skipped, not enough cash")
            return False
        rpu = round(fill * SL_PCT, 2)
        name = f"NIFTY {dt.date.fromisoformat(opt['expiry']).strftime('%d%b').upper()} {opt['strike']:g} {opt['side']}"
        nid = 1 + max([int(t["trade_id"]) for t in self.trades] + [p["id"] for p in self.pos] + [0])
        p = dict(id=nid, stock="NIFTY", symbol=name, secid=opt["secid"], setup=setup,
                 entry_date=str(now().date()), entry_time=f"{now():%H:%M:%S}",
                 fill=fill, qty=qty, sl=round(fill - rpu, 2),
                 t1p=round(fill + rpu, 2), t2=round(fill + 2 * rpu, 2), t3=round(fill + 3 * rpu, 2),
                 t4=round(fill + 4 * rpu, 2), t5=round(fill + FINAL_R * rpu, 2), stage=0,
                 days=0, ltp=price, best=price, worst=price, best_time=f"{now():%H:%M:%S}")
        self.pos.append(p)
        log(f"NIFTY BUY {name} {qty} @ {fill} (value Rs {fill * qty:.0f}) SL {p['sl']} +1R {p['t1p']} "
            f"final {p['t5']} [{setup}]")
        return True

    def manage(self, p, price, t):
        """ladder, stop and square off; True if the position was closed"""
        p["ltp"] = price
        if price > p["best"]:
            p["best"], p["best_time"] = price, f"{now():%H:%M:%S}"
        p["worst"] = min(p["worst"], price)
        rpu = p["t1p"] - p["fill"]
        reason = None
        if p["entry_date"] < str(now().date()):
            reason = "OLD POSITION"
        elif price >= p["t5"]:
            reason = "T5 TARGET 1:5"
        elif price <= p["sl"]:
            reason = "TRAIL STOP" if p["stage"] > 0 else "STOP LOSS"
        elif t >= SQUARE_OFF:
            reason = "3:15 EXIT"
        if reason:
            self.sell(p, price, reason)
            return True
        stage = min(FINAL_R - 1, int((p["best"] - p["fill"]) / rpu + 1e-9)) if rpu > 0 else 0
        if stage > p["stage"]:
            p["stage"] = stage
            p["sl"] = round(p["fill"] + (stage - 1) * rpu, 2)
            log(f"{p['symbol']} reached +{stage}R, stop moved to {p['sl']}")
        return False

    def sell(self, p, price, reason):
        px = round(price * (1 - SLIP), 2)
        gross = (px - p["fill"]) * p["qty"]
        cost = charges(p["fill"] * p["qty"], px * p["qty"])
        net = gross - cost
        risk = (p["t1p"] - p["fill"]) * p["qty"]
        self.trades.append(dict(
            trade_id=p["id"], stock=p["stock"], symbol=p["symbol"], setup=p["setup"],
            entry_date=p["entry_date"], entry_time=p["entry_time"],
            entry_price=p["fill"], qty=p["qty"],
            exit_date=str(now().date()), exit_time=f"{now():%H:%M:%S}",
            exit_price=px, exit_reason=reason, gross_pnl=round(gross, 2),
            costs=cost, net_pnl=round(net, 2),
            r_multiple=round(net / risk, 2) if risk else 0,
            best=p["best"], worst=p["worst"],
            mfe_pct=round(p["best"] / p["fill"] - 1, 4),
            mae_pct=round(p["worst"] / p["fill"] - 1, 4),
            best_time=p["best_time"]))
        self.pos.remove(p)
        log(f"NIFTY SELL {p['symbol']} @ {px} [{reason}] net Rs {net:.0f}")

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
        save("nopt_positions.csv", self.pos)
        save("nopt_trades.csv", self.trades)
        save("nopt_pending.csv", self.watch)
        save("nopt_account.csv", self.account)


# ---------- MAIN ----------
def trend_against(side, ctx):
    if TREND_EXIT != "BOTH" or ctx["hma"] is None:
        return False
    if side == "CE":
        return ctx["dir"] == -1 and ctx["close"] < ctx["hma"]
    return ctx["dir"] == 1 and ctx["close"] > ctx["hma"]


def main():
    stop_at = os.getenv("STOP_AT")
    stop_at = dt.time.fromisoformat(stop_at) if stop_at else None
    if now().weekday() >= 5 or now().time() >= END:
        log("Market closed. Exit.")
        return
    if stop_at and now().time() >= stop_at:
        log("Past STOP_AT, the next job takes over.")
        return
    options, expiry_today = load_options()
    book = Book()
    if expiry_today and not book.pos:
        log("Nifty expiry day: this strategy trades the other days. Exit.")
        return
    if not options and not book.pos:
        log("No Nifty option expiry at least 1 day away. Exit.")
        return
    book.write()
    base.sync()
    while now().time() < dt.time(9, 15, 30):
        time.sleep(5)
    log("Nifty options watcher started")
    ctx, slot = None, None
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
            px = quotes([p["secid"] for p in book.pos])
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
        spot = px.get(UNDER_ID, 0)
        event = False
        for p in list(book.pos):
            if px.get(p["secid"], 0) > 0:
                event |= book.manage(p, px[p["secid"]], t)
        n = now().replace(tzinfo=None)
        cut = n - dt.timedelta(seconds=BAR_DELAY)
        new_slot = (cut.hour * 60 + cut.minute - 555) // BAR_MIN
        if new_slot != slot and t >= dt.time(9, 20):
            slot = new_slot
            try:
                c = analyse(fetch_rows(), cut)
            except Exception as e:
                if "HTTP 401" in str(e) or "HTTP 403" in str(e):
                    raise
                print("candle error:", e, flush=True)
                c = None
            if c:
                ctx = c
                log(f"5m candle {c['end']:%H:%M} close {c['close']:g} | range {c['rl']:g}-{c['rh']:g} | "
                    f"ST {'GREEN' if c['dir'] == 1 else 'RED' if c['dir'] == -1 else '?'} | "
                    f"HMA30 {'%.1f' % c['hma'] if c['hma'] else 'n/a'} | signal {c['sig']} (before {c['prev']})")
                for p in list(book.pos):                          # trend exit: both indicators against the trade
                    if trend_against(p["symbol"][-2:], c) and px.get(p["secid"], 0) > 0:
                        book.sell(p, px[p["secid"]], "TREND EXIT")
                        event = True
                if (c["sig"] != 0 and c["sig"] != c["prev"] and not book.pos and options
                        and FIRST_SIGNAL_END <= t < LAST_ENTRY and book.today_count() < MAX_TRADES
                        and spot > 0 and not expiry_today):
                    side = "CE" if c["sig"] == 1 else "PE"
                    opt = min((o for o in options if o["side"] == side), key=lambda o: abs(o["strike"] - spot))
                    try:
                        time.sleep(1.2)
                        price = fresh_price(opt, spot)
                    except Exception as e:
                        print("option price error:", e, flush=True)
                        price = 0
                    if price > 0 and book.buy(opt, price, f"RANGE+ST+HMA {side}"):
                        event = True
        if ctx and options:
            book.watch = []
            if not book.pos and book.today_count() < MAX_TRADES and t < LAST_ENTRY:
                lot = options[0]["lot"] * LOTS
                book.watch = [dict(symbol="NIFTY CE above range high", setup="RANGE+ST+HMA", entry=ctx["rh"],
                                   sl="-", t1="-", t2="-", qty=lot, ltp=spot),
                              dict(symbol="NIFTY PE below range low", setup="RANGE+ST+HMA", entry=ctx["rl"],
                                   sl="-", t1="-", t2="-", qty=lot, ltp=spot)]
        book.write()
        if time.time() - last_beat >= 300:
            last_beat = time.time()
            print(f"[{now():%H:%M}] NIFTY {spot:g} | open {len(book.pos)} | trades today {book.today_count()} | "
                  f"net Rs {book.realized():.0f}", flush=True)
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

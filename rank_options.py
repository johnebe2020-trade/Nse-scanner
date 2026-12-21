"""RANK OPTIONS - LIVE PAPER, no real orders. Three exit styles (A, B, C) run side by side on the same entries.
IDEA  At 9:30 the F&O stocks are ranked by % change since yesterday's close. The top 10 are CALL candidates, the
bottom 10 are PUT candidates. A one-candle spike (one 5-minute candle made 60% or more of the move) is dropped.
ENTRY (all in the direction of the rank; PUT is the exact mirror)
  The FIRST candle is the 5-minute candle 9:30-9:35. Its high (FH) and low (FL) are the key levels.
  FIRST    one of the next two candles (9:35 or 9:40) closes above FH, and not more than 0.6% above it -> buy CALL
  RECROSS  no chasing: if the stock ran away (closed more than 0.6% above FH) or never closed above FH in the first
           two candles, we wait for a pullback; a later candle that closes back above FH after a candle at/below it
           is the entry (green candle, not more than 0.6% above FH)
  HLBREAK  in the same waiting state: a higher low is formed and a candle closes above the nearest resistance
           (highest high of the last 6 candles) and above FH -> buy
  The idea is dead for the day if any candle closes below FL. One entry per stock per day.
  Gates: Nifty must be with the trade (CALL: up on the day and above its day average; PUT: mirror), live price must
  still be beyond FH, stop distance (live price to FL) between 0.3% and 1.5%, no entry after 12:00, option ATM of the
  nearest expiry with a fresh price, max 3 open per variant, capital Rs 1,00,000 per variant, 2 lots (1 lot if 2 lots
  cost more than Rs 30,000), at most Rs 30,000 premium per position.
EXIT STYLES
  A RIDE   stop = FL (stock price). At +1R (stock moves one stop distance) the stop goes to the entry price, then
           it trails the lowest low of the last 6 completed 5-minute candles (PUT: highest high). No target.
           Also exits at once if the stock falls out of the top/bottom 20 of the rank AND is back below FH.
  B HALF   same as A, but at +1R half of the lots are sold (needs 2 lots), the rest trails like A.
  C FIXED  option rupee rules like the other strategies: stop Rs 500, +500 starts the trail (250 below the best),
           +1000 full exit. The stock-based stop is not used.
  All variants: square off 15:15, anything left from an earlier day is closed.
Files per variant (a, b, c): rank_a_positions.csv rank_a_trades.csv rank_a_pending.csv rank_a_account.csv (same for b, c)
Logs: rank_signals.csv (every candidate decision), rank_cands.json (today's candidates, for the second job)"""
import os, csv, io, json, time, statistics, datetime as dt
import requests
import pdh_paper as base
from pdh_paper import now, log, load, save, post, IST

base.EXTRA_FILES.extend(["rank_signals.csv", "rank_cands.json"])

# ---------- SETTINGS ----------
SYMBOLS = base.SYMBOLS
CAPITAL = 100000
LOTS = 2
MAX_OPEN = 3
MAX_POS_VALUE = 30000
SL_RS, T1_RS, T2_RS, TRAIL_RS = 500, 500, 1000, 250
SLIP = 0.003
CHARGES = 60
TOPN = 10
OUT_RANK = 20                     # story-failed exit: out of the top/bottom 20
SNAP_AT = dt.time(9, 30, 5)
FIRST_START = dt.time(9, 30)
SPIKE_RATIO = 0.6
MAX_EXT = 0.006
MIN_STOP, MAX_STOP = 0.003, 0.015
TRAIL_BARS = 6
LAST_ENTRY = dt.time(12, 0)
SQUARE_OFF = dt.time(15, 15)
BAR_MIN = 5
BAR_DELAY = 8
CALL_GAP = 0.25
POLL = 10
SYNC_EVERY = 120
VARIANTS = ("A", "B", "C")
NIFTY_ID = 13

POS_COLS = ["id", "stock", "symbol", "secid", "setup", "entry_date", "entry_time", "fill", "qty", "sl", "t1p",
            "t2", "days", "ltp", "best", "worst", "best_time", "side", "spot0", "ssl", "r0", "fh", "bestspot",
            "lock", "half", "lot"]
TRD_COLS = ["trade_id", "stock", "symbol", "setup", "entry_date", "entry_time", "entry_price", "qty", "exit_date",
            "exit_time", "exit_price", "exit_reason", "gross_pnl", "costs", "net_pnl", "r_multiple", "best",
            "worst", "mfe_pct", "mae_pct", "best_time", "spot_entry", "spot_exit"]
PEN_COLS = ["symbol", "setup", "entry", "sl", "t1", "t2", "qty", "ltp"]
SIGNAL_COLS = ["date", "time", "stock", "side", "rank", "chg_pct", "spike_share", "persistent", "event", "fh",
               "fl", "close", "live", "nifty", "result", "reason"]
base.COLS = COLS = {}
for _v in VARIANTS:
    p = "rank_%s_" % _v.lower()
    COLS[p + "positions.csv"] = POS_COLS
    COLS[p + "trades.csv"] = TRD_COLS
    COLS[p + "pending.csv"] = PEN_COLS
    COLS[p + "account.csv"] = ["date", "cash", "invested_at_cost", "open_positions", "market_value", "equity",
                               "realized_pnl_total", "closed_trades", "pending_orders"]


# ---------- CONTRACTS AND PRICES ----------
def load_options():
    today = str(now().date())
    out = {s: [] for s in SYMBOLS}
    for r in csv.DictReader(io.StringIO(base.master_text())):
        if r.get("SEM_EXM_EXCH_ID") != "NSE" or r.get("SEM_INSTRUMENT_NAME") != "OPTSTK":
            continue
        parts = r["SEM_TRADING_SYMBOL"].split("-")
        s = "-".join(parts[:-3]) if len(parts) >= 4 else parts[0]
        exp = r["SEM_EXPIRY_DATE"][:10]
        if s in out and exp > today:
            out[s].append(dict(secid=int(r["SEM_SMST_SECURITY_ID"]), expiry=exp,
                               strike=float(r["SEM_STRIKE_PRICE"]), side=r["SEM_OPTION_TYPE"],
                               lot=int(float(r["SEM_LOT_UNITS"]))))
    res = {}
    for s, rows in out.items():
        if rows:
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
    return {int(k): float(v["last_price"]) for seg in data.values() for k, v in seg.items()}


def fresh_price(opt, spot):
    data = post("/marketfeed/ohlc", {"NSE_FNO": [opt["secid"]]})["data"]
    v = {int(k): x for seg in data.values() for k, x in seg.items()}.get(opt["secid"])
    if not v:
        return 0
    ltp = float(v["last_price"])
    o = v.get("ohlc") or {}
    if float(o.get("open", 0) or 0) <= 0 or float(o.get("high", 0) or 0) <= 0:
        return 0
    lo, hi = float(o.get("low", 0) or 0), float(o.get("high", 0) or 0)
    if lo > 0 and not (lo * 0.99 <= ltp <= hi * 1.01):
        return 0
    intrinsic = max(0.0, spot - opt["strike"]) if opt["side"] == "CE" else max(0.0, opt["strike"] - spot)
    return 0 if ltp < 0.8 * intrinsic else ltp


def prev_closes(ids, syms):
    out = {}
    today = now().date()
    for s in syms:
        try:
            d = post("/charts/historical", {
                "securityId": str(ids[s]), "exchangeSegment": "NSE_EQ", "instrument": "EQUITY",
                "expiryCode": 0, "oi": False,
                "fromDate": str(today - dt.timedelta(days=15)), "toDate": str(today)})
            days = [(dt.datetime.fromtimestamp(t, IST).date(), float(c)) for t, c in zip(d["timestamp"], d["close"])]
            days = [x for x in days if x[0] < today]
            if days:
                out[s] = max(days)[1]
        except Exception as e:
            if "HTTP 401" in str(e) or "HTTP 403" in str(e):
                raise
        time.sleep(0.35)
    return out


def fetch_bars(sec_id, today):
    d = post("/charts/intraday", {
        "securityId": str(int(sec_id)), "exchangeSegment": "NSE_EQ", "instrument": "EQUITY",
        "interval": str(BAR_MIN), "oi": False,
        "fromDate": f"{today} 09:15:00", "toDate": f"{today} 15:30:00"})
    ts = d.get("timestamp") or []
    vols = d.get("volume") or [0] * len(ts)
    return [dict(start=dt.datetime.fromtimestamp(float(ts[i]), IST).replace(tzinfo=None),
                 open=float(d["open"][i]), high=float(d["high"][i]), low=float(d["low"][i]),
                 close=float(d["close"][i]), vol=float(vols[i] or 0)) for i in range(len(ts))]


def last_bar_start(n):
    t = n - dt.timedelta(seconds=BAR_DELAY)
    floor = t.replace(minute=t.minute - t.minute % BAR_MIN, second=0, microsecond=0)
    return floor - dt.timedelta(minutes=BAR_MIN)


_NIF = {}


def nifty_check(side):
    """(ok, text): Nifty up on the day and above its day average for CALL, mirror for PUT. NA passes."""
    c = _NIF.get("c")
    if not c or (now() - c[0]).total_seconds() > 60:
        st = None
        try:
            today = now().date()
            if "prev" not in _NIF or _NIF["prev"][0] != today:
                d = post("/charts/historical", {"securityId": str(NIFTY_ID), "exchangeSegment": "IDX_I",
                                                "instrument": "INDEX", "expiryCode": 0, "oi": False,
                                                "fromDate": str(today - dt.timedelta(days=12)), "toDate": str(today)})
                days = sorted((dt.datetime.fromtimestamp(t, IST).date(), float(cl))
                              for t, cl in zip(d["timestamp"], d["close"]))
                _NIF["prev"] = (today, [x for x in days if x[0] < today][-1][1])
            time.sleep(0.25)
            d = post("/charts/intraday", {"securityId": str(NIFTY_ID), "exchangeSegment": "IDX_I",
                                          "instrument": "INDEX", "interval": "5", "oi": False,
                                          "fromDate": f"{today} 09:15:00", "toDate": f"{today} 15:30:00"})
            tp = [(float(h) + float(l) + float(cl)) / 3 for h, l, cl in zip(d["high"], d["low"], d["close"])]
            last = float(d["close"][-1])
            st = dict(chg=last / _NIF["prev"][1] - 1, above=last >= sum(tp) / len(tp))
        except Exception as e:
            print("nifty state error:", e, flush=True)
        c = _NIF["c"] = (now(), st)
    st = c[1]
    if not st:
        return True, "NA"
    ok = (st["chg"] > 0 and st["above"]) if side == "CE" else (st["chg"] < 0 and not st["above"])
    return ok, f"{st['chg'] * 100:+.2f}% {'above' if st['above'] else 'below'} avg"


def add_signal(row):
    new = not os.path.exists("rank_signals.csv")
    with open("rank_signals.csv", "a", newline="") as f:
        w = csv.DictWriter(f, fieldnames=SIGNAL_COLS)
        if new:
            w.writeheader()
        w.writerow({k: row.get(k, "") for k in SIGNAL_COLS})


# ---------- CANDIDATE (entry state machine, one per ranked stock) ----------
class Cand:
    """All price comparisons are done in 'favourable' space: sgn = +1 for CALL, -1 for PUT, so one set of rules
    serves both sides."""

    def __init__(self, stock, side, rank, chg, spike_share):
        self.stock, self.side, self.rank, self.chg = stock, side, rank, chg
        self.sgn = 1 if side == "CE" else -1
        self.spike_share = spike_share
        self.persistent = ""
        self.state = "WAIT" if spike_share < SPIKE_RATIO else "SPIKE"
        self.bars = []                 # favourable-space candles from 9:30 on
        self.last_start = None
        self.fh = self.fl = None       # first candle levels, favourable space

    def real(self, x):
        return self.sgn * x

    def feed(self, b):
        """b: raw candle. Returns an event name (FIRST / RECROSS / HLBREAK) or None."""
        s = self.sgn
        t = dict(o=s * b["open"], c=s * b["close"], h=max(s * b["high"], s * b["low"]),
                 l=min(s * b["high"], s * b["low"]))
        self.last_start = b["start"]
        self.bars.append(t)
        n = len(self.bars) - 1
        if n == 0:
            self.fh, self.fl = t["h"], t["l"]
            return None
        if self.state in ("DEAD", "DONE", "SPIKE"):
            return None
        scale = abs(self.fh)
        if t["c"] < self.fl:
            self.state = "DEAD"
            return None
        ext = (t["c"] - self.fh) / scale
        if self.state == "WAIT":
            if n <= 2:
                if t["c"] > self.fh:
                    if ext <= MAX_EXT:
                        self.state = "DONE"
                        return "FIRST"
                    self.state = "PULL"                  # ran away: no chasing
                elif n == 2:
                    self.state = "PULL"
            return None
        if self.state == "PULL":
            prev = self.bars[-2]
            if t["c"] > self.fh and prev["c"] <= self.fh + 0.0005 * scale and t["c"] > t["o"] and ext <= MAX_EXT:
                self.state = "DONE"
                return "RECROSS"
            if len(self.bars) >= 8 and t["c"] > t["o"] and t["c"] > self.fh:
                res = max(x["h"] for x in self.bars[-7:-1])
                low_now = min(x["l"] for x in self.bars[-3:])
                low_before = min(x["l"] for x in self.bars[-6:-3])
                if t["c"] > res and low_now > low_before and (t["c"] - res) / scale <= MAX_EXT:
                    self.state = "DONE"
                    return "HLBREAK"
        return None

    def to_dict(self):
        return dict(stock=self.stock, side=self.side, rank=self.rank, chg=self.chg, spike_share=self.spike_share,
                    persistent=self.persistent)


# ---------- BOOK (one per variant) ----------
class Book:
    def __init__(self, v):
        self.v = v
        self.pre = "rank_%s_" % v.lower()
        self.f_pos, self.f_trd = self.pre + "positions.csv", self.pre + "trades.csv"
        self.f_pen, self.f_acc = self.pre + "pending.csv", self.pre + "account.csv"
        self.pos = load(self.f_pos)
        for p in self.pos:
            for k in ("fill", "sl", "t1p", "t2", "ltp", "best", "spot0", "ssl", "r0", "fh", "bestspot"):
                p[k] = float(p.get(k) or 0)
            p["worst"] = float(p.get("worst") or p["ltp"])
            for k in ("id", "qty", "secid", "lock", "half", "lot"):
                p[k] = int(float(p.get(k) or 0))
            p["best_time"] = p.get("best_time") or ""
        self.trades = load(self.f_trd)
        self.account = load(self.f_acc)
        self.watch = []

    def realized(self):
        return sum(float(t["net_pnl"]) for t in self.trades)

    def used(self):
        return sum(p["fill"] * p["qty"] for p in self.pos)

    def cash(self):
        return CAPITAL + self.realized() - self.used()

    def today_rows(self):
        d = str(now().date())
        return [r for r in self.pos + self.trades if r["entry_date"] == d]

    def buy(self, stock, opt, price, setup, side, spot, ssl, fh):
        fill = round(price * (1 + SLIP), 2)
        qty = opt["lot"] * LOTS
        if fill * qty > MAX_POS_VALUE and LOTS > 1:
            qty = opt["lot"]
        if fill * qty > MAX_POS_VALUE:
            return False, "lot too big"
        if fill * qty > self.cash():
            return False, "no cash"
        nid = 1 + max([int(t["trade_id"]) for t in self.trades] + [p["id"] for p in self.pos] + [0])
        name = f"{stock} {opt['strike']:g} {opt['side']}"
        r0 = abs(spot - ssl)
        sgn = 1 if side == "CE" else -1
        if self.v == "C":
            sl, t1p, t2 = fill - SL_RS / qty, fill + T1_RS / qty, fill + T2_RS / qty
        else:                                # display only: option price when the stock reaches the stop (delta 0.5)
            sl, t1p, t2 = fill - 0.5 * r0, fill + 0.5 * r0, fill + r0
        p = dict(id=nid, stock=stock, symbol=name, secid=opt["secid"], setup=setup, entry_date=str(now().date()),
                 entry_time=f"{now():%H:%M:%S}", fill=fill, qty=qty, sl=round(sl, 2), t1p=round(t1p, 2),
                 t2=round(t2, 2), days=0, ltp=price, best=price, worst=price, best_time=f"{now():%H:%M:%S}",
                 side=side, spot0=spot, ssl=ssl, r0=r0, fh=fh, bestspot=spot, lock=0, half=0, lot=opt["lot"])
        self.pos.append(p)
        log(f"BUY [{self.v}] {name} {qty} @ {fill} [{setup}] stock {spot} stop {ssl}")
        return True, ""

    def sell(self, p, price, reason, spot, qty=None):
        qty = qty or p["qty"]
        px = round(price * (1 - SLIP), 2)
        gross = (px - p["fill"]) * qty
        net = gross - CHARGES
        base_r = SL_RS if self.v == "C" else max(0.5 * p["r0"] * qty, 1)
        self.trades.append(dict(
            trade_id=p["id"], stock=p["stock"], symbol=p["symbol"], setup=p["setup"],
            entry_date=p["entry_date"], entry_time=p["entry_time"], entry_price=p["fill"], qty=qty,
            exit_date=str(now().date()), exit_time=f"{now():%H:%M:%S}", exit_price=px, exit_reason=reason,
            gross_pnl=round(gross, 2), costs=CHARGES, net_pnl=round(net, 2), r_multiple=round(net / base_r, 2),
            best=p["best"], worst=p["worst"], mfe_pct=round(p["best"] / p["fill"] - 1, 4),
            mae_pct=round(p["worst"] / p["fill"] - 1, 4), best_time=p["best_time"], spot_entry=p["spot0"],
            spot_exit=spot))
        log(f"SELL [{self.v}] {p['symbol']} {qty} @ {px} [{reason}] net Rs {net:.0f}")
        if qty >= p["qty"]:
            self.pos.remove(p)
        else:
            p["qty"] -= qty

    def manage(self, p, price, spot, t, rank_out, trail_ssl):
        """price = option price, spot = stock price, rank_out = story failed (A/B), trail_ssl = new trailing stop
        from completed candles or None. Returns True if the position was closed."""
        p["ltp"] = price
        if price > p["best"]:
            p["best"], p["best_time"] = price, f"{now():%H:%M:%S}"
        p["worst"] = min(p["worst"], price)
        sgn = 1 if p["side"] == "CE" else -1
        if spot > 0:
            p["bestspot"] = max(p["bestspot"], spot) if sgn > 0 else min(p["bestspot"], spot)
        if p["entry_date"] < str(now().date()):
            self.sell(p, price, "OLD POSITION", spot)
            return True
        if t >= SQUARE_OFF:
            self.sell(p, price, "3:15 EXIT", spot)
            return True
        if self.v == "C":
            reason = None
            if price <= p["sl"]:
                reason = "TRAIL STOP" if p["sl"] > p["fill"] else "STOP LOSS"
            elif price >= p["t2"]:
                reason = "T2 TARGET"
            if reason:
                self.sell(p, price, reason, spot)
                return True
            if price >= p["t1p"] or p["best"] >= p["t1p"]:
                new = round(p["best"] - TRAIL_RS / p["qty"], 2)
                if new > p["sl"]:
                    p["sl"] = new
            return False
        if spot <= 0:
            return False
        if sgn * (spot - p["ssl"]) <= 0:
            self.sell(p, price, "TRAIL STOP" if sgn * (p["ssl"] - p["spot0"]) >= 0 else "STOCK STOP", spot)
            return True
        if rank_out and sgn * (spot - p["fh"]) < 0:
            self.sell(p, price, "STORY FAILED", spot)
            return True
        if not p["lock"] and sgn * (p["bestspot"] - p["spot0"]) >= p["r0"]:       # +1R reached
            p["lock"] = 1
            p["ssl"] = max(p["ssl"], p["spot0"]) if sgn > 0 else min(p["ssl"], p["spot0"])
            if self.v == "B" and not p["half"] and p["qty"] >= 2 * p["lot"]:
                p["half"] = 1
                self.sell(p, price, "HALF AT +1R", spot, qty=(p["qty"] // p["lot"] // 2) * p["lot"])
        if p["lock"] and trail_ssl is not None:
            p["ssl"] = max(p["ssl"], trail_ssl) if sgn > 0 else min(p["ssl"], trail_ssl)
        return False

    def write(self):
        mv = sum(p["ltp"] * p["qty"] for p in self.pos)
        row = dict(date=str(now().date()), cash=round(self.cash(), 2), invested_at_cost=round(self.used(), 2),
                   open_positions=len(self.pos), market_value=round(mv, 2), equity=round(self.cash() + mv, 2),
                   realized_pnl_total=round(self.realized(), 2), closed_trades=len(self.trades),
                   pending_orders=len(self.watch))
        self.account = [a for a in self.account if a["date"] != row["date"]] + [row]
        save(self.f_pos, self.pos)
        save(self.f_trd, self.trades)
        save(self.f_pen, self.watch)
        save(self.f_acc, self.account)


# ---------- SNAPSHOT ----------
def spike_share(bars):
    """biggest single 5-minute move of the opening 15 minutes as a share of the whole move (direction of the move)"""
    rb = [b for b in bars if dt.time(9, 15) <= b["start"].time() < FIRST_START]
    if len(rb) < 2:
        return 0.0
    total = rb[-1]["close"] - rb[0]["open"]
    if total == 0:
        return 0.0
    s = 1 if total > 0 else -1
    return max(s * (b["close"] - b["open"]) for b in rb) / (s * total)


def rank_now(syms, ids, pc, px):
    rows = []
    for s in syms:
        ltp, prev = px.get(ids[s], 0), pc.get(s, 0)
        if ltp > 0 and prev > 0:
            rows.append((s, (ltp / prev - 1) * 100))
    rows.sort(key=lambda r: -r[1])
    n = len(rows)
    return {s: (i + 1, n - i, chg) for i, (s, chg) in enumerate(rows)}      # stock -> (rank_gain, rank_loss, chg)


def take_snapshot(ids, syms, pc, today):
    px = quotes([ids[s] for s in syms], [])
    rk = rank_now(syms, ids, pc, px)
    if len(rk) < 50:
        raise RuntimeError(f"Only {len(rk)} stocks had price and previous close")
    ups = sorted(rk, key=lambda s: rk[s][0])[:TOPN]
    dns = sorted(rk, key=lambda s: rk[s][1])[:TOPN]
    cands = {}
    for side, group, idx in (("CE", ups, 0), ("PE", dns, 1)):
        for s in group:
            try:
                bars = fetch_bars(ids[s], today)
            except Exception as e:
                if "HTTP 401" in str(e) or "HTTP 403" in str(e):
                    raise
                bars = []
            time.sleep(CALL_GAP)
            cands[s] = Cand(s, side, rk[s][idx], round(rk[s][2], 2), round(spike_share(bars), 2))
    log("Top gainers: " + ", ".join(f"{s} {rk[s][2]:+.2f}%" for s in ups[:5]))
    log("Top losers: " + ", ".join(f"{s} {rk[s][2]:+.2f}%" for s in dns[:5]))
    spikes = [s for s, c in cands.items() if c.state == "SPIKE"]
    log(f"Candidates {len(cands)}, dropped as spikes: {spikes}")
    for s, c in cands.items():
        if c.state == "SPIKE":
            add_signal(dict(date=today, time=f"{now():%H:%M:%S}", stock=s, side=c.side, rank=c.rank, chg_pct=c.chg,
                            spike_share=c.spike_share, event="SNAPSHOT", result="DROPPED", reason="one-candle spike"))
    json.dump(dict(date=today, cands=[c.to_dict() for c in cands.values()]), open("rank_cands.json", "w"))
    return cands


def load_cands(today):
    try:
        d = json.load(open("rank_cands.json"))
    except Exception:
        return None
    if d.get("date") != today:
        return None
    out = {}
    for c in d["cands"]:
        k = Cand(c["stock"], c["side"], c["rank"], c["chg"], c["spike_share"])
        k.persistent = c.get("persistent", "")
        out[c["stock"]] = k
    return out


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
    syms = [s for s in SYMBOLS if s in options]
    today = str(now().date())
    books = {v: Book(v) for v in VARIANTS}
    for b in books.values():
        b.write()
    base.sync()

    cands = load_cands(today)
    pc = prev_closes(ids, syms)
    log(f"Previous close ready for {len(pc)} stocks")
    if cands is None:                                              # first job of the day: take the 9:30 snapshot
        while now().time() < SNAP_AT:
            if now().time() >= dt.time(10, 30):
                log("Too late for the 9:30 snapshot. Exit.")
                return
            time.sleep(1)
        if now().time() >= dt.time(9, 45):
            log("Started after 9:45: the 9:30 ranking cannot be rebuilt. No new entries today.")
            cands = {}
        else:
            cands = take_snapshot(ids, syms, pc, today)
    taken = {r["stock"] for b in books.values() for r in b.today_rows()}
    for s in taken:
        if s in cands:
            cands[s].state = "DONE"

    def advance(upto, execute):
        """feed finished candles up to 'upto' into every live candidate; returns events of the newest candle"""
        events = []
        for s, c in cands.items():
            if c.state in ("DEAD", "DONE", "SPIKE") or (c.last_start is not None and c.last_start >= upto):
                continue
            try:
                bars = fetch_bars(ids[s], today)
            except Exception as e:
                if "HTTP 401" in str(e) or "HTTP 403" in str(e):
                    raise
                continue
            finally:
                time.sleep(CALL_GAP)
            for b in bars:
                if b["start"].time() >= FIRST_START and b["start"] <= upto and \
                        (c.last_start is None or b["start"] > c.last_start):
                    ev = c.feed(b)
                    if ev and execute and b["start"] == upto:
                        events.append((s, ev, b))
        return events

    processed = last_bar_start(now().replace(tzinfo=None))
    advance(processed, False)                                       # replay what is already finished
    log(f"Rank Options watcher started, candidates {len(cands)} "
        f"({', '.join(f'{c.stock}:{c.state}' for c in cands.values())})")
    held_bars = {}
    last_sync = last_beat = time.time()
    fails = 0
    persistent_done = (not cands) or any(c.persistent != "" for c in cands.values())
    tries = 0
    last_full = 0.0
    rk = {}
    while True:
        t = now().time()
        if stop_at and t >= stop_at:
            log("Handing over to next job")
            break
        if t >= dt.time(15, 30) and not any(b.pos for b in books.values()):
            break
        held = {p["stock"] for b in books.values() for p in b.pos}
        try:
            need_full = (not persistent_done and t >= dt.time(9, 45, 5)) or \
                        (bool(held) and time.time() - last_full >= 30)
            if need_full:
                want = [ids[s] for s in syms]
            else:
                want = sorted({ids[s] for s, c in cands.items() if c.state in ("WAIT", "PULL")} |
                              {ids[s] for s in held})
            opts = [p["secid"] for b in books.values() for p in b.pos]
            px = quotes(want, opts) if (want or opts) else {}
            if need_full:
                last_full = time.time()
            fails = 0
        except Exception as e:
            fails += 1
            print("price error:", e, flush=True)
            if fails >= 30:
                base.sync()
                raise
            time.sleep(10)
            continue
        if need_full:
            rk = rank_now(syms, ids, pc, px)
        if not persistent_done and t >= dt.time(9, 45, 5) and cands:
            for s, c in cands.items():
                if s in rk:
                    r = rk[s][0] if c.side == "CE" else rk[s][1]
                    c.persistent = "1" if r <= TOPN else "0"
            json.dump(dict(date=today, cands=[c.to_dict() for c in cands.values()]), open("rank_cands.json", "w"))
            persistent_done = True
        bar = last_bar_start(now().replace(tzinfo=None))
        newbar = bar > processed
        if newbar:
            processed = bar
            for s in held:                                          # candles of held stocks for the trail
                try:
                    held_bars[s] = fetch_bars(ids[s], today)
                except Exception as e:
                    if "HTTP 401" in str(e) or "HTTP 403" in str(e):
                        raise
                time.sleep(CALL_GAP)
        event = False
        for b in books.values():                                    # exits
            for p in list(b.pos):
                opx = px.get(p["secid"], 0)
                if opx <= 0:
                    continue
                spot = px.get(ids[p["stock"]], 0)
                sgn = 1 if p["side"] == "CE" else -1
                rr = rk.get(p["stock"])
                rank_out = bool(rr) and (rr[0] if sgn > 0 else rr[1]) > OUT_RANK
                trail = None
                bl = [x for x in held_bars.get(p["stock"], []) if x["start"] <= processed]
                if len(bl) >= TRAIL_BARS:
                    last = bl[-TRAIL_BARS:]
                    trail = min(x["low"] for x in last) if sgn > 0 else max(x["high"] for x in last)
                event |= b.manage(p, opx, spot, t, rank_out, trail)
        if t >= dt.time(15, 30):
            break
        if newbar:
            tries = 0
        lagging = any(c.state in ("WAIT", "PULL") and (c.last_start is None or c.last_start < processed)
                      for c in cands.values())
        if lagging and tries < 8:                                   # entries (retry while a candle is not published yet)
            tries += 1
            evs = advance(processed, True)
            nif = {"CE": nifty_check("CE"), "PE": nifty_check("PE")} if evs else {}
            for s, ev, c in evs:
                cd = cands[s]
                live = px.get(ids[s], 0)
                fh, fl = cd.real(cd.fh), cd.real(cd.fl)
                sgn = cd.sgn
                result, why = "REJECT", ""
                ok = True
                if t >= LAST_ENTRY:
                    ok, why = False, "after the last entry time"
                elif not nif[cd.side][0]:
                    ok, why = False, f"Nifty not with the trade ({nif[cd.side][1]})"
                elif not (live > 0 and sgn * (live - fh) > 0):
                    ok, why = False, f"price {live} is back inside the first candle level {fh}"
                else:
                    risk = abs(live - fl) / live
                    if risk > MAX_STOP:
                        ok, why = False, f"stop {risk * 100:.2f}% away, too wide"
                if ok:
                    ssl = fl if abs(live - fl) / live >= MIN_STOP else live * (1 - sgn * MIN_STOP)
                    opt = min((o for o in options[s] if o["side"] == cd.side), key=lambda o: abs(o["strike"] - live))
                    try:
                        time.sleep(1.2)
                        price = fresh_price(opt, live)
                    except Exception as ex:
                        print("option price error:", ex, flush=True)
                        price = 0
                    if price <= 0:
                        ok, why = False, "no fresh option price"
                    else:
                        setup = f"RANK {'UP' if cd.side == 'CE' else 'DOWN'} {ev} {cd.side}"
                        res = []
                        for v, b in books.items():
                            if len(b.pos) >= MAX_OPEN:
                                res.append(f"{v}: 3 open")
                                continue
                            done, r = b.buy(s, opt, price, setup, cd.side, live, round(ssl, 2), fh)
                            res.append(f"{v}: {'taken' if done else r}")
                            event |= done
                        result, why = "TAKEN", "; ".join(res)
                add_signal(dict(date=today, time=f"{now():%H:%M:%S}", stock=s, side=cd.side, rank=cd.rank,
                                chg_pct=cd.chg, spike_share=cd.spike_share, persistent=cd.persistent, event=ev,
                                fh=round(fh, 2), fl=round(fl, 2), close=c["close"], live=live,
                                nifty=nif[cd.side][1], result=result, reason=why))
                log(f"RANK {ev} {s} {cd.side} -> {result} {why}")
        for b in books.values():
            b.watch = []
            for s, cd in cands.items():
                if cd.state in ("WAIT", "PULL") and not any(p["stock"] == s for p in b.pos) and cd.fh is not None:
                    sp = px.get(ids[s], 0)
                    fh = cd.real(cd.fh)
                    if sp and abs(sp / fh - 1) <= base.NEAR:
                        b.watch.append(dict(symbol=s, setup=f"RANK {cd.state} {cd.side} above FH" if cd.side == "CE"
                                            else f"RANK {cd.state} {cd.side} below FL", entry=round(fh, 2),
                                            sl="-", t1="-", t2="-", qty=options[s][0]["lot"] * LOTS, ltp=sp))
            b.write()
        if time.time() - last_beat >= 300:
            last_beat = time.time()
            print(f"[{now():%H:%M}] cands {sum(1 for c in cands.values() if c.state in ('WAIT', 'PULL'))} live | "
                  + " | ".join(f"{v} open {len(b.pos)} net {b.realized():.0f}" for v, b in books.items()), flush=True)
        if event or time.time() - last_sync >= SYNC_EVERY:
            base.sync()
            last_sync = time.time()
        if t >= SQUARE_OFF and not any(b.pos for b in books.values()):
            break
        time.sleep(POLL)
    for b in books.values():
        b.write()
    base.sync()
    log("Done. " + " | ".join(f"{v} net Rs {b.realized():.0f}" for v, b in books.items()))


if __name__ == "__main__":
    main()

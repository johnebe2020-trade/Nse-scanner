"""CPR breakout on stock OPTIONS (ATM) - LIVE PAPER (no real orders).
Capital Rs 5,00,000 | Rs 25,000 per trade | max 20 open | one trade per stock per day.
Levels: daily CPR (previous day) and weekly CPR (last completed week), CPR = [min(BC,TC), max(BC,TC)].
Signals on 5-min candle CLOSES, candles closing 9:25 or later (the 9:20-9:25 candle is the first one).
  Price inside BOTH CPRs, or inside the weekly CPR with nowhere to go -> no trade.
  Rule 3: candle closes beyond the DAILY CPR (fresh break), weekly CPR still ahead
          -> buy ATM CE (up) / PE (down). Target = just before the weekly CPR (max 2R, min 1R). SL fixed.
  Rule 4: candle closes beyond BOTH CPRs
          -> target 2R, SL to entry at +1R, SL to +1R at +2R, final exit at +3R.
  SL (on the stock) = breakout candle's other end, at least 0.3% and at most 1.0% of price.
  Exits are decided on the stock price, executed at the option price. Square off 3:15."""
import os, csv, io, json, math, time, datetime as dt
import pdh_paper as base import day_target
from pdh_paper import now, log, load, save, post
import requests
base.EXTRA_FILES.append("cpr_levels.json")

SYMBOLS = base.SYMBOLS
NEAR = base.NEAR
CAPITAL = 500000
TRADE_RS = 25000
MAX_LOT_VALUE = 37500        # if even 1 lot costs more than this, skip the stock
MAX_OPEN = 20
SL_MIN, SL_MAX = 0.003, 0.010
EDGE_BUF = 0.0005            # stop 0.05% before the weekly CPR edge
SLIP = 0.003
CHARGES = 60
TARGET = day_target.DayTarget("cpr", 5000, (8000,), SLIP, CHARGES, now=now, log=log)   # no new entries after Rs 5000; Rs 8000 only logged
base.EXTRA_FILES.extend(TARGET.files())
POLL = 8
SYNC_EVERY = 120
FIRST_BAR_CLOSE = dt.time(9, 25)
LAST_ENTRY = dt.time(14, 45)
SQUARE_OFF = dt.time(15, 15)

base.COLS = COLS = {
    "cpr_positions.csv": ["id", "stock", "symbol", "secid", "setup", "entry_date", "entry_time", "fill",
                          "qty", "sl", "t1p", "t2", "days", "ltp", "best", "worst", "best_time",
                          "side", "u_entry", "u_sl", "u_tgt", "risk", "kind", "stage"],
    "cpr_trades.csv": ["trade_id", "stock", "symbol", "entry_date", "entry_time", "entry_price", "qty",
                       "exit_date", "exit_time", "exit_price", "exit_reason", "gross_pnl", "costs",
                       "net_pnl", "r_multiple", "best", "worst", "mfe_pct", "mae_pct", "best_time"],
    "cpr_pending.csv": ["symbol", "setup", "entry", "sl", "t1", "t2", "qty", "ltp"],
    "cpr_account.csv": base.COLS["pdh_account.csv"],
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
    """ATM strike."""
    strikes = sorted({o["strike"] for o in rows if o["side"] == side})
    atm = min(range(len(strikes)), key=lambda i: abs(strikes[i] - spot))
    i = atm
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


# ---------- levels ----------
def cpr(h, l, c):
    p = (h + l + c) / 3
    bc = (h + l) / 2
    tc = 2 * p - bc
    return min(bc, tc), max(bc, tc)


def build_levels(days, today):
    """days: sorted list of (date, h, l, c). Returns (dBot, dTop, wBot, wTop) or None."""
    past = [d for d in days if d[0] < today]
    if not past:
        return None
    pd_ = past[-1]
    this_wk = today.isocalendar()[:2]
    weeks = {}
    for d in past:
        k = d[0].isocalendar()[:2]
        if k < this_wk:
            weeks.setdefault(k, []).append(d)
    if not weeks:
        return None
    w = weeks[max(weeks)]
    wh, wl, wc = max(x[1] for x in w), min(x[2] for x in w), w[-1][3]
    return cpr(pd_[1], pd_[2], pd_[3]) + cpr(wh, wl, wc)


def get_cpr_levels(ids):
    today = now().date()
    cache = "cpr_levels.json"
    old = {}
    if os.path.exists(cache):
        try:
            j = json.load(open(cache))
            if j.get("date") == str(today):
                old = j.get("levels", {})
        except Exception:
            old = {}
    out = {}
    for s in list(SYMBOLS):
        if s in old:
            out[s] = tuple(old[s])
            continue
        try:
            d = post("/charts/historical", {
                "securityId": str(ids[s]), "exchangeSegment": "NSE_EQ", "instrument": "EQUITY",
                "expiryCode": 0, "oi": False,
                "fromDate": str(today - dt.timedelta(days=24)), "toDate": str(today)})
            days = sorted((dt.datetime.fromtimestamp(t, base.IST).date(), float(h), float(l), float(c))
                          for t, h, l, c in zip(d["timestamp"], d["high"], d["low"], d["close"]))
            exp = today - dt.timedelta(days=1)
            while exp.weekday() >= 5:
                exp -= dt.timedelta(days=1)
            while days and days[-1][0] < exp and now().time() < dt.time(9, 10):
                print(f"{s}: latest candle {days[-1][0]} older than {exp}, waiting", flush=True)
                time.sleep(60)
                d = post("/charts/historical", {
                    "securityId": str(ids[s]), "exchangeSegment": "NSE_EQ", "instrument": "EQUITY",
                    "expiryCode": 0, "oi": False,
                    "fromDate": str(today - dt.timedelta(days=24)), "toDate": str(today)})
                days = sorted((dt.datetime.fromtimestamp(t, base.IST).date(), float(h), float(l), float(c))
                              for t, h, l, c in zip(d["timestamp"], d["high"], d["low"], d["close"]))
            lv = build_levels(days, today)
            if lv:
                out[s] = lv
        except Exception as e:
            if "HTTP 401" in str(e) or "HTTP 403" in str(e):
                raise
            print(f"{s}: no CPR levels ({e}). Skipped.", flush=True)
        time.sleep(0.35)
    if not out:
        raise RuntimeError("No CPR levels for any stock")
    SYMBOLS[:] = [s for s in SYMBOLS if s in out]
    json.dump(dict(date=str(today), levels={k: list(v) for k, v in out.items()}), open(cache, "w"))
    log(f"CPR levels ready for {len(SYMBOLS)} stocks")
    return out


# ---------- signal ----------
def signal(prev_close, bar, lv):
    """bar = (open, high, low, close) of the candle that just closed. lv = (dBot,dTop,wBot,wTop).
    Returns None or dict(side, kind, u_sl, u_tgt, risk, note)."""
    dB, dT, wB, wT = lv
    o, h, l, c = bar
    if prev_close is None:
        return None
    if dB <= c <= dT and wB <= c <= wT:
        return None                                   # inside both CPRs
    up = c > dT and prev_close <= dT
    dn = c < dB and prev_close >= dB
    if not (up or dn):
        return None
    if up:
        risk = min(max(c - l, SL_MIN * c), SL_MAX * c)
        if c > wT:                                    # beyond both
            return dict(side="CE", kind=4, u_sl=c - risk, u_tgt=c + 2 * risk, risk=risk, note="above both CPR")
        if wB > c:                                    # weekly CPR ahead
            room = wB * (1 - EDGE_BUF) - c
            if room < risk:
                return None
            return dict(side="CE", kind=3, u_sl=c - risk, u_tgt=c + min(room, 2 * risk), risk=risk,
                        note="above daily CPR, weekly ahead")
        return None                                   # inside weekly CPR
    risk = min(max(h - c, SL_MIN * c), SL_MAX * c)
    if c < wB:
        return dict(side="PE", kind=4, u_sl=c + risk, u_tgt=c - 2 * risk, risk=risk, note="below both CPR")
    if wT < c:
        room = c - wT * (1 + EDGE_BUF)
        if room < risk:
            return None
        return dict(side="PE", kind=3, u_sl=c + risk, u_tgt=c - min(room, 2 * risk), risk=risk,
                    note="below daily CPR, weekly ahead")
    return None


class Bars:
    """5-minute candles built from polled prices. A candle is returned when the next one starts."""
    def __init__(self):
        self.cur = {}      # stock -> [bucket, o, h, l, c]
        self.prev_close = {}

    def update(self, s, price, t):
        b = (t.hour * 60 + t.minute) // 5
        cur = self.cur.get(s)
        if cur is None or cur[0] != b:
            done = None
            if cur is not None:
                done = (cur[0], tuple(cur[1:]))
            self.cur[s] = [b, price, price, price, price]
            return done
        cur[2] = max(cur[2], price)
        cur[3] = min(cur[3], price)
        cur[4] = price
        return None


class Book:
    def __init__(self):
        self.pos = load("cpr_positions.csv")
        for p in self.pos:
            for k in ("fill", "sl", "t1p", "t2", "ltp", "best", "worst", "u_entry", "u_sl", "u_tgt", "risk"):
                p[k] = float(p[k])
            for k in ("id", "qty", "secid", "kind", "stage"):
                p[k] = int(p[k])
            p["best_time"] = p.get("best_time") or ""
        self.trades = load("cpr_trades.csv")
        self.account = load("cpr_account.csv")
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
        return any(r["stock"] == stock and r["entry_date"] == d for r in self.pos + self.trades)

    def buy(self, stock, opt, price, sig, spot):
        fill = round(price * (1 + SLIP), 2)
        lot_val = fill * opt["lot"]
        lots = int(TRADE_RS // lot_val)
        if lots < 1:
            if lot_val > MAX_LOT_VALUE:
                log(f"{stock} skipped, 1 lot costs Rs {lot_val:.0f}")
                self.blocked[stock] = True
                return False
            lots = 1
        qty = lots * opt["lot"]
        if fill * qty > self.cash():
            log(f"{stock} skipped, not enough cash")
            return False
        name = f"{stock} {opt['strike']:g} {opt['side']}"
        nid = 1 + max([int(t["trade_id"]) for t in self.trades] + [p["id"] for p in self.pos] + [0])
        p = dict(id=nid, stock=stock, symbol=name, secid=opt["secid"],
                 setup=f"CPR R{sig['kind']} " + ("UP" if sig["side"] == "CE" else "DOWN"),
                 entry_date=str(now().date()), entry_time=f"{now():%H:%M:%S}", fill=fill, qty=qty,
                 sl=round(sig["u_sl"], 2), t1p=0, t2=round(sig["u_tgt"], 2), days=0, ltp=price,
                 best=price, worst=price, best_time=f"{now():%H:%M:%S}", side=sig["side"],
                 u_entry=round(spot, 2), u_sl=round(sig["u_sl"], 2), u_tgt=round(sig["u_tgt"], 2),
                 risk=round(sig["risk"], 2), kind=sig["kind"], stage=0)
        self.pos.append(p)
        log(f"BUY {name} {qty} @ {fill} (Rs {fill * qty:.0f}) stock {spot:.2f} SL {p['u_sl']} "
            f"TGT {p['u_tgt']} [{sig['note']}]")
        return True

    def manage(self, p, spot, opt_px, t):
        """spot = stock price, opt_px = option price (0 if unknown). True if closed."""
        if opt_px > 0:
            p["ltp"] = opt_px
            if opt_px > p["best"]:
                p["best"], p["best_time"] = opt_px, f"{now():%H:%M:%S}"
            p["worst"] = min(p["worst"], opt_px)
        sgn = 1 if p["side"] == "CE" else -1
        fav = sgn * (spot - p["u_entry"]) / p["risk"]          # profit in R
        reason = None
        if p["entry_date"] < str(now().date()):
            reason = "OLD POSITION"
        elif sgn * (spot - p["u_sl"]) <= 0:
            reason = "TRAIL STOP" if p["stage"] > 0 else "STOP LOSS"
        elif p["kind"] == 3 and sgn * (spot - p["u_tgt"]) >= 0:
            reason = "TARGET (before weekly CPR)"
        elif p["kind"] == 4 and fav >= 3:
            reason = "TARGET 1:3"
        elif t >= SQUARE_OFF:
            reason = "3:15 EXIT"
        if reason:
            if opt_px <= 0:
                return False                                   # no option price yet, retry next poll
            self.sell(p, opt_px, reason)
            return True
        if p["kind"] == 4:
            if fav >= 2 and p["stage"] < 2:
                p["stage"], p["u_sl"] = 2, round(p["u_entry"] + sgn * p["risk"], 2)
                p["sl"] = p["u_sl"]
                log(f"{p['symbol']} +2R, stop moved to +1R ({p['u_sl']})")
            elif fav >= 1 and p["stage"] < 1:
                p["stage"], p["u_sl"] = 1, p["u_entry"]
                p["sl"] = p["u_sl"]
                log(f"{p['symbol']} +1R, stop moved to entry")
        return False

    def sell(self, p, price, reason):
        px = round(price * (1 - SLIP), 2)
        gross = (px - p["fill"]) * p["qty"]
        net = gross - CHARGES
        self.trades.append(dict(
            trade_id=p["id"], stock=p["stock"], symbol=p["symbol"], entry_date=p["entry_date"],
            entry_time=p["entry_time"], entry_price=p["fill"], qty=p["qty"], exit_date=str(now().date()),
            exit_time=f"{now():%H:%M:%S}", exit_price=px, exit_reason=reason, gross_pnl=round(gross, 2),
            costs=CHARGES, net_pnl=round(net, 2),
            r_multiple=round(net / max(1.0, p["fill"] * p["qty"] * 0.25), 2),   # vs 25% premium risk
            best=p["best"], worst=p["worst"], mfe_pct=round(p["best"] / p["fill"] - 1, 4),
            mae_pct=round(p["worst"] / p["fill"] - 1, 4), best_time=p["best_time"]))
        self.pos.remove(p)
        log(f"SELL {p['symbol']} @ {px} [{reason}] net Rs {net:.0f}")

    def write(self):
        mv = sum(p["ltp"] * p["qty"] for p in self.pos)
        row = dict(date=str(now().date()), cash=round(self.cash(), 2), invested_at_cost=round(self.used(), 2),
                   open_positions=len(self.pos), market_value=round(mv, 2),
                   equity=round(self.cash() + mv, 2), realized_pnl_total=round(self.realized(), 2),
                   closed_trades=len(self.trades), pending_orders=len(self.watch))
        self.account = [a for a in self.account if a["date"] != row["date"]]
        self.account.append(row)
        save("cpr_positions.csv", self.pos)
        save("cpr_trades.csv", self.trades)
        save("cpr_pending.csv", self.watch)
        save("cpr_account.csv", self.account)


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
    lv = get_cpr_levels(ids)
    book = Book()
    book.write()
    base.sync()
    while now().time() < dt.time(9, 15):
        time.sleep(5)
    log("CPR watcher started")
    bars = Bars()
    last_sync = last_beat = time.time()
    fails = 0
    while True:
        t = now().time()
        if stop_at and t >= stop_at:
            log("Handing over to next job")
            break
        try:
            px = quotes([ids[s] for s in SYMBOLS], [p["secid"] for p in book.pos])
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
        for p in list(book.pos):
            spot = px.get(ids[p["stock"]])
            if spot:
                event |= book.manage(p, spot, px.get(p["secid"], 0), t)
        if t >= dt.time(15, 30):
            break
          
        if TARGET.update(book):
            event = True
        book.watch = []
        for s in SYMBOLS:
            spot = px.get(ids[s])
            if not spot:
                continue
            done = bars.update(s, spot, t)
            if done is None:
                continue
            bucket, bar = done
            close_t = dt.time((bucket + 1) * 5 // 60, (bucket + 1) * 5 % 60) if bucket < 287 else dt.time(23, 59)
            prev = bars.prev_close.get(s)
            bars.prev_close[s] = bar[3]
            if (close_t < FIRST_BAR_CLOSE or t >= LAST_ENTRY or book.traded_today(s) or Target.halted
                    or s in book.blocked or len(book.pos) >= MAX_OPEN):
                continue
            sig = signal(prev, bar, lv[s])
            if not sig:
                continue
            opt = pick_option(options[s], sig["side"], bar[3])
            try:
                time.sleep(1.2)
                price = fresh_price(opt, bar[3])
            except Exception as e:
                print("option price error:", e, flush=True)
                price = 0
            if price > 0 and book.buy(s, opt, price, sig, spot):
                event = True

        book.write()
        if time.time() - last_beat >= 300:
            last_beat = time.time()
            print(f"[{now():%H:%M}] watching {len(SYMBOLS)} | open {len(book.pos)} | "
                  f"closed today {sum(1 for x in book.trades if x['exit_date'] == str(now().date()))}", flush=True)
        if event or time.time() - last_sync >= SYNC_EVERY:
            base.sync()
            last_sync = time.time()
        if t >= SQUARE_OFF and not book.pos:
            break
        time.sleep(POLL)
    TARGET.finish(book)
    book.write()
    base.sync()
    log(f"Done. Total realised net Rs {book.realized():.0f}")


if __name__ == "__main__":
    main()

"""CPR breakout on stock OPTIONS (ATM) V2 - LIVE PAPER (no real orders).
Capital Rs 5,00,000 | Rs 25,000 per trade | max 20 open | one trade per stock per day.
Levels: daily CPR (previous day), weekly CPR (last completed week), PDH and PDL.  CPR = [min(BC,TC), max(BC,TC)].
Signals on REAL 5-minute candle closes (Dhan candles, with volume). First signal candle closes 9:35, last 14:40.
 CE: the candle closes firmly (0.15%) above BOTH the daily TC and PDH, and the previous candle had not already.
 PE: the mirror, firmly below BOTH the daily BC and PDL.
 Candle must be a strong breakout candle: CE green, body >= 50% of its range, close in the top 30% of the range
 (PE red, close in the bottom 30%).  Volume >= 1.5x the average of the previous 20 five-minute candles.
 Kind 3 (weekly CPR still ahead): target = just before the weekly CPR (max 2R, min 1R), stop fixed. Same as before.
 Kind 4 (closes firmly beyond the weekly CPR as well): ladder, R = stock stop distance:
    +1R stop to entry, +2R stop to +1R, +3R stop to +2R, +4R (T3) stop to +3R, +5R (T4) final exit.
 Stock stop = breakout candle's other end, at least 0.3% and at most 1.0% of the price.
 ATM option. Exits are decided on the stock price, executed at the option price.
 Option OI (nearest wall, put/call OI) is only LOGGED for now (OI_BLOCK = False).
 No new entry after 2:40 candle close (before 2:45). All positions closed at 3:00 PM, then the script stops.
 Every signal and its reason goes to cpr2_signals.csv."""
import os, csv, io, json, math, time, datetime as dt
import requests
import pdh_paper_v2 as base
import day_target
from pdh_paper_v2 import now, load, save, post, IST


def log(msg):
    print(f"[{now():%H:%M:%S}] {msg}", flush=True)
    tok, chat = os.getenv("TG_TOKEN"), os.getenv("TG_CHAT")
    if tok and chat:
        try:
            requests.post(f"https://api.telegram.org/bot{tok}/sendMessage",
                          data={"chat_id": chat, "text": "CPR v2: " + msg}, timeout=10)
        except Exception:
            pass


base.log = log

SYMBOLS = base.SYMBOLS
NEAR = base.NEAR
CAPITAL = 500000
TRADE_RS = 25000
MAX_LOT_VALUE = 37500        # if even 1 lot costs more than this, skip the stock
MAX_OPEN = 20
SL_MIN, SL_MAX = 0.003, 0.010
EDGE_BUF = 0.0005            # stop 0.05% before the weekly CPR edge
FIRM = 0.0015                # close must be this far beyond the levels
BODY_MIN = 0.5               # candle body / range
CLOSE_POS = 0.7              # CE: close in the top 30% of the range (PE: bottom 30%)
VOL_MULT, VOL_BARS, MIN_PRIOR = 1.5, 20, 10
FINAL_R = 5.0                # T4 final exit in R
OI_BLOCK = False             # True = a failed OI check blocks the trade (log only for now)
OI_GAP = 3.1                 # option chain API: 1 request per 3 seconds
SLIP = 0.003
CHARGES = 60
POLL = 8
SYNC_EVERY = 120
CAND_DELAY = 20              # seconds after a 5-minute close before fetching candles (staggered from the other jobs)
MAX_LATE = 90
START = dt.time(9, 15)
FIRST_SIGNAL_CLOSE = dt.time(9, 35)
LAST_SIGNAL_CLOSE = dt.time(14, 40)
SQUARE_OFF = dt.time(15, 0)

base.COLS.clear()
base.COLS.update({
    "cpr2_positions.csv": ["id", "stock", "symbol", "secid", "setup", "entry_date", "entry_time", "fill",
                           "qty", "sl", "t1p", "t2", "days", "ltp", "best", "worst", "best_time",
                           "side", "u_entry", "u_sl", "u_tgt", "risk", "kind", "stage"],
    "cpr2_trades.csv": ["trade_id", "stock", "symbol", "entry_date", "entry_time", "entry_price", "qty",
                        "exit_date", "exit_time", "exit_price", "exit_reason", "gross_pnl", "costs",
                        "net_pnl", "r_multiple", "best", "worst", "mfe_pct", "mae_pct", "best_time"],
    "cpr2_pending.csv": ["symbol", "setup", "entry", "sl", "t1", "t2", "qty", "ltp"],
    "cpr2_account.csv": ["date", "cash", "invested_at_cost", "open_positions", "market_value", "equity",
                         "realized_pnl_total", "closed_trades", "pending_orders"],
    "cpr2_signals.csv": ["date", "close_time", "stock", "side", "kind", "close", "vol_ratio", "pattern",
                         "oi_wall", "oi_wall_dist_pct", "pcr", "oi_would_pass", "decision", "reason"],
})
COLS = base.COLS
base.EXTRA_FILES[:] = ["cpr2_levels.json"]
TARGET = day_target.DayTarget("cpr2", 5000, (8000,), SLIP, CHARGES, now=now, log=log)   # no new entries after Rs 5000; Rs 8000 only logged
base.EXTRA_FILES.extend(TARGET.files())
SIGFILE = "cpr2_signals.csv"


def load_options():
    today = str(now().date())
    out = {s: [] for s in SYMBOLS}
    for r in csv.DictReader(io.StringIO(base.master_text())):
        if (r.get("SEM_EXM_EXCH_ID") != "NSE" or r.get("SEM_INSTRUMENT_NAME") != "OPTSTK"):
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
    return {int(k): float(v["last_price"]) for seg in data.values() for k, v in seg.items()}


def pick_option(rows, side, spot):
    """ATM strike."""
    strikes = sorted({o["strike"] for o in rows if o["side"] == side})
    atm = min(range(len(strikes)), key=lambda i: abs(strikes[i] - spot))
    return next(o for o in rows if o["side"] == side and o["strike"] == strikes[atm])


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
    day_low, day_high = float(o.get("low", 0) or 0), float(o.get("high", 0) or 0)
    if day_low > 0 and not (day_low * 0.99 <= ltp <= day_high * 1.01):
        print(f"  {opt['strike']:g} {opt['side']}: price {ltp} outside today's range, stale, ignored", flush=True)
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
    """days: sorted list of (date, h, l, c). Returns (dBot, dTop, wBot, wTop, PDH, PDL) or None."""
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
    return cpr(pd_[1], pd_[2], pd_[3]) + cpr(wh, wl, wc) + (pd_[1], pd_[2])


def get_cpr_levels(ids):
    today = now().date()
    cache = "cpr2_levels.json"
    old = {}
    if os.path.exists(cache):
        try:
            j = json.load(open(cache))
            if j.get("date") == str(today):
                old = j.get("levels", {})
        except Exception:
            old = {}

    def fetch(s):
        d = post("/charts/historical", {
            "securityId": str(ids[s]), "exchangeSegment": "NSE_EQ", "instrument": "EQUITY",
            "expiryCode": 0, "oi": False,
            "fromDate": str(today - dt.timedelta(days=24)), "toDate": str(today)})
        return sorted((dt.datetime.fromtimestamp(t, IST).date(), float(h), float(l), float(c))
                      for t, h, l, c in zip(d["timestamp"], d["high"], d["low"], d["close"]))

    out = {}
    for s in list(SYMBOLS):
        if s in old and len(old[s]) == 6:
            out[s] = tuple(old[s])
            continue
        try:
            days = fetch(s)
            exp = today - dt.timedelta(days=1)
            while exp.weekday() >= 5:
                exp -= dt.timedelta(days=1)
            while days and days[-1][0] < exp and now().time() < dt.time(9, 10):
                print(f"{s}: latest candle {days[-1][0]} older than {exp}, waiting", flush=True)
                time.sleep(60)
                days = fetch(s)
            lv = build_levels([d for d in days if d[0] < today], today)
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


# ---------- the entry rule on real 5-minute candles ----------
def check_signal(rows, lv, cand_end):
    """rows: stock 5-min candles [(start,o,h,l,c,v)], cand_end: time the signal candle closed.
    Returns (decision, reason, info). decision: NONE (no fresh firm break, not logged), SKIP or OK."""
    want = cand_end - dt.timedelta(minutes=5)
    idx = next((i for i, r in enumerate(rows) if r[0] == want), None)
    if idx is None or idx == 0:
        return "SKIP", "NO CANDLE", {}
    dB, dT, wB, wT, pdh, pdl = lv
    _, o, h, l, c, vol = rows[idx]
    pc = rows[idx - 1][4]
    up_lvl, dn_lvl = max(dT, pdh) * (1 + FIRM), min(dB, pdl) * (1 - FIRM)
    wT_f, wB_f = wT * (1 + FIRM), wB * (1 - FIRM)
    side = kind = None
    if c > up_lvl:
        side = "CE"
        if c > wT_f:
            kind, top = 4, max(up_lvl, wT_f)
        elif c < wB:
            kind, top = 3, up_lvl
        else:
            return "NONE", "INSIDE WEEKLY CPR", {}
        if pc > top:
            return "NONE", "NOT A FRESH BREAK", {}
    elif c < dn_lvl:
        side = "PE"
        if c < wB_f:
            kind, bot = 4, min(dn_lvl, wB_f)
        elif c > wT:
            kind, bot = 3, dn_lvl
        else:
            return "NONE", "INSIDE WEEKLY CPR", {}
        if pc < bot:
            return "NONE", "NOT A FRESH BREAK", {}
    else:
        return "NONE", "NO BREAK", {}
    rng = h - l
    body_ok = rng > 0 and abs(c - o) >= BODY_MIN * rng
    pos = (c - l) / rng if rng > 0 else 0.5
    pat_ok = body_ok and ((side == "CE" and c > o and pos >= CLOSE_POS) or (side == "PE" and c < o and pos <= 1 - CLOSE_POS))
    prior = [r[5] for r in rows[max(0, idx - VOL_BARS):idx]]
    ratio = vol / (sum(prior) / len(prior)) if len(prior) >= MIN_PRIOR and sum(prior) > 0 else 0.0
    info = dict(side=side, kind=kind, close=c, ratio=ratio, pattern="OK" if pat_ok else "WEAK")
    if not pat_ok:
        return "SKIP", "WEAK BREAKOUT CANDLE", info
    if len(prior) < MIN_PRIOR or sum(prior) <= 0:
        return "SKIP", "NO VOLUME DATA", info
    if ratio < VOL_MULT:
        return "SKIP", "LOW VOLUME", info
    if side == "CE":
        risk = min(max(c - l, SL_MIN * c), SL_MAX * c)
        if kind == 4:
            info.update(u_sl=c - risk, u_tgt=c + FINAL_R * risk, note="above daily and weekly CPR")
        else:
            room = wB * (1 - EDGE_BUF) - c
            if room < risk:
                return "SKIP", "NO ROOM BEFORE WEEKLY CPR", info
            info.update(u_sl=c - risk, u_tgt=c + min(room, 2 * risk), note="above daily CPR, weekly ahead")
    else:
        risk = min(max(h - c, SL_MIN * c), SL_MAX * c)
        if kind == 4:
            info.update(u_sl=c + risk, u_tgt=c - FINAL_R * risk, note="below daily and weekly CPR")
        else:
            room = c - wT * (1 + EDGE_BUF)
            if room < risk:
                return "SKIP", "NO ROOM BEFORE WEEKLY CPR", info
            info.update(u_sl=c + risk, u_tgt=c - min(room, 2 * risk), note="below daily CPR, weekly ahead")
    info["risk"] = risk
    return "OK", "OK", info


# ---------- option OI (logged only) ----------
_LAST_CHAIN = [0.0]


def oi_info(stock, side, spot, sec_id, expiry, u_tgt):
    """Nearest OI wall and put/call OI from the option chain. Returns dict of log fields (empty values on failure)."""
    out = dict(oi_wall="", oi_wall_dist_pct="", pcr="", oi_would_pass="")
    try:
        wait = OI_GAP - (time.time() - _LAST_CHAIN[0])
        if wait > 0:
            time.sleep(wait)
        try:
            r = post("/optionchain", {"UnderlyingScrip": int(sec_id), "UnderlyingSeg": "NSE_EQ", "Expiry": expiry})
        finally:
            _LAST_CHAIN[0] = time.time()
        oc = (r.get("data") or {}).get("oc") or {}
        rows = sorted((float(k), float((v.get("ce") or {}).get("oi") or 0), float((v.get("pe") or {}).get("oi") or 0))
                      for k, v in oc.items())
        if not rows:
            return out
        atm = min(range(len(rows)), key=lambda i: abs(rows[i][0] - spot))
        near = rows[max(0, atm - 5):atm + 6]
        call_oi, put_oi = sum(x[1] for x in near), sum(x[2] for x in near)
        pcr = put_oi / call_oi if call_oi else 0.0
        if side == "CE":                                   # resistance = biggest call OI above price
            above = [x for x in rows if x[0] > spot][:10]
            wall = max(above, key=lambda x: x[1]) if above else None
            dist = (wall[0] - spot) if wall else None
            ok = bool(wall) and dist >= abs(u_tgt - spot) and pcr >= 1
        else:                                              # support = biggest put OI below price
            below = [x for x in rows if x[0] < spot][-10:]
            wall = max(below, key=lambda x: x[2]) if below else None
            dist = (spot - wall[0]) if wall else None
            ok = bool(wall) and dist >= abs(u_tgt - spot) and pcr <= 1
        if wall:
            out.update(oi_wall=f"{wall[0]:g}", oi_wall_dist_pct=round(dist / spot * 100, 2),
                       pcr=round(pcr, 2), oi_would_pass="YES" if ok else "NO")
    except Exception as e:
        print(f"  {stock}: option chain error: {e}", flush=True)
    return out


class Book:
    def __init__(self):
        self.pos = load("cpr2_positions.csv")
        for p in self.pos:
            for k in ("fill", "sl", "t1p", "t2", "ltp", "best", "worst", "u_entry", "u_sl", "u_tgt", "risk"):
                p[k] = float(p[k])
            for k in ("id", "qty", "secid", "kind", "stage"):
                p[k] = int(p[k])
            p["best_time"] = p.get("best_time") or ""
        self.trades = load("cpr2_trades.csv")
        self.account = load("cpr2_account.csv")
        self.signals = load(SIGFILE)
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
        """Returns (True, '') or (False, reason)."""
        fill = round(price * (1 + SLIP), 2)
        lot_val = fill * opt["lot"]
        lots = int(TRADE_RS // lot_val)
        if lots < 1:
            if lot_val > MAX_LOT_VALUE:
                log(f"{stock} skipped, 1 lot costs Rs {lot_val:.0f}")
                self.blocked[stock] = True
                return False, f"1 LOT COSTS Rs {lot_val:.0f}"
            lots = 1
        qty = lots * opt["lot"]
        if fill * qty > self.cash():
            log(f"{stock} skipped, not enough cash")
            return False, "NOT ENOUGH CASH"
        name = f"{stock} {opt['strike']:g} {opt['side']}"
        nid = 1 + max([int(t["trade_id"]) for t in self.trades] + [p["id"] for p in self.pos] + [0])
        p = dict(id=nid, stock=stock, symbol=name, secid=opt["secid"],
                 setup=f"CPR V2 R{sig['kind']} " + ("UP" if sig["side"] == "CE" else "DOWN"),
                 entry_date=str(now().date()), entry_time=f"{now():%H:%M:%S}", fill=fill, qty=qty,
                 sl=round(sig["u_sl"], 2), t1p=0, t2=round(sig["u_tgt"], 2), days=0, ltp=price,
                 best=price, worst=price, best_time=f"{now():%H:%M:%S}", side=sig["side"],
                 u_entry=round(spot, 2), u_sl=round(sig["u_sl"], 2), u_tgt=round(sig["u_tgt"], 2),
                 risk=round(sig["risk"], 2), kind=sig["kind"], stage=0)
        self.pos.append(p)
        log(f"BUY {name} {qty} @ {fill} (Rs {fill * qty:.0f}) stock {spot:.2f} SL {p['u_sl']} "
            f"TGT {p['u_tgt']} [{sig['note']}]")
        return True, ""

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
        elif p["kind"] == 4 and fav >= FINAL_R:
            reason = "T4 TARGET 1:5"
        elif t >= SQUARE_OFF:
            reason = "3:00 EXIT"
        if reason:
            if opt_px <= 0:
                return False                                   # no option price yet, retry next poll
            self.sell(p, opt_px, reason)
            return True
        if p["kind"] == 4:
            for n_, keep in ((1, 0), (2, 1), (3, 2), (4, 3)):  # at +nR the stop goes to +keepR
                if fav >= n_ and p["stage"] < n_:
                    p["stage"] = n_
                    p["u_sl"] = round(p["u_entry"] + sgn * keep * p["risk"], 2)
                    p["sl"] = p["u_sl"]
                    log(f"{p['symbol']} +{n_}R, stop moved to {'entry' if keep == 0 else f'+{keep}R'} ({p['u_sl']})")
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
        save("cpr2_positions.csv", self.pos)
        save("cpr2_trades.csv", self.trades)
        save("cpr2_pending.csv", self.watch)
        save("cpr2_account.csv", self.account)
        save(SIGFILE, self.signals)


def boundary(n):
    return n.replace(minute=n.minute - n.minute % 5, second=0, microsecond=0)


def scan(book, ids, options, lv, b, px):
    cands = []
    for s in SYMBOLS:
        spot = px.get(ids[s])
        if not spot or s not in options or book.traded_today(s) or s in book.blocked or len(book.pos) >= MAX_OPEN:
            continue
        dB, dT, wB, wT, pdh, pdl = lv[s]
        up1, dn1 = max(dT, pdh), min(dB, pdl)
        near_up = up1 * (1 + 0.8 * FIRM) <= spot <= up1 * 1.012 or (wT >= up1 and wT * (1 + 0.8 * FIRM) <= spot <= wT * 1.012)
        near_dn = dn1 * (1 - 0.8 * FIRM) >= spot >= dn1 * 0.988 or (wB <= dn1 and wB * (1 - 0.8 * FIRM) >= spot >= wB * 0.988)
        if near_up or near_dn:
            cands.append(s)
    good = []
    for s in cands:
        try:
            rows = base.candles5(ids[s])
        except Exception as e:
            print(f"{s}: candle fetch failed ({e})", flush=True)
            continue
        finally:
            time.sleep(0.3)
        decision, reason, info = check_signal(rows, lv[s], b)
        if decision == "NONE":
            continue
        row = dict(date=str(b.date()), close_time=f"{b:%H:%M}", stock=s, side=info.get("side", ""),
                   kind=info.get("kind", ""), close=round(info.get("close", 0), 2),
                   vol_ratio=round(info.get("ratio", 0), 2), pattern=info.get("pattern", ""),
                   oi_wall="", oi_wall_dist_pct="", pcr="", oi_would_pass="", decision=decision if decision == "OK" else "SKIP",
                   reason=reason)
        if decision == "OK":
            row["decision"], row["reason"] = "PASS", "OK"
            good.append((info["ratio"], s, info, row))
        seen = any(x["date"] == row["date"] and x["stock"] == s and x["reason"] == row["reason"]
                   for x in book.signals)
        if row["decision"] == "PASS" or not seen:
            book.signals.append(row)
    good.sort(key=lambda g: -g[0])
    for ratio, s, sig, row in good:
        spot = px.get(ids[s])
        opt = pick_option(options[s], sig["side"], sig["close"])
        if OI_BLOCK:                                   # only when blocking: look at the OI before buying
            row.update(oi_info(s, sig["side"], sig["close"], ids[s], opt["expiry"], sig["u_tgt"]))
            if row["oi_would_pass"] == "NO":
                row["decision"], row["reason"] = "SKIP", "OI WALL / PCR AGAINST"
                continue
        try:
            time.sleep(1.2)
            price = fresh_price(opt, sig["close"])
        except Exception as e:
            print("option price error:", e, flush=True)
            price = 0
        if price <= 0:
            row["decision"], row["reason"] = "SKIP", "NO FRESH OPTION PRICE"
            continue
        ok, why = book.buy(s, opt, price, sig, spot)
        row["decision"], row["reason"] = ("BUY", "OK") if ok else ("SKIP", why)
        if not OI_BLOCK:                               # log only: the entry is not delayed by the chain call
            row.update(oi_info(s, sig["side"], sig["close"], ids[s], opt["expiry"], sig["u_tgt"]))
        if ok:
            log(f"{s} {sig['side']} R{sig['kind']} volume x{ratio:.1f}, OI wall {row['oi_wall']} "
                f"({row['oi_wall_dist_pct']}%), PCR {row['pcr']}, OI check {row['oi_would_pass'] or 'n/a'}")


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
    while now().time() < START:
        time.sleep(5)
    log("CPR V2 watcher started")
    last_b = boundary(now().replace(tzinfo=None))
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

        n = now().replace(tzinfo=None)                 # entries, once per closed 5-minute candle
        b = boundary(n)
        if b > last_b and (n - b).total_seconds() >= CAND_DELAY:
            last_b = b
            if FIRST_SIGNAL_CLOSE <= b.time() <= LAST_SIGNAL_CLOSE and not TARGET.halted:
                if (n - b).total_seconds() > MAX_LATE:
                    log(f"Candle scan for {b:%H:%M} skipped, too late")
                else:
                    try:
                        before = len(book.pos)
                        scan(book, ids, options, lv, b, px)
                        if len(book.pos) != before:
                            event = True
                    except Exception as e:
                        print("scan error:", e, flush=True)

        book.watch = []
        if t < LAST_SIGNAL_CLOSE:                      # dashboard waiting list: stocks close to a firm break
            for s in SYMBOLS:
                spot = px.get(ids[s])
                if not spot or book.traded_today(s):
                    continue
                dB, dT, wB, wT, pdh, pdl = lv[s]
                for tag, level, ok in (("CE needs close above", max(dT, pdh) * (1 + FIRM), None),
                                       ("PE needs close below", min(dB, pdl) * (1 - FIRM), None)):
                    if abs(spot / level - 1) <= base.NEAR:
                        book.watch.append(dict(symbol=s, setup=tag, entry=round(level, 2), sl="-", t1="-", t2="-",
                                               qty=options[s][0]["lot"], ltp=spot))

        book.write()
        if time.time() - last_beat >= 300:
            last_beat = time.time()
            print(f"[{now():%H:%M}] watching {len(SYMBOLS)} | open {len(book.pos)} | "
                  f"closed today {sum(1 for x in book.trades if x['exit_date'] == str(now().date()))} | "
                  f"signals today {sum(1 for x in book.signals if x['date'] == str(now().date()))}", flush=True)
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

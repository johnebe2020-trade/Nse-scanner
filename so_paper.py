"""Stock options paper trader (15-minute signals on F&O stocks, ATM CE / PE, intraday with stop loss).
PAPER ONLY - no real orders.
RULES (checked on every completed 15-minute candle of the stock)
  BUY CE  when ALL four are true on the candle:
          1) close above Supertrend(10,3)   (Supertrend green)
          2) close above the previous day's pivot R1   (R1 = 2*P - low, P = (high+low+close)/3)
          3) close above the Bollinger upper band (20, 2)
          4) RSI(14) above 70
  BUY PE  the mirror: close below Supertrend (red), below S1 (2*P - high), below the lower
          Bollinger band, RSI below 30
  Strike: ATM (nearest to the stock's price), nearest monthly expiry that has at least 3 days left.
  EXIT (first one that happens):
          0) PROFIT BOOKING: premium +30% -> sell HALF the lots (a 1-lot position sells everything)
             and the remaining half's stop jumps to +15%; premium +40% -> sell whatever is left
          1) STOP: premium falls 30% below your fill (initial stop). The stop then moves up as the
             premium rises:  +10% gain -> stop at entry price,  +20% -> entry + costs,
             +50% -> stop at +25%,  +75% -> +50% ... (every extra 25% moves it up one 25% step)
          2) Supertrend turns red (CE) / green (PE) on the stock's 15-minute chart
          3) 15:00 square-off (no overnight carry; set CARRY_OVERNIGHT = True to carry again)
          4) Expiry day safety exit from 15:00
  One position per stock, one entry per stock per day. 2 lots per trade (1 lot if 2 lots would
  cost more than the per-position cap).
Sizing: capital Rs 2,50,000, max 3 open positions, each position at most Rs 30,000 of premium.
The job LOOPS every minute (like the PDH jobs): option prices of open positions are checked every
minute, the 15-minute candles of all F&O stocks are refreshed once per completed candle.
Env: STOP_AT=12:20 hands over to the next job (the afternoon job has no STOP_AT).
Run:  python so_paper.py            (build the contract list if needed, then trade)
      python so_paper.py check      (test only: contracts, one stock's candles, one option quote)
Secrets as env: DHAN_CLIENT_ID, DHAN_ACCESS_TOKEN
Files for the dashboard: paper_so_account.csv, paper_so_trades.csv, paper_so_positions.csv,
paper_so_pending.csv ; contract list data/so_universe.csv (not committed)"""
import os
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
import numpy as np
import pandas as pd

# ---------------- SETTINGS ----------------
CAPITAL = 250000
LOTS = 2
MAX_POSITIONS = 3
MAX_POS_VALUE = 30000        # premium paid per position never above this (falls back to 1 lot)
SL_PCT = 0.30                # initial stop: premium 30% below fill
BE_AT = 0.10                 # +10% gain: stop moves to entry price
COST_AT = 0.20               # +20% gain: stop moves to entry + costs
STEP = 0.25                  # from +50% gain: stop = (gain - 25%) in 25% steps
CARRY_OVERNIGHT = False      # False = square off everything at EOD_EXIT_FROM
EOD_EXIT_FROM = "15:00"
MIN_PREMIUM = 3.0            # skip options priced below this
MIN_DTE = 3                  # nearest expiry with at least this many days left
ST_PERIOD, ST_MULT = 10, 3.0
BB_LEN, BB_MULT = 20, 2.0
RSI_LEN, RSI_HI, RSI_LO = 14, 70.0, 30.0
ENTRY_FROM, ENTRY_TO = "09:30", "14:30"   # candle CLOSE times allowed for entries
EXPIRY_EXIT_FROM = "15:00"
MAX_BAR_AGE_MIN = 25          # Supertrend-exit check only uses a candle newer than this
ENTRY_MAX_AGE_MIN = 8         # a BUY/SELL signal candle older than this is ignored
TP1_PCT, TP2_PCT = 0.30, 0.40  # profit booking: +30% sell half the lots, +40% sell the rest
TP1_LOCK_PCT = 0.15           # after the +30% booking the remaining half gets its stop raised to +15% (0 = off)
POLL_SEC = 60                 # loop speed (option prices of open positions)
SYNC_EVERY = 120              # push the CSVs to GitHub at most this often (seconds)
BAR_MIN = 15
HIST_DAYS = 12
SLIP_PCT = 0.005              # option slippage per side (0.5%)
BROKERAGE, STT_SELL, EXCH, GST, STAMP_BUY = 20.0, 0.001, 0.000355, 0.18, 0.00003
START_DATE = "2026-12-07"
UNIVERSE_FILE = "data/so_universe.csv"
ACC_FILE = "paper_so_account.csv"
TRD_FILE = "paper_so_trades.csv"
POS_FILE = "paper_so_positions.csv"
PEN_FILE = "paper_so_pending.csv"
BASE = "https://api.dhan.co/v2"
MASTER_URLS = ["https://images.dhan.co/api-data/api-scrip-master-detailed.csv",
               "https://images.dhan.co/api-data/api-scrip-master.csv"]
IST = timezone(timedelta(hours=5, minutes=30))
CID = os.environ.get("DHAN_CLIENT_ID", "").strip()
TOKEN = os.environ.get("DHAN_ACCESS_TOKEN", "").strip()

POS_COLS = ["id", "symbol", "setup", "flags", "signal_date", "entry_date", "entry_time", "fill",
            "qty", "sl", "sl0", "t1p", "t2", "days", "last_price", "st_line", "open_pnl", "sec_id",
            "best", "worst", "tp1"]
TRD_COLS = ["trade_id", "symbol", "setup", "flags", "signal_date", "entry_date", "entry_time",
            "entry_price", "qty", "invested", "stop_loss", "target1", "target2", "exit_date",
            "exit_time", "exit_qty", "exit_price", "exit_reason", "days_held", "gross_pnl", "costs",
            "net_pnl", "net_pct", "r_multiple", "cash_after", "best", "worst", "mfe_pct", "mae_pct"]
ACC_COLS = ["date", "cash", "invested_at_cost", "open_positions", "market_value", "equity",
            "realized_pnl_total", "closed_trades", "pending_orders"]


def now_ist():
    return datetime.now(IST)


# ---------------- INDICATORS ----------------
def st_batch(h, l, c, period=ST_PERIOD, mult=ST_MULT):
    """up (True = green), final upper, final lower, atr  (same recursion as the other scripts)"""
    n = len(c)
    pc = np.r_[c[0], c[:-1]]
    tr = np.maximum(h - l, np.maximum(np.abs(h - pc), np.abs(l - pc)))
    a = 1.0 / period
    atr = np.zeros(n)
    atr[0] = tr[0]
    for i in range(1, n):
        atr[i] = a * tr[i] + (1 - a) * atr[i - 1]
    hl2 = (h + l) / 2
    ub, lb = hl2 + mult * atr, hl2 - mult * atr
    fu, fl = ub.copy(), lb.copy()
    up = np.ones(n, dtype=bool)
    for i in range(1, n):
        fu[i] = ub[i] if (ub[i] < fu[i - 1] or c[i - 1] > fu[i - 1]) else fu[i - 1]
        fl[i] = lb[i] if (lb[i] > fl[i - 1] or c[i - 1] < fl[i - 1]) else fl[i - 1]
        if up[i - 1]:
            up[i] = not (c[i] < fl[i])
        else:
            up[i] = c[i] > fu[i]
    return up, fu, fl, atr


def rsi_wilder(c, n=RSI_LEN):
    d = c.diff()
    g = d.clip(lower=0).ewm(alpha=1.0 / n, adjust=False).mean()
    ls = (-d.clip(upper=0)).ewm(alpha=1.0 / n, adjust=False).mean()
    rs = g / ls.replace(0, np.nan)
    out = 100 - 100 / (1 + rs)
    return out.where(ls != 0, 100.0)


def analyse(bars):
    """bars: DataFrame with date, start, open, high, low, close (completed candles only).
    returns dict for the LAST candle: close, st_up, st_line, r1, s1, bb_up, bb_lo, rsi, signal"""
    if len(bars) < 60:
        return None
    c = bars["close"].astype(float)
    up, fu, fl, atr = st_batch(bars["high"].values.astype(float), bars["low"].values.astype(float), c.values)
    mid = c.rolling(BB_LEN).mean()
    sd = c.rolling(BB_LEN).std(ddof=0)
    bb_up, bb_lo = mid + BB_MULT * sd, mid - BB_MULT * sd
    rsi = rsi_wilder(c)
    last_date = bars["date"].iloc[-1]
    prev = bars[bars["date"] < last_date]
    if prev.empty:
        return None
    pd_date = prev["date"].iloc[-1]
    pday = prev[prev["date"] == pd_date]
    H, L, C = float(pday["high"].max()), float(pday["low"].min()), float(pday["close"].iloc[-1])
    pv = (H + L + C) / 3.0
    r1, s1 = 2 * pv - L, 2 * pv - H
    cl = float(c.iloc[-1])
    st_up = bool(up[-1])
    r = float(rsi.iloc[-1])
    sig = None
    if np.isnan(bb_up.iloc[-1]) or np.isnan(r):
        return None
    if st_up and cl > r1 and cl > bb_up.iloc[-1] and r > RSI_HI:
        sig = "CE"
    elif (not st_up) and cl < s1 and cl < bb_lo.iloc[-1] and r < RSI_LO:
        sig = "PE"
    return dict(close=cl, st_up=st_up, st_line=float(fl[-1] if st_up else fu[-1]), r1=r1, s1=s1,
                bb_up=float(bb_up.iloc[-1]), bb_lo=float(bb_lo.iloc[-1]), rsi=r, signal=sig,
                bar_start=bars["start"].iloc[-1], bar_date=last_date)


def order_cost(side, price, qty):
    t = price * qty
    exch = EXCH * t
    c = BROKERAGE + exch + GST * (BROKERAGE + exch)
    return c + (STAMP_BUY * t if side == "BUY" else STT_SELL * t)


# ---------------- DHAN ----------------
def dhan_post(path, body):
    import requests
    headers = {"access-token": TOKEN, "client-id": CID, "Content-Type": "application/json",
               "Accept": "application/json"}
    for attempt in range(3):
        try:
            r = requests.post(BASE + path, json=body, headers=headers, timeout=60)
        except Exception as e:
            print("  network error:", e)
            time.sleep(2)
            continue
        if r.status_code == 200:
            return r.json()
        print(f"  Dhan HTTP {r.status_code}: {r.text[:160]}")
        if r.status_code in (429, 500, 502, 503, 805):
            time.sleep(2 * (attempt + 1))
            continue
        return None
    return None


def fetch_quotes(segment, ids):
    """returns {sec_id: (ltp, open, high, low, prev_close)}"""
    out = {}
    ids = list(ids)
    for i in range(0, len(ids), 1000):
        js = dhan_post("/marketfeed/ohlc", {segment: [int(x) for x in ids[i:i + 1000]]})
        if js and isinstance(js.get("data"), dict):
            for sid, v in (js["data"].get(segment) or {}).items():
                o = v.get("ohlc") or {}
                out[int(sid)] = (float(v.get("last_price", 0) or 0), float(o.get("open", 0) or 0),
                                 float(o.get("high", 0) or 0), float(o.get("low", 0) or 0),
                                 float(o.get("close", 0) or 0))
        else:
            return None
        time.sleep(1.1)
    return out


def fetch_bars(und_id, now):
    """completed 15-minute candles of the stock (NSE equity), last HIST_DAYS calendar days"""
    body = {"securityId": str(int(und_id)), "exchangeSegment": "NSE_EQ", "instrument": "EQUITY",
            "interval": str(BAR_MIN),
            "fromDate": f"{(now - timedelta(days=HIST_DAYS)):%Y-%m-%d} 09:15:00",
            "toDate": f"{now:%Y-%m-%d} 15:30:00"}
    js = dhan_post("/charts/intraday", body)
    if not js or not js.get("timestamp"):
        return None
    t = pd.to_datetime(pd.Series(js["timestamp"]).astype(float), unit="s") + timedelta(hours=5, minutes=30)
    df = pd.DataFrame({"start": t, "open": js["open"], "high": js["high"], "low": js["low"],
                       "close": js["close"]})
    df = df.dropna()
    df["date"] = df["start"].dt.strftime("%Y-%m-%d")
    naive_now = now.replace(tzinfo=None)
    df = df[df["start"] + timedelta(minutes=BAR_MIN) <= naive_now - timedelta(seconds=20)]   # drop the forming candle
    return df.reset_index(drop=True)


# ---------------- CONTRACT LIST ----------------
def read_master():
    for u in MASTER_URLS:
        try:
            m = pd.read_csv(u, low_memory=False)
            print("Dhan master loaded:", u, "rows", len(m))
            return m
        except Exception as e:
            print("could not read", u, e)
    return None


def build_universe(today, m=None):
    """F&O stock option contracts (nearest two expiries) with lot size and the stock's equity id"""
    if m is None:
        m = read_master()
    if m is None:
        return None
    cols = list(m.columns)

    def pick(c):
        for x in c:
            if x in cols:
                return x
        return None
    ex, sg = pick(["EXCH_ID", "SEM_EXM_EXCH_ID"]), pick(["SEGMENT", "SEM_SEGMENT"])
    ins, sid = pick(["INSTRUMENT", "SEM_INSTRUMENT_NAME"]), pick(["SECURITY_ID", "SEM_SMST_SECURITY_ID"])
    usym, uid = pick(["UNDERLYING_SYMBOL"]), pick(["UNDERLYING_SECURITY_ID"])
    lot, exp = pick(["LOT_SIZE", "SEM_LOT_UNITS"]), pick(["SM_EXPIRY_DATE", "SEM_EXPIRY_DATE"])
    stk, ot = pick(["STRIKE_PRICE", "SEM_STRIKE_PRICE"]), pick(["OPTION_TYPE", "SEM_OPTION_TYPE"])
    tsym = pick(["SEM_TRADING_SYMBOL", "DISPLAY_NAME", "SYMBOL_NAME"])
    print("master columns used:", dict(ex=ex, sg=sg, ins=ins, sid=sid, usym=usym, uid=uid, lot=lot,
                                       exp=exp, stk=stk, ot=ot))
    if not (ins and sid and lot and exp and stk and ot):
        print("STOP: master columns not recognised. Columns are:", cols)
        return None
    d = m[m[ins].astype(str).str.strip() == "OPTSTK"].copy()
    if ex:
        d = d[d[ex].astype(str).str.strip() == "NSE"]
    if d.empty:
        print("STOP: no OPTSTK rows found in the master.")
        return None
    if usym:
        d["und"] = d[usym].astype(str).str.strip().str.upper()
    else:
        d["und"] = d[tsym].astype(str).str.split("-").str[0].str.strip().str.upper()
    d["expiry"] = pd.to_datetime(d[exp], errors="coerce").dt.normalize()
    d = d[d["expiry"] >= pd.Timestamp(today)]
    d["strike"] = pd.to_numeric(d[stk], errors="coerce")
    d["otype"] = d[ot].astype(str).str.strip().str.upper().str[:2]
    d = d[d["otype"].isin(["CE", "PE"]) & d["strike"].notna()]
    d["lot"] = pd.to_numeric(d[lot], errors="coerce")
    d["sec_id"] = pd.to_numeric(d[sid], errors="coerce")
    d = d.dropna(subset=["expiry", "lot", "sec_id"])
    # underlying equity id
    if uid:
        d["und_id"] = pd.to_numeric(d[uid], errors="coerce")
    else:
        d["und_id"] = np.nan
    if d["und_id"].isna().mean() > 0.5:
        eqm = m
        if ex:
            eqm = eqm[eqm[ex].astype(str).str.strip() == "NSE"]
        if sg:
            eqm = eqm[eqm[sg].astype(str).str.strip() == "E"]
        sc = pick(["SERIES", "SEM_SERIES"])
        if sc:
            eqm = eqm[eqm[sc].astype(str).str.strip() == "EQ"]
        key = usym or tsym
        mp = {str(k).strip().upper(): int(v) for k, v in zip(eqm[key], eqm[sid]) if pd.notna(v)}
        d["und_id"] = d["und"].map(mp)
    d = d.dropna(subset=["und_id"])
    # keep the two nearest expiries per stock
    keep = []
    for und, g in d.groupby("und"):
        exps = sorted(g["expiry"].unique())[:2]
        keep.append(g[g["expiry"].isin(exps)])
    d = pd.concat(keep) if keep else d.iloc[0:0]
    d["lot"] = d["lot"].astype(int)
    d["sec_id"] = d["sec_id"].astype(int)
    d["und_id"] = d["und_id"].astype(int)
    d["for_date"] = f"{today:%Y-%m-%d}"
    d["expiry"] = d["expiry"].dt.strftime("%Y-%m-%d")
    out = d[["und", "und_id", "expiry", "strike", "otype", "lot", "sec_id", "for_date"]].reset_index(drop=True)
    os.makedirs("data", exist_ok=True)
    out.to_csv(UNIVERSE_FILE, index=False)
    print(f"Contract list saved: {out['und'].nunique()} stocks, {len(out)} option contracts, "
          f"expiries {sorted(out['expiry'].unique())[:3]}")
    return out


def load_universe(today):
    if os.path.exists(UNIVERSE_FILE):
        try:
            u = pd.read_csv(UNIVERSE_FILE)
            if len(u) and str(u["for_date"].iloc[0]) == f"{today:%Y-%m-%d}":
                return u
        except Exception:
            pass
    return build_universe(today)


def pick_contract(uni_und, spot, today, otype):
    """nearest expiry with >= MIN_DTE days left, strike nearest to spot"""
    g = uni_und[uni_und["otype"] == otype]
    if g.empty:
        return None
    exps = sorted(g["expiry"].unique())
    ok = [e for e in exps if (datetime.strptime(e, "%Y-%m-%d").date() - today).days >= MIN_DTE]
    if not ok:
        return None
    g = g[g["expiry"] == ok[0]]
    i = (g["strike"] - spot).abs().idxmin()
    return g.loc[i]


def num(x, default=None):
    try:
        v = float(x)
        return default if np.isnan(v) else v
    except (TypeError, ValueError):
        return default


def ladder_sl(fill, best, qty):
    """Stop price earned by the best premium so far (None = no change)."""
    g = best / fill - 1
    sl = None
    if g >= BE_AT - 1e-9:
        sl = fill                                              # breakeven
    if g >= COST_AT - 1e-9:
        c = order_cost("BUY", fill, qty) + order_cost("SELL", fill, qty)
        sl = round((fill + c / qty) / (1 - SLIP_PCT), 2)       # covers brokerage, taxes, slippage
    steps = int(g / STEP + 1e-9)
    if steps >= 2:
        sl = round(fill * (1 + (steps - 1) * STEP), 2)         # +50% -> lock +25% ...
    return sl


def next_trigger(fill, best):
    """Premium at which the stop will move next (not used on the dashboard any more)."""
    g = best / fill - 1
    if g < BE_AT - 1e-9:
        return round(fill * (1 + BE_AT), 2)
    if g < COST_AT - 1e-9:
        return round(fill * (1 + COST_AT), 2)
    return round(fill * (1 + max(2, int(g / STEP + 1e-9) + 1) * STEP), 2)


# ---------------- FILES ----------------
def read_csv(path, cols):
    if os.path.exists(path):
        try:
            d = pd.read_csv(path)
            for c in cols:
                if c not in d.columns:
                    d[c] = ""
            return d
        except Exception:
            pass
    return pd.DataFrame(columns=cols)


def hhmm(t):
    return t.hour * 60 + t.minute


def parse_hm(s):
    a, b = s.split(":")
    return int(a) * 60 + int(b)


# ---------------- LIVE ----------------
DATA_FILES = [ACC_FILE, TRD_FILE, POS_FILE, PEN_FILE]


def sync():
    """Push the CSVs and redeploy the dashboard (only inside GitHub Actions)."""
    if os.getenv("GITHUB_ACTIONS") != "true":
        return

    def run(*cmd):
        return subprocess.run(cmd, capture_output=True, text=True)

    files = [f for f in DATA_FILES if os.path.exists(f)]
    if not files:
        return
    run("git", "add", *files)
    if run("git", "diff", "--cached", "--quiet").returncode == 0:
        return
    run("git", "commit", "-m", "stock options paper update")
    pull = run("git", "pull", "--rebase", "--autostash")
    push = run("git", "push")
    if pull.returncode or push.returncode:
        print("git sync failed:", pull.stderr[-200:], push.stderr[-200:], flush=True)
        return
    d = run("gh", "workflow", "run", "dashboard.yml", "--ref", os.getenv("GITHUB_REF_NAME", "main"))
    if d.returncode:
        print("dashboard trigger failed:", d.stderr[-200:], flush=True)


def refresh_candles(uni, now):
    """15-minute candles + indicators for every F&O stock. None when too few stocks have data."""
    res, n_ok = {}, 0
    for und, g in uni.groupby("und"):
        bars = fetch_bars(int(g["und_id"].iloc[0]), now)
        time.sleep(0.25)
        if bars is None or bars.empty:
            continue
        a = analyse(bars)
        if a:
            res[und] = a
            n_ok += 1
    print(f"{now:%H:%M} candles analysed for {n_ok} of {uni['und'].nunique()} stocks", flush=True)
    if n_ok < 0.5 * uni["und"].nunique():
        print("Too few stocks have data (token expired / holiday / data issue). Will retry.", flush=True)
        return None
    return res


def cycle(now, uni, res):
    """One pass: option prices -> exits (stop / profit booking / Supertrend / EOD) -> entries -> files.
    returns (open_positions, trades_closed_or_opened) or None when Dhan gave no option prices."""
    today = now.date()
    tstr = f"{today:%Y-%m-%d}"
    mins = hhmm(now)
    pos = read_csv(POS_FILE, POS_COLS)
    trd = read_csv(TRD_FILE, TRD_COLS)
    fresh, entry_fresh = {}, {}
    for und, a in res.items():
        close_time = a["bar_start"] + timedelta(minutes=BAR_MIN)
        age = (now.replace(tzinfo=None) - close_time).total_seconds() / 60
        same_day = a["bar_date"] == tstr
        fresh[und] = same_day and age <= MAX_BAR_AGE_MIN
        entry_fresh[und] = same_day and age <= ENTRY_MAX_AGE_MIN
        a["close_hm"] = hhmm(close_time)
    stamp = f"{now:%H:%M}"
    realized = float(pd.to_numeric(trd["net_pnl"], errors="coerce").fillna(0).sum())
    cash = CAPITAL + realized - float((pd.to_numeric(pos["qty"], errors="coerce") *
                                       pd.to_numeric(pos["fill"], errors="coerce")).fillna(0).sum())
    m_id = pd.to_numeric(trd["trade_id"], errors="coerce").max()
    next_id = 1 if pd.isna(m_id) else int(m_id) + 1
    m_pid = pd.to_numeric(pos["id"], errors="coerce").max()
    pos_id = 1 if pd.isna(m_pid) else int(m_pid) + 1
    # ---- option quotes for open positions
    held_ids = [int(x) for x in pd.to_numeric(pos["sec_id"], errors="coerce").dropna()]
    q = fetch_quotes("NSE_FNO", held_ids) if held_ids else {}
    if q is None:
        print("No option quotes from Dhan. Nothing changed.", flush=True)
        return None
    keep, new_trades = [], []
    # ---- exits
    for r in pos.to_dict("records"):
        und, otype, strike, expiry, lot = str(r["flags"]).split("|")
        a = res.get(und)
        v = q.get(int(r["sec_id"]))
        if not v or v[0] <= 0:
            keep.append(r)
            continue
        ltp = v[0]
        if mins < parse_hm("09:16"):
            keep.append(r)
            continue
        qty, fill = int(r["qty"]), float(r["fill"])
        lot_sz = max(1, int(float(lot)))
        lots_held = max(1, qty // lot_sz)
        tp_done = str(r.get("tp1", "")).strip() in ("1", "1.0")
        best = max(num(r.get("best"), fill), ltp)
        worst = min(num(r.get("worst"), fill), ltp)
        sl0 = num(r.get("sl0")) or round(fill * (1 - SL_PCT), 2)
        sl = num(r.get("sl")) or sl0
        new_sl = ladder_sl(fill, best, qty)
        if new_sl and new_sl > sl:
            sl = new_sl
        if tp_done and TP1_LOCK_PCT:
            sl = max(sl, round(fill * (1 + TP1_LOCK_PCT), 2))   # runner half is protected at +15%
        why, sell_qty = None, qty
        if ltp <= sl:
            why = "TRAIL_STOP" if sl >= fill else "STOP_LOSS"
        elif ltp >= fill * (1 + TP2_PCT):
            why = "TARGET_40"                                   # sell everything that is left
        elif ltp >= fill * (1 + TP1_PCT) and not tp_done:
            why = "TARGET_30"
            if lots_held >= 2:
                sell_qty = (lots_held // 2) * lot_sz            # half the lots, the rest runs to +40%
        elif a and fresh.get(und):
            if otype == "CE" and not a["st_up"]:
                why = "ST_RED"
            elif otype == "PE" and a["st_up"]:
                why = "ST_GREEN"
        exp_d = datetime.strptime(expiry, "%Y-%m-%d").date()
        if why is None and not CARRY_OVERNIGHT and (str(r["entry_date"]) < tstr or mins >= parse_hm(EOD_EXIT_FROM)):
            why = "EOD"
        if why is None and (today > exp_d or (today == exp_d and mins >= parse_hm(EXPIRY_EXIT_FROM))):
            why = "EXPIRY"
        if why:
            px = ltp * (1 - SLIP_PCT)
            gross = (px - fill) * sell_qty
            c = order_cost("BUY", fill, sell_qty) + order_cost("SELL", px, sell_qty)
            net = gross - c
            cash += sell_qty * fill + net
            new_trades.append({
                "trade_id": next_id, "symbol": r["symbol"], "setup": r["setup"], "flags": r["flags"],
                "signal_date": r["signal_date"], "entry_date": r["entry_date"], "entry_time": r["entry_time"],
                "entry_price": round(fill, 2), "qty": sell_qty, "invested": round(fill * sell_qty, 2),
                "stop_loss": round(sl, 2), "target1": "", "target2": "", "exit_date": tstr, "exit_time": stamp,
                "exit_qty": sell_qty, "exit_price": round(px, 2), "exit_reason": why,
                "days_held": (today - datetime.strptime(str(r["entry_date"]), "%Y-%m-%d").date()).days + 1,
                "gross_pnl": round(gross, 2), "costs": round(c, 2), "net_pnl": round(net, 2),
                "net_pct": round(100 * net / (fill * sell_qty), 2),
                "r_multiple": round(net / (fill * sell_qty * SL_PCT), 2), "cash_after": round(cash, 2),
                "best": round(best, 2), "worst": round(worst, 2),
                "mfe_pct": round(best / fill - 1, 4), "mae_pct": round(worst / fill - 1, 4)})
            next_id += 1
            print(f"  SOLD {r['symbol']} {sell_qty} of {qty} @ {px:.2f} ({why}) net {net:+.0f}", flush=True)
            if sell_qty >= qty:
                continue                                         # position fully closed
            qty -= sell_qty                                      # partial: half stays open
            r["qty"], r["tp1"] = qty, 1
            tp_done = True
            if TP1_LOCK_PCT:
                sl = max(sl, round(fill * (1 + TP1_LOCK_PCT), 2))
        r["last_price"] = round(ltp, 2)
        r["st_line"] = round(a["st_line"], 2) if a else r["st_line"]
        r["days"] = (today - datetime.strptime(str(r["entry_date"]), "%Y-%m-%d").date()).days + 1
        r["open_pnl"] = round((ltp - float(r["fill"])) * int(r["qty"]), 2)
        if sl > num(r.get("sl"), 0) and new_sl and sl == new_sl:
            print(f"  {r['symbol']}: stop moved up to {sl:.2f} (best {best:.2f}, gain {best / fill - 1:+.0%})", flush=True)
        r["sl"], r["sl0"] = round(sl, 2), round(sl0, 2)
        r["t1p"] = round(fill * (1 + (TP2_PCT if tp_done else TP1_PCT)), 2)     # next profit target
        r["t2"] = round(fill * (1 + TP2_PCT), 2)
        r["best"], r["worst"] = round(best, 2), round(worst, 2)
        keep.append(r)
    # ---- entries
    held_und = {str(r["flags"]).split("|")[0] for r in keep}
    traded_today = {str(f).split("|")[0] for f, d in zip(trd["flags"], trd["entry_date"].astype(str)) if d == tstr} | \
                   {str(r["flags"]).split("|")[0] for r in keep if str(r["entry_date"]) == tstr} | \
                   {str(t["flags"]).split("|")[0] for t in new_trades if str(t["entry_date"]) == tstr}
    cands = []
    for und, a in sorted(res.items()):
        if not a["signal"] or not entry_fresh.get(und):
            continue
        if not (parse_hm(ENTRY_FROM) <= a["close_hm"] <= parse_hm(ENTRY_TO)):
            continue
        if und in held_und or und in traded_today:
            continue
        ct = pick_contract(uni[uni["und"] == und], a["close"], today, a["signal"])
        if ct is None:
            continue
        cands.append((und, a, ct))
    bought = []
    if cands and len(keep) < MAX_POSITIONS:
        qq = fetch_quotes("NSE_FNO", [int(ct["sec_id"]) for _, _, ct in cands]) or {}
        for und, a, ct in cands:
            if len(keep) >= MAX_POSITIONS:
                break
            v = qq.get(int(ct["sec_id"]))
            if not v or v[0] < MIN_PREMIUM:
                continue
            fill = v[0] * (1 + SLIP_PCT)
            qty = int(ct["lot"]) * LOTS
            value = fill * qty
            if value > MAX_POS_VALUE and LOTS > 1:           # try 1 lot
                qty = int(ct["lot"])
                value = fill * qty
            if value > MAX_POS_VALUE or value > cash:
                print(f"  skip {und}: position value {value:,.0f} above the cap {MAX_POS_VALUE:,.0f} / cash {cash:,.0f}", flush=True)
                continue
            cash -= value
            name = f"{und} {int(ct['strike']) if float(ct['strike']).is_integer() else ct['strike']} {ct['otype']}"
            keep.append({"id": pos_id + len(bought), "symbol": name,
                         "setup": "BB+ST+R1+RSI " + ("CALL" if ct["otype"] == "CE" else "PUT"),
                         "flags": f"{und}|{ct['otype']}|{ct['strike']}|{ct['expiry']}|{int(ct['lot'])}",
                         "signal_date": tstr, "entry_date": tstr, "entry_time": stamp, "fill": round(fill, 2),
                         "qty": qty, "sl": round(fill * (1 - SL_PCT), 2), "sl0": round(fill * (1 - SL_PCT), 2),
                         "t1p": round(fill * (1 + TP1_PCT), 2), "t2": round(fill * (1 + TP2_PCT), 2), "days": 1,
                         "last_price": round(v[0], 2), "st_line": round(a["st_line"], 2),
                         "open_pnl": round((v[0] - fill) * qty, 2), "sec_id": int(ct["sec_id"]),
                         "best": round(v[0], 2), "worst": round(v[0], 2), "tp1": ""})
            bought.append(name)
            print(f"  BOUGHT {name} qty {qty} @ {fill:.2f}", flush=True)
    # ---- write
    posd = pd.DataFrame(keep, columns=POS_COLS)
    posd["last_price"] = pd.to_numeric(posd["last_price"], errors="coerce").fillna(pd.to_numeric(posd["fill"], errors="coerce"))
    posd.to_csv(POS_FILE, index=False)
    if new_trades:
        trd = pd.concat([trd, pd.DataFrame(new_trades, columns=TRD_COLS)], ignore_index=True)
    trd[TRD_COLS].to_csv(TRD_FILE, index=False)
    mv = float((pd.to_numeric(posd["qty"]) * pd.to_numeric(posd["last_price"])).sum()) if len(posd) else 0.0
    inv = float((pd.to_numeric(posd["qty"]) * pd.to_numeric(posd["fill"])).sum()) if len(posd) else 0.0
    realized = float(pd.to_numeric(trd["net_pnl"], errors="coerce").fillna(0).sum())
    acc = read_csv(ACC_FILE, ACC_COLS)
    acc = acc[acc["date"].astype(str) != tstr]
    row = {"date": tstr, "cash": round(cash, 2), "invested_at_cost": round(inv, 2),
           "open_positions": len(posd), "market_value": round(mv, 2), "equity": round(cash + mv, 2),
           "realized_pnl_total": round(realized, 2), "closed_trades": len(trd), "pending_orders": 0}
    acc = pd.concat([acc, pd.DataFrame([row])], ignore_index=True)
    acc[ACC_COLS].to_csv(ACC_FILE, index=False)
    if not os.path.exists(PEN_FILE):
        pd.DataFrame(columns=["symbol", "setup", "entry", "sl", "t1", "t2", "qty"]).to_csv(PEN_FILE, index=False)
    return len(posd), len(new_trades) + len(bought)


def live():
    now = now_ist()
    today = now.date()
    tstr = f"{today:%Y-%m-%d}"
    force = os.environ.get("FORCE") == "1"
    if (now.weekday() >= 5 or not (parse_hm("09:00") <= hhmm(now) <= parse_hm("15:45"))) and not force:
        print("Market closed now - nothing to do.")
        return
    if tstr < START_DATE:
        print("Before the start date.")
        return
    stop_at = parse_hm(os.environ["STOP_AT"]) if os.environ.get("STOP_AT") else None
    if stop_at and hhmm(now) >= stop_at:
        print("Past STOP_AT - the next job takes over.")
        return
    if not CID or not TOKEN:
        print("Dhan secret missing.")
        return
    uni = load_universe(today)
    if uni is None or uni.empty:
        return
    print(f"Stock options loop started {now:%H:%M:%S}, poll {POLL_SEC}s, profit booking +{TP1_PCT:.0%}/+{TP2_PCT:.0%}", flush=True)
    res, last_slot, next_try = {}, None, 0.0
    last_sync, fails = time.time(), 0
    while True:
        t0 = time.time()
        now = now_ist()
        mins = hhmm(now)
        if stop_at and mins >= stop_at:
            print("Handing over to the next job.", flush=True)
            break
        if (now.weekday() >= 5 and not force) or mins >= parse_hm("15:30"):
            break
        slot = mins // 15
        into_slot = (mins % 15) * 60 + now.second
        if slot != last_slot and into_slot >= 25 and t0 >= next_try:
            r = refresh_candles(uni, now)
            if r is None:
                next_try = time.time() + 180
            else:
                res, last_slot = r, slot
        try:
            out = cycle(now_ist(), uni, res)
            fails = 0
        except Exception as e:
            fails += 1
            print("cycle error:", repr(e), flush=True)
            if fails >= 30:
                print("Failing continuously. Stopping.", flush=True)
                sync()
                raise
            time.sleep(10)
            continue
        if out is not None:
            n_open, n_events = out
            if n_events or time.time() - last_sync >= SYNC_EVERY:
                sync()
                last_sync = time.time()
            if now_ist().hour * 60 + now_ist().minute >= parse_hm(EOD_EXIT_FROM) and n_open == 0 and not CARRY_OVERNIGHT:
                print("All positions closed after the end-of-day exit time. Done for today.", flush=True)
                break
        time.sleep(max(5.0, POLL_SEC - (time.time() - t0)))
    sync()


def check():
    """test mode: contracts, one stock's candles and indicators, one option quote"""
    now = now_ist()
    uni = build_universe(now.date())
    if uni is None or uni.empty:
        return
    print(uni.head(4).to_string(index=False))
    und = "RELIANCE" if "RELIANCE" in set(uni["und"]) else uni["und"].iloc[0]
    g = uni[uni["und"] == und]
    bars = fetch_bars(int(g["und_id"].iloc[0]), now)
    if bars is None or bars.empty:
        print("No candles returned for", und, "(token expired, or the market data plan is not active)")
    else:
        print(f"{und}: {len(bars)} candles, last completed {bars['start'].iloc[-1]}")
        a = analyse(bars)
        print({k: (round(v, 2) if isinstance(v, float) else v) for k, v in (a or {}).items()})
        if a:
            ct = pick_contract(g, a["close"], now.date(), "CE")
            print("ATM CE contract:", None if ct is None else dict(ct))
            if ct is not None and CID and TOKEN:
                print("option quote:", fetch_quotes("NSE_FNO", [int(ct["sec_id"])]))


def main():
    mode = sys.argv[1] if len(sys.argv) > 1 else "auto"
    if mode == "check":
        check()
    else:
        live()


if __name__ == "__main__":
    main()

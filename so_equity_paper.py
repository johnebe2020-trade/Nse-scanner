"""STOCK EQUITY (cash) paper trader, Nifty 500, 15-minute signals, intraday. PAPER ONLY, no real orders.
This is the Stock Options strategy moved from options to the shares themselves (V2, runs beside the old one).
Same four rules on every completed 15-minute candle of the stock (imports the indicators from so_paper.py):
  BUY (long)   1) close above Supertrend(10,3) (green) 2) close above the previous day's pivot R1
               3) close above the Bollinger upper band (20,2) 4) RSI(14) above 70
  SELL (short) the mirror: Supertrend red, close below S1, below the lower Bollinger band, RSI below 30
  Entry only on a candle that closes between 09:30 and 14:30; one position per stock, one entry per stock per day.
  Price paid = live price right after the candle (skipped if it ran more than 0.3% away from the candle close).
STOP     1% from the entry, or the signal candle's extreme (0.1% beyond it) if that is closer; never closer than 0.4%.
TARGETS  +1% : half of the shares are booked and the stop for the rest moves to the entry price
         +2% : everything that is left is sold
OTHER EXITS  Supertrend turns the other way on a fresh 15-minute candle | 15:15 square-off (no overnight)
SIZE     capital Rs 2,50,000, max 3 open positions, about Rs 80,000 per position
Files: paper_soeq_account.csv, paper_soeq_trades.csv, paper_soeq_positions.csv, paper_soeq_pending.csv
Run:  python so_equity_paper.py           (live loop, env STOP_AT=12:20 hands over to the next job)
      python so_equity_paper.py check     (test only: universe and one stock's candles)"""
import os
import subprocess
import sys
import time
from datetime import datetime, timedelta

import numpy as np
import pandas as pd

import so_paper as so
from so_paper import (analyse, fetch_bars, fetch_quotes, read_csv, hhmm, parse_hm, now_ist, num,
                      ACC_COLS, TRD_COLS, POS_COLS, BAR_MIN, MAX_BAR_AGE_MIN, ENTRY_MAX_AGE_MIN)

# ---------------- SETTINGS ----------------
CAPITAL = 250000
MAX_POSITIONS = 3
POS_VALUE = 80000
SL_PCT = 0.01
SL_MIN_PCT = 0.004
SL_BUFFER = 0.001
TP1_PCT, TP2_PCT = 0.01, 0.02
SLIP_PCT = 0.0005
ENTRY_FROM, ENTRY_TO = "09:30", "14:30"
EOD_EXIT_FROM = "15:15"
MAX_CHASE = 0.003
POLL_SEC = 60
SYNC_EVERY = 120
START_DATE = "2026-12-07"
UNIVERSE_LIST = "ind_nifty500list.csv"
UNIVERSE_FILE = "data/soeq_universe.csv"
ACC_FILE = "paper_soeq_account.csv"
TRD_FILE = "paper_soeq_trades.csv"
POS_FILE = "paper_soeq_positions.csv"
PEN_FILE = "paper_soeq_pending.csv"
DATA_FILES = [ACC_FILE, TRD_FILE, POS_FILE, PEN_FILE]
so.HIST_DAYS = 7          # a few days of 15-minute candles are enough for the indicators and yesterday's pivot
POS_COLS = list(POS_COLS)


def order_cost(side, price, qty):
    t = price * qty
    brk = min(20.0, 0.0003 * t)
    exch = 0.0000345 * t
    c = brk + exch + 0.18 * (brk + exch)
    return c + (0.00003 * t if side == "BUY" else 0.00025 * t)


# ---------------- UNIVERSE ----------------
def build_universe(today):
    lst = pd.read_csv(UNIVERSE_LIST)
    lst.columns = [x.strip() for x in lst.columns]
    if "Series" in lst.columns:
        lst = lst[lst["Series"].astype(str).str.strip() == "EQ"]
    want = {str(s).strip().upper() for s in lst["Symbol"]}
    m = so.read_master()
    if m is None:
        return None
    cols = list(m.columns)

    def pick(c):
        for x in c:
            if x in cols:
                return x
        return None
    ex, sg = pick(["EXCH_ID", "SEM_EXM_EXCH_ID"]), pick(["SEGMENT", "SEM_SEGMENT"])
    sid, sc = pick(["SECURITY_ID", "SEM_SMST_SECURITY_ID"]), pick(["SERIES", "SEM_SERIES"])
    d = m
    if ex:
        d = d[d[ex].astype(str).str.strip() == "NSE"]
    if sg:
        d = d[d[sg].astype(str).str.strip() == "E"]
    if sc:
        d = d[d[sc].astype(str).str.strip() == "EQ"]
    best, best_n = None, 0
    for c in ["SEM_TRADING_SYMBOL", "UNDERLYING_SYMBOL", "SYMBOL_NAME", "DISPLAY_NAME"]:
        if c in d.columns:
            n = d[c].astype(str).str.strip().str.upper().isin(want).sum()
            if n > best_n:
                best, best_n = c, n
    if not best or not sid:
        print("STOP: could not match the Nifty 500 symbols in the master. Columns:", cols)
        return None
    d = d[d[best].astype(str).str.strip().str.upper().isin(want)]
    out = pd.DataFrame({"und": d[best].astype(str).str.strip().str.upper(),
                        "und_id": pd.to_numeric(d[sid], errors="coerce")}).dropna()
    out["und_id"] = out["und_id"].astype(int)
    out = out.drop_duplicates("und").reset_index(drop=True)
    out["for_date"] = f"{today:%Y-%m-%d}"
    os.makedirs("data", exist_ok=True)
    out.to_csv(UNIVERSE_FILE, index=False)
    print(f"Universe saved: {len(out)} of {len(want)} Nifty 500 stocks matched (column {best})")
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


# ---------------- LIVE ----------------
def sync():
    if os.getenv("GITHUB_ACTIONS") != "true":
        return

    def run(*cmd):
        return subprocess.run(cmd, capture_output=True, text=True)
    files = [f for f in DATA_FILES if os.path.exists(f)]
    if not files:
        return
    run("git", "add", "-A", *files)
    if run("git", "diff", "--cached", "--quiet").returncode == 0:
        return
    run("git", "commit", "-m", "stock equity paper update")
    pull = run("git", "pull", "--rebase", "--autostash")
    push = run("git", "push")
    if pull.returncode or push.returncode:
        print("git sync failed:", pull.stderr[-200:], push.stderr[-200:], flush=True)
        return
    d = run("gh", "workflow", "run", "dashboard.yml", "--ref", os.getenv("GITHUB_REF_NAME", "main"))
    if d.returncode:
        print("dashboard trigger failed:", d.stderr[-200:], flush=True)


def refresh_candles(uni, now):
    res, n_ok = {}, 0
    for _, row in uni.iterrows():
        bars = fetch_bars(int(row["und_id"]), now)
        time.sleep(0.25)
        if bars is None or bars.empty:
            continue
        a = analyse(bars)
        if a:
            a["und_id"] = int(row["und_id"])
            a["high"] = float(bars["high"].iloc[-1])
            a["low"] = float(bars["low"].iloc[-1])
            res[row["und"]] = a
            n_ok += 1
    print(f"{now:%H:%M} candles analysed for {n_ok} of {len(uni)} stocks", flush=True)
    if n_ok < 0.5 * len(uni):
        print("Too few stocks have data (token expired / holiday / data issue). Will retry.", flush=True)
        return None
    return res


def make_stop(side, fill, a):
    if side == "LONG":
        sl = max(fill * (1 - SL_PCT), a["low"] * (1 - SL_BUFFER))
        return round(min(sl, fill * (1 - SL_MIN_PCT)), 2)
    sl = min(fill * (1 + SL_PCT), a["high"] * (1 + SL_BUFFER))
    return round(max(sl, fill * (1 + SL_MIN_PCT)), 2)


def cycle(now, uni, res):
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
    held_ids = [int(x) for x in pd.to_numeric(pos["sec_id"], errors="coerce").dropna()]
    q = fetch_quotes("NSE_EQ", held_ids) if held_ids else {}
    if q is None:
        print("No quotes from Dhan. Nothing changed.", flush=True)
        return None
    keep, new_trades = [], []
    # ---- exits
    for r in pos.to_dict("records"):
        und, side = str(r["flags"]).split("|")[:2]
        a = res.get(und)
        v = q.get(int(r["sec_id"]))
        if not v or v[0] <= 0 or mins < parse_hm("09:16"):
            keep.append(r)
            continue
        ltp = v[0]
        sgn = 1 if side == "LONG" else -1
        qty, fill = int(r["qty"]), float(r["fill"])
        tp_done = str(r.get("tp1", "")).strip() in ("1", "1.0")
        best = max(num(r.get("best"), fill), ltp) if sgn > 0 else min(num(r.get("best"), fill), ltp)
        worst = min(num(r.get("worst"), fill), ltp) if sgn > 0 else max(num(r.get("worst"), fill), ltp)
        sl0 = num(r.get("sl0")) or make_stop(side, fill, {"low": fill, "high": fill})
        sl = num(r.get("sl")) or sl0
        if tp_done:
            sl = max(sl, fill) if sgn > 0 else min(sl, fill)          # runner is protected at the entry price
        gain = sgn * (ltp / fill - 1)
        why, sell_qty = None, qty
        if (sgn > 0 and ltp <= sl) or (sgn < 0 and ltp >= sl):
            why = "TRAIL_STOP" if (sl >= fill if sgn > 0 else sl <= fill) else "STOP_LOSS"
        elif gain >= TP2_PCT:
            why = "TARGET_2"
        elif gain >= TP1_PCT and not tp_done:
            why = "TARGET_1"
            if qty >= 2:
                sell_qty = qty // 2
        elif a and fresh.get(und):
            if side == "LONG" and not a["st_up"]:
                why = "ST_RED"
            elif side == "SHORT" and a["st_up"]:
                why = "ST_GREEN"
        if why is None and (str(r["entry_date"]) < tstr or mins >= parse_hm(EOD_EXIT_FROM)):
            why = "EOD"
        if why:
            px = ltp * (1 - SLIP_PCT * sgn)
            gross = sgn * (px - fill) * sell_qty
            c = order_cost("BUY" if sgn > 0 else "SELL", fill, sell_qty) + order_cost("SELL" if sgn > 0 else "BUY", px, sell_qty)
            net = gross - c
            cash += sell_qty * fill + net
            r0 = abs(fill - sl0)
            new_trades.append({
                "trade_id": next_id, "symbol": r["symbol"], "setup": r["setup"], "flags": r["flags"],
                "signal_date": r["signal_date"], "entry_date": r["entry_date"], "entry_time": r["entry_time"],
                "entry_price": round(fill, 2), "qty": sell_qty, "invested": round(fill * sell_qty, 2),
                "stop_loss": round(sl, 2), "target1": "", "target2": "", "exit_date": tstr, "exit_time": stamp,
                "exit_qty": sell_qty, "exit_price": round(px, 2), "exit_reason": why,
                "days_held": (today - datetime.strptime(str(r["entry_date"]), "%Y-%m-%d").date()).days + 1,
                "gross_pnl": round(gross, 2), "costs": round(c, 2), "net_pnl": round(net, 2),
                "net_pct": round(100 * net / (fill * sell_qty), 2),
                "r_multiple": round(net / (sell_qty * r0), 2) if r0 > 0 else 0, "cash_after": round(cash, 2),
                "best": round(best, 2), "worst": round(worst, 2),
                "mfe_pct": round(sgn * (best / fill - 1), 4), "mae_pct": round(sgn * (worst / fill - 1), 4)})
            next_id += 1
            print(f"  SOLD {r['symbol']} {side} {sell_qty} of {qty} @ {px:.2f} ({why}) net {net:+.0f}", flush=True)
            if sell_qty >= qty:
                continue
            qty -= sell_qty
            r["qty"], r["tp1"] = qty, 1
            tp_done = True
            sl = max(sl, fill) if sgn > 0 else min(sl, fill)
        r["last_price"] = round(ltp, 2)
        r["st_line"] = round(a["st_line"], 2) if a else r["st_line"]
        r["days"] = (today - datetime.strptime(str(r["entry_date"]), "%Y-%m-%d").date()).days + 1
        r["open_pnl"] = round(sgn * (ltp - fill) * int(r["qty"]), 2)
        r["sl"], r["sl0"] = round(sl, 2), round(sl0, 2)
        r["t1p"] = round(fill * (1 + sgn * (TP2_PCT if tp_done else TP1_PCT)), 2)
        r["t2"] = round(fill * (1 + sgn * TP2_PCT), 2)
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
        if not (parse_hm(ENTRY_FROM) <= a["close_hm"] <= parse_hm(ENTRY_TO)) or mins >= parse_hm(ENTRY_TO) + 5:
            continue
        if und in held_und or und in traded_today:
            continue
        cands.append((und, a))
    bought = []
    if cands and len(keep) < MAX_POSITIONS:
        qq = fetch_quotes("NSE_EQ", [a["und_id"] for _, a in cands]) or {}
        for und, a in cands:
            if len(keep) >= MAX_POSITIONS:
                break
            v = qq.get(a["und_id"])
            if not v or v[0] <= 0:
                continue
            side = "LONG" if a["signal"] == "CE" else "SHORT"
            sgn = 1 if side == "LONG" else -1
            if sgn * (v[0] / a["close"] - 1) > MAX_CHASE:
                print(f"  skip {und}: price {v[0]} already {sgn * (v[0] / a['close'] - 1):.2%} past the candle close", flush=True)
                continue
            fill = v[0] * (1 + SLIP_PCT * sgn)
            qty = int(POS_VALUE // fill)
            if qty < 1 or qty * fill > cash:
                print(f"  skip {und}: no cash / price too high", flush=True)
                continue
            cash -= qty * fill
            sl = make_stop(side, fill, a)
            keep.append({"id": pos_id + len(bought), "symbol": und,
                         "setup": "BB+ST+R1+RSI " + ("LONG" if side == "LONG" else "SHORT"),
                         "flags": f"{und}|{side}", "signal_date": tstr, "entry_date": tstr, "entry_time": stamp,
                         "fill": round(fill, 2), "qty": qty, "sl": sl, "sl0": sl,
                         "t1p": round(fill * (1 + sgn * TP1_PCT), 2), "t2": round(fill * (1 + sgn * TP2_PCT), 2),
                         "days": 1, "last_price": round(v[0], 2), "st_line": round(a["st_line"], 2),
                         "open_pnl": 0, "sec_id": a["und_id"], "best": round(v[0], 2),
                         "worst": round(v[0], 2), "tp1": ""})
            bought.append(und)
            print(f"  ENTERED {side} {und} qty {qty} @ {fill:.2f} SL {sl}", flush=True)
    # ---- write
    posd = pd.DataFrame(keep, columns=POS_COLS)
    posd["last_price"] = pd.to_numeric(posd["last_price"], errors="coerce").fillna(pd.to_numeric(posd["fill"], errors="coerce"))
    posd.to_csv(POS_FILE, index=False)
    if new_trades:
        trd = pd.concat([trd, pd.DataFrame(new_trades, columns=TRD_COLS)], ignore_index=True)
    trd[TRD_COLS].to_csv(TRD_FILE, index=False)
    mv = 0.0
    for r in posd.to_dict("records"):          # a short is worth qty * (2 x fill - last): cash was reduced by qty x fill
        sgn = -1 if str(r["flags"]).split("|")[1] == "SHORT" else 1
        mv += float(r["qty"]) * float(r["fill"]) + sgn * (float(r["last_price"]) - float(r["fill"])) * float(r["qty"])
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
    if not so.CID or not so.TOKEN:
        print("Dhan secret missing.")
        return
    uni = load_universe(today)
    if uni is None or uni.empty:
        return
    print(f"Stock equity loop started {now:%H:%M:%S}, {len(uni)} stocks, poll {POLL_SEC}s", flush=True)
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
            if hhmm(now_ist()) >= parse_hm(EOD_EXIT_FROM) and n_open == 0:
                print("All positions closed after the end-of-day exit time. Done for today.", flush=True)
                break
        time.sleep(max(5.0, POLL_SEC - (time.time() - t0)))
    sync()


def check():
    now = now_ist()
    uni = build_universe(now.date())
    if uni is None or uni.empty:
        return
    print(uni.head(4).to_string(index=False))
    und = "RELIANCE" if "RELIANCE" in set(uni["und"]) else uni["und"].iloc[0]
    bars = fetch_bars(int(uni[uni["und"] == und]["und_id"].iloc[0]), now)
    if bars is None or bars.empty:
        print("No candles returned for", und)
    else:
        print(f"{und}: {len(bars)} candles, last completed {bars['start'].iloc[-1]}")
        a = analyse(bars)
        print({k: (round(v, 2) if isinstance(v, float) else v) for k, v in (a or {}).items()})


if __name__ == "__main__":
    check() if (len(sys.argv) > 1 and sys.argv[1] == "check") else live()

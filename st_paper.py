"""Supertrend (10, 3) daily paper trader, all NSE EQ stocks from EQUITY_L.csv, live prices from Dhan.
PAPER ONLY - no real orders.
RULES
  BUY  when a stock's daily Supertrend is green AT THE CLOSE (checked from 15:20 IST: yesterday's
       final bands + today's high/low and the current price as today's close). An intraday flip
       that reverses before the close is ignored, so it matches the daily chart.
  SELL when the Supertrend is red at the close (same 15:20 check), or at any time during the day
       when the price falls 2% below the buy price (stop loss, stays live all day)
  After a stop loss there is no new buy in that stock until the Supertrend has turned red and
  green again (the rule only fires on a turn to green). One buy per stock per day.
SIZING (my assumption, change at the top): Rs 10,000 per position, max 25 open positions,
  capital Rs 2,50,000. Stocks must have price >= Rs 20 and 20-day average volume >= 1 lakh.
  A buy more than 3% above the Supertrend flip level is skipped as 'late'.
Run:  python st_paper.py          (prepare yesterday's Supertrend state if needed, then run live)
      python st_paper.py prep     (only prepare / test the stock mapping)
Secrets as env: DHAN_CLIENT_ID, DHAN_ACCESS_TOKEN
Output files (read by the dashboard): paper_st_account.csv, paper_st_trades.csv,
paper_st_positions.csv, paper_st_pending.csv ; state file data/st_state.csv"""
import os
import sys
import time
from datetime import datetime, timedelta, timezone
import numpy as np
import pandas as pd

# ---------------- SETTINGS ----------------
EQUITY_FILE = "EQUITY_L.csv"
CAPITAL = 250000
POSITION_SIZE = 10000
MAX_POSITIONS = 25
SL_PCT = 0.02
ST_PERIOD, ST_MULT = 10, 3.0
MIN_PRICE = 20
MIN_AVG_VOL = 100000
LATE_PCT = 0.03
CLOSE_HOUR, CLOSE_MIN = 15, 20   # Supertrend buy / sell decisions are taken only from this time
SLIP_PCT = 0.0005
COST_PCT = 0.0025
DP_CHARGE = 15
START_DATE = "2026-11-30"
STATE_FILE = "data/st_state.csv"
ACC_FILE = "paper_st_account.csv"
TRD_FILE = "paper_st_trades.csv"
POS_FILE = "paper_st_positions.csv"
PEN_FILE = "paper_st_pending.csv"
HISTORY = "1y"
BASE = "https://api.dhan.co/v2"
MASTER_URLS = ["https://images.dhan.co/api-data/api-scrip-master-detailed.csv",
               "https://images.dhan.co/api-data/api-scrip-master.csv"]
IST = timezone(timedelta(hours=5, minutes=30))
CID = os.environ.get("DHAN_CLIENT_ID", "").strip()
TOKEN = os.environ.get("DHAN_ACCESS_TOKEN", "").strip()

POS_COLS = ["id", "symbol", "setup", "flags", "signal_date", "entry_date", "entry_time", "fill",
            "qty", "sl", "sl0", "t1p", "t2", "days", "last_price", "st_line", "open_pnl", "sec_id"]
TRD_COLS = ["trade_id", "symbol", "setup", "flags", "signal_date", "entry_date", "entry_time",
            "entry_price", "qty", "invested", "stop_loss", "target1", "target2", "exit_date",
            "exit_time", "exit_qty", "exit_price", "exit_reason", "days_held", "gross_pnl", "costs",
            "net_pnl", "net_pct", "r_multiple", "cash_after"]
ACC_COLS = ["date", "cash", "invested_at_cost", "open_positions", "market_value", "equity",
            "realized_pnl_total", "closed_trades", "pending_orders"]


def now_ist():
    return datetime.now(IST)


def tick(x):
    return round(round(x / 0.05) * 0.05, 2)


# ---------------- SUPERTREND ----------------
def st_batch(h, l, c, period=ST_PERIOD, mult=ST_MULT):
    """returns arrays: up, fu, fl, atr (same recursion as the backtests)"""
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


def st_live(prev_close, prev_atr, prev_fu, prev_fl, prev_up, h, l, ltp):
    """today's forming candle: high h, low l, current price ltp as the close"""
    tr = max(h - l, abs(h - prev_close), abs(l - prev_close))
    a = 1.0 / ST_PERIOD
    atr = a * tr + (1 - a) * prev_atr
    hl2 = (h + l) / 2
    ub, lb = hl2 + ST_MULT * atr, hl2 - ST_MULT * atr
    fu = ub if (ub < prev_fu or prev_close > prev_fu) else prev_fu
    fl = lb if (lb > prev_fl or prev_close < prev_fl) else prev_fl
    up = (not (ltp < fl)) if prev_up else (ltp > fu)
    return up, fu, fl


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
        print(f"  Dhan HTTP {r.status_code}: {r.text[:200]}")
        if r.status_code in (429, 500, 502, 503):
            time.sleep(2 * (attempt + 1))
            continue
        return None
    return None


def fetch_ohlc(ids):
    """returns {sec_id: (ltp, open, high, low, prev_close)}"""
    out = {}
    ids = list(ids)
    for i in range(0, len(ids), 1000):
        js = dhan_post("/marketfeed/ohlc", {"NSE_EQ": [int(x) for x in ids[i:i + 1000]]})
        if js and isinstance(js.get("data"), dict):
            for sid, v in (js["data"].get("NSE_EQ") or {}).items():
                o = v.get("ohlc") or {}
                out[int(sid)] = (float(v.get("last_price", 0) or 0), float(o.get("open", 0) or 0),
                                 float(o.get("high", 0) or 0), float(o.get("low", 0) or 0),
                                 float(o.get("close", 0) or 0))
        else:
            return None
        time.sleep(1.1)
    return out


def load_master(eq):
    """map EQUITY_L symbols to Dhan NSE security ids (by ISIN when possible)."""
    m = None
    for u in MASTER_URLS:
        try:
            m = pd.read_csv(u, low_memory=False)
            print("Dhan master loaded:", u, "rows", len(m))
            break
        except Exception as e:
            print("could not read", u, e)
    if m is None:
        return None
    cols = list(m.columns)

    def pick(c):
        for x in c:
            if x in cols:
                return x
        return None
    ex, sg = pick(["SEM_EXM_EXCH_ID", "EXCH_ID"]), pick(["SEM_SEGMENT", "SEGMENT"])
    sid = pick(["SEM_SMST_SECURITY_ID", "SECURITY_ID"])
    ser = pick(["SEM_SERIES", "SERIES"])
    isn = pick(["ISIN", "SEM_ISIN"])
    if ex:
        m = m[m[ex].astype(str).str.strip() == "NSE"]
    if sg:
        m = m[m[sg].astype(str).str.strip() == "E"]
    if ser:
        m = m[m[ser].astype(str).str.strip() == "EQ"]
    print("NSE equity rows in Dhan master:", len(m), "| columns:", cols[:14])
    res = {}
    if isn and isn in m.columns:
        by = {str(k).strip(): int(v) for k, v in zip(m[isn], m[sid]) if str(k) != "nan"}
        for s, i in zip(eq["SYMBOL"], eq["ISIN"]):
            if i in by:
                res[s] = by[i]
        print("mapped by ISIN:", len(res))
    if len(res) < 1000:
        best, bestn = None, 0
        for c in [x for x in ("SEM_TRADING_SYMBOL", "UNDERLYING_SYMBOL", "SYMBOL_NAME", "SEM_CUSTOM_SYMBOL",
                              "DISPLAY_NAME") if x in m.columns]:
            keys = set(m[c].astype(str).str.strip().str.upper())
            n = sum(1 for s in eq["SYMBOL"] if s in keys)
            print("  symbol column", c, "matches", n)
            if n > bestn:
                best, bestn = c, n
        if best:
            by = {str(k).strip().upper(): int(v) for k, v in zip(m[best], m[sid])}
            for s in eq["SYMBOL"]:
                if s not in res and s in by:
                    res[s] = by[s]
            print("mapped after symbol match:", len(res))
    return res


# ---------------- PREP (yesterday's state) ----------------
def prep():
    import yfinance as yf
    eq = pd.read_csv(EQUITY_FILE)
    eq.columns = [c.strip() for c in eq.columns]
    eq = eq[eq["SERIES"].astype(str).str.strip() == "EQ"].copy()
    eq["SYMBOL"] = eq["SYMBOL"].astype(str).str.strip().str.upper()
    eq["ISIN"] = eq["ISIN NUMBER"].astype(str).str.strip() if "ISIN NUMBER" in eq.columns else ""
    mp = load_master(eq)
    if not mp or len(mp) < 1000:
        print("STOP: could not map enough symbols to Dhan ids (need 1000+). Send me this log.")
        return False
    today = now_ist().date()
    symbols = [s for s in eq["SYMBOL"] if s in mp]
    rows = []
    for i in range(0, len(symbols), 100):
        chunk = symbols[i:i + 100]
        tk = [s + ".NS" for s in chunk]
        try:
            data = yf.download(tk, period=HISTORY, interval="1d", group_by="ticker",
                               auto_adjust=True, threads=True, progress=False)
        except Exception as e:
            print("chunk failed", i, e)
            continue
        for s, t in zip(chunk, tk):
            try:
                d = data[t].dropna(subset=["Open", "High", "Low", "Close"])
                d.index = pd.to_datetime(d.index).tz_localize(None).normalize()
                d = d[d.index.date < today]
                d = d[(d["Low"] > 0) & (d["High"] >= d["Low"])]
                if len(d) < 80:
                    continue
                up, fu, fl, atr = st_batch(d["High"].values, d["Low"].values, d["Close"].values)
                v = d["Volume"].fillna(0)
                rows.append(dict(symbol=s, sec_id=mp[s], last_date=f"{d.index[-1]:%Y-%m-%d}",
                                 last_close=float(d["Close"].iloc[-1]), last_high=float(d["High"].iloc[-1]),
                                 last_low=float(d["Low"].iloc[-1]), atr=float(atr[-1]), fu=float(fu[-1]),
                                 fl=float(fl[-1]), up=int(up[-1]), avgvol=float(v.tail(20).mean())))
            except Exception:
                continue
        print(f"prep {min(i + 100, len(symbols))}/{len(symbols)}", flush=True)
    if len(rows) < 800:
        print("STOP: too few stocks with data:", len(rows))
        return False
    st = pd.DataFrame(rows)
    st["for_date"] = f"{today:%Y-%m-%d}"
    os.makedirs("data", exist_ok=True)
    st.to_csv(STATE_FILE, index=False)
    print(f"State saved: {len(st)} stocks as of {st['last_date'].max()}; green {int(st['up'].sum())}, "
          f"red {int((st['up'] == 0).sum())}; liquid (price>={MIN_PRICE}, avg vol>={MIN_AVG_VOL}): "
          f"{int(((st['last_close'] >= MIN_PRICE) & (st['avgvol'] >= MIN_AVG_VOL)).sum())}")
    return True


# ---------------- LIVE ----------------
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


def costs_for(fill, qty):
    return COST_PCT * fill * qty + DP_CHARGE


def live():
    now = now_ist()
    today = f"{now:%Y-%m-%d}"
    if now.weekday() >= 5 or not (now.replace(hour=9, minute=15, second=0, microsecond=0) <= now
                                  <= now.replace(hour=15, minute=31, second=0, microsecond=0)):
        if os.environ.get("FORCE") != "1":
            print("Market closed now - nothing to do.")
            return
    if today < START_DATE:
        print("Before the start date.")
        return
    if not CID or not TOKEN:
        print("Dhan secret missing.")
        return
    st = pd.read_csv(STATE_FILE)
    st = st[(st["last_close"] >= MIN_PRICE) & (st["avgvol"] >= MIN_AVG_VOL)]
    pos = read_csv(POS_FILE, POS_COLS)
    trd = read_csv(TRD_FILE, TRD_COLS)
    held_syms = set(pos["symbol"].astype(str))
    st_all = pd.read_csv(STATE_FILE).set_index("symbol")
    need = set(st["sec_id"].astype(int)) | {int(x) for x in pos["sec_id"].dropna()}
    q = fetch_ohlc(sorted(need))
    if not q:
        print("No quotes from Dhan (token expired or API error). Nothing changed.")
        return
    # holiday guard: market data identical to the last completed session
    same = tot = 0
    for r in st.itertuples():
        v = q.get(int(r.sec_id))
        if v and v[2] > 0:
            tot += 1
            if abs(v[2] - r.last_high) < 0.01 and abs(v[3] - r.last_low) < 0.01:
                same += 1
    if tot and same / tot > 0.6 and os.environ.get("FORCE") != "1":
        print(f"Looks like a market holiday ({same}/{tot} stocks unchanged) - skipping.")
        return
    stamp = f"{now:%H:%M}"
    closing = (now >= now.replace(hour=CLOSE_HOUR, minute=CLOSE_MIN, second=0, microsecond=0)
               or os.environ.get("CLOSE_MODE") == "1")
    if not closing:
        print("Before 15:20 - only stop losses are checked; Supertrend buys/sells wait for the close.")
    realized = float(pd.to_numeric(trd["net_pnl"], errors="coerce").fillna(0).sum())
    cash = CAPITAL + realized - float((pd.to_numeric(pos["qty"], errors="coerce") *
                                       pd.to_numeric(pos["fill"], errors="coerce")).fillna(0).sum())
    m_id = pd.to_numeric(trd["trade_id"], errors="coerce").max()
    next_id = 1 if pd.isna(m_id) else int(m_id) + 1
    m_pid = pd.to_numeric(pos["id"], errors="coerce").max()
    pos_id = 1 if pd.isna(m_pid) else int(m_pid) + 1
    keep = []
    new_trades = []
    # ---- exits
    for r in pos.to_dict("records"):
        sym = str(r["symbol"])
        sid = int(r["sec_id"])
        v = q.get(sid)
        s0 = st_all.loc[sym] if sym in st_all.index else None
        if not v or v[0] <= 0 or v[2] <= 0 or s0 is None:
            keep.append(r)
            continue
        ltp, o, h, l, pcl = v
        up, fu, fl = st_live(s0.last_close, s0.atr, s0.fu, s0.fl, bool(s0.up), h, l, ltp)
        sl = float(r["sl"])
        why = "SL" if ltp <= sl else ("ST_RED" if (closing and not up) else None)
        if why:
            qty = int(r["qty"])
            fill = float(r["fill"])
            px = ltp * (1 - SLIP_PCT)
            gross = (px - fill) * qty
            c = costs_for(fill, qty)
            net = gross - c
            cash += qty * fill + net
            new_trades.append({
                "trade_id": next_id, "symbol": sym, "setup": "SUPERTREND", "flags": "-",
                "signal_date": r["signal_date"], "entry_date": r["entry_date"], "entry_time": r["entry_time"],
                "entry_price": round(fill, 2), "qty": qty, "invested": round(fill * qty, 2),
                "stop_loss": round(float(r["sl0"]), 2),
                "target1": "", "target2": "", "exit_date": today, "exit_time": stamp, "exit_qty": qty,
                "exit_price": round(px, 2), "exit_reason": why,
                "days_held": (now.date() - datetime.strptime(str(r["entry_date"]), "%Y-%m-%d").date()).days + 1,
                "gross_pnl": round(gross, 2), "costs": round(c, 2), "net_pnl": round(net, 2),
                "net_pct": round(100 * net / (fill * qty), 2),
                "r_multiple": round(net / (qty * fill * SL_PCT), 2), "cash_after": round(cash, 2)})
            next_id += 1
        else:
            r["last_price"] = round(ltp, 2)
            r["st_line"] = round(fl if up else fu, 2)
            r["days"] = (now.date() - datetime.strptime(str(r["entry_date"]), "%Y-%m-%d").date()).days + 1
            r["open_pnl"] = round((ltp - float(r["fill"])) * int(r["qty"]), 2)
            keep.append(r)
    # ---- entries (only from 15:20, so the daily colour is the closing colour)
    held_syms = {str(r["symbol"]) for r in keep}
    traded_today = {str(x) for x in trd.loc[trd["entry_date"].astype(str) == today, "symbol"]} | \
                   {t["symbol"] for t in new_trades} | \
                   {str(r["symbol"]) for r in keep if str(r["entry_date"]) == today}
    cands = []
    skipped_mismatch = late = 0
    for r in (st.itertuples() if closing else []):
        if r.up == 1 or r.symbol in held_syms or r.symbol in traded_today:
            continue
        v = q.get(int(r.sec_id))
        if not v or v[0] <= 0 or v[2] <= 0:
            continue
        ltp, o, h, l, pcl = v
        if pcl > 0 and abs(pcl / r.last_close - 1) > 0.02:
            skipped_mismatch += 1
            continue
        up, fu, fl = st_live(r.last_close, r.atr, r.fu, r.fl, False, h, l, ltp)
        if not up:
            continue
        if ltp > fu * (1 + LATE_PCT):
            late += 1
            continue
        cands.append((ltp / fu, r.symbol, int(r.sec_id), ltp, fl))
    cands.sort()
    bought = []
    for _, sym, sid, ltp, fl in cands:
        if len(keep) >= MAX_POSITIONS:
            break
        fill = ltp * (1 + SLIP_PCT)
        qty = int(POSITION_SIZE // fill)
        if qty < 1 or qty * fill > cash:
            continue
        cash -= qty * fill
        sl = round(fill * (1 - SL_PCT), 2)
        keep.append({"id": pos_id + len(bought), "symbol": sym, "setup": "SUPERTREND", "flags": "-",
                     "signal_date": today, "entry_date": today, "entry_time": stamp, "fill": round(fill, 2),
                     "qty": qty, "sl": sl, "sl0": sl, "t1p": "-", "t2": "-", "days": 1, "last_price": round(ltp, 2),
                     "st_line": round(fl, 2), "open_pnl": round((ltp - fill) * qty, 2), "sec_id": sid})
        bought.append(sym)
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
    acc = acc[acc["date"].astype(str) != today]
    row = {"date": today, "cash": round(cash, 2), "invested_at_cost": round(inv, 2),
           "open_positions": len(posd), "market_value": round(mv, 2),
           "equity": round(cash + mv, 2), "realized_pnl_total": round(realized, 2),
           "closed_trades": len(trd), "pending_orders": 0}
    acc = pd.concat([acc, pd.DataFrame([row])], ignore_index=True)
    acc[ACC_COLS].to_csv(ACC_FILE, index=False)
    if not os.path.exists(PEN_FILE):
        pd.DataFrame(columns=["symbol", "setup", "entry", "sl", "t1", "t2", "qty"]).to_csv(PEN_FILE, index=False)
    print(f"{today} {stamp}: bought {len(bought)} {bought[:8]}, sold {len(new_trades)} "
          f"{[(t['symbol'], t['exit_reason']) for t in new_trades][:8]}, open {len(posd)}, "
          f"cash {cash:.0f}, equity {cash + mv:.0f}, late-skipped {late}, data-mismatch {skipped_mismatch}")


def main():
    mode = sys.argv[1] if len(sys.argv) > 1 else "auto"
    today = f"{now_ist():%Y-%m-%d}"
    have = False
    if os.path.exists(STATE_FILE):
        try:
            have = str(pd.read_csv(STATE_FILE, nrows=1)["for_date"].iloc[0]) == today
        except Exception:
            have = False
    if mode == "prep" or not have:
        if not prep():
            return
    if mode != "prep":
        live()


if __name__ == "__main__":
    main()

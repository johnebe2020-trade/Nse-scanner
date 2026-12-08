"""Daily candles for NSE stocks straight from Dhan (used instead of Yahoo, which is often a day late).
fetch_history(symbols, calendar_days, min_bars) -> {symbol: DataFrame[Open, High, Low, Close, Volume]}
Same shape as the old Yahoo function, so the strategy scripts do not change otherwise.
Needs env DHAN_CLIENT_ID and DHAN_ACCESS_TOKEN (or DHAN_TOKEN).
Prices are NOT adjusted for splits/bonus (Yahoo's were). Fine for paper trading; a split day can show a fake gap.
A candle dated today is dropped before 16:00 IST (it would still be forming)."""
import os
import time
from datetime import datetime, timedelta, timezone
import pandas as pd

BASE = "https://api.dhan.co/v2"
MASTER_URLS = ["https://images.dhan.co/api-data/api-scrip-master-detailed.csv",
               "https://images.dhan.co/api-data/api-scrip-master.csv"]
UNIVERSE_FILE = "ind_nifty500list.csv"
IST = timezone(timedelta(hours=5, minutes=30))
CID = os.environ.get("DHAN_CLIENT_ID", "").strip()
TOKEN = (os.environ.get("DHAN_ACCESS_TOKEN") or os.environ.get("DHAN_TOKEN") or "").strip()
PAUSE = 0.22          # Dhan data API allows about 5 requests per second


def _pick(cols, names):
    for n in names:
        if n in cols:
            return n
    return None


def security_ids(symbols):
    """{symbol: Dhan security id} from Dhan's scrip master (matched by symbol, then by ISIN)."""
    m = None
    for u in MASTER_URLS:
        try:
            m = pd.read_csv(u, low_memory=False)
            print("Dhan master loaded:", u, "rows", len(m), flush=True)
            break
        except Exception as e:
            print("could not read", u, e, flush=True)
    if m is None:
        return {}
    cols = list(m.columns)
    ex = _pick(cols, ["EXCH_ID", "SEM_EXM_EXCH_ID"])
    sg = _pick(cols, ["SEGMENT", "SEM_SEGMENT"])
    sc = _pick(cols, ["SERIES", "SEM_SERIES"])
    sid = _pick(cols, ["SECURITY_ID", "SEM_SMST_SECURITY_ID"])
    isin = _pick(cols, ["ISIN"])
    if ex:
        m = m[m[ex].astype(str).str.strip() == "NSE"]
    if sg:
        m = m[m[sg].astype(str).str.strip() == "E"]
    if sc:
        m = m[m[sc].astype(str).str.strip() == "EQ"]
    by_sym, by_isin = {}, {}
    for c in [x for x in ["SEM_TRADING_SYMBOL", "UNDERLYING_SYMBOL", "TRADING_SYMBOL"] if x in cols]:
        for k, v in zip(m[c], m[sid]):
            if pd.notna(k) and pd.notna(v):
                key = str(k).strip().upper()
                if key.endswith("-EQ"):
                    key = key[:-3]
                by_sym.setdefault(key, int(v))
    if isin:
        for k, v in zip(m[isin], m[sid]):
            if pd.notna(k) and pd.notna(v):
                by_isin.setdefault(str(k).strip().upper(), int(v))
    sym_isin = {}
    try:
        u = pd.read_csv(UNIVERSE_FILE)
        u.columns = [x.strip() for x in u.columns]
        ic = _pick(list(u.columns), ["ISIN Code", "ISIN"])
        if ic:
            sym_isin = {str(s).strip().upper(): str(i).strip().upper() for s, i in zip(u["Symbol"], u[ic])}
    except Exception:
        pass
    out = {}
    for s in symbols:
        k = s.strip().upper()
        v = by_sym.get(k) or by_isin.get(sym_isin.get(k, ""))
        if v:
            out[s] = v
    missing = [s for s in symbols if s not in out]
    print(f"Dhan ids found for {len(out)} of {len(symbols)} symbols" +
          (f", missing {missing[:10]}" if missing else ""), flush=True)
    return out


def _post(body, tries=3):
    import requests
    headers = {"access-token": TOKEN, "client-id": CID, "Content-Type": "application/json",
               "Accept": "application/json"}
    last = ""
    for a in range(tries):
        try:
            r = requests.post(BASE + "/charts/historical", json=body, headers=headers, timeout=60)
        except Exception as e:
            last = str(e)
            time.sleep(2)
            continue
        if r.status_code == 200:
            return r.json(), ""
        last = f"HTTP {r.status_code} {r.text[:120]}"
        if r.status_code in (429, 500, 502, 503, 805):
            time.sleep(2 * (a + 1))
            continue
        break
    return None, last


def _frame(js, today_ist, now_hm, min_bars):
    if not js or not js.get("timestamp"):
        return None
    t = pd.to_datetime(pd.Series(js["timestamp"]).astype(float), unit="s") + timedelta(hours=5, minutes=30)
    d = pd.DataFrame({"Open": js["open"], "High": js["high"], "Low": js["low"], "Close": js["close"],
                      "Volume": js.get("volume") or [0] * len(t)})
    d.index = pd.DatetimeIndex(t).normalize()
    d = d[~d.index.duplicated(keep="last")].sort_index()
    d = d.dropna(subset=["Open", "High", "Low", "Close"])
    if now_hm < 16 * 60:                       # today's candle is still forming
        d = d[d.index < pd.Timestamp(today_ist)]
    d = d[(d["Low"] > 0) & (d["High"] >= d["Low"])]
    d = d.astype(float).fillna(0)
    return d if len(d) >= min_bars else None


def fetch_history(symbols, calendar_days=760, min_bars=60):
    if not TOKEN or not CID:
        print("Dhan secrets missing - cannot use Dhan.", flush=True)
        return {}
    ids = security_ids(symbols)
    if not ids:
        return {}
    now = datetime.now(IST)
    today = now.date()
    now_hm = now.hour * 60 + now.minute
    frm = (today - timedelta(days=calendar_days)).strftime("%Y-%m-%d")
    to = (today + timedelta(days=1)).strftime("%Y-%m-%d")
    out, bad, streak, shown = {}, 0, 0, 0
    todo = list(ids.items())
    for n, (s, sid) in enumerate(todo, 1):
        js, err = _post({"securityId": str(sid), "exchangeSegment": "NSE_EQ", "instrument": "EQUITY",
                         "expiryCode": 0, "oi": False, "fromDate": frm, "toDate": to})
        time.sleep(PAUSE)
        d = _frame(js, today, now_hm, min_bars) if js else None
        if d is None:
            bad += 1
            streak += 1
            if err and shown < 3:
                print(f"  {s}: {err}", flush=True)
                shown += 1
            if streak >= 15 and not out:
                print("Dhan keeps failing (token expired?). Giving up on Dhan.", flush=True)
                return {}
        else:
            out[s] = d
            streak = 0
        if n % 100 == 0 or n == len(todo):
            print(f"dhan history {n}/{len(todo)}  ok {len(out)}  failed {bad}", flush=True)
    if out:
        k = "RELIANCE" if "RELIANCE" in out else next(iter(out))
        print(f"{k}: last candle {out[k].index[-1]:%Y-%m-%d} close {out[k]['Close'].iloc[-1]:.2f}", flush=True)
    return out

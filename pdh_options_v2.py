"""PDH/PDL breakout on stock OPTIONS V2 - LIVE PAPER (no real orders).

One script, two accounts:  OPT_VARIANT=5L (default, Rs 5,00,000)  or  OPT_VARIANT=1L (Rs 1,00,000).
Rules (Hey, 19 Dec 2026):
 1. No trade before 9:30. The 9:15-9:30 candles (3 candles) give the opening range, so the first signal
    candle is the one closing at 9:35. Last signal candle closes 14:40 (every entry is before 2:45).
 2. CE: a 5-min candle closes above the HIGHER of PDH and the top wick (high) of the 9:15-9:30 candles.
    PE: closes below the LOWER of PDL and the bottom wick (low) of the 9:15-9:30 candles.
 3. Good volume: candle volume >= 1.5x the average of the previous 20 five-minute candles.
 4. No chasing: the candle close must be within 0.5% of the level.
 5. Stock future trend (HMA-Gann on 5-min candles) must agree: CE up, PE down.
 6. Sector index must agree: CE needs it >= +0.25% vs yesterday and above its day average, PE the mirror.
 7. Nifty must agree: CE needs Nifty above yesterday's close and above its day average, PE the mirror.
 8. IV must be low to moderate: the option's IV may not be more than 15% above that stock's own 9:30 IV.
 9. ATM strike, 1 lot, one trade at most Rs 25,000.
10. Stop Rs 650, T1 1000 starts the trail 500, T2 1500, T3 2500 (trail 750), T4 3500 (trail 1000), T5 5000 final.
11. Re-entry in the same stock (after its trade has closed) only when a 5-min candle closes beyond the high (CE)
    or low (PE) of the first 30 minutes 9:15-9:45 (and PDH/PDL), with every other filter again.
12. Open positions run until 3:00 PM, then everything is closed and the script stops.
Sector index names and the Nifty/sector data are read from Dhan; if a sector index cannot be found the
sector check is skipped (logged as NA). Every signal with its reason is written to <tag>_signals.csv."""
import os, re, csv, io, json, math, time, datetime as dt
import requests
import pdh_paper_v2 as base          # helpers: Dhan calls, symbols, levels, sync
from pdh_paper_v2 import now, load, save, post, IST
try:
    import feed as livefeed          # Dhan live websocket price feed (feed.py)
except Exception as _e:              # no feed.py: the script keeps using REST prices
    livefeed = None

VARIANT = os.getenv("OPT_VARIANT", "5L").strip().upper()
if VARIANT == "1L":
    TAG, CAPITAL, MAX_OPEN, DAILY_TARGET = "pdh1l2", 100000, 3, 3000
else:
    VARIANT, TAG, CAPITAL, MAX_OPEN, DAILY_TARGET = "5L", "pdh_opt2", 500000, 20, 0


def log(msg):
    print(f"[{now():%H:%M:%S}] {msg}", flush=True)
    tok, chat = os.getenv("TG_TOKEN"), os.getenv("TG_CHAT")
    if tok and chat:
        try:
            requests.post(f"https://api.telegram.org/bot{tok}/sendMessage",
                          data={"chat_id": chat, "text": f"PDH Opt v2 {VARIANT}: " + msg}, timeout=10)
        except Exception:
            pass


base.log = log

# ---------- SETTINGS ----------
SYMBOLS = base.SYMBOLS
NEAR = base.NEAR
LOTS = 1
MAX_TRADE_RS = 25000              # one lot must cost at most this, else the stock is skipped
MIN_STOP_DIST = 0.15              # skip if the Rs stop is closer than 3 ticks of premium (illiquid / cheap options)
MAX_TRADES_PER_STOCK = 3          # first entry + 2 re-entries a day
SL_RS = 650
T1_RS, T2_RS, T3_RS, T4_RS, T5_RS = 1000, 1500, 2500, 3500, 5000
TRAIL_RS = 500                    # trail distance from the best profit, from T1
TRAIL3_RS = 750                   # after T3
TRAIL4_RS = 1000                  # after T4
ITM_STEPS = 0                     # ATM

VOL_MULT, VOL_BARS, MIN_PRIOR = 1.5, 20, 10
MAX_FAR = 0.005                   # candle close within 0.5% of the level
CAND_UP = 0.03                    # a stock is checked when its price is within this beyond PDH/PDL (opening range can sit higher)
IV_MAX_RISE = 0.15                # IV may be at most 15% above the stock's own 9:30 IV
SECTOR_MIN = 0.0025               # sector index move needed vs yesterday's close
NIFTY_BLOCK = True                # False = Nifty is only logged
SECTOR_BLOCK = True
IV_BLOCK = True
FUT_FILTER = True
RATE = 0.07                       # for the implied volatility calculation

BAR_MIN = 5
BAR_DELAY = 8
HMA_LEN = 34
TREND_DAYS = 5
TREND_CACHE_SECS = 30
CAND_DELAY = 14 if VARIANT == "1L" else 8     # staggered so the scans do not hit Dhan together
MAX_LATE = 90
SLIP = 0.003
CHARGES = 60
POLL = 5
FEED_ON = True
POLL_FEED = 1
FILL_BIDASK = True
MAX_SPREAD = 0.05
EQ_COVER = 0.8
OPT_MAX_AGE = 10
OPT_REST_EVERY = 5
REST_GAP = 1.1
SYNC_EVERY = 2 * 60
START = dt.time(9, 15)
FIRST_SIGNAL_CLOSE = dt.time(9, 35)
LAST_SIGNAL_CLOSE = dt.time(14, 40)
SQUARE_OFF = dt.time(15, 0)
IV_SNAPSHOT_AT = dt.time(9, 30)
IV_SNAPSHOT_UNTIL = dt.time(9, 45)

POS_F, TRD_F, PEN_F, ACC_F = (f"{TAG}_positions.csv", f"{TAG}_trades.csv",
                              f"{TAG}_pending.csv", f"{TAG}_account.csv")
SIG_F, IV_F = f"{TAG}_signals.csv", f"{TAG}_iv.csv"
HALT_F, LEVELS_F = f"{TAG}_halt.txt", f"{TAG}_levels.json"

_ACC = ["date", "cash", "invested_at_cost", "open_positions", "market_value", "equity",
        "realized_pnl_total", "closed_trades", "pending_orders"]
COLS = {
    POS_F: ["id", "stock", "symbol", "secid", "setup", "entry_date", "entry_time", "fill", "qty", "sl",
            "t1p", "t2", "days", "ltp", "best", "worst", "best_time"],
    TRD_F: ["trade_id", "stock", "symbol", "entry_date", "entry_time", "entry_price", "qty", "exit_date",
            "exit_time", "exit_price", "exit_reason", "gross_pnl", "costs", "net_pnl", "r_multiple",
            "best", "worst", "mfe_pct", "mae_pct", "best_time"],
    PEN_F: ["symbol", "setup", "entry", "sl", "t1", "t2", "qty", "ltp"],
    ACC_F: _ACC,
    SIG_F: ["date", "close_time", "stock", "side", "level", "close", "vol_ratio", "fut_trend", "sector",
            "sector_chg", "nifty", "iv_base", "iv_now", "decision", "reason"],
    IV_F: ["date", "time", "stock", "spot", "expiry", "strike", "iv_ce", "iv_pe"],
}
base.COLS.clear()
base.COLS.update(COLS)
base.EXTRA_FILES[:] = [LEVELS_F]
if DAILY_TARGET:
    base.EXTRA_FILES.append(HALT_F)
base.LEVELS_FILE = LEVELS_F


# ---------- sectors ----------
SECTOR_STOCKS = {
    "BANK": "HDFCBANK ICICIBANK AXISBANK KOTAKBANK INDUSINDBK FEDERALBNK IDFCFIRSTB BANDHANBNK AUBANK RBLBANK YESBANK",
    "PSUBANK": "SBIN BANKBARODA PNB CANBK UNIONBANK BANKINDIA INDIANB",
    "FINSERV": "BAJFINANCE BAJAJFINSV CHOLAFIN SHRIRAMFIN MUTHOOTFIN MANAPPURAM SBICARD HDFCLIFE SBILIFE ICICIGI "
               "ICICIPRULI LICI LICHSGFIN PFC RECLTD POONAWALLA JIOFIN HDFCAMC ANGELONE BSE CDSL CAMS MFSL "
               "PNBHOUSING IIFL LTF M&MFIN IRFC KFINTECH NUVAMA PAYTM POLICYBZR 360ONE",
    "IT": "TCS INFY WIPRO HCLTECH TECHM LTIM LTTS PERSISTENT COFORGE MPHASIS OFSS KPITTECH TATAELXSI TATATECH",
    "AUTO": "MARUTI M&M TATAMOTORS TMPV TMCV EICHERMOT HEROMOTOCO BAJAJ-AUTO TVSMOTOR ASHOKLEY BOSCHLTD "
            "MOTHERSON SONACOMS UNOMINDA BHARATFORG EXIDEIND TIINDIA",
    "PHARMA": "SUNPHARMA CIPLA DRREDDY DIVISLAB LUPIN AUROPHARMA ALKEM TORNTPHARM ZYDUSLIFE GLENMARK MANKIND "
              "BIOCON LAURUSLABS GRANULES SYNGENE IPCALAB FORTIS",
    "HEALTH": "APOLLOHOSP MAXHEALTH",
    "FMCG": "HINDUNILVR ITC NESTLEIND BRITANNIA TATACONSUM DABUR MARICO COLPAL GODREJCP UNITDSPR UNITEDSPR VBL "
            "RADICO PATANJALI",
    "METAL": "TATASTEEL JSWSTEEL HINDALCO VEDL JINDALSTEL SAIL NMDC NATIONALUM HINDZINC APLAPOLLO JSL",
    "ENERGY": "RELIANCE NTPC POWERGRID TATAPOWER ADANIGREEN ADANIPOWER NHPC JSWENERGY COALINDIA SUZLON "
              "WAAREEENER PREMIERENE INOXWIND",
    "OILGAS": "ONGC BPCL IOC GAIL HINDPETRO PETRONET OIL IGL MGL",
    "REALTY": "DLF GODREJPROP OBEROIRLTY PHOENIXLTD PRESTIGE LODHA",
    "INFRA": "LT ADANIPORTS ULTRACEMCO AMBUJACEM SHREECEM GMRAIRPORT GRASIM",
    "CONSDUR": "TITAN HAVELLS VOLTAS DIXON KALYANKJIL PGEL BLUESTARCO",
}
SECTOR_OF = {s: k for k, v in SECTOR_STOCKS.items() for s in v.split()}
SECTOR_NAMES = {          # Dhan master names to look for (compared without spaces and punctuation)
    "BANK": ["NIFTYBANK", "BANKNIFTY"], "PSUBANK": ["NIFTYPSUBANK"],
    "FINSERV": ["NIFTYFINSERVICE", "NIFTYFINANCIALSERVICES", "FINNIFTY"],
    "IT": ["NIFTYIT"], "AUTO": ["NIFTYAUTO"], "PHARMA": ["NIFTYPHARMA"], "HEALTH": ["NIFTYHEALTHCARE", "NIFTYHEALTHCAREINDEX"],
    "FMCG": ["NIFTYFMCG"], "METAL": ["NIFTYMETAL"], "ENERGY": ["NIFTYENERGY"],
    "OILGAS": ["NIFTYOILGAS", "NIFTYOILANDGAS"], "REALTY": ["NIFTYREALTY"],
    "INFRA": ["NIFTYINFRA", "NIFTYINFRASTRUCTURE"], "CONSDUR": ["NIFTYCONSRDURBL", "NIFTYCONSUMERDURABLES"],
}
NIFTY_ID = 13
SEC_IDS = {}                      # sector key -> Dhan index security id (found in the master)


def norm(x):
    return re.sub(r"[^A-Z0-9]", "", (x or "").upper())


def find_sector_indices():
    want = {n: k for k, names in SECTOR_NAMES.items() for n in names}
    got = {}
    for r in csv.DictReader(io.StringIO(base.master_text())):
        if r.get("SEM_EXM_EXCH_ID") != "NSE" or r.get("SEM_INSTRUMENT_NAME") != "INDEX":
            continue
        for fld in ("SEM_TRADING_SYMBOL", "SEM_CUSTOM_SYMBOL"):
            k = want.get(norm(r.get(fld)))
            if k and k not in got:
                got[k] = int(r["SEM_SMST_SECURITY_ID"])
    SEC_IDS.update(got)
    miss = sorted(set(SECTOR_NAMES) - set(got))
    log(f"Sector indices found: {sorted(got)}; NOT found (sector check skipped for them): {miss}")


# ---------- implied volatility (Black-Scholes, stdlib only) ----------
def ncdf(x):
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def bs_price(S, K, T, sig, side):
    d1 = (math.log(S / K) + (RATE + 0.5 * sig * sig) * T) / (sig * math.sqrt(T))
    d2 = d1 - sig * math.sqrt(T)
    if side == "CE":
        return S * ncdf(d1) - K * math.exp(-RATE * T) * ncdf(d2)
    return K * math.exp(-RATE * T) * ncdf(-d2) - S * ncdf(-d1)


def implied_vol(price, S, K, expiry, side):
    """IV as a fraction (0.30 = 30%), None when it cannot be solved."""
    try:
        exp_dt = dt.datetime.fromisoformat(expiry).replace(hour=15, minute=30, tzinfo=IST)
        T = max((exp_dt - now()).total_seconds(), 3600) / (365 * 86400)
        if price <= 0 or S <= 0 or K <= 0:
            return None
        lo, hi = 0.01, 3.0
        if not (bs_price(S, K, T, lo, side) <= price <= bs_price(S, K, T, hi, side)):
            return None
        for _ in range(60):
            mid = (lo + hi) / 2
            if bs_price(S, K, T, mid, side) < price:
                lo = mid
            else:
                hi = mid
        return round((lo + hi) / 2, 4)
    except Exception:
        return None


# ---------- options, prices, futures (same machinery as the old script) ----------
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


_LAST_REST = [0.0]


def rpost(path, body):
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
    return {int(k): float(v["last_price"]) for seg in data.values() for k, v in seg.items()}


FEED = None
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
            if miss:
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
    today = str(now().date())
    best = {}
    for r in csv.DictReader(io.StringIO(base.master_text())):
        if (r.get("SEM_EXM_EXCH_ID") != "NSE" or r.get("SEM_INSTRUMENT_NAME") != "FUTSTK"):
            continue
        parts = r["SEM_TRADING_SYMBOL"].split("-")
        if len(parts) < 3:
            continue
        s = "-".join(parts[:-2])
        exp = r["SEM_EXPIRY_DATE"][:10]
        if s in SYMBOLS and exp >= today and (s not in best or exp < best[s]["expiry"]):
            best[s] = dict(secid=int(r["SEM_SMST_SECURITY_ID"]), expiry=exp)
    return best


def pick_option(rows, side, spot):
    strikes = sorted({o["strike"] for o in rows if o["side"] == side})
    atm = min(range(len(strikes)), key=lambda i: abs(strikes[i] - spot))
    i = atm - ITM_STEPS if side == "CE" else atm + ITM_STEPS
    i = max(0, min(len(strikes) - 1, i))
    return next(o for o in rows if o["side"] == side and o["strike"] == strikes[i])


def wma(v, n):
    out = [None] * len(v)
    w = n * (n + 1) / 2
    for i in range(n - 1, len(v)):
        seg = v[i - n + 1:i + 1]
        if any(x is None for x in seg):
            continue
        out[i] = sum((k + 1) * x for k, x in enumerate(seg)) / w
    return out


def hma(v, n):
    half, root = max(1, n // 2), max(1, int(round(n ** 0.5)))
    a, b = wma(v, half), wma(v, n)
    raw = [None if x is None or y is None else 2 * x - y for x, y in zip(a, b)]
    return wma(raw, root)


def gann_trend(highs, lows, closes, n=None):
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
    today = now().date()
    d = post("/charts/intraday", {
        "securityId": str(secid), "exchangeSegment": "NSE_FNO", "instrument": "FUTSTK",
        "interval": str(BAR_MIN), "oi": False,
        "fromDate": f"{today - dt.timedelta(days=TREND_DAYS)} 09:00:00",
        "toDate": f"{today} 23:59:59"})
    cut = now().replace(tzinfo=None) - dt.timedelta(seconds=BAR_DELAY)
    highs, lows, closes = [], [], []
    for t, h, l, c in zip(d.get("timestamp") or [], d.get("high") or [], d.get("low") or [], d.get("close") or []):
        start = dt.datetime.fromtimestamp(float(t), IST).replace(tzinfo=None)
        if start + dt.timedelta(minutes=BAR_MIN) <= cut:
            highs.append(float(h)); lows.append(float(l)); closes.append(float(c))
    return gann_trend(highs, lows, closes), len(closes)


FUTS = {}
TREND = {}
TREND_NAME = {1: "UP", -1: "DOWN", 0: "unknown"}


def get_trend(s):
    fut = FUTS.get(s)
    if not fut:
        return 0
    c = TREND.get(s)
    if not c or (now() - c[0]).total_seconds() > TREND_CACHE_SECS:
        try:
            time.sleep(0.25)
            tr, n = fetch_trend(fut["secid"])
        except Exception as e:
            print(f"  {s}: futures trend error: {e}", flush=True)
            tr, n = 0, 0
        TREND[s] = (now(), tr)
    return TREND[s][1]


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
    day_low, day_high = float(o.get("low", 0) or 0), float(o.get("high", 0) or 0)
    if day_low > 0 and not (day_low * 0.99 <= ltp <= day_high * 1.01):
        print(f"  {opt['strike']:g} {opt['side']}: price {ltp} outside today's range, stale, ignored", flush=True)
        return 0
    intrinsic = max(0.0, spot - opt["strike"]) if opt["side"] == "CE" else max(0.0, opt["strike"] - spot)
    if ltp < 0.8 * intrinsic:
        print(f"  {opt['strike']:g} {opt['side']}: price {ltp} below intrinsic {intrinsic:.2f}, ignored", flush=True)
        return 0
    return ltp


# ---------- index state (Nifty and sector indices) ----------
_IDX = {}
_IDX_PREV = {}


def idx_state(sec_id):
    """{'chg': move vs yesterday close, 'above_avg': price above the day average, 'last'} or None."""
    c = _IDX.get(sec_id)
    if c and (now() - c[0]).total_seconds() < 60:
        return c[1]
    st = None
    try:
        today = now().date()
        if sec_id not in _IDX_PREV or _IDX_PREV[sec_id][0] != today:
            d = post("/charts/historical", {
                "securityId": str(sec_id), "exchangeSegment": "IDX_I", "instrument": "INDEX",
                "expiryCode": 0, "oi": False,
                "fromDate": str(today - dt.timedelta(days=12)), "toDate": str(today)})
            days = sorted((dt.datetime.fromtimestamp(t, IST).date(), float(cl))
                          for t, cl in zip(d["timestamp"], d["close"]))
            days = [x for x in days if x[0] < today]
            _IDX_PREV[sec_id] = (today, days[-1][1])
        prev = _IDX_PREV[sec_id][1]
        time.sleep(0.25)
        d = post("/charts/intraday", {
            "securityId": str(sec_id), "exchangeSegment": "IDX_I", "instrument": "INDEX",
            "interval": "5", "oi": False,
            "fromDate": f"{today} 09:15:00", "toDate": f"{today} 15:30:00"})
        tp = [(float(h) + float(l) + float(cl)) / 3
              for h, l, cl in zip(d.get("high") or [], d.get("low") or [], d.get("close") or [])]
        last = float((d.get("close") or [0])[-1])
        if tp and last > 0:
            st = dict(chg=last / prev - 1, above_avg=last >= sum(tp) / len(tp), last=last)
    except Exception as e:
        print(f"index {sec_id} state error: {e}", flush=True)
    _IDX[sec_id] = (now(), st)
    return st


def sector_check(stock, side):
    """(ok, text, chg). ok is True when the check passes or cannot be made (NA)."""
    key = SECTOR_OF.get(stock)
    if not key or key not in SEC_IDS:
        return True, "NA", ""
    st = idx_state(SEC_IDS[key])
    if not st:
        return True, f"{key} NA", ""
    if side == "CE":
        ok = st["chg"] >= SECTOR_MIN and st["above_avg"]
    else:
        ok = st["chg"] <= -SECTOR_MIN and not st["above_avg"]
    return ok, key, round(st["chg"] * 100, 2)


def nifty_check(side):
    st = idx_state(NIFTY_ID)
    if not st:
        return True, "NA"
    if side == "CE":
        ok = st["chg"] > 0 and st["above_avg"]
    else:
        ok = st["chg"] < 0 and not st["above_avg"]
    return ok, f"{st['chg'] * 100:+.2f}% {'above' if st['above_avg'] else 'below'} avg"


# ---------- the entry rule on the stock's 5-minute candles ----------
def check_signal(rows, lvl, cand_end, reentry):
    """rows: stock 5-min candles [(start,o,h,l,c,v)], cand_end: time the signal candle closed.
    Returns (decision, reason, side, level, close, vol_ratio)."""
    want = cand_end - dt.timedelta(minutes=5)
    idx = next((i for i, r in enumerate(rows) if r[0] == want), None)
    if idx is None:
        return "SKIP", "NO CANDLE", None, 0.0, 0.0, 0.0
    day = [r for r in rows if r[0].date() == cand_end.date()]
    rng_end, need = (dt.time(9, 45), 6) if reentry else (dt.time(9, 30), 3)
    rng = [r for r in day if dt.time(9, 15) <= r[0].time() < rng_end]
    if len(rng) < need:
        return "SKIP", "OPENING RANGE INCOMPLETE", None, 0.0, 0.0, 0.0
    hi_lvl = max(lvl["pdh"], max(r[2] for r in rng))
    lo_lvl = min(lvl["pdl"], min(r[3] for r in rng))
    close, vol = rows[idx][4], rows[idx][5]
    if close > hi_lvl:
        side, level = "CE", hi_lvl
    elif close < lo_lvl:
        side, level = "PE", lo_lvl
    else:
        return "NONE", "INSIDE", None, 0.0, close, 0.0
    prior = [r[5] for r in rows[max(0, idx - VOL_BARS):idx]]
    ratio = 0.0
    if len(prior) >= MIN_PRIOR and sum(prior) > 0:
        ratio = vol / (sum(prior) / len(prior))
    if abs(close / level - 1) > MAX_FAR:
        return "SKIP", "CLOSE TOO FAR FROM LEVEL", side, level, close, ratio
    if len(prior) < MIN_PRIOR or sum(prior) <= 0:
        return "SKIP", "NO VOLUME DATA", side, level, close, ratio
    if ratio < VOL_MULT:
        return "SKIP", "LOW VOLUME", side, level, close, ratio
    return "OK", "OK", side, level, close, ratio


class Book:
    def __init__(self):
        self.pos = load(POS_F)
        for p in self.pos:
            for k in ("fill", "sl", "t1p", "t2", "ltp", "best"):
                p[k] = float(p[k])
            p["worst"] = float(p.get("worst") or p["ltp"])
            p["best_time"] = p.get("best_time") or ""
            for k in ("id", "qty", "secid"):
                p[k] = int(p[k])
        self.trades = load(TRD_F)
        self.account = load(ACC_F)
        self.signals = load(SIG_F)
        self.iv_rows = load(IV_F)
        self.watch = []
        self.blocked = {}
        self.halted = False
        if DAILY_TARGET and os.path.exists(HALT_F):
            try:
                self.halted = open(HALT_F).read().strip() == str(now().date())
            except Exception:
                pass

    def realized(self):
        return sum(float(t["net_pnl"]) for t in self.trades)

    def used(self):
        return sum(p["fill"] * p["qty"] for p in self.pos)

    def cash(self):
        return CAPITAL + self.realized() - self.used()

    def entries_today(self, stock):
        d = str(now().date())
        return sum(1 for r in self.pos + self.trades if r["stock"] == stock and r["entry_date"] == d)

    def open_in(self, stock):
        return any(p["stock"] == stock for p in self.pos)

    def last_exit(self, stock):
        d = str(now().date())
        ts = [r["exit_time"] for r in self.trades if r["stock"] == stock and r["exit_date"] == d]
        return max(ts) if ts else ""

    def can_try(self, stock):
        return stock not in self.blocked or self.cash() > self.blocked[stock] + 1

    def day_net(self):
        d = str(now().date())
        closed = sum(float(t["net_pnl"]) for t in self.trades if t["exit_date"] == d)
        openp = sum((p["ltp"] * (1 - SLIP) - p["fill"]) * p["qty"] - CHARGES for p in self.pos)
        return closed + openp

    def check_halt(self):
        if DAILY_TARGET and not self.halted and self.day_net() >= DAILY_TARGET:
            self.halted = True
            try:
                with open(HALT_F, "w") as f:
                    f.write(str(now().date()))
            except Exception:
                pass
            log(f"Daily target Rs {DAILY_TARGET} reached. No new trades today; open ones keep running.")

    def buy(self, stock, opt, price, side, level, bid=0.0, ask=0.0):
        """Returns (True, '') or (False, reason)."""
        fill = round(price * (1 + SLIP), 2)
        basis = "ltp+slip"
        if ask > 0 and bid > 0 and ask / bid - 1 <= MAX_SPREAD and abs(ask / price - 1) <= MAX_SPREAD:
            fill, basis = round(ask, 2), f"ask (bid {bid})"
        qty = opt["lot"] * LOTS
        if fill * qty > MAX_TRADE_RS:
            return False, f"LOT COSTS Rs {fill * qty:.0f} (MAX {MAX_TRADE_RS})"
        if SL_RS / qty < MIN_STOP_DIST:
            return False, f"STOP TOO TIGHT ({SL_RS / qty:.2f} per unit)"
        if len(self.pos) >= MAX_OPEN:
            return False, "MAX OPEN POSITIONS"
        if fill * qty > self.cash():
            if stock not in self.blocked:
                log(f"{stock} skipped, not enough cash")
            self.blocked[stock] = self.cash()
            return False, "NOT ENOUGH CASH"
        self.blocked.pop(stock, None)
        name = f"{stock} {opt['strike']:g} {opt['side']}"
        nid = 1 + max([int(t["trade_id"]) for t in self.trades] + [p["id"] for p in self.pos] + [0])
        p = dict(id=nid, stock=stock, symbol=name, secid=opt["secid"],
                 setup=("PDH BREAK" if side == "CE" else "PDL BREAK") + (" RE" if self.entries_today(stock) else ""),
                 entry_date=str(now().date()), entry_time=f"{now():%H:%M:%S}",
                 fill=fill, qty=qty, sl=round(fill - SL_RS / qty, 2),
                 t1p=round(fill + T1_RS / qty, 2), t2=round(fill + T5_RS / qty, 2),
                 days=0, ltp=price, best=price, worst=price, best_time=f"{now():%H:%M:%S}")
        self.pos.append(p)
        log(f"BUY {name} {qty} @ {fill} [{basis}] (value Rs {fill * qty:.0f}) level {level:.2f} "
            f"SL {p['sl']} T1 {p['t1p']} T5 {p['t2']}")
        return True, ""

    @staticmethod
    def stage(best_rs):
        return sum(1 for x in (T1_RS, T2_RS, T3_RS, T4_RS, T5_RS) if best_rs >= x)

    def manage(self, p, price, t, bid=0.0):
        """Returns True if the position was closed."""
        before = self.stage((p["best"] - p["fill"]) * p["qty"])
        p["ltp"] = price
        if price > p["best"]:
            p["best"], p["best_time"] = price, f"{now():%H:%M:%S}"
        p["worst"] = min(p["worst"], price)
        best_rs = (p["best"] - p["fill"]) * p["qty"]
        after = self.stage(best_rs)
        if after > before:
            log(f"{p['symbol']} reached T{after}")
        reason = None
        if p["entry_date"] < str(now().date()):
            reason = "OLD POSITION"
        elif price <= p["sl"]:
            reason = "TRAIL STOP" if p["sl"] > p["fill"] else "STOP LOSS"
        elif price >= p["t2"]:
            reason = "T5 TARGET"
        elif t >= SQUARE_OFF:
            reason = "3:00 EXIT"
        if reason:
            self.sell(p, price, reason, bid)
            return True
        if best_rs >= T1_RS:
            trail = TRAIL4_RS if best_rs >= T4_RS else TRAIL3_RS if best_rs >= T3_RS else TRAIL_RS
            new = round(p["best"] - trail / p["qty"], 2)
            if new > p["sl"]:
                p["sl"] = new
        return False

    def sell(self, p, price, reason, bid=0.0):
        px = round(price * (1 - SLIP), 2)
        if bid > 0 and 0.95 * price <= bid <= price * 1.05 and price / bid - 1 <= MAX_SPREAD:
            px = round(bid, 2)
        gross = (px - p["fill"]) * p["qty"]
        net = gross - CHARGES
        self.trades.append(dict(
            trade_id=p["id"], stock=p["stock"], symbol=p["symbol"], entry_date=p["entry_date"],
            entry_time=p["entry_time"], entry_price=p["fill"], qty=p["qty"],
            exit_date=str(now().date()), exit_time=f"{now():%H:%M:%S}", exit_price=px,
            exit_reason=reason, gross_pnl=round(gross, 2), costs=CHARGES, net_pnl=round(net, 2),
            r_multiple=round(net / SL_RS, 2), best=p["best"], worst=p["worst"],
            mfe_pct=round(p["best"] / p["fill"] - 1, 4), mae_pct=round(p["worst"] / p["fill"] - 1, 4),
            best_time=p["best_time"]))
        self.pos.remove(p)
        log(f"SELL {p['symbol']} @ {px} [{reason}] net Rs {net:.0f}")

    def write(self):
        mv = sum(p["ltp"] * p["qty"] for p in self.pos)
        row = dict(date=str(now().date()), cash=round(self.cash(), 2), invested_at_cost=round(self.used(), 2),
                   open_positions=len(self.pos), market_value=round(mv, 2), equity=round(self.cash() + mv, 2),
                   realized_pnl_total=round(self.realized(), 2), closed_trades=len(self.trades),
                   pending_orders=len(self.watch))
        self.account = [a for a in self.account if a["date"] != row["date"]]
        self.account.append(row)
        save(POS_F, self.pos)
        save(TRD_F, self.trades)
        save(PEN_F, self.watch)
        save(ACC_F, self.account)
        save(SIG_F, self.signals)
        save(IV_F, self.iv_rows)


# ---------- IV baseline at 9:30 ----------
IV_BASE = {}      # stock -> {"CE": iv, "PE": iv}


def load_iv_base(book):
    d = str(now().date())
    for r in book.iv_rows:
        if r["date"] == d and r["time"] <= f"{IV_SNAPSHOT_UNTIL:%H:%M:%S}":
            IV_BASE[r["stock"]] = {"CE": float(r["iv_ce"]) if r["iv_ce"] else None,
                                   "PE": float(r["iv_pe"]) if r["iv_pe"] else None}


def iv_snapshot(book, ids, options, px):
    """One REST call: ATM CE and PE of every stock -> IV, saved as the day's 9:30 baseline."""
    picks = {}
    for s in SYMBOLS:
        spot = px.get(ids[s])
        if spot and s in options:
            picks[s] = (pick_option(options[s], "CE", spot), pick_option(options[s], "PE", spot), spot)
    opt_ids = [o.get("secid") for ce, pe, _ in picks.values() for o in (ce, pe)]
    ltp = {}
    for i in range(0, len(opt_ids), 400):
        ltp.update(rest_quotes([], opt_ids[i:i + 400]))
    n = 0
    for s, (ce, pe, spot) in picks.items():
        ivs = {}
        for o in (ce, pe):
            p = ltp.get(o["secid"], 0)
            ivs[o["side"]] = implied_vol(p, spot, o["strike"], o["expiry"], o["side"]) if p > 0 else None
        IV_BASE[s] = ivs
        book.iv_rows.append(dict(date=str(now().date()), time=f"{now():%H:%M:%S}", stock=s, spot=spot,
                                 expiry=ce["expiry"], strike=ce["strike"],
                                 iv_ce=ivs.get("CE") or "", iv_pe=ivs.get("PE") or ""))
        n += 1
    log(f"IV baseline saved for {n} stocks")


# ---------- the 5-minute scan ----------
def scan(book, ids, options, lv, b, px):
    cands = []
    for s in SYMBOLS:
        spot = px.get(ids[s])
        if not spot or s not in options or book.open_in(s) or not book.can_try(s):
            continue
        n_ent = book.entries_today(s)
        if n_ent >= MAX_TRADES_PER_STOCK:
            continue
        if n_ent:                                        # re-entry: candle after the first 30 minutes and after the last exit
            if b - dt.timedelta(minutes=5) < dt.datetime.combine(b.date(), dt.time(9, 45)):
                continue
            le = book.last_exit(s)
            if le and le > f"{b - dt.timedelta(minutes=5):%H:%M:%S}":
                continue
        pdh, pdl = lv[s]["pdh"], lv[s]["pdl"]
        if pdh * 0.998 <= spot <= pdh * (1 + CAND_UP) or pdl * (1 - CAND_UP) <= spot <= pdl * 1.002:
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
        decision, reason, side, level, close, ratio = check_signal(rows, lv[s], b, book.entries_today(s) > 0)
        if decision == "NONE":
            continue
        row = dict(date=str(b.date()), close_time=f"{b:%H:%M}", stock=s, side=side or "", level=round(level, 2),
                   close=round(close, 2), vol_ratio=round(ratio, 2), fut_trend="", sector="", sector_chg="",
                   nifty="", iv_base="", iv_now="", decision="SKIP", reason=reason)
        if decision == "OK":
            tr = get_trend(s) if FUT_FILTER else 0
            row["fut_trend"] = TREND_NAME[tr]
            sec_ok, sec_txt, sec_chg = sector_check(s, side)
            nif_ok, nif_txt = nifty_check(side)
            row["sector"], row["sector_chg"], row["nifty"] = sec_txt, sec_chg, nif_txt
            if FUT_FILTER and tr != (1 if side == "CE" else -1):
                row["reason"] = "FUTURES TREND AGAINST"
            elif SECTOR_BLOCK and not sec_ok:
                row["reason"] = "SECTOR NOT WITH US"
            elif NIFTY_BLOCK and not nif_ok:
                row["reason"] = "NIFTY NOT WITH US"
            else:
                row["decision"], row["reason"] = "PASS", "OK"
                good.append((ratio, s, side, level, row))
        seen = any(x["date"] == row["date"] and x["stock"] == s and x["reason"] == row["reason"]
                   for x in book.signals)
        if row["decision"] == "PASS" or not seen:
            book.signals.append(row)
    if not good:
        return
    good.sort(key=lambda g: -g[0])
    for ratio, s, side, level, row in good:
        if book.halted:
            row["decision"], row["reason"] = "SKIP", "DAILY TARGET REACHED"
            continue
        spot = px.get(ids[s])
        opt = pick_option(options[s], side, spot)
        try:
            price = fresh_price(opt, spot)
        except Exception as e:
            print("option price error:", e, flush=True)
            price = 0
        if price <= 0:
            row["decision"], row["reason"] = "SKIP", "NO FRESH OPTION PRICE"
            continue
        iv_now = implied_vol(price, spot, opt["strike"], opt["expiry"], side)
        base_iv = (IV_BASE.get(s) or {}).get(side)
        row["iv_now"], row["iv_base"] = iv_now or "", base_iv or ""
        if IV_BLOCK and iv_now and base_iv and iv_now > base_iv * (1 + IV_MAX_RISE):
            row["decision"], row["reason"] = "SKIP", f"IV UP {iv_now / base_iv - 1:+.0%} SINCE 9:30"
            continue
        bid, ask = option_book(opt)
        ok, why = book.buy(s, opt, price, side, level, bid, ask)
        if ok:
            row["decision"], row["reason"] = "BUY", "OK"
            log(f"{s} {side} volume x{ratio:.1f}, fut {row['fut_trend']}, sector {row['sector']} {row['sector_chg']}%, "
                f"Nifty {row['nifty']}, IV {iv_now} (9:30 {base_iv})")
        else:
            row["decision"], row["reason"] = "SKIP", why


def boundary(n):
    return n.replace(minute=n.minute - n.minute % 5, second=0, microsecond=0)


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
    lv = base.get_levels(ids)
    find_sector_indices()
    global FUT_FILTER
    try:
        FUTS.update(load_futures())
    except Exception as e:
        print("futures load error:", e, flush=True)
    if len(FUTS) < 0.5 * len(SYMBOLS):
        log(f"Futures found for only {len(FUTS)} of {len(SYMBOLS)} stocks. Futures filter switched OFF for today.")
        FUT_FILTER = False
    else:
        log(f"Futures loaded for {len(FUTS)} of {len(SYMBOLS)} stocks")
    log(f"Rules V2 {VARIANT}: SL Rs {SL_RS}, T1-T5 {T1_RS}/{T2_RS}/{T3_RS}/{T4_RS}/{T5_RS}, ATM, max Rs {MAX_TRADE_RS} a trade, "
        f"capital Rs {CAPITAL}, last signal {LAST_SIGNAL_CLOSE:%H:%M}, exit {SQUARE_OFF:%H:%M}")

    book = Book()
    load_iv_base(book)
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

    last_b = boundary(now().replace(tzinfo=None))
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
        for p in list(book.pos):                       # exits
            if px.get(p["secid"], 0) > 0:
                closed = book.manage(p, px[p["secid"]], t, best_bid(p["secid"]))
                event |= closed
                if closed and FEED:
                    FEED.unsubscribe([("NSE_FNO", p["secid"])])
        if t >= dt.time(15, 30):
            break
        book.check_halt()

        if (IV_SNAPSHOT_AT <= t < IV_SNAPSHOT_UNTIL and not IV_BASE):    # 9:30 IV baseline, once
            try:
                iv_snapshot(book, ids, options, px)
            except Exception as e:
                print("IV snapshot error:", e, flush=True)
                IV_BASE["_failed"] = {}

        n = now().replace(tzinfo=None)                 # entries, once per closed 5-minute candle
        b = boundary(n)
        if b > last_b and (n - b).total_seconds() >= CAND_DELAY:
            last_b = b
            if FIRST_SIGNAL_CLOSE <= b.time() <= LAST_SIGNAL_CLOSE and not book.halted:
                if (n - b).total_seconds() > MAX_LATE:
                    log(f"Candle scan for {b:%H:%M} skipped, too late")
                else:
                    try:
                        before = len(book.pos)
                        scan(book, ids, options, lv, b, px)
                        if len(book.pos) != before:
                            event = True
                            if FEED:
                                FEED.subscribe([("NSE_FNO", p["secid"]) for p in book.pos], "full")
                    except Exception as e:
                        print("scan error:", e, flush=True)

        book.watch = []
        if t < LAST_SIGNAL_CLOSE:
            for s in SYMBOLS:
                spot = px.get(ids[s])
                if not spot or book.open_in(s):
                    continue
                for tag, level, ok in (("CE above PDH", lv[s]["pdh"], spot >= lv[s]["pdh"] * (1 - NEAR) and spot <= lv[s]["pdh"] * 1.005),
                                       ("PE below PDL", lv[s]["pdl"], spot <= lv[s]["pdl"] * (1 + NEAR) and spot >= lv[s]["pdl"] * 0.995)):
                    if ok:
                        book.watch.append(dict(symbol=s, setup=tag + " (needs candle close)", entry=level,
                                               sl="-", t1="-", t2="-", qty=options[s][0]["lot"] * LOTS, ltp=spot))

        book.write()
        if time.time() - last_beat >= 300:
            last_beat = time.time()
            print(f"[{now():%H:%M}] watching {len(SYMBOLS)} | open {len(book.pos)} | near level {len(book.watch)} | "
                  f"signals today {sum(1 for x in book.signals if x['date'] == str(now().date()))} | "
                  f"feed {'live' if feed_ok() else 'REST'}", flush=True)
        if event or time.time() - last_sync >= SYNC_EVERY:
            base.sync()
            last_sync = time.time()
        if t >= SQUARE_OFF and not book.pos:
            break
        time.sleep(POLL_FEED if feed_ok() else POLL)

    if FEED:
        FEED.stop()
    book.write()
    base.sync()
    log(f"Done. Total realised net Rs {book.realized():.0f}")


if __name__ == "__main__":
    main()

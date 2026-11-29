"""Download Nifty weekly option 15-minute candles from Dhan (expired/rolling data)
and Nifty index 15-minute candles. Saves CSV files in data/ and skips days
already saved, so you can run it again and again.
Secrets needed (GitHub repo secrets): DHAN_CLIENT_ID and the token, which the
workflow passes in from the DHAN_TOKEN secret.
Env: DAYS (how many calendar days back, default 5)
     SPOT_ONLY=1 downloads only the Nifty spot candles
Series saved for every trading day:
  PE ATM, PE ATM-8 (put hedge), CE ATM, CE ATM+8 (call hedge)"""
import os
import sys
import time
from datetime import datetime, timedelta
import pandas as pd
import requests

CLIENT_ID = os.environ.get("DHAN_CLIENT_ID", "").strip()
TOKEN = os.environ.get("DHAN_ACCESS_TOKEN", "").strip()
DAYS = int(os.environ.get("DAYS", "5") or 5)
SPOT_ONLY = os.environ.get("SPOT_ONLY", "") == "1"
NIFTY_ID = "13"
BASE = "https://api.dhan.co/v2"
OUT_OPT = "data/nifty_options_15m.csv"
OUT_SPOT = "data/nifty_spot_15m.csv"
SERIES = [("PUT", "ATM"), ("PUT", "ATM-8"), ("CALL", "ATM"), ("CALL", "ATM+8")]
HEAD = {"access-token": TOKEN, "client-id": CLIENT_ID,
        "Content-Type": "application/json", "Accept": "application/json"}
IST = timedelta(hours=5, minutes=30)


def post(path, body):
    for attempt in range(4):
        try:
            r = requests.post(BASE + path, json=body, headers=HEAD, timeout=60)
        except Exception as e:
            print("  network error:", e)
            time.sleep(2)
            continue
        if r.status_code == 200:
            return r.json()
        print(f"  HTTP {r.status_code}: {r.text[:200]}")
        if r.status_code in (429, 500, 502, 503):
            time.sleep(3 * (attempt + 1))
            continue
        return None
    return None


def to_ist(ts):
    return datetime.utcfromtimestamp(float(ts)) + IST


def fetch_day(day, opt, strike):
    body = {"exchangeSegment": "NSE_FNO", "interval": "15", "securityId": NIFTY_ID,
            "instrument": "OPTIDX", "expiryFlag": "WEEK", "expiryCode": 1,
            "strike": strike, "drvOptionType": opt,
            "requiredData": ["open", "high", "low", "close", "iv", "volume",
                             "strike", "oi", "spot"],
            "fromDate": f"{day:%Y-%m-%d}",
            "toDate": f"{day + timedelta(days=1):%Y-%m-%d}"}
    js = post("/charts/rollingoption", body)
    if not js:
        return []
    d = (js.get("data") or {})
    blk = d.get("ce" if opt == "CALL" else "pe")
    if not blk or not blk.get("timestamp"):
        return []
    rows = []
    n = len(blk["timestamp"])
    for i in range(n):
        t = to_ist(blk["timestamp"][i])
        if t.date() != day.date():
            continue
        row = {"date": f"{t:%Y-%m-%d}", "time": f"{t:%H:%M}", "type": opt,
               "tag": strike}
        for k in ("open", "high", "low", "close", "volume", "iv", "oi",
                  "spot", "strike"):
            arr = blk.get(k)
            row[k] = arr[i] if arr and i < len(arr) else None
        rows.append(row)
    return rows


def fetch_spot(start, end):
    rows = []
    cur = start
    while cur <= end:
        nxt = min(cur + timedelta(days=60), end)
        body = {"securityId": NIFTY_ID, "exchangeSegment": "IDX_I",
                "instrument": "INDEX", "interval": "15",
                "fromDate": f"{cur:%Y-%m-%d} 09:15:00",
                "toDate": f"{nxt:%Y-%m-%d} 15:30:00"}
        js = post("/charts/intraday", body)
        if js and js.get("timestamp"):
            for i, ts in enumerate(js["timestamp"]):
                t = to_ist(ts)
                rows.append({"date": f"{t:%Y-%m-%d}", "time": f"{t:%H:%M}",
                             "open": js["open"][i], "high": js["high"][i],
                             "low": js["low"][i], "close": js["close"][i],
                             "volume": js["volume"][i]})
        else:
            print(f"  no spot data for {cur:%Y-%m-%d}..{nxt:%Y-%m-%d}")
        time.sleep(0.4)
        cur = nxt + timedelta(days=1)
    return rows


def main():
    if not CLIENT_ID or not TOKEN:
        sys.exit("DHAN_CLIENT_ID / DHAN_ACCESS_TOKEN secret is missing.")
    os.makedirs("data", exist_ok=True)
    have = pd.read_csv(OUT_OPT) if os.path.exists(OUT_OPT) else pd.DataFrame()
    done = set(have["date"].unique()) if len(have) else set()
    end = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
    start = end - timedelta(days=DAYS)
    print(f"Range {start:%Y-%m-%d} to {end:%Y-%m-%d}; days already saved: {len(done)}")
    new = []
    day = start
    calls = 0
    while day <= end:
        if day.weekday() < 5 and not SPOT_ONLY and f"{day:%Y-%m-%d}" not in done:
            got = []
            for opt, strike in SERIES:
                got += fetch_day(day, opt, strike)
                calls += 1
                time.sleep(0.4)
            if got:
                new += got
                n_series = len({(r['type'], r['tag']) for r in got})
                print(f"{day:%Y-%m-%d}: {len(got)} candles, {n_series} of 4 series")
            else:
                print(f"{day:%Y-%m-%d}: no data (holiday or not available)")
        day += timedelta(days=1)
    if new:
        df = pd.concat([have, pd.DataFrame(new)], ignore_index=True)
        df = df.drop_duplicates(["date", "time", "type", "tag"]).sort_values(
            ["date", "time", "type", "tag"])
        df.to_csv(OUT_OPT, index=False)
        print(f"Saved {len(df)} option rows in {OUT_OPT} ({calls} calls)")
        print(df.groupby(["type", "tag"]).size().to_string())
        print("Sample rows:")
        print(df.head(8).to_string(index=False))
    else:
        print("Nothing new downloaded.")
    spot = fetch_spot(start, end)
    if spot:
        sdf = pd.DataFrame(spot)
        if os.path.exists(OUT_SPOT):
            sdf = pd.concat([pd.read_csv(OUT_SPOT), sdf], ignore_index=True)
        sdf = sdf.drop_duplicates(["date", "time"]).sort_values(["date", "time"])
        sdf.to_csv(OUT_SPOT, index=False)
        print(f"Saved {len(sdf)} Nifty spot rows in {OUT_SPOT}")
        print(sdf.groupby("date").size().describe().to_string())
        print(sdf.tail(3).to_string(index=False))


if __name__ == "__main__":
    main()

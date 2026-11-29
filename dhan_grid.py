"""Step 2: find the days when the entry conditions fire (Nifty 15-minute spot),
count them by month, and (DOWNLOAD=1) download the full option strike window
for those days only (ATM-10 .. ATM+10, calls and puts) into data/nifty_grid_15m.csv.
Entry conditions on a 15-minute candle close (all three):
  close > Bollinger middle (20 SMA of close)
  close > Supertrend(10, 3)  (green)
  close > CPR R1 of the previous day (R1 = 2*pivot - previous low)
One entry per day: the first candle that closes 09:30..14:30 with all three true.
Needs data/nifty_spot_15m.csv and rs_supertrend.py + dhan_options.py in the repo."""
import os
import sys
import time
from datetime import datetime, timedelta
import numpy as np
import pandas as pd
import rs_supertrend as B
import dhan_options as D

SPOT = "data/nifty_spot_15m.csv"
GRID = "data/nifty_grid_15m.csv"
DOWNLOAD = os.environ.get("DOWNLOAD", "") == "1"
BB_LEN = 20
ST_PERIOD, ST_MULT = 10, 3.0
LAST_SIGNAL = "14:15"      # last signal candle label (closes 14:30)


def load_spot():
    df = pd.read_csv(SPOT)
    df["dt"] = pd.to_datetime(df["date"] + " " + df["time"])
    return df.sort_values("dt").reset_index(drop=True)


def add_indicators(df):
    df = df.copy()
    df["bbmid"] = df["close"].rolling(BB_LEN).mean()
    st, up = B.supertrend(df["high"], df["low"], df["close"], ST_PERIOD, ST_MULT)
    df["st"], df["up"] = st, up
    day = df.groupby("date").agg(H=("high", "max"), L=("low", "min"), C=("close", "last"))
    day["P"] = (day["H"] + day["L"] + day["C"]) / 3
    day["R1"] = 2 * day["P"] - day["L"]
    day["R1_prev"] = day["R1"].shift(1)
    df["r1"] = df["date"].map(day["R1_prev"])
    return df


def signals(df):
    """one row per day: the first candle where all conditions are true."""
    cond = (df["close"] > df["bbmid"]) & (df["close"] > df["st"]) & df["up"] & (df["close"] > df["r1"])
    out = []
    for d, g in df[cond].groupby("date"):
        g = g[(g["time"] >= "09:15") & (g["time"] <= LAST_SIGNAL)]
        if len(g):
            out.append(g.iloc[0])
    return pd.DataFrame(out)


def main():
    df = add_indicators(load_spot())
    sig = signals(df)
    days_total = df["date"].nunique()
    print(f"Spot days: {days_total}, signal days (all 3 conditions, first one per day): {len(sig)}")
    if len(sig):
        sig = sig.copy()
        sig["month"] = sig["date"].str[:7]
        print(sig.groupby("month").size().to_string())
        print("first signals:")
        print(sig[["date", "time", "close", "bbmid", "st", "r1"]].head(8).to_string(index=False))
    if not DOWNLOAD:
        print("Counting only. Run again with download=1 to fetch the strike window.")
        return
    if not D.CLIENT_ID or not D.TOKEN:
        sys.exit("secret missing")
    have = pd.read_csv(GRID) if os.path.exists(GRID) else pd.DataFrame()
    done = set(have["date"].unique()) if len(have) else set()
    rows = []
    todo = [d for d in sig["date"].tolist() if d not in done]
    print(f"Days to download: {len(todo)} (already saved: {len(done)})", flush=True)
    for n, d in enumerate(todo, 1):
        day = datetime.strptime(d, "%Y-%m-%d")
        got = []
        for opt in ("PUT", "CALL"):
            for k in range(-10, 11):
                tag = "ATM" if k == 0 else f"ATM{k:+d}"
                got += D.fetch_day(day, opt, tag)
                time.sleep(0.35)
        rows += got
        print(f"{n}/{len(todo)} {d}: {len(got)} candles", flush=True)
        if n % 10 == 0 or n == len(todo):
            new = pd.DataFrame(rows)
            full = pd.concat([have, new], ignore_index=True) if len(have) else new
            full = full.drop_duplicates(["date", "time", "type", "tag"])
            full.to_csv(GRID, index=False)
    print("Saved", GRID, flush=True)


if __name__ == "__main__":
    main()

"""Backtest of the option strategy from the builder screenshot (Nifty weekly options).
ENTRY  first 15-min candle (09:15..14:15) closing above BB middle, Supertrend and
       previous-day CPR R1 (same signals as dhan_grid.py). Enter on the NEXT candle's open.
LEG 1  SELL 1 lot ATM PUT, stop +15 points, target -30 points (on the premium)
LEG 2  BUY  1 lot PUT 8 strikes (400 pts) OTM as hedge
       Leg 1 target hit -> hedge sold at that candle's close
       Leg 1 stop hit   -> hedge stop moved to its cost (sell if it falls back to cost)
ADJ    after Leg 1 stop: next candle open (until 15:00) SELL 2 lots ATM CALL (same 15/30 points)
       + BUY 2 lots CALL 400 pts OTM; same close / move-to-cost rules for the hedge
END    everything still open is closed at the last candle's close of the day (15:15 candle)
Stop first if stop and target are both inside one candle. Fixed contracts are followed
by strike through the data/nifty_grid_15m.csv window (ATM-10..ATM+10 at each candle).
If a contract leaves the window its last price is carried (counted and printed).
Costs: brokerage, STT 0.1% on sells, exchange 0.0355%, GST, stamp, 1 point slippage per fill."""
import sys
from collections import defaultdict
import numpy as np
import pandas as pd
import dhan_grid as G

LOT = 65
SL_PTS, TP_PTS = 15.0, 30.0
HEDGE_PTS = 400.0
SLIP = 1.0
BROKERAGE = 20.0
STT_SELL = 0.001
EXCH = 0.000355
GST = 0.18
STAMP_BUY = 0.00003
LAST_ADJ = "15:00"


def order_cost(side, price, qty):
    t = price * qty
    exch = EXCH * t
    c = BROKERAGE + exch + GST * (BROKERAGE + exch)
    if side == "BUY":
        c += STAMP_BUY * t
    else:
        c += STT_SELL * t
    return c


class Day:
    def __init__(self, date, store, atm):
        self.date = date
        self.store = store
        self.atm = atm
        self.times = sorted({t for (ty, t) in atm if ty == "PUT"})
        self.last = {}
        self.carried = 0

    def bar(self, typ, K, i):
        v = self.store.get((typ, self.times[i], K))
        if v is not None:
            self.last[(typ, K)] = v
            return v
        p = self.last.get((typ, K))
        if p is None:
            return None
        self.carried += 1
        c = p[3]
        return (c, c, c, c)


def short_leg(D, typ, K, i0, last_i):
    """sell leg with fixed point stop / target. returns (entry, exit, exit_i, why)"""
    b0 = D.bar(typ, K, i0)
    if b0 is None:
        return None
    entry = b0[0] - SLIP
    sl, tp = entry + SL_PTS, entry - TP_PTS
    for i in range(i0, last_i + 1):
        o, h, l, c = D.bar(typ, K, i)
        if i > i0 and o >= sl:
            return entry, o + SLIP, i, "SL"
        if h >= sl:
            return entry, sl + SLIP, i, "SL"
        if i > i0 and o <= tp:
            return entry, o + SLIP, i, "TP"
        if l <= tp:
            return entry, tp + SLIP, i, "TP"
        if i == last_i:
            return entry, c + SLIP, i, "EOD"


def hedge_leg(D, typ, K, i0, last_i, how, i_exit):
    """long hedge. how = 'TP' (sell at close of i_exit) or 'SL' (stop at cost from next candle) or 'EOD'"""
    b0 = D.bar(typ, K, i0)
    if b0 is None:
        return None
    hent = b0[0] + SLIP
    for i in range(i0, last_i + 1):
        o, h, l, c = D.bar(typ, K, i)
        if how == "TP" and i == i_exit:
            return hent, c - SLIP, i
        if how == "SL" and i > i_exit:
            if o <= hent:
                return hent, o - SLIP, i
            if l <= hent:
                return hent, hent - SLIP, i
        if i == last_i:
            return hent, c - SLIP, i
    return hent, b0[3] - SLIP, last_i


def run_day(D, sig_time):
    t = D.times
    if sig_time not in t:
        return None
    j = t.index(sig_time) + 1
    last_i = len(t) - 1
    if j > last_i:
        return None
    K0 = D.atm.get(("PUT", t[j]))
    if K0 is None:
        return None
    legs = []
    r1 = short_leg(D, "PUT", K0, j, last_i)
    h1 = None
    if r1 is None:
        return None
    entry, ex, i_ex, why = r1
    legs.append(dict(name="L1 sell PUT", lots=1, side="SELL", entry=entry, exit=ex, why=why))
    h1 = hedge_leg(D, "PUT", K0 - HEDGE_PTS, j, last_i, why if why in ("TP", "SL") else "EOD", i_ex)
    if h1:
        legs.append(dict(name="L2 hedge PUT", lots=1, side="BUY", entry=h1[0], exit=h1[1], why=why))
    flipped = False
    if why == "SL" and i_ex + 1 <= last_i and t[i_ex + 1] <= LAST_ADJ:
        ja = i_ex + 1
        K1 = D.atm.get(("CALL", t[ja]))
        if K1 is not None:
            r3 = short_leg(D, "CALL", K1, ja, last_i)
            if r3:
                flipped = True
                e3, x3, i3, w3 = r3
                legs.append(dict(name="L3 sell CALL", lots=2, side="SELL", entry=e3, exit=x3, why=w3))
                h4 = hedge_leg(D, "CALL", K1 + HEDGE_PTS, ja, last_i, w3 if w3 in ("TP", "SL") else "EOD", i3)
                if h4:
                    legs.append(dict(name="L4 hedge CALL", lots=2, side="BUY", entry=h4[0], exit=h4[1], why=w3))
    gross = cost = 0.0
    for L in legs:
        q = L["lots"] * LOT
        if L["side"] == "SELL":
            pts = L["entry"] - L["exit"]
            cost += order_cost("SELL", L["entry"], q) + order_cost("BUY", L["exit"], q)
        else:
            pts = L["exit"] - L["entry"]
            cost += order_cost("BUY", L["entry"], q) + order_cost("SELL", L["exit"], q)
        L["pts"] = pts
        L["rs"] = pts * q
        gross += pts * q
    return dict(date=D.date, sig_time=sig_time, K0=K0, l1=why, flipped=flipped,
                legs=legs, gross=gross, cost=cost, net=gross - cost,
                flip_net=sum(L["rs"] for L in legs if L["name"][:2] in ("L3", "L4")))


def load():
    spot = G.add_indicators(G.load_spot())
    sig = G.signals(spot)
    g = pd.read_csv(G.GRID)
    store, atm = {}, {}
    for r in g.itertuples(index=False):
        if pd.isna(r.strike):
            continue
        store.setdefault(r.date, {})[(r.type, r.time, float(r.strike))] = (r.open, r.high, r.low, r.close)
        if r.tag == "ATM":
            atm.setdefault(r.date, {})[(r.type, r.time)] = float(r.strike)
    return sig, store, atm


def mdd(series):
    cum = np.cumsum(series)
    peak = np.maximum.accumulate(cum)
    return float((peak - cum).max()) if len(cum) else 0.0


def table(name, rows):
    if not rows:
        print(f"  {name:<14}   0")
        return
    net = np.array([r["net"] for r in rows])
    print(f"  {name:<14} {len(rows):>4} days  win {100 * (net > 0).mean():>3.0f}%  "
          f"net Rs {net.sum():>9.0f}  avg Rs {net.mean():>7.0f}  worst Rs {net.min():>8.0f}")


def main():
    sig, store, atm = load()
    results, skipped = [], 0
    carried = 0
    for _, s in sig.iterrows():
        d = s["date"]
        if d not in store:
            skipped += 1
            continue
        D = Day(d, store[d], atm[d])
        r = run_day(D, s["time"])
        carried += D.carried
        if r is None:
            skipped += 1
            continue
        r["month"] = d[:7]
        r["tue"] = pd.Timestamp(d).weekday() == 1
        results.append(r)
    print(f"Signal days {len(sig)}; simulated {len(results)}; skipped (no data) {skipped}; "
          f"carried-forward bars {carried}")
    if not results:
        return
    net = np.array([r["net"] for r in results])
    gross = np.array([r["gross"] for r in results])
    cost = np.array([r["cost"] for r in results])
    print(f"\nTOTAL  gross Rs {gross.sum():.0f}   costs Rs {cost.sum():.0f}   NET Rs {net.sum():.0f}   "
          f"(lot {LOT})")
    print(f"  win days {100 * (net > 0).mean():.0f}%  avg/day Rs {net.mean():.0f}  best Rs {net.max():.0f}  "
          f"worst Rs {net.min():.0f}  max drawdown Rs {mdd(net):.0f}")
    half = len(results) // 2
    print(f"  first half  net Rs {net[:half].sum():.0f} ({half} days)   second half net Rs {net[half:].sum():.0f} "
          f"({len(results) - half} days)")
    print("\nLEG 1 OUTCOME")
    for k in ("TP", "SL", "EOD"):
        rows = [r for r in results if r["l1"] == k]
        table(k, rows)
    print("\nFLIP (Legs 3 and 4 only)")
    fl = [r for r in results if r["flipped"]]
    print(f"  flips {len(fl)}   flip gross Rs {sum(r['flip_net'] for r in fl):.0f}")
    l3 = [L for r in results for L in r["legs"] if L["name"].startswith("L3")]
    for k in ("TP", "SL", "EOD"):
        print(f"  Leg 3 {k}: {sum(1 for L in l3 if L['why'] == k)}")
    print("\nEXPIRY DAY (Tuesday) vs OTHER DAYS")
    table("Tuesday", [r for r in results if r["tue"]])
    table("Other days", [r for r in results if not r["tue"]])
    print("\nBY MONTH")
    by = defaultdict(list)
    for r in results:
        by[r["month"]].append(r)
    for m in sorted(by):
        table(m, by[m])
    print("\nWORST 5 DAYS")
    for r in sorted(results, key=lambda x: x["net"])[:5]:
        print(f"  {r['date']} {r['sig_time']} L1 {r['l1']} flip {r['flipped']} net Rs {r['net']:.0f}")
    print("\nFIRST 3 TRADES IN DETAIL")
    for r in results[:3]:
        print(f"  {r['date']} signal {r['sig_time']} strike {r['K0']:.0f}")
        for L in r["legs"]:
            print(f"    {L['name']:<14} x{L['lots']} {L['side']:<4} in {L['entry']:.2f} out {L['exit']:.2f} "
                  f"{L['why']:<3} pts {L['pts']:.2f}")


if __name__ == "__main__":
    main()

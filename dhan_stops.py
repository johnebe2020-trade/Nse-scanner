"""Final check for the builder-screenshot strategy, rules fixed BEFORE looking at results.
PART A  does the signal predict Nifty direction at all? (spot only)
        move from the entry candle's open to the close 2, 4, 8 candles later and to the day's close,
        compared with the same move for EVERY candle (09:30..14:30 entries) on all days.
PART B  the option strategy with different stops: stop 15/30/45 points x target 30/60 points
        x flip on/off = 12 variants, same costs, same data as dhan_backtest.py.
PASS = net > 0 and both halves > 0 and positive in at least half of the months."""
from collections import defaultdict
import numpy as np
import pandas as pd
import dhan_grid as G
import dhan_backtest as T

STOPS = [15.0, 30.0, 45.0]
TARGETS = [30.0, 60.0]


# ---------- PART A ----------
def part_a():
    spot = G.add_indicators(G.load_spot())
    sig = G.signals(spot)
    sig_keys = {(r["date"], r["time"]) for _, r in sig.iterrows()}
    rows_s, rows_b = [], []
    for d, g in spot.groupby("date"):
        g = g.reset_index(drop=True)
        n = len(g)
        for i in range(n - 1):
            lab = g.loc[i, "time"]
            if not ("09:15" <= lab <= "14:15"):
                continue
            j = i + 1
            o = g.loc[j, "open"]
            rec = dict(date=d)
            for k in (2, 4, 8):
                e = min(j + k - 1, n - 1)
                rec[f"m{k}"] = g.loc[e, "close"] - o
            rec["eod"] = g.loc[n - 1, "close"] - o
            rows_b.append(rec)
            if (d, lab) in sig_keys:
                rows_s.append(rec)
    S, Bs = pd.DataFrame(rows_s), pd.DataFrame(rows_b)
    print(f"PART A  signals {len(S)} vs all candles {len(Bs)} (entry 09:30..14:30)")
    print("  move in Nifty points after entry (mean / median / % up)")
    for col, nm in (("m2", "30 min"), ("m4", "60 min"), ("m8", "120 min"), ("eod", "to close")):
        s, b = S[col], Bs[col]
        se = s.std() / np.sqrt(len(s)) if len(s) > 1 else np.nan
        print(f"  {nm:<9} signal {s.mean():>6.1f} / {s.median():>6.1f} / {100 * (s > 0).mean():>3.0f}%   "
              f"all candles {b.mean():>6.1f} / {b.median():>6.1f} / {100 * (b > 0).mean():>3.0f}%   "
              f"edge {s.mean() - b.mean():>6.1f} pts (+-{1.96 * se:.1f})")
    mid = S["date"].sort_values().iloc[len(S) // 2]
    for nm, part in (("first half", S[S["date"] <= mid]), ("second half", S[S["date"] > mid])):
        print(f"  {nm:<11} 60-min mean {part['m4'].mean():>6.1f}  to-close mean {part['eod'].mean():>6.1f}  ({len(part)} signals)")


# ---------- PART B ----------
def net_of(r, flip):
    gross = cost = 0.0
    for L in r["legs"]:
        if not flip and L["name"][:2] in ("L3", "L4"):
            continue
        q = L["lots"] * T.LOT
        gross += L["pts"] * q
        if L["side"] == "SELL":
            cost += T.order_cost("SELL", L["entry"], q) + T.order_cost("BUY", L["exit"], q)
        else:
            cost += T.order_cost("BUY", L["entry"], q) + T.order_cost("SELL", L["exit"], q)
    return gross - cost


def part_b():
    sig, store, atm = T.load()
    print("\nPART B  option strategy, stop x target x flip")
    print("  stop tgt flip | days  win%     net Rs |    H1 Rs    H2 Rs | months+ | maxDD Rs | L1 stopped | PASS")
    for sl in STOPS:
        for tp in TARGETS:
            T.SL_PTS, T.TP_PTS = sl, tp
            res = []
            for _, s in sig.iterrows():
                d = s["date"]
                if d not in store:
                    continue
                D = T.Day(d, store[d], atm[d])
                r = T.run_day(D, s["time"])
                if r:
                    r["month"] = d[:7]
                    res.append(r)
            for flip in (True, False):
                net = np.array([net_of(r, flip) for r in res])
                if not len(net):
                    continue
                h = len(net) // 2
                bym = defaultdict(float)
                for r, v in zip(res, net):
                    bym[r["month"]] += v
                mpos = sum(1 for v in bym.values() if v > 0)
                stopped = sum(1 for r in res if r["l1"] == "SL")
                ok = net.sum() > 0 and net[:h].sum() > 0 and net[h:].sum() > 0 and mpos >= len(bym) / 2
                print(f"  {sl:>4.0f} {tp:>3.0f} {'on ' if flip else 'off'}  | {len(net):>4} {100 * (net > 0).mean():>4.0f}% "
                      f"{net.sum():>10.0f} | {net[:h].sum():>8.0f} {net[h:].sum():>8.0f} | "
                      f"{mpos:>2}/{len(bym):<2}   | {T.mdd(net):>8.0f} | {stopped:>4}/{len(res):<4}  | {'YES' if ok else ''}")


if __name__ == "__main__":
    part_a()
    part_b()

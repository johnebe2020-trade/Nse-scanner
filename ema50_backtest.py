"""EMA50 breakout - OLD rules vs NEW rules back-test (Nifty 500, daily candles). PAPER STUDY, no orders.
Runs the same Pine state machine as ema_break_paper.py and the same position handling, but over the whole
available history, for every combination of the four rules that changed:
   PIVOTS   5/5 (old)               or 3/3 (new)
   ENTRY    next morning's open (old) or same-day close 15:25 (new)
   STOP     swing low (old)          or middle of breakout line and swing low (new)
   TARGETS  5/10/15% (old, Rs 40k)   or 2/3/4% (new, Rs 50k)
So the table shows which change helped or hurt. OLD = all four old, NEW = all four new.
Data: Yahoo (adjusted for splits), 5 years; falls back to Dhan 760 days.
Output: log table + ema50_bt_summary.csv, ema50_bt_trades_old.csv, ema50_bt_trades_new.csv, ema50_bt_attribution.csv"""
import itertools
import os
import sys
import time
from collections import Counter

import numpy as np
import pandas as pd

import ema_break_paper as eb

CAPITAL = 500000
MAX_POSITIONS = 12
MAX_SL_PCT = 0.10
GAP_LIMIT = 0.03
SLIP = 0.0005
COST = 0.0025
DP = 15
WARMUP_DAYS = 160

PIVOTS = {"old": 5, "new": 3}
ENTRY = {"old": "next_open", "new": "close"}
STOP = {"old": "swing", "new": "mid"}
TARGETS = {"old": ((0.05, 0.10, 0.15), 40000), "new": ((0.02, 0.03, 0.04), 50000)}
RULES = ["pivots", "entry", "stop", "targets"]


def prepare(data):
    """per symbol arrays + the pine signals for both pivot settings"""
    arr, sigs = {}, {5: {}, 3: {}}
    for s, df in data.items():
        idx = df.index
        arr[s] = dict(idx={d: i for i, d in enumerate(idx)},
                      o=df["Open"].values.astype(float), h=df["High"].values.astype(float),
                      l=df["Low"].values.astype(float), c=df["Close"].values.astype(float))
        for L in (5, 3):
            buy, line, low, e = eb.pine_signals(df, L=L, R=L)
            sigs[L][s] = (buy, line, low, e)
        arr[s]["e"] = sigs[3][s][3]
    by_date = {}
    for L in (5, 3):
        bd = {}
        for s, (buy, line, low, e) in sigs[L].items():
            idx = data[s].index
            for i in np.nonzero(buy)[0]:
                bd.setdefault(idx[i], []).append((s, int(i)))
        by_date[L] = bd
    return arr, sigs, by_date


def simulate(data, arr, sigs, by_date, cfg, start):
    L = PIVOTS[cfg["pivots"]]
    entry_mode, stop_mode = ENTRY[cfg["entry"]], STOP[cfg["stop"]]
    T, pos_value = TARGETS[cfg["targets"]]
    dates = sorted({d for df in data.values() for d in df.index if d >= start})
    cash = float(CAPITAL)
    pos, pend, trades, equity = [], [], [], []

    def sell_leg(p, qty, raw):
        nonlocal cash
        if qty <= 0:
            return
        px = raw * (1 - SLIP)
        gross = (px - p["fill"]) * qty
        cost = COST * p["fill"] * qty + DP
        net = gross - cost
        cash += qty * p["fill"] + net
        p["qty"] -= qty
        p["net"] += net

    def close_trade(p, why, d):
        r0 = p["fill"] - p["sl0"]
        trades.append(dict(symbol=p["sym"], entry_date=p["entry_date"], exit_date=d, fill=round(p["fill"], 2),
                           qty=p["qty0"], stop_pct=round(100 * r0 / p["fill"], 2), net=round(p["net"], 2),
                           r=round(p["net"] / (p["qty0"] * r0), 2) if r0 > 0 else 0.0,
                           reason=why, days=p["days"]))

    def ladder(p, k):
        gap = p["fill"] - p["sl0"]
        prev_t = p["fill"] if k == 1 else p["fill"] * (1 + T[k - 2])
        p["sl"] = max(p["sl"], min(p["sl0"] + k * gap, prev_t))

    def run_targets(p, op, hi, d, same_day):
        """sell target legs hit today; returns True if the trade ended on T3"""
        while p["k"] < 3:
            k = p["k"]
            tgt = p["fill"] * (1 + T[k])
            if hi < tgt:
                return False
            px = tgt if same_day else max(op, tgt)
            qty = p["qty"] if k == 2 else min(p["qty0"] // 3, p["qty"])
            sell_leg(p, qty, px)
            p["k"] = k + 1
            if k + 1 == 3:
                close_trade(p, "T3", d)
                return True
            ladder(p, k + 1)
        return False

    for d in dates:
        # (a) exits and targets on today's candle
        keep = []
        for p in pos:
            a = arr[p["sym"]]
            i = a["idx"].get(d)
            if i is None:
                keep.append(p)
                continue
            op, hi, lo = a["o"][i], a["h"][i], a["l"][i]
            p["days"] += 1
            tag = "TRAIL_SL" if p["sl"] >= p["fill"] else "SL"
            if p["exit_flag"]:
                sell_leg(p, p["qty"], op)
                close_trade(p, "EMA_EXIT", d)
                continue
            if op <= p["sl"]:
                sell_leg(p, p["qty"], op)
                close_trade(p, tag, d)
                continue
            if lo <= p["sl"]:
                sell_leg(p, p["qty"], p["sl"])
                close_trade(p, tag, d)
                continue
            if run_targets(p, op, hi, d, False):
                continue
            keep.append(p)
        pos = keep
        # (b) yesterday's orders filled at today's open (old entry rule)
        if entry_mode == "next_open":
            held = {p["sym"] for p in pos}
            for o_ in sorted(pend, key=lambda o: (o["entry"] - o["sl"]) / o["entry"]):
                s = o_["sym"]
                a = arr.get(s)
                i = a["idx"].get(d) if a else None
                if i is None or s in held or len(pos) >= MAX_POSITIONS:
                    continue
                op, hi, lo, cl = a["o"][i], a["h"][i], a["l"][i], a["c"][i]
                sl = o_["sl"]
                if op > o_["entry"] * (1 + GAP_LIMIT) or op <= sl:
                    continue
                fill = round(op * (1 + SLIP), 2)
                if (fill - sl) / fill > MAX_SL_PCT:
                    continue
                qty = int(pos_value // fill)
                if qty < 1 or qty * fill > cash:
                    continue
                cash -= qty * fill
                p = dict(sym=s, entry_date=d, fill=fill, qty=qty, qty0=qty, sl=sl, sl0=sl, k=0, net=0.0,
                         days=1, exit_flag=False, last=cl)
                held.add(s)
                if lo <= sl:
                    sell_leg(p, qty, sl)
                    close_trade(p, "SL", d)
                    continue
                if run_targets(p, op, hi, d, True):
                    continue
                pos.append(p)
            pend = []
        # (c) end of day: EMA exit flag, mark to market
        for p in pos:
            a = arr[p["sym"]]
            i = a["idx"].get(d)
            if i is None:
                continue
            if a["c"][i] < a["e"][i]:
                p["exit_flag"] = True
            p["last"] = a["c"][i]
        # (d) scan today's close for new buy signals
        held = {p["sym"] for p in pos}
        cands = []
        for s, i in by_date[L].get(d, []):
            if s in held:
                continue
            buy, line, low, e = sigs[L][s]
            cl = arr[s]["c"][i]
            if not (low[i] < cl) or (cl - low[i]) / cl > MAX_SL_PCT:
                continue
            cands.append(((cl - low[i]) / cl, s, i, cl, float(low[i]), float(line[i])))
        cands.sort()
        for risk, s, i, cl, lo_, ln in cands[:max(MAX_POSITIONS - len(pos), 0)]:
            sl = round((ln + lo_) / 2, 2) if stop_mode == "mid" else round(lo_, 2)
            if entry_mode == "next_open":
                pend.append(dict(sym=s, entry=cl, sl=sl))
                continue
            fill = round(cl * (1 + SLIP), 2)
            qty = int(pos_value // fill)
            if qty < 1 or qty * fill > cash or sl >= fill:
                continue
            cash -= qty * fill
            pos.append(dict(sym=s, entry_date=d, fill=fill, qty=qty, qty0=qty, sl=sl, sl0=sl, k=0, net=0.0,
                            days=0, exit_flag=False, last=cl))
        mv = sum(p["last"] * p["qty"] for p in pos)
        equity.append((d, cash + mv))
    return trades, equity


def metrics(trades, equity, last_days=90):
    t = pd.DataFrame(trades)
    if t.empty:
        return dict(trades=0)
    net = t["net"]
    wins, losses = net[net > 0].sum(), -net[net < 0].sum()
    eq = pd.Series([e for _, e in equity], index=[d for d, _ in equity])
    dd = (eq - eq.cummax()).min()
    cut = eq.index[-1] - pd.Timedelta(days=last_days)
    recent = t[pd.to_datetime(t["exit_date"]) >= cut]["net"].sum()
    ex = Counter(t["reason"])
    return dict(trades=len(t), win_pct=round(100 * (net > 0).mean(), 1), net=round(net.sum()),
                ret_pct=round(100 * net.sum() / CAPITAL, 1), pf=round(wins / losses, 2) if losses else 99.0,
                avg_net=round(net.mean()), avg_r=round(t["r"].mean(), 2), max_dd=round(dd),
                avg_stop_pct=round(t["stop_pct"].mean(), 1), avg_days=round(t["days"].mean(), 1),
                last90_net=round(recent), t3=ex.get("T3", 0), sl=ex.get("SL", 0),
                trail=ex.get("TRAIL_SL", 0), ema_exit=ex.get("EMA_EXIT", 0))


def label(cfg):
    if all(cfg[r] == "old" for r in RULES):
        return "OLD (all old rules)"
    if all(cfg[r] == "new" for r in RULES):
        return "NEW (all new rules)"
    return " ".join(f"{r[:3]}={'O' if cfg[r] == 'old' else 'N'}" for r in RULES)


def load_data():
    if os.getenv("SELFTEST"):
        return synthetic()
    syms = eb.symbols()
    print("Nifty 500 symbols:", len(syms), flush=True)
    data = {}
    try:
        import yfinance as yf
        for i in range(0, len(syms), 100):
            chunk = syms[i:i + 100]
            tk = [s + ".NS" for s in chunk]
            try:
                raw = yf.download(tk, period="5y", interval="1d", group_by="ticker", auto_adjust=True,
                                  threads=True, progress=False)
            except Exception as e:
                print("chunk failed", i, e)
                continue
            for s, t in zip(chunk, tk):
                try:
                    d = raw[t].dropna(subset=["Open", "High", "Low", "Close"])
                    d.index = pd.to_datetime(d.index).tz_localize(None).normalize()
                    d = d[(d["Low"] > 0) & (d["High"] >= d["Low"])]
                    if len(d) >= 250:
                        data[s] = d[["Open", "High", "Low", "Close", "Volume"]].fillna(0)
                except Exception:
                    continue
            print(f"yahoo {min(i + 100, len(syms))}/{len(syms)} ok {len(data)}", flush=True)
            time.sleep(1)
    except Exception as e:
        print("Yahoo failed:", e)
    if len(data) < 300:
        print("Yahoo gave too few stocks, trying Dhan (760 days)", flush=True)
        import dhan_daily
        data = dhan_daily.fetch_history(syms, 760, 250)
    return data


def synthetic():
    rng = np.random.default_rng(7)
    idx = pd.bdate_range("2023-01-02", periods=700)
    out = {}
    for n in range(80):
        r = rng.normal(0.0004, 0.018, len(idx)) + np.where(np.sin(np.arange(len(idx)) / (40 + n)) > 0.3, 0.004, -0.001)
        c = 100 * np.exp(np.cumsum(r))
        o = np.r_[c[0], c[:-1]] * (1 + rng.normal(0, 0.004, len(idx)))
        h = np.maximum(o, c) * (1 + np.abs(rng.normal(0, 0.006, len(idx))))
        l = np.minimum(o, c) * (1 - np.abs(rng.normal(0, 0.006, len(idx))))
        out[f"S{n}"] = pd.DataFrame(dict(Open=o, High=h, Low=l, Close=c, Volume=1e6), index=idx)
    return out


def main():
    data = load_data()
    if len(data) < (30 if os.getenv("SELFTEST") else 300):
        print("STOP: only", len(data), "stocks have data.")
        sys.exit(1)
    first = min(df.index[0] for df in data.values())
    last = max(df.index[-1] for df in data.values())
    start = first + pd.Timedelta(days=WARMUP_DAYS)
    print(f"{len(data)} stocks, candles {first:%Y-%m-%d} to {last:%Y-%m-%d}, trading from {start:%Y-%m-%d}", flush=True)
    arr, sigs, by_date = prepare(data)
    rows, all_trades = [], {}
    for combo in itertools.product(["old", "new"], repeat=4):
        cfg = dict(zip(RULES, combo))
        tr, eq = simulate(data, arr, sigs, by_date, cfg, start)
        m = metrics(tr, eq)
        m.update(cfg)
        m["name"] = label(cfg)
        rows.append(m)
        all_trades[m["name"]] = tr
        print(f"  done {m['name']}: {m.get('trades')} trades, net {m.get('net')}", flush=True)
    res = pd.DataFrame(rows)
    res = res.sort_values("net", ascending=False)
    cols = ["name", "trades", "win_pct", "net", "ret_pct", "pf", "avg_net", "avg_r", "max_dd", "avg_stop_pct",
            "avg_days", "last90_net", "t3", "sl", "trail", "ema_exit"]
    pd.set_option("display.width", 250)
    pd.set_option("display.max_columns", 50)
    print("\n=== ALL 16 COMBINATIONS (sorted by net Rs) ===")
    print(res[cols].to_string(index=False))
    res[cols + RULES].to_csv("ema50_bt_summary.csv", index=False)
    print("\n=== WHAT EACH RULE CHANGE DOES (average net Rs of the 8 combinations, same rule value) ===")
    att = []
    for r in RULES:
        o, n = res[res[r] == "old"], res[res[r] == "new"]
        att.append(dict(rule=r, old_avg_net=round(o["net"].mean()), new_avg_net=round(n["net"].mean()),
                        new_minus_old=round(n["net"].mean() - o["net"].mean()),
                        old_avg_pf=round(o["pf"].mean(), 2), new_avg_pf=round(n["pf"].mean(), 2)))
    att = pd.DataFrame(att)
    print(att.to_string(index=False))
    att.to_csv("ema50_bt_attribution.csv", index=False)
    for key, fn in (("OLD (all old rules)", "ema50_bt_trades_old.csv"), ("NEW (all new rules)", "ema50_bt_trades_new.csv")):
        t = pd.DataFrame(all_trades[key])
        t.to_csv(fn, index=False)
        if not t.empty:
            t["year"] = pd.to_datetime(t["exit_date"]).dt.year
            g = t.groupby("year")["net"].agg(["count", "sum"]).round(0)
            print(f"\n{key} by exit year:\n{g.to_string()}")


if __name__ == "__main__":
    main()

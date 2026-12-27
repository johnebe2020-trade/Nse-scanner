"""PDH Options V2 HUNT - SHADOW COPY beside the live PDH Options V2 (pdh_options_v2.py).
It builds itself from pdh_options_v2.py at start-up and changes only HOW a valid signal is entered.
V2 signal (5-min close beyond the level with volume etc.) no longer buys at once. The stock is ARMED, then:
  1. wait for a pull-back / stop-hunt to the level: a 5-min candle whose low (calls) comes back within 0.25% of the level.
     If that candle pokes 0.05% through the level, has a lower wick of at least half its range and closes back
     above the level, it is a HUNT, otherwise a PULLBACK.
  2. then 2 five-minute candles in our direction (calls: green, closing above the level) = confirmation
  3. enter on the close of the 2nd confirming candle; the usual futures / sector / Nifty / IV checks run then
  A close 0.15% back through the level = failed (disarmed). No pull-back within 60 min = dropped (no chasing).
  Price already 1% beyond the level at confirmation = dropped.
The first 15 minutes (9:15-9:30) are checked for a sudden spike that reversed; it is only LOGGED (open15 column).
Own files: pdh_opt2h_*.csv. Exits are exactly V2's."""

SRC = open("pdh_options_v2.py").read()


def sub(old, new):
    global SRC
    if SRC.count(old) != 1:
        raise SystemExit("pdh_options_v2.py has changed, V2H cannot patch this line: " + old[:70])
    SRC = SRC.replace(old, new)


sub('TAG, CAPITAL, MAX_OPEN, DAILY_TARGET = "pdh1l2", 100000, 3, 3000', 'TAG, CAPITAL, MAX_OPEN, DAILY_TARGET = "pdh1l2h", 100000, 3, 3000')
sub('"5L", "pdh_opt2", 500000, 20, 0', '"5L", "pdh_opt2h", 500000, 20, 0')
sub('f"PDH Opt v2 {VARIANT}: "', 'f"PDH Opt v2 HUNT {VARIANT}: "')
sub('"sector_chg", "nifty", "iv_base", "iv_now", "decision", "reason"],',
    '"sector_chg", "nifty", "iv_base", "iv_now", "decision", "reason", "kind", "open15"],')

sub("IV_SNAPSHOT_UNTIL = dt.time(9, 45)\n", '''IV_SNAPSHOT_UNTIL = dt.time(9, 45)

# ---------- V2 HUNT RULES ----------
H_TOL = 0.0025                    # pull-back counts when the candle comes back within 0.25% of the level
H_PIERCE = 0.0005                 # a hunt candle pokes 0.05% through the level ...
H_WICK = 0.5                      # ... has a wick of at least half its range ...
H_FAIL = 0.0015                   # a close 0.15% back through the level = failed
H_CONFIRM_WINDOW = 6              # the 2 confirming candles must come within 6 candles of the retest candle
H_TIMEOUT = 60                    # minutes to wait for a pull-back
H_CHASE = 0.01                    # no entry if the close is already 1% beyond the level
SPIKE = 0.007                     # first-15-minute spike size that gets flagged (0.7%)
ARMED = {}                        # stock -> armed signal
LAST_KIND = {}                    # stock -> HUNT / PULLBACK for the trade label


def _beyond(x, lvl, s):
    return (x / lvl - 1) * s


def hunt_eval(rows, st, b):
    """rows: 5-min candles [(start,o,h,l,c,v)], b: end of the latest finished candle. -> (WAIT|GO|FAIL|EXPIRE, text)"""
    s = 1 if st["side"] == "CE" else -1
    lvl = st["level"]
    five = dt.timedelta(minutes=5)
    after = [r for r in rows if r[0] > st["t0"] and r[0] + five <= b]
    ri, streak = None, 0
    for i, r in enumerate(after):
        o, h, l, c = r[1], r[2], r[3], r[4]
        if _beyond(c, lvl, s) < -H_FAIL:
            return "FAIL", "CLOSED BACK THROUGH THE LEVEL"
        adverse = l if s > 0 else h
        if ri is None:
            if _beyond(adverse, lvl, s) <= H_TOL:
                ri = i
                rng = h - l
                wick = (min(o, c) - l) if s > 0 else (h - max(o, c))
                hunt = (_beyond(adverse, lvl, s) < -H_PIERCE and rng > 0 and wick / rng >= H_WICK
                        and _beyond(c, lvl, s) >= 0)
                st["kind"] = "HUNT" if hunt else "PULLBACK"
            continue
        if i - ri > H_CONFIRM_WINDOW:
            return "EXPIRE", "NO 2-CANDLE CONFIRMATION"
        good = _beyond(c, lvl, s) >= 0 and ((c > o) if s > 0 else (c < o))
        streak = streak + 1 if good else 0
        if streak >= 2:
            if _beyond(c, lvl, s) > H_CHASE:
                return "EXPIRE", "RAN AWAY FROM THE LEVEL"
            if i == len(after) - 1:
                return "GO", st["kind"]
            return "EXPIRE", "CONFIRMED EARLIER, NOT TAKEN"
    if ri is None and (b - st["t0"]).total_seconds() > H_TIMEOUT * 60:
        return "EXPIRE", "NO PULL-BACK IN 60 MIN"
    return "WAIT", ""


def open15_flag(rows, b):
    d = [r for r in rows if r[0].date() == b.date() and dt.time(9, 15) <= r[0].time() < dt.time(9, 30)]
    if len(d) < 3:
        return ""
    o0, hi, lo, c3 = d[0][1], max(r[2] for r in d), min(r[3] for r in d), d[-1][4]
    if (hi - o0) / o0 >= SPIKE and c3 <= hi - 0.5 * (hi - o0):
        return "SPIKE UP, REVERSED"
    if (o0 - lo) / o0 >= SPIKE and c3 >= lo + 0.5 * (o0 - lo):
        return "SPIKE DOWN, REVERSED"
    return ""


def hunt_wrap(s, rows, b, decision, reason, side, level, close, ratio):
    """V2 says OK -> arm instead of buying. An armed stock is judged on the candles after the signal."""
    st = ARMED.get(s)
    if st:
        res, why = hunt_eval(rows, st, b)
        if res == "WAIT":
            return "NONE", "", None, 0.0, close, 0.0
        ARMED.pop(s, None)
        if res == "GO":
            LAST_KIND[s] = why
            return "OK", "OK", st["side"], st["level"], close, st["ratio"]
        return "SKIP", why, st["side"], st["level"], close, st["ratio"]
    if decision == "OK":
        ARMED[s] = dict(side=side, level=level, t0=b - dt.timedelta(minutes=5), ratio=ratio, kind="PULLBACK")
        return "SKIP", "ARMED, WAITING FOR PULL-BACK", side, level, close, ratio
    return decision, reason, side, level, close, ratio
''')

sub("        if pdh * 0.998 <= spot <= pdh * (1 + CAND_UP) or pdl * (1 - CAND_UP) <= spot <= pdl * 1.002:",
    "        if s in ARMED or pdh * 0.998 <= spot <= pdh * (1 + CAND_UP) or pdl * (1 - CAND_UP) <= spot <= pdl * 1.002:")
sub('''        decision, reason, side, level, close, ratio = check_signal(rows, lv[s], b, book.entries_today(s) > 0)
        if decision == "NONE":
            continue
''', '''        decision, reason, side, level, close, ratio = check_signal(rows, lv[s], b, book.entries_today(s) > 0)
        decision, reason, side, level, close, ratio = hunt_wrap(s, rows, b, decision, reason, side, level, close, ratio)
        if decision == "NONE":
            continue
''')
sub('nifty="", iv_base="", iv_now="", decision="SKIP", reason=reason)',
    'nifty="", iv_base="", iv_now="", decision="SKIP", reason=reason,\n                   kind=LAST_KIND.get(s, "") if decision == "OK" else "", open15=open15_flag(rows, b))')
sub('setup=("PDH BREAK" if side == "CE" else "PDL BREAK") + (" RE" if self.entries_today(stock) else ""),',
    'setup=("PDH " if side == "CE" else "PDL ") + LAST_KIND.get(stock, "BREAK") + (" RE" if self.entries_today(stock) else ""),')
sub('log("Options watcher started")', 'log("PDH Options V2 HUNT (shadow) watcher started")')
sub('CAND_DELAY = 14 if VARIANT == "1L" else 8', 'CAND_DELAY = 24 if VARIANT == "1L" else 20')

exec(compile(SRC, "pdh_options_v2h_generated", "exec"), {"__name__": "__main__", "__file__": __file__})

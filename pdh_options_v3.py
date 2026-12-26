"""PDH Options V3 - SHADOW COPY beside the live PDH Options (pdh_options.py).
It builds itself from pdh_options.py at start-up (so V1 fixes carry over) and changes only the entry rules:
  before 10:15   : enter on the break, exactly as V1
  10:15 - 12:15  : enter only after a RETEST of PDH / PDL (break, move away, pull back to the level, bounce)
  12:15 - 14:00  : same retest rule, but the level is the DAY's high / low so far (and never below PDH / PDL)
  no entries after 14:00, one trade per stock per day (as V1)
  LOCK_AT        : once the option is up this much, the stop moves to the entry price (0 = off)
Own files: pdh_opt3_*.csv. Tick based: the day high / low is seen from about 9:20 only."""
import sys

SRC = open("pdh_options.py").read()


def sub(old, new):
    global SRC
    if SRC.count(old) != 1:
        raise SystemExit("pdh_options.py has changed, V3 cannot patch this line: " + old[:70])
    SRC = SRC.replace(old, new)


SRC = SRC.replace("pdh_opt_", "pdh_opt3_")                      # own files (positions, trades, pending, account, levels, shadow)
if 'DayTarget("pdh_opt"' in SRC:                                 # daily target: V3 keeps its own halt and target files
    SRC = SRC.replace('DayTarget("pdh_opt"', 'DayTarget("pdh_opt3"')

sub("SQUARE_OFF = dt.time(15, 15)\n", '''SQUARE_OFF = dt.time(15, 15)

# ---------- V3 RULES ----------
CHASE_UNTIL = dt.time(10, 15)     # before this: enter on the break like V1
RETEST_UNTIL = dt.time(12, 15)    # until this: retest of PDH / PDL only; after it: retest of the day high / low
FIRM = 0.0015                     # a break counts when price is 0.15% beyond the level
AWAY = 0.004                      # ... and it must then move 0.4% away from the level
RETEST_TOL = 0.0025               # pull-back counts when price comes back within 0.25% of the level
FAIL = 0.0015                     # price 0.15% back through the level = failed break (dead for this window)
RESUME = 0.001                    # bounce of 0.10% off the pull-back low = retest confirmed
RT_CHASE = 0.005                  # no entry if price is already more than 0.5% beyond the level
LOCK_AT = 0.05                    # option up 5% -> stop to entry (0 = off)
STATE = {}                        # (stock, side) -> retest state
TAGS = {}                         # stock -> setup label for the trade
DAYHL = {}                        # stock -> [day high, day low] seen by this job
FROZEN = {}                       # stock -> (level for calls, level for puts) fixed at 12:15


def retest_step(k, lvl, x):
    """x = how far beyond the level price is (fraction, + beyond / - back through). True when the retest is confirmed."""
    st = STATE.get(k)
    if st is None or st["lvl"] != lvl:
        st = STATE[k] = dict(lvl=lvl, stage="idle", peak=0.0, pl=0.0)
    g = st["stage"]
    if g in ("failed", "done"):
        return False
    if g == "idle":
        if x >= FIRM:
            st["stage"], st["peak"] = "broken", x
        return False
    if x < -FAIL:
        st["stage"] = "failed"
        return False
    if g == "broken":
        st["peak"] = max(st["peak"], x)
        if st["peak"] >= AWAY:
            st["stage"] = "away"
        return False
    if g == "away":
        if x <= RETEST_TOL:
            st["stage"], st["pl"] = "pulled", x
        return False
    if g == "pulled":
        st["pl"] = min(st["pl"], x)
        if x > RT_CHASE:
            st["stage"] = "away"
            return False
        if x >= max(st["pl"] + RESUME, FIRM):
            st["stage"] = "done"
            return True
    return False


def v3_gate(s, spot, t, hl, v1_side):
    """hl = (PDH, PDL). Returns CE / PE / None for this stock now."""
    d = DAYHL.setdefault(s, [spot, spot])
    late = t >= RETEST_UNTIL
    if late:
        if s not in FROZEN:                                  # day high / low up to 12:15, never inside PDH / PDL
            FROZEN[s] = (max(hl[0], d[0]), min(hl[1], d[1]))
        hi, lo = FROZEN[s]
    else:
        hi, lo = hl
    d[0], d[1] = max(d[0], spot), min(d[1], spot)
    ce = retest_step((s, "CE", int(late)), hi, spot / hi - 1)
    pe = retest_step((s, "PE", int(late)), lo, 1 - spot / lo)
    if t < CHASE_UNTIL:
        TAGS.pop(s, None)
        return v1_side
    if ce:
        TAGS[s] = "DAYHIGH RETEST" if late else "PDH RETEST"
        return "CE"
    if pe:
        TAGS[s] = "DAYLOW RETEST" if late else "PDL RETEST"
        return "PE"
    return None
''')
sub("LAST_ENTRY = dt.time(14, 45)", "LAST_ENTRY = dt.time(14, 0)")
sub('setup="PDH BREAK" if opt["side"] == "CE" else "PDL BREAK",',
    'setup=TAGS.get(stock, "PDH BREAK" if opt["side"] == "CE" else "PDL BREAK"),')
sub('''        p["worst"] = min(p["worst"], price)
        reason = None
''', '''        p["worst"] = min(p["worst"], price)
        if LOCK_AT and p["best"] >= p["fill"] * (1 + LOCK_AT) and p["sl"] < p["fill"]:
            p["sl"] = p["fill"]
            log(f"{p['symbol']} up {LOCK_AT * 100:.0f}%, stop moved to entry")
        reason = None
''')
sub('reason = "TRAIL STOP" if p["sl"] > p["fill"] else "STOP LOSS"',
    'reason = "TRAIL STOP" if p["sl"] > p["fill"] else ("LOCK EXIT" if p["sl"] >= p["fill"] else "STOP LOSS")')
sub('''            if not CONFIRM_ON:
                pass
''', '''            side = v3_gate(s, spot, t, (high, low), side)
            if not CONFIRM_ON:
                pass
''')
sub('log("Options watcher started")', 'log("PDH Options V3 (shadow) watcher started")')

exec(compile(SRC, "pdh_options_v3_generated", "exec"), {"__name__": "__main__", "__file__": __file__})

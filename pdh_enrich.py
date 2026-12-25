"""PDH Options study: same tests as the CPR study, with PDH/PDL as the level.
Reuses cpr_enrich.py. Reads the four PDH trade files, writes pdh_enrich_trades.csv and pdh_enrich_summary.txt."""
import cpr_enrich as ce

NAMES = ["PDHopt", "PDHopt2", "PDH1L", "PDH1L2"]
ce.FILES = {"PDHopt": "pdh_opt_trades.csv", "PDHopt2": "pdh_opt2_trades.csv",
            "PDH1L": "pdh1l_trades.csv", "PDH1L2": "pdh1l2_trades.csv"}
ce.OUT_CSV, ce.OUT_TXT = "pdh_enrich_trades.csv", "pdh_enrich_summary.txt"


def pdh_level(s, lv):
    return lv["pdh"] if s > 0 else lv["pdl"]


ce.up_level = pdh_level
_orig = ce.report


def report(rows, day_res):
    out = ["PDH study: level = PDH (calls) / PDL (puts). 'beyond all four' = also daily CPR, weekly CPR and R1/S1.",
           "'since first full break' and 'retest before entry' are measured against PDH/PDL only.", ""]
    for name in NAMES:
        rs = [dict(r, ver="V1") for r in rows if r["ver"] == name]
        if not rs:
            continue
        head = _orig(rs, day_res).split("PART 3")[0].split("=== V2")[0]
        out.append(head.replace("=== V1", "=== " + name, 1))
    out.append("PART 3" + _orig([], day_res).split("PART 3")[1])
    return "\n".join(out)


ce.report = report

if __name__ == "__main__":
    ce.main()

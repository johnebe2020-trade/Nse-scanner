"""Archive and reset the INTRADAY and OPTIONS paper strategies (run by archive_reset.yml).
Needs CONFIRM=RESET. DRY_RUN=true only prints what would happen.
Swing strategies (EMA50, EMA44, VCP, daily ones), rank data and study outputs are NOT touched."""
import os, sys, csv, shutil, datetime as dt
from zoneinfo import ZoneInfo

PREFIXES = ["pdh", "pdh_opt", "pdh1l", "mcx_opt", "orb", "paper_so", "cpr", "mcx_st",
            "pdh2", "pdh_opt2", "pdh1l2", "cpr2", "pdh_opt3", "pdh_opt2h",
            "orb2", "rank_a", "rank_b", "rank_c", "nopt"]
SUFFIXES = ["positions", "trades", "pending", "account", "signals", "iv", "shadow", "target"]
EXTRA_DELETE = ["pdh1l_halt.txt", "pdh1l2_halt.txt", "pdh_opt_halt.txt", "pdh_opt3_halt.txt", "cpr_halt.txt", "cpr2_halt.txt"]


def main():
    if os.getenv("CONFIRM", "").strip() != "RESET":
        print("Type RESET in the confirm box to run this. Nothing was changed.")
        sys.exit(1)
    dry = os.getenv("DRY_RUN", "").lower() == "true"
    today = dt.datetime.now(ZoneInfo("Asia/Kolkata")).date()
    arch = f"archive/week_{today}"
    n = 2
    while os.path.exists(arch):          # never overwrite an earlier archive of the same day
        arch = f"archive/week_{today}_{n}"
        n += 1
    files = [f"{p}_{s}.csv" for p in PREFIXES for s in SUFFIXES if os.path.exists(f"{p}_{s}.csv")]
    if not files:
        print("No strategy files found. Nothing to do.")
        return
    lines = [f"Archive of {today}", ""]
    for p in PREFIXES:
        tf = f"{p}_trades.csv"
        if not os.path.exists(tf):
            continue
        try:
            rows = list(csv.DictReader(open(tf, newline="")))
            net = sum(float(r.get("net_pnl") or 0) for r in rows)
            wins = sum(1 for r in rows if float(r.get("net_pnl") or 0) > 0)
            lines.append(f"{p:10s} trades {len(rows):4d}  wins {wins:4d}  net Rs {net:,.0f}")
        except Exception as e:
            lines.append(f"{p:10s} could not summarise ({e})")
    print("\n".join(lines))
    print(f"\n{'WOULD archive' if dry else 'Archiving'} {len(files)} files to {arch}/ and reset them")
    if dry:
        for f in files:
            print("  ", f)
        return
    os.makedirs(arch, exist_ok=True)
    open(f"{arch}/summary.txt", "w").write("\n".join(lines) + "\n")
    for f in files:
        shutil.copy2(f, f"{arch}/{f}")
        with open(f, newline="") as src:
            header = src.readline()
        with open(f, "w", newline="") as dst:
            dst.write(header)
    for f in EXTRA_DELETE:
        if os.path.exists(f):
            shutil.copy2(f, f"{arch}/{f}")
            os.remove(f)
    print("Done.")


if __name__ == "__main__":
    main()

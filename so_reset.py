"""Stock Options paper: archive the current run, then start fresh (PAPER only).
Usage: python so_reset.py RESET
 - copies paper_so_*.csv to archive/so_v1_<date>/
 - rewrites paper_so_trades / positions / pending as empty files
 - writes paper_so_account.csv with one starting row (cash = CAPITAL)
Needs so_paper.py in the same folder (uses its column lists and CAPITAL)."""
import os, shutil, sys
from datetime import datetime, timedelta, timezone
import pandas as pd
import so_paper as s

if len(sys.argv) < 2 or sys.argv[1] != "RESET":
    sys.exit("Safety stop: run as  python so_reset.py RESET")

ist = datetime.now(timezone.utc) + timedelta(hours=5, minutes=30)
today = f"{ist:%Y-%m-%d}"
files = [s.ACC_FILE, s.TRD_FILE, s.POS_FILE, s.PEN_FILE]
dest = f"archive/so_v1_{today}"
os.makedirs(dest, exist_ok=True)
kept = [f for f in files if os.path.exists(f)]
for f in kept:
    shutil.copy2(f, os.path.join(dest, f))
print(f"archived {len(kept)} files to {dest}")

pd.DataFrame(columns=s.TRD_COLS).to_csv(s.TRD_FILE, index=False)
pd.DataFrame(columns=s.POS_COLS).to_csv(s.POS_FILE, index=False)
pd.DataFrame(columns=["symbol", "setup", "entry", "sl", "t1", "t2", "qty"]).to_csv(s.PEN_FILE, index=False)
row = {"date": today, "cash": s.CAPITAL, "invested_at_cost": 0, "open_positions": 0,
       "market_value": 0, "equity": s.CAPITAL, "realized_pnl_total": 0,
       "closed_trades": 0, "pending_orders": 0}
pd.DataFrame([row], columns=s.ACC_COLS).to_csv(s.ACC_FILE, index=False)
print(f"reset done: capital Rs {s.CAPITAL:,.0f}, all positions and trades cleared")

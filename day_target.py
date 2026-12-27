"""Daily target for the paper strategies (shared helper, one file for all).
  target : when the day's net (closed trades + open trades marked to the market, after costs) reaches this,
           the strategy takes NO NEW ENTRIES for the rest of the day. Open trades keep running.
  watch  : more levels (for example 8000) that are only LOGGED to <prefix>_target.csv. Nothing is blocked.
Files: <prefix>_halt.txt (date of the day that was halted, so a restart or the afternoon job keeps it)
       <prefix>_target.csv (one row each time a level is first crossed, and a LAST row per day with the peak)."""
import os, csv, datetime as dt


class DayTarget:
    COLS = ["date", "level", "kind", "time", "net", "peak", "open_positions", "closed_today"]

    def __init__(self, prefix, target, watch=(), slip=0.003, charges=60, now=None, log=print):
        self.target, self.watch, self.slip, self.charges = target, tuple(watch), slip, charges
        self._now = now or (lambda: dt.datetime.now())
        self.log = log
        self.halt_file, self.csv_file = f"{prefix}_halt.txt", f"{prefix}_target.csv"
        self.peak = 0.0
        self.rows = []
        if os.path.exists(self.csv_file):
            try:
                with open(self.csv_file) as f:
                    self.rows = list(csv.DictReader(f))
            except Exception:
                self.rows = []
        today = str(self._now().date())
        self.halted = False
        try:
            self.halted = open(self.halt_file).read().strip() == today
        except Exception:
            pass
        self.seen = {r["level"] for r in self.rows if r["date"] == today and r["kind"] in ("HALT", "LOG")}
        for r in self.rows:
            if r["date"] == today and r.get("peak"):
                self.peak = max(self.peak, float(r["peak"]))

    def files(self):
        return [self.halt_file, self.csv_file]

    def day_net(self, book):
        d = str(self._now().date())
        closed = sum(float(t["net_pnl"]) for t in book.trades if t["exit_date"] == d)
        openp = sum((float(p["ltp"]) * (1 - self.slip) - float(p["fill"])) * float(p["qty"]) - self.charges for p in book.pos)
        return closed + openp

    def _row(self, level, kind, net, book):
        d = str(self._now().date())
        return dict(date=d, level=level, kind=kind, time=f"{self._now():%H:%M:%S}", net=round(net), peak=round(self.peak),
                    open_positions=len(book.pos), closed_today=sum(1 for t in book.trades if t["exit_date"] == d))

    def _save(self):
        with open(self.csv_file, "w", newline="") as f:
            w = csv.DictWriter(f, self.COLS, extrasaction="ignore")
            w.writeheader()
            w.writerows(self.rows)

    def update(self, book):
        """Call once per pass. Returns True when something new happened (so the caller can sync)."""
        net = self.day_net(book)
        self.peak = max(self.peak, net)
        changed = False
        for level, kind in [(self.target, "HALT")] + [(w, "LOG") for w in self.watch]:
            key = str(level)
            if net >= level and key not in self.seen:
                self.seen.add(key)
                self.rows.append(self._row(level, kind, net, book))
                changed = True
                if kind == "HALT":
                    self.halted = True
                    try:
                        with open(self.halt_file, "w") as f:
                            f.write(str(self._now().date()))
                    except Exception:
                        pass
                    self.log(f"DAILY TARGET Rs {level} reached (net about Rs {net:.0f}). No new entries today; "
                             f"{len(book.pos)} open trade(s) keep running.")
                else:
                    self.log(f"Level Rs {level} reached (net about Rs {net:.0f}). Only logged, trading continues.")
        if changed:
            self._save()
        return changed

    def finish(self, book):
        """Call when the job ends: one LAST row per day with the final net and the peak."""
        d = str(self._now().date())
        net = self.day_net(book)
        self.peak = max(self.peak, net)
        self.rows = [r for r in self.rows if not (r["date"] == d and r["kind"] == "LAST")]
        self.rows.append(self._row("", "LAST", net, book))
        self._save()

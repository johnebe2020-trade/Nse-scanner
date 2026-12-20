"""Starts the workflows listed in start_jobs.json for 'morning' or 'evening' one by one.
A workflow that is already running (or queued) is skipped, a missing one is reported and skipped."""
import json, os, subprocess, sys, time


def gh(*args):
    r = subprocess.run(["gh", *args], capture_output=True, text=True)
    return r.returncode, (r.stdout + r.stderr).strip()


def main():
    which = sys.argv[1]
    jobs = json.load(open("start_jobs.json"))[which]
    started, skipped, failed = [], [], []
    for i, j in enumerate(jobs):
        wf = j["workflow"]
        busy = False
        for st in ("in_progress", "queued"):
            rc, out = gh("run", "list", "--workflow", wf, "--status", st, "--json", "databaseId", "-q", "length")
            if rc == 0 and out.strip() not in ("", "0"):
                busy = True
        if busy:
            print(f"SKIP   {wf}: already running", flush=True)
            skipped.append(wf)
            continue
        rc, out = gh("workflow", "run", wf)
        if rc == 0:
            print(f"START  {wf}", flush=True)
            started.append(wf)
        else:
            print(f"FAILED {wf}: {out}", flush=True)
            failed.append(wf)
        if i < len(jobs) - 1 and j.get("gap", 0) > 0:
            time.sleep(j["gap"])
    print(f"\n{which}: started {len(started)}, skipped {len(skipped)}, failed {len(failed)}")
    if failed:
        sys.exit(1)


if __name__ == "__main__":
    main()

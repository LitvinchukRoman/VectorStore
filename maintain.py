#!/usr/bin/env python3
"""
`vs maintain` — keeps the store fresh without anyone thinking about it.

A LaunchAgent starts it every hour (`vs maintain install`). It looks at
.state.json, runs only the jobs that are due and records the result:

  sync      every 3 h    re-index changed files of all code repos
  backup    every 20 h   notes -> iCloud Drive
  impact    weekly       usage metrics -> metrics/history.jsonl
  docs      weekly       pull upstream docs mirrors and re-index them
  compact   monthly      gzip old query logs

A failed job is retried on the next hourly run; the error goes to `vs log errors`.
If Qdrant is down nothing runs (it is started by `vs up` / `vs autostart`).

  vs maintain                run what is due
  vs maintain --force sync   run one job now
  vs maintain --dry-run      show what is due
"""
from __future__ import annotations

import argparse
import fcntl
import os
import subprocess
import sys
import time

from vslog import HERE, LOG_DIR, compact_query_logs, get_state, log_error, log_event, set_state

HOUR = 3600
PY = sys.executable


def sh(*cmd: str, timeout: int, **extra_env: str) -> None:
    env = {**os.environ, "VS_VIA": os.environ.get("VS_VIA", "maintain"), **extra_env}
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env, cwd=HERE)
    if r.returncode:
        tail = (r.stderr.strip() or r.stdout.strip())[-600:]
        raise RuntimeError(f"{os.path.basename(cmd[-1])} exited with {r.returncode}: {tail}")


JOBS = {
    "sync": (3 * HOUR, lambda: sh(str(HERE / "sync_code.sh"), timeout=2 * HOUR)),
    "backup": (20 * HOUR, lambda: sh(PY, str(HERE / "backup.py"), "backup", "--quiet", timeout=600)),
    "impact": (7 * 24 * HOUR, lambda: sh(PY, str(HERE / "impact.py"), timeout=900)),
    "docs": (7 * 24 * HOUR, lambda: sh(str(HERE / "docs" / "refresh.sh"), timeout=3 * HOUR,
                                       DOCS_RESUME_HOURS="144")),
    "compact": (30 * 24 * HOUR, compact_query_logs),
}


def due(state: dict, now: float) -> list[str]:
    return [j for j, (every, _) in JOBS.items() if now - (state.get(f"job:{j}") or 0) >= every]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--force", choices=list(JOBS), action="append", help="run this job now")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()

    jobs = a.force or due(get_state(), time.time())
    if a.dry_run:
        print("due:", ", ".join(jobs) or "nothing")
        return 0

    LOG_DIR.mkdir(parents=True, exist_ok=True)
    lock = open(LOG_DIR / ".maintain.lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("another `vs maintain` is running")
        return 0

    set_state(maintain_ts=time.time())
    from vstore import qdrant_alive
    if not qdrant_alive():
        print("Qdrant is down, nothing to do")
        return 0

    failed = 0
    for j in jobs:
        t0 = time.time()
        try:
            JOBS[j][1]()
            set_state(**{f"job:{j}": time.time()})
            log_event("maintain", job=j, secs=round(time.time() - t0, 1))
            print(f"✓ {j} ({time.time() - t0:.0f}s)")
        except Exception as e:  # noqa: BLE001 — one broken job must not stop the others
            failed += 1
            log_error(f"maintain.{j}", e, secs=round(time.time() - t0, 1))
            print(f"✗ {j}: {e}", file=sys.stderr)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""
One-off migration: give every old note a date and a status. Payload only,
vectors are not touched. Notes written after the upgrade already have dates.

Where a date comes from (first match wins, stored in `date_source`):
  chat    the chat in which the note was written (its text matches a qdrant_store
          call), dated by the last <timestamp> the chat showed before that call
  text    the latest YYYY-MM-DD in the note's source label or text
  —       nothing found: `created_at` stays empty and search shows "unknown"

Usage:
  python migrate_dates.py            dry run: report only
  python migrate_dates.py --apply
"""
from __future__ import annotations

import argparse
import collections
import datetime as dt
import json
import re
from pathlib import Path

from impact import CHATS, as_dict
from vslog import log_event
from vstore import iter_batches, iter_notes, qdrant, require_qdrant

STAMP = re.compile(r"<timestamp>\w+, (\w{3} \d{1,2}, \d{4})")
ISO = re.compile(r"20\d\d-[01]\d-[0-3]\d")
SHELL_NOTE = re.compile(r"""vs\s+note\s+(?:"((?:[^"\\]|\\.)*)"|'([^']*)')""", re.S)


def key(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()[:120]


def dates_from_chats() -> dict[str, str]:
    """{note text key: ISO date of the first time it was stored}"""
    found: dict[str, str] = {}
    for f in CHATS.glob("*/agent-transcripts/**/*.jsonl"):
        day = None
        for line in open(f, encoding="utf-8", errors="ignore"):
            try:
                content = (json.loads(line).get("message") or {}).get("content")
            except Exception:
                continue
            for b in ([{"text": content}] if isinstance(content, str) else content or []):
                if isinstance(b, str):
                    b = {"text": b}
                m = STAMP.findall(b.get("text") or "")
                if m:
                    day = dt.datetime.strptime(m[-1], "%b %d, %Y").date().isoformat()
                inp = as_dict(b.get("input"))
                if not day or not inp:
                    continue
                args = as_dict(inp.get("arguments")) or inp
                texts = []
                # Any tool call with `content`: a match against real note text decides.
                if args.get("content"):
                    texts.append(args["content"])
                texts += [a or c for a, c in SHELL_NOTE.findall(str(inp.get("command") or ""))]
                for t in texts:
                    k = key(str(t))
                    if k and (k not in found or day < found[k]):
                        found[k] = day
    return found


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--collection", default="knowledge")
    ap.add_argument("--apply", action="store_true")
    a = ap.parse_args()
    require_qdrant("migrate_dates")

    chat_dates = dates_from_chats()
    today = dt.date.today().isoformat()
    plan: dict[tuple, list[int]] = collections.defaultdict(list)
    how, months, unknown = collections.Counter(), collections.Counter(), []
    for pid, p in iter_notes(a.collection):
        if p.get("created_at") or p.get("path"):
            how["already dated"] += 1
            continue
        day, src = chat_dates.get(key(p.get("text", ""))), "chat"
        if not day:
            iso = [d for d in ISO.findall(f"{p.get('source')} {p.get('text', '')}") if d <= today]
            day, src = (max(iso), "text") if iso else (None, None)
        how[src or "unknown"] += 1
        if day:
            months[day[:7]] += 1
        else:
            unknown.append((pid, p.get("source"), p.get("text", "")[:80]))
        plan[(day, src, p.get("status") or "active")].append(pid)

    print("source of the date:", dict(how))
    print("by month:", dict(sorted(months.items())))
    for u in unknown:
        print("  undated:", *u)
    if not a.apply:
        print("\ndry run — nothing written. Re-run with --apply")
        return 0

    n = 0
    for (day, src, status), ids in plan.items():
        payload = {"status": status}
        if day:
            payload |= {"created_at": day, "updated_at": day, "date_source": src}
        for batch in iter_batches(ids, 256):
            qdrant.set_payload(a.collection, payload=payload, points=batch, wait=True)
            n += len(batch)
    print(f"✓ {n} notes updated")
    log_event("maintain", op="migrate_dates", updated=n, **{k.replace(" ", "_"): v for k, v in how.items()})
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

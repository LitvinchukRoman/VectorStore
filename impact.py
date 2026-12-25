#!/usr/bin/env python3
"""
`vs impact` — does the agent actually use what the store returns?

Passive: reads Cursor chat transcripts, the query log and the notes. Makes no
API calls, runs no agents, costs nothing.

How "used" is decided. Every note gets a set of rare identifiers (host names,
ids, paths, versions: tokens found in at most 2 note sources). A search counts
as used when such an identifier from the returned notes shows up in what the
agent writes or runs within the next 25 steps, was NOT in the chat before the
search, and the note was not written in that same chat. The same test against
random notes ("random") shows how often this happens by pure chance.

It is an indirect signal: it proves that found facts are picked up, not that the
work got faster. A search that only confirmed something counts as unused.

Usage:
  vs impact                 last 8 weeks + record the last 28 days in metrics/history.jsonl
  vs impact --weeks 12      longer trend
  vs impact --samples 10    show example searches where a note was used
"""
from __future__ import annotations

import argparse
import collections
import datetime as dt
import json
import random
import re
import time
from pathlib import Path

from vslog import append_metric, log_event, read_events, read_queries, set_state

CHATS = Path.home() / ".cursor" / "projects"
NEXT_STEPS = 25   # how far after the search we look
TOP = 3           # hits considered per search (older log lines only have 3)
TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_\-./:]{8,}[A-Za-z0-9]")
WEAK_SCORE = 0.0  # reranker score of the best hit below this = nothing relevant found


def tokens(text: str) -> set[str]:
    return {t for t in TOKEN.findall(text)
            if re.search(r"[\d_\-./]", t) and not t.startswith("cursor-chat")}


def as_dict(v) -> dict:
    if isinstance(v, str):
        try:
            v = json.loads(v)
        except Exception:
            return {}
    return v if isinstance(v, dict) else {}


def chat_blocks(path: Path) -> list[tuple[str, str, dict]]:
    """[(role, text, tool_input)] in order. Content may be a string or blocks."""
    out = []
    with open(path, encoding="utf-8", errors="ignore") as f:
        for line in f:
            try:
                o = json.loads(line)
            except Exception:
                continue
            c = (o.get("message") or {}).get("content")
            for b in ([{"text": c}] if isinstance(c, str) else c or []):
                if isinstance(b, str):
                    b = {"text": b}
                inp = as_dict(b.get("input"))
                out.append((o.get("role") or "", b.get("text") or json.dumps(inp, ensure_ascii=False), inp))
    return out


def week(ts: float) -> str:
    y, w, _ = dt.date.fromtimestamp(ts).isocalendar()
    return f"{y}-W{w:02d}"


def analyse(notes: dict[int, dict], queries: list[dict]) -> list[dict]:
    """One record per checked `knowledge` search found in the chats."""
    rng = random.Random(7)
    by_src: dict[str, set[str]] = collections.defaultdict(set)
    for p in notes.values():
        by_src[p.get("source") or ""] |= tokens(p.get("text", ""))
    df = collections.Counter(t for ts in by_src.values() for t in ts)
    rare = {s: {t for t in ts if df[t] <= 2} for s, ts in by_src.items()}
    pool = [s for s, ts in rare.items() if ts and s not in ("", "cursor")]

    log: dict[str, list[dict]] = collections.defaultdict(list)
    for r in queries:
        if r.get("collection") == "knowledge" and r.get("via") == "mcp":
            log[r.get("q", "")].append(r)

    recs = []
    for f in CHATS.glob("*/agent-transcripts/**/*.jsonl"):
        if "subagents" in f.parts:
            continue
        blocks = chat_blocks(f)
        if not any("qdrant_find" in t for _, t, _ in blocks):
            continue
        written = " ".join(t for _, t, _ in blocks if "qdrant_store" in t)
        mtime = f.stat().st_mtime
        for i, (_, text, inp) in enumerate(blocks):
            if "qdrant_find" not in text or not inp:
                continue
            a = as_dict(inp.get("arguments")) or inp
            if (a.get("collection") or "knowledge") != "knowledge":
                continue
            hits = [r for r in log.get(a.get("query") or "", []) if r["ts"] <= mtime + 60]
            if not hits:
                continue
            r = hits[-1]
            srcs = []
            for h in (r.get("top") or [])[:TOP]:
                p = notes.get(int(h["id"])) if h.get("id") else None
                s = p.get("source") if p else h.get("loc")
                if rare.get(s) and s != "cursor" and s not in written:
                    srcs.append(s)
            if not srcs:
                continue
            before = " ".join(t for _, t, _ in blocks[:i + 1])
            after = " ".join(t for role, t, _ in blocks[i + 1:i + 1 + NEXT_STEPS] if role == "assistant")

            def picked(sources: list[str]) -> list[str]:
                return sorted({t for s in sources for t in rare[s] if t in after and t not in before})

            recs.append({"ts": r["ts"], "chat": f.stem, "q": a["query"], "sources": srcs,
                         "used": picked(srcs), "random": picked(rng.sample(pool, len(srcs)))})
    return recs


def summarise(recs: list[dict], queries: list[dict], events: list[dict], notes: dict[int, dict],
              since: float, until: float) -> dict:
    def within(ts: float) -> bool:
        return since <= ts < until

    rs = [r for r in recs if within(r["ts"])]
    qs = [q for q in queries if q.get("via") == "mcp" and within(q.get("ts", 0))]
    kq = [q for q in qs if q.get("collection") == "knowledge"]
    scored = [q for q in kq if q.get("top")]
    find = [e for e in events if e["kind"] == "find" and e.get("via") == "mcp" and within(e["ts"])]
    store = [e for e in events if e["kind"] == "store" and e.get("collection") == "knowledge"
             and within(e["ts"]) and e.get("op") != "retire"]
    chats: dict[str, bool] = {}
    for r in rs:
        chats[r["chat"]] = chats.get(r["chat"], False) or bool(r["used"])
    d0, d1 = (dt.date.fromtimestamp(x).isoformat() for x in (since, until))

    def pct(a: int, b: int) -> float | None:
        return round(100 * a / b, 1) if b else None

    waits = [q["ms"] for q in qs if q.get("ms")]
    return {
        "searches": len(qs), "knowledge_searches": len(kq), "checked": len(rs),
        "used_pct": pct(sum(bool(r["used"]) for r in rs), len(rs)),
        "placebo_pct": pct(sum(bool(r["random"]) for r in rs), len(rs)),
        "chats": len(chats), "chats_helped_pct": pct(sum(chats.values()), len(chats)),
        "empty_pct": pct(sum(not q.get("n") for q in kq), len(kq)),
        "weak_pct": pct(sum((q["top"][0].get("score") or 0) < WEAK_SCORE for q in scored), len(scored)),
        "stale_pct": pct(sum(bool(e.get("verify")) for e in find if e.get("collection") == "knowledge"),
                         sum(e.get("collection") == "knowledge" for e in find)),
        "notes_added": sum(d0 <= (p.get("created_at") or "") < d1 for p in notes.values()),
        "notes_rejected": sum(not e.get("ok") for e in store) if store else None,
        "notes_replaced": sum(d0 <= (p.get("superseded_at") or "") < d1 for p in notes.values()),
        "wait_min": round(sum(waits) / 60000, 1) if waits else None,
        "wait_p50_s": round(sorted(waits)[len(waits) // 2] / 1000, 1) if waits else None,
    }


COLS = [("searches", "searches"), ("checked", "checked"), ("used_pct", "used %"), ("placebo_pct", "random %"),
        ("chats", "chats"), ("chats_helped_pct", "helped %"), ("empty_pct", "empty %"), ("weak_pct", "weak %"),
        ("stale_pct", "stale %"), ("notes_added", "+notes"), ("notes_rejected", "rejected"),
        ("notes_replaced", "replaced"), ("wait_p50_s", "p50 s"), ("wait_min", "wait min")]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--weeks", type=int, default=8)
    ap.add_argument("--samples", type=int, default=0)
    ap.add_argument("--label", default=None, help="tag this run in the history (e.g. baseline)")
    ap.add_argument("--dump", default=None, help="write per-search records to a JSON file")
    args = ap.parse_args()

    from vstore import iter_notes, require_qdrant
    require_qdrant("vs impact")
    t0 = time.time()
    notes = dict(iter_notes("knowledge"))
    queries, events = read_queries(), read_events({"find", "store"})
    recs = analyse(notes, queries)
    if args.dump:
        Path(args.dump).write_text(json.dumps(recs, ensure_ascii=False))

    today = dt.date.today()
    monday = today - dt.timedelta(days=today.weekday())
    print(f"{'week':<10}" + "".join(f"{h:>10}" for _, h in COLS))
    for k in range(args.weeks - 1, -1, -1):
        d = monday - dt.timedelta(weeks=k)
        a = time.mktime(d.timetuple())
        s = summarise(recs, queries, events, notes, a, time.mktime((d + dt.timedelta(days=7)).timetuple()))
        if s["searches"]:
            print(f"{week(a):<10}" + "".join(f"{'-' if s[c] is None else s[c]:>10}" for c, _ in COLS))

    now = time.time()
    total = summarise(recs, queries, events, notes, 0, now + 1)
    month = summarise(recs, queries, events, notes, now - 28 * 86400, now + 1)
    # Only ids tell notes apart (many share a source), so count what the log can prove.
    seen_ids = {h["id"] for q in queries for h in q.get("top") or [] if h.get("id")}
    seen_src = {h.get("loc") for q in queries for h in q.get("top") or [] if not h.get("id")}
    active = {i: p for i, p in notes.items() if p.get("status") != "superseded"}
    never = sum(str(i) not in seen_ids and p.get("source") not in seen_src for i, p in active.items())

    print(f"\nall time: {total['checked']} searches checked, a returned note was used after {total['used_pct']}% "
          f"(random notes: {total['placebo_pct']}%)")
    print(f"          the store helped at least once in {total['chats_helped_pct']}% of {total['chats']} chats")
    print(f"28 days:  used {month['used_pct']}%, chats helped {month['chats_helped_pct']}%")
    print(f"notes never returned by any logged search: {never} of {len(active)}")

    if args.samples:
        used = [r for r in recs if r["used"]]
        for r in random.sample(used, min(args.samples, len(used))):
            print(f"\n  {time.strftime('%Y-%m-%d', time.localtime(r['ts']))}  {r['q']}\n"
                  f"    from {', '.join(r['sources'])}\n    used: {', '.join(r['used'][:6])}")

    append_metric("impact", label=args.label, window_days=28, **month, never_found=never, notes=len(active),
                  all_time={k: total[k] for k in ("checked", "used_pct", "placebo_pct", "chats", "chats_helped_pct")})
    log_event("impact", used_pct=month["used_pct"], placebo_pct=month["placebo_pct"],
              checked=month["checked"], secs=round(time.time() - t0, 1))
    set_state(impact_ts=time.time())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

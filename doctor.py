"""
`vs doctor` — one glance to know whether the store is healthy and what it did.

Sections: Qdrant, collections, notes, backup, code index freshness, search
latency, last errors, benchmarks, disk used by logs and backups.
`brief()` is the one-line version used by the sessionStart hook.
"""
from __future__ import annotations

import json
import subprocess
import time
from datetime import date
from pathlib import Path

from vslog import HERE, LOG_DIR, dir_size, get_state, read_events, read_metrics

# Collections expected once fully populated. Informational: doctor flags any
# that are absent so you know what still needs indexing.
EXPECTED_COLLECTIONS = {
    # code
    "infra", "gitops", "infra-ovh", "services-meta", "github-actions", "pdfguru-automation",
    # devops docs
    "docs-k8s", "docs-karpenter", "docs-terraform", "docs-aws", "docs-argocd",
    "docs-helm", "docs-github-actions", "docs-docker", "docs-observability",
    # dev-base docs
    "docs-algorithms", "docs-distributed", "docs-security",
    "docs-typescript", "docs-react", "docs-python",
    # memory
    "knowledge", "chats",
}
SIZE_LIMIT_MB = 100


def age(ts: float | None) -> str:
    if not ts:
        return "never"
    s = max(0, int(time.time() - ts))
    return f"{s // 60}m ago" if s < 3600 else f"{s // 3600}h ago" if s < 86400 else f"{s // 86400}d ago"


def pct(xs: list[float], q: float) -> float:
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(q * len(xs)))] if xs else 0.0


def backup_problems(st: dict) -> list[str]:
    out = []
    if time.time() - (st.get("backup_ts") or 0) > 2 * 86400:
        out.append(f"last backup {age(st.get('backup_ts'))} — run `vs backup`")
    if not st.get("backup_cloud"):
        out.append("backup is only on this Mac: iCloud Drive is off")
    elif st.get("backup_error"):
        out.append(f"backup error: {st['backup_error']}")
    return out


def recent_errors(days: float = 2) -> list[dict]:
    return [e for e in read_events(since=time.time() - days * 86400)
            if not e.get("ok", True)
            and e.get("kind") != "store"        # a rejected note is the quality gate at work
            and not e.get("cloud_error")]       # reported by backup_problems()


def brief() -> str:
    """Warnings for the agent's session start; empty when all is well."""
    warn = backup_problems(get_state())
    errs = recent_errors(1)
    if errs:
        warn.append(f"{len(errs)} error(s) in 24h, last: {errs[-1].get('where') or errs[-1].get('kind')} (`vs log errors`)")
    return "; ".join(warn)


def repos() -> list[dict]:
    """The repo list lives in sync_code.sh; ask it instead of keeping a copy."""
    out = subprocess.run([str(HERE / "sync_code.sh"), "--list"], capture_output=True, text=True).stdout
    res = []
    for line in out.splitlines():
        if line.count("|") < 2:
            continue
        path, coll, extra = line.split("|", 2)
        opts: dict[str, list[str]] = {}
        cur = None
        for w in extra.split():
            if w.startswith("--"):
                cur = opts.setdefault(w[2:], [])
            elif cur is not None:
                cur.append(w)
        res.append({"path": path, "collection": coll, **opts})
    return res


def run(as_json: bool = False) -> int:
    from vstore import qdrant  # imported late so brief() stays fast

    try:
        cols = sorted(c.name for c in qdrant.get_collections().collections)
    except Exception as e:  # noqa: BLE001
        print("Qdrant:  ✗ DOWN — run `vs up`")
        print(f"         ({type(e).__name__}: {str(e)[:100]})")
        return 1

    problems: list[str] = []
    st = get_state()
    print("Qdrant:  ✓ UP\n")
    print(f"{'COLLECTION':<24} {'POINTS':<10} STATUS")
    total = 0
    for n in cols:
        info = qdrant.get_collection(n)
        pts = info.points_count or 0
        total += pts
        print(f"{n:<24} {pts:<10} {info.status}")
        if not pts:
            problems.append(f"{n} is empty")
    print(f"total: {total} points across {len(cols)} collections")
    missing = sorted(EXPECTED_COLLECTIONS - set(cols))
    if missing:
        problems.append(f"expected but absent: {', '.join(missing)}")

    if "knowledge" in cols:
        from vstore import iter_notes
        notes = [p for _, p in iter_notes("knowledge")]
        sup = sum(p.get("status") == "superseded" for p in notes)
        dated = sorted(p["created_at"] for p in notes if p.get("created_at"))
        print(f"\nNOTES     {len(notes)} total, {len(notes) - sup} active, {sup} superseded, "
              f"{len(notes) - len(dated)} undated"
              + (f", newest {(date.today() - date.fromisoformat(dated[-1])).days}d old" if dated else ""))

    print(f"\nBACKUP    {age(st.get('backup_ts'))}, {st.get('backup_notes', '?')} notes, "
          f"iCloud: {'yes' if st.get('backup_cloud') else 'NO'}")
    problems += backup_problems(st)

    print("\nCODE INDEX")
    from load import pending
    for r in repos():
        src = Path(r["path"]).name
        rec = st.get(f"sync:{r['collection']}--{src}") or {}
        try:
            p = pending(Path(r["path"]), r["collection"], src, r.get("include", []), r.get("exclude", []))
            left = p["new"] + p["changed"] + p["deleted"]
            detail = f"{left} files not indexed (new {p['new']}, changed {p['changed']}, deleted {p['deleted']})" if left else "up to date"
        except Exception as e:  # noqa: BLE001
            left, detail = 0, f"check failed: {e}"
        print(f"  {r['collection']:<20} synced {age(rec.get('ts')):<10} {detail}")
        if left > 200:
            problems.append(f"{r['collection']}: {left} files not indexed — `vs sync-code {r['path']}`")
    maint = st.get("maintain_ts")
    print(f"  schedule: last `vs maintain` {age(maint)}")
    if not maint or time.time() - maint > 6 * 3600:
        problems.append("`vs maintain` is not running on schedule — `vs maintain install`")

    finds = [e for e in read_events({"find"}, since=time.time() - 7 * 86400)
             if e.get("via") != "eval" and (e.get("ms") or {}).get("total")]
    print("\nSEARCH    ", end="")
    if finds:
        tot = [e["ms"]["total"] / 1000 for e in finds]
        rr = [e["ms"].get("rerank", 0) / 1000 for e in finds]
        print(f"7 days: {len(finds)} searches, p50 {pct(tot, .5):.1f}s, p95 {pct(tot, .95):.1f}s "
              f"(rerank p50 {pct(rr, .5):.1f}s), empty {sum(not e.get('n') for e in finds)}")
    else:
        print("no searches logged in the last 7 days")

    errs = recent_errors(7)
    print(f"\nERRORS    {len(errs)} in 7 days" + (f", last: {errs[-1]['at']} "
          f"{errs[-1].get('where') or errs[-1]['kind']}: {str(errs[-1].get('error', ''))[:120]}" if errs else ""))

    print("\nBENCHMARK")
    ev = [m for m in read_metrics("eval") if m.get("full")]
    if ev:
        k = ev[-1]["groups"].get("knowledge", {})
        print(f"  eval   {ev[-1]['at']}: knowledge recall@5 {k.get('recall5')}, MRR {k.get('mrr')}, "
              f"score {ev[-1].get('score')}  [{ev[-1].get('config')}]")
    im = read_metrics("impact")
    if im:
        print(f"  impact {im[-1]['at']}: found notes were used after {im[-1].get('used_pct')}% of searches "
              f"(random notes: {im[-1].get('placebo_pct')}%)")

    logs, backs = dir_size(LOG_DIR) / 1e6, dir_size(HERE / "backups") / 1e6
    print(f"\nDISK      logs {logs:.1f} MB, backups {backs:.1f} MB (limit {SIZE_LIMIT_MB} MB together)")
    if logs + backs > SIZE_LIMIT_MB:
        problems.append(f"logs + backups take {logs + backs:.0f} MB")

    print("\n" + ("✓ no problems" if not problems else "PROBLEMS\n" + "\n".join(f"  ⚠ {p}" for p in problems)))
    if as_json:
        print(json.dumps(problems, ensure_ascii=False))
    return 0


if __name__ == "__main__":  # used by the sessionStart hook
    print(brief())

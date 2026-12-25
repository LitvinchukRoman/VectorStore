#!/usr/bin/env python3
"""
Structured, size-bounded logging for ~/VectorStore.

One JSON object per line, one function to write them: log_event(kind, ...).

    logs/events.jsonl            everything that happened: find / store / sync /
                                 backup / eval / impact / mcp / error
                                 rotated by size: 5 MB x (1 live + 3 old, gzipped)
    logs/query/YYYY-MM.jsonl     compact retrieval log used by `vs mine` and
                                 `vs impact`; old months are gzipped, 12 kept
    metrics/history.jsonl        one line per eval / impact run (the trend)
    .state.json                  "when did X last run" for `vs maintain`/`vs doctor`

Logging must never break a search or a write: every public function swallows
its own failures. Has no dependency on vstore.py, so anything can import it.

Read it with:  vs log [find|store|sync|backup|errors|...] [-n N] [--json]
"""
from __future__ import annotations

import contextlib
import fcntl
import gzip
import json
import os
import shutil
import time
import traceback
from pathlib import Path
from typing import Any, Iterator

HERE = Path(__file__).parent
LOG_DIR = Path(os.environ.get("VS_LOG_DIR", HERE / "logs"))
EVENTS = LOG_DIR / "events.jsonl"
QUERY_DIR = LOG_DIR / "query"
METRICS = HERE / "metrics" / "history.jsonl"
STATE = HERE / ".state.json"
LEGACY_QUERY_LOG = HERE / ".query_log.jsonl"

MAX_BYTES = int(os.environ.get("VS_LOG_MAX_BYTES", str(5 * 1024 * 1024)))
KEEP_ROTATED = 3
KEEP_QUERY_MONTHS = 12
MAX_FIELD = 1500  # chars; long strings are cut so one event cannot flood the log


# ---------------------------------------------------------------------------
# low level: locked append + rotation (several MCP servers / CLI runs may write)
# ---------------------------------------------------------------------------

@contextlib.contextmanager
def _locked(name: str) -> Iterator[None]:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    with open(LOG_DIR / f".{name}.lock", "w") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lk, fcntl.LOCK_UN)


def _gzip_file(src: Path, dst: Path) -> None:
    tmp = dst.with_suffix(dst.suffix + ".tmp")
    with open(src, "rb") as fi, gzip.open(tmp, "wb") as fo:
        shutil.copyfileobj(fi, fo)
    os.replace(tmp, dst)


def _rotate_events() -> None:
    """events.jsonl -> events.1.jsonl.gz -> .2 -> .3 -> dropped."""
    (LOG_DIR / f"events.{KEEP_ROTATED}.jsonl.gz").unlink(missing_ok=True)
    for i in range(KEEP_ROTATED - 1, 0, -1):
        p = LOG_DIR / f"events.{i}.jsonl.gz"
        if p.exists():
            os.replace(p, LOG_DIR / f"events.{i + 1}.jsonl.gz")
    _gzip_file(EVENTS, LOG_DIR / "events.1.jsonl.gz")
    EVENTS.unlink()


def _clip(v: Any) -> Any:
    if isinstance(v, str) and len(v) > MAX_FIELD:
        return v[:MAX_FIELD] + f"…(+{len(v) - MAX_FIELD})"
    if isinstance(v, dict):
        return {k: _clip(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_clip(x) for x in list(v)[:50]]
    return v


# ---------------------------------------------------------------------------
# events
# ---------------------------------------------------------------------------

def log_event(kind: str, ok: bool = True, **fields: Any) -> None:
    """Append one event. Never raises."""
    try:
        rec = {"ts": round(time.time(), 1),
               "at": time.strftime("%Y-%m-%d %H:%M:%S"),
               "kind": kind, "ok": ok}
        rec.update({k: _clip(v) for k, v in fields.items() if v is not None})
        line = json.dumps(rec, ensure_ascii=False, default=str) + "\n"
        with _locked("events"):
            if EVENTS.exists() and EVENTS.stat().st_size + len(line) > MAX_BYTES:
                _rotate_events()
            with open(EVENTS, "a", encoding="utf-8") as f:
                f.write(line)
    except Exception:
        pass


def log_error(where: str, exc: BaseException, **fields: Any) -> None:
    tb = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))[-MAX_FIELD:]
    log_event("error", ok=False, where=where, error=f"{type(exc).__name__}: {exc}",
              trace=tb, **fields)


def read_events(kinds: set[str] | None = None, since: float = 0.0) -> list[dict]:
    """Events oldest -> newest, across rotated files."""
    out: list[dict] = []
    files = [LOG_DIR / f"events.{i}.jsonl.gz" for i in range(KEEP_ROTATED, 0, -1)] + [EVENTS]
    for p in files:
        for rec in _read_jsonl(p):
            if rec.get("ts", 0) >= since and (not kinds or rec.get("kind") in kinds):
                out.append(rec)
    return out


def _read_jsonl(p: Path) -> Iterator[dict]:
    if not p.exists():
        return
    opener = gzip.open if p.suffix == ".gz" else open
    try:
        with opener(p, "rt", encoding="utf-8", errors="ignore") as f:
            for line in f:
                try:
                    yield json.loads(line)
                except Exception:
                    continue
    except Exception:
        return


# ---------------------------------------------------------------------------
# query log (monthly files)
# ---------------------------------------------------------------------------

def migrate_legacy_query_log() -> int:
    """Split the old single .query_log.jsonl into monthly files, once."""
    if not LEGACY_QUERY_LOG.exists():
        return 0
    with _locked("query"):
        if not LEGACY_QUERY_LOG.exists():
            return 0
        QUERY_DIR.mkdir(parents=True, exist_ok=True)
        by_month: dict[str, list[str]] = {}
        n = 0
        for rec in _read_jsonl(LEGACY_QUERY_LOG):
            m = time.strftime("%Y-%m", time.localtime(rec.get("ts", 0)))
            by_month.setdefault(m, []).append(json.dumps(rec, ensure_ascii=False))
            n += 1
        for m, lines in by_month.items():
            target = QUERY_DIR / f"{m}.jsonl"
            newer = target.read_text(encoding="utf-8") if target.exists() else ""
            tmp = target.with_suffix(".tmp")
            tmp.write_text("\n".join(lines) + "\n" + newer, encoding="utf-8")
            os.replace(tmp, target)
        # Append: an MCP server started before the upgrade can re-create the file.
        keep = (HERE / "backups" if (HERE / "backups").exists() else LOG_DIR) / "query_log.legacy.jsonl"
        with open(keep, "a", encoding="utf-8") as f:
            f.write(LEGACY_QUERY_LOG.read_text(encoding="utf-8", errors="ignore"))
        LEGACY_QUERY_LOG.unlink()
    return n


def append_query(rec: dict) -> None:
    try:
        migrate_legacy_query_log()
        with _locked("query"):
            QUERY_DIR.mkdir(parents=True, exist_ok=True)
            with open(QUERY_DIR / f"{time.strftime('%Y-%m')}.jsonl", "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:
        pass


def read_queries(since: float = 0.0) -> list[dict]:
    migrate_legacy_query_log()
    out: list[dict] = []
    for p in sorted(QUERY_DIR.glob("*.jsonl*")) if QUERY_DIR.exists() else []:
        if p.suffix == ".tmp":
            continue
        out.extend(r for r in _read_jsonl(p) if r.get("ts", 0) >= since)
    out.sort(key=lambda r: r.get("ts", 0))
    return out


def compact_query_logs() -> dict[str, int]:
    """gzip every finished month, drop everything older than KEEP_QUERY_MONTHS."""
    cur = time.strftime("%Y-%m")
    zipped = dropped = 0
    with _locked("query"):
        for p in sorted(QUERY_DIR.glob("*.jsonl")) if QUERY_DIR.exists() else []:
            if p.stem < cur:
                _gzip_file(p, p.with_suffix(".jsonl.gz"))
                p.unlink()
                zipped += 1
        for p in sorted(QUERY_DIR.glob("*.jsonl.gz"))[:-KEEP_QUERY_MONTHS]:
            p.unlink()
            dropped += 1
    return {"zipped": zipped, "dropped": dropped}


# ---------------------------------------------------------------------------
# metrics history + run state
# ---------------------------------------------------------------------------

def append_metric(kind: str, **fields: Any) -> dict:
    rec = {"ts": round(time.time(), 1), "at": time.strftime("%Y-%m-%d %H:%M"), "kind": kind, **fields}
    METRICS.parent.mkdir(parents=True, exist_ok=True)
    with open(METRICS, "a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    return rec


def read_metrics(kind: str | None = None) -> list[dict]:
    return [r for r in _read_jsonl(METRICS) if kind is None or r.get("kind") == kind]


def get_state() -> dict:
    try:
        return json.loads(STATE.read_text())
    except Exception:
        return {}


def set_state(**kv: Any) -> None:
    try:
        with _locked("state"):
            st = get_state()
            st.update(kv)
            tmp = STATE.with_suffix(".tmp")
            tmp.write_text(json.dumps(st, indent=1, sort_keys=True))
            os.replace(tmp, STATE)
    except Exception:
        pass


def dir_size(p: Path) -> int:
    return sum(f.stat().st_size for f in p.rglob("*") if f.is_file()) if p.exists() else 0


# ---------------------------------------------------------------------------
# `vs log`
# ---------------------------------------------------------------------------

_SKIP = {"ts", "at", "kind", "ok", "trace"}


def format_event(r: dict) -> str:
    mark = " " if r.get("ok", True) else "✗"
    k = r.get("kind", "?")
    if k == "find":
        t = r.get("ms") or {}
        top = " ".join(f"{h.get('id')}:{h.get('score')}" for h in (r.get("top") or [])[:3])
        flt = " ".join(f"{x}={r[x]}" for x in ("tag", "env", "source") if r.get(x))
        body = (f"[{r.get('collection')}] {r.get('q')!r} {flt} n={r.get('n')} "
                f"{t.get('total', '?')}ms (embed {t.get('embed', '-')}, qdrant {t.get('qdrant', '-')}, "
                f"rerank {t.get('rerank', '-')})  {top}")
    else:
        body = "  ".join(f"{a}={json.dumps(b, ensure_ascii=False) if isinstance(b, (dict, list)) else b}"
                         for a, b in r.items() if a not in _SKIP)
    return f"{r.get('at')} {mark} {k:<7} {body[:400]}"


def cmd_log(kind: str | None, n: int, as_json: bool, trace: bool = False) -> int:
    kinds = None if kind in (None, "all") else {"error"} if kind == "errors" else {kind}
    evs = read_events(kinds)
    if kind == "errors":  # failures of any kind, not only kind=error
        evs = [e for e in read_events() if not e.get("ok", True)]
    for e in evs[-n:]:
        print(json.dumps(e, ensure_ascii=False) if as_json else format_event(e))
        if trace and e.get("trace"):
            print("    " + e["trace"].replace("\n", "\n    "))
    if not evs:
        print("(no events)")
    return 0


if __name__ == "__main__":  # shell scripts: python vslog.py <kind> <ok:0|1> key=value ...
    import sys
    kv = dict(a.split("=", 1) for a in sys.argv[3:] if "=" in a)
    log_event(sys.argv[1], sys.argv[2] == "1", **kv)

#!/usr/bin/env python3
"""
Extract Cursor agent transcripts into clean markdown for the `chats` collection
— so the agent can later retrieve "what did we do / decide about X before".

Walks ~/.cursor/projects/*/agent-transcripts/**/*.jsonl, keeps only the human
and assistant *text* (drops tool calls, tool outputs and system-injected
wrappers), scrubs secrets, and writes one .md per conversation into a staging
dir OUTSIDE this repo (~/.cache/vectorstore-chats) — outside, because load.py
honours .gitignore and would otherwise drop files under a gitignored path.

`vs index-chats` runs this, then `vs load <stagingdir> --collection chats`.

Usage:
    python chat_index.py [--project SUBSTR] [--min-chars 200] [--keep]
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
from pathlib import Path

from vstore import scrub_secrets

CURSOR_PROJECTS = Path.home() / ".cursor" / "projects"
# NOT under ~/.cache: load.py's fallback ignore drops any path containing a
# component like ".cache"/".venv"/"build". We also give the staging dir its own
# .git (like the docs mirrors) so load.py's `git check-ignore` resolves inside
# it — where nothing is ignored — regardless of whether $HOME is a git repo.
DEFAULT_OUT = Path.home() / ".vectorstore" / "chats"

# System-injected wrappers that are pure noise in a memory index.
_STRIP_TAGS = [
    "timestamp", "open_and_recently_viewed_files", "system_reminder",
    "system_notification", "function_results", "attached_files",
    "additional_data", "user_info", "current_file", "linter_errors",
    "manually_added_selection", "attached_files_summary",
]
_USER_QUERY_RE = re.compile(r"<user_query>(.*?)</user_query>", re.S)


def _strip_wrappers(text: str) -> str:
    for tag in _STRIP_TAGS:
        text = re.sub(rf"<{tag}>.*?</{tag}>", "", text, flags=re.S)
    return text.strip()


def _blocks_text(content) -> str:
    """Join only the text blocks; ignore tool_use / tool_result (noise)."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = [b["text"] for b in content
                 if isinstance(b, dict) and b.get("type") == "text" and b.get("text")]
        return "\n".join(parts)
    return ""


def extract(jsonl: Path) -> str:
    turns: list[tuple[str, str]] = []
    for line in jsonl.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except Exception:
            continue
        role = rec.get("role") or rec.get("type")
        if role not in ("user", "assistant"):
            continue
        text = _blocks_text((rec.get("message") or {}).get("content"))
        if not text:
            continue
        if role == "user":
            m = _USER_QUERY_RE.search(text)
            text = m.group(1).strip() if m else _strip_wrappers(text)
            if len(text) < 8:          # pure system/hook turn — skip
                continue
            turns.append(("User", text))
        else:
            text = text.strip()
            if text:
                turns.append(("Assistant", text))
    if not turns:
        return ""
    return "\n\n".join(f"## {who}\n{txt}" for who, txt in turns)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--project", default=None, help="only projects whose dir name contains this")
    ap.add_argument("--min-chars", type=int, default=200, help="skip conversations shorter than this")
    ap.add_argument("--out", default=str(DEFAULT_OUT))
    ap.add_argument("--keep", action="store_true", help="do not wipe the staging dir first")
    args = ap.parse_args()

    out = Path(args.out)
    if out.exists() and not args.keep:
        shutil.rmtree(out)
    out.mkdir(parents=True, exist_ok=True)
    if not (out / ".git").exists():          # own repo -> load.py never ignores it
        try:
            subprocess.run(["git", "init", "-q"], cwd=out, check=False)
        except Exception:
            pass

    if not CURSOR_PROJECTS.exists():
        print(f"no Cursor projects dir at {CURSOR_PROJECTS}")
        return 0

    n_written = n_skipped = 0
    for proj_dir in sorted(CURSOR_PROJECTS.glob("*")):
        if args.project and args.project not in proj_dir.name:
            continue
        tdir = proj_dir / "agent-transcripts"
        if not tdir.is_dir():
            continue
        for jsonl in tdir.rglob("*.jsonl"):
            sub = "-sub" if "subagents" in jsonl.parts else ""
            body = extract(jsonl)
            if len(body) < args.min_chars:
                n_skipped += 1
                continue
            body, _ = scrub_secrets(body)
            header = f"# Chat {jsonl.stem}{sub}\nproject: {proj_dir.name}\n\n"
            (out / f"{proj_dir.name}__{jsonl.stem}{sub}.md").write_text(header + body, encoding="utf-8")
            n_written += 1

    print(f"✓ extracted {n_written} conversation(s) → {out}  (skipped {n_skipped} trivial)")
    print(f"  now index them: vs load {out} --collection chats --tags chat --source chats")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

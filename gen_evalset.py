#!/usr/bin/env python3
"""
Build benchmark cases for `knowledge` (evalset.knowledge.yaml, git-ignored:
the notes are private and this repo is public).

  generated   pick notes evenly by month and length, take one fact from each,
              let a small model write the query an agent would type for it.
              A third of the facts sit after character 1000 of the note.
  judge       for every case, the model also reads the other likely candidates
              and marks those that answer the query equally well, so a search is
              not punished for returning another correct note.

Hand-picked cases (type: real / stale) live in the same file and are kept.

  python gen_evalset.py --n 120           add generated cases (keeps the others)
  python gen_evalset.py --judge           (re)fill `also_ok` for all cases
Costs a few cents of OpenAI usage.
"""
from __future__ import annotations

import argparse
import collections
import json
import random
import re
from concurrent.futures import ThreadPoolExecutor

import yaml

from vslog import read_queries
from vstore import HERE, hybrid_find, iter_notes, openai_client, require_qdrant

FILE = HERE / "evalset.knowledge.yaml"
MODEL = "gpt-5.4-mini"
JUDGE = "gpt-5.4"


def ask(prompt: str, model: str = MODEL) -> dict:
    r = openai_client.chat.completions.create(
        model=model, messages=[{"role": "user", "content": prompt}],
        response_format={"type": "json_object"})
    return json.loads(r.choices[0].message.content)


def load() -> list[dict]:
    return (yaml.safe_load(FILE.read_text()) or {}).get("cases", []) if FILE.exists() else []


def save(cases: list[dict]) -> None:
    order = {"real": 0, "stale": 1, "generated": 2, "generated-deep": 3}
    cases.sort(key=lambda c: order.get(c["type"], 9))
    FILE.write_text("# Benchmark cases for the `knowledge` collection. Private: built from your notes.\n"
                    "# expect_id: the note that answers; also_ok: other notes that answer equally well;\n"
                    "# older_id (type stale): outdated note that must rank below expect_id.\n"
                    + yaml.safe_dump({"cases": cases}, allow_unicode=True, sort_keys=False, width=140))


def generate(n: int, deep_share: float = 1 / 3) -> list[dict]:
    rng = random.Random(11)
    notes = {i: p for i, p in iter_notes("knowledge") if p.get("status") != "superseded" and len(p["text"]) > 250}
    style = [q["q"] for q in read_queries() if q.get("collection") == "knowledge" and q.get("via") == "mcp"
             and 3 <= len(q["q"].split()) <= 12]
    n_deep = round(n * deep_share)

    def spread(ids: list[int], k: int) -> list[int]:
        """Round-robin over months, one note per source."""
        by = collections.defaultdict(list)
        for i in ids:
            by[(notes[i].get("created_at") or "?")[:7]].append(i)
        for v in by.values():
            rng.shuffle(v)
        out, used = [], set()
        while len(out) < k and any(by.values()):
            for m in sorted(by):
                if by[m] and len(out) < k:
                    i = by[m].pop()
                    if notes[i].get("source") not in used:
                        used.add(notes[i].get("source"))
                        out.append(i)
        return out

    deep = spread([i for i, p in notes.items() if len(p["text"]) > 1350], n_deep)
    rest = spread([i for i in notes if i not in set(deep)], n - n_deep)

    def one(job: tuple[int, bool]) -> dict | None:
        i, is_deep = job
        text = notes[i]["text"]
        if is_deep:
            part = text[1000:]
            part = part[part.find(" ") + 1:]
        else:
            part = text[:1000]
        part = part[:1400]
        ex = "\n".join(f"- {q}" for q in random.Random(i).sample(style, 12))
        r = ask(
            "A DevOps engineer's AI agent searches a knowledge base of notes BEFORE it starts a task, so it does "
            "not know the answer yet. Real queries it typed:\n" + ex +
            f"\n\nNote topic (start of the note): {text[:200]}\n\nPart of the note:\n\"\"\"{part}\"\"\"\n\n"
            "Pick ONE specific, useful fact from that part. Write the search query the agent would type when it has "
            "the problem this fact solves. Rules: 4-10 words, same style as the examples, name the system or service, "
            "do NOT copy a phrase longer than 2 words from the note, do NOT include the answer itself.\n"
            'Return JSON {"query": "...", "fact": "the fact in one short sentence"}')
        q = str(r.get("query") or "").strip()
        return {"query": q, "collection": "knowledge", "type": "generated-deep" if is_deep else "generated",
                "expect_id": str(i), "fact": str(r.get("fact") or "")} if q else None

    with ThreadPoolExecutor(8) as ex:
        return [c for c in ex.map(one, [(i, True) for i in deep] + [(i, False) for i in rest]) if c]


def judge(cases: list[dict]) -> None:
    """Fill also_ok. Candidates come from fusion search WITHOUT the reranker, so
    the labels do not favour any reranker configuration."""
    notes = dict(iter_notes("knowledge"))

    def one(c: dict) -> None:
        want = c["expect_id"]
        c.setdefault("fact", notes[int(want)]["text"][:300])
        pool = [h for h in hybrid_find("knowledge", c["query"], limit=15, rerank=False)
                if h["id"] not in (want, c.get("older_id"))]
        listing = "\n\n".join(f"[{k}] {h['text'][:2500]}" for k, h in enumerate(pool))
        r = ask(f"Search query: {c['query']}\nFact that answers it: {c['fact']}\n\n"
                f"Candidate notes:\n{listing}\n\n"
                "Which candidate notes STATE THIS SAME FACT, so that a reader of that note alone would learn it? "
                "A note about the same system, a related problem or a different detail does NOT count. "
                "Usually the answer is none, so an empty list is normal. For each one give an exact quote from the "
                'note that states the fact. Return JSON {"ok": [{"note": number, "quote": "..."}]}', JUDGE)
        ok = []
        for x in r.get("ok", []):
            k, quote = x.get("note"), re.sub(r"\s+", " ", str(x.get("quote") or "")).strip(" .…\"'")
            if isinstance(k, int) and 0 <= k < len(pool) and len(quote) > 20 \
                    and quote.lower() in re.sub(r"\s+", " ", pool[k]["text"]).lower():
                ok.append(pool[k]["id"])
        c.pop("also_ok", None)
        if ok:
            c["also_ok"] = ok

    with ThreadPoolExecutor(8) as ex:
        list(ex.map(one, cases))


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--n", type=int, default=0)
    ap.add_argument("--judge", action="store_true")
    a = ap.parse_args()
    require_qdrant("gen_evalset")
    cases = load()
    if a.n:
        new = generate(a.n)
        judge(new)
        cases = [c for c in cases if not c["type"].startswith("generated")] + new
    elif a.judge:
        judge(cases)
    save(cases)
    print(dict(collections.Counter(c["type"] for c in cases)), "also_ok:", sum(bool(c.get("also_ok")) for c in cases))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

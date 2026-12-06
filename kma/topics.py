"""Topic selection: reader recommendations first, else a rating-weighted random pick from the pool."""
from __future__ import annotations

import difflib
import logging
import random
import re
import time
import uuid

from . import config
from .llm import LLMError, pool

log = logging.getLogger("kma.topics")


def _norm(t: str) -> str:
    return re.sub(r"[^a-z0-9 ]+", " ", t.lower()).strip()


def similar(a: str, b: str) -> bool:
    a, b = _norm(a), _norm(b)
    if not a or not b:
        return False
    if difflib.SequenceMatcher(None, a, b).ratio() >= 0.82:
        return True
    sa, sb = set(a.split()) - {"the", "a", "and", "of", "in", "to", "for"}, set(b.split()) - {"the", "a", "and", "of", "in", "to", "for"}
    return bool(sa and sb) and len(sa & sb) / len(sa | sb) >= 0.6


# ---- history ---------------------------------------------------------------
def history() -> list[dict]:
    return config.read_json(config.HISTORY_PATH, [])


def add_history(entry: dict) -> None:
    h = history()
    h = [e for e in h if e.get("slug") != entry.get("slug")]
    h.append(entry)
    config.write_json(config.HISTORY_PATH, h)


def used_topics() -> list[str]:
    return [e["topic"] for e in history() if e.get("topic")]


def used_urls() -> set[str]:
    return {u for e in history() for u in e.get("sources", [])}


def is_duplicate(topic: str) -> bool:
    return any(similar(topic, t) for t in used_topics())


# ---- recommendations -------------------------------------------------------
def add_recommendation(topic: str, note: str = "", via: str = "cli") -> dict:
    rec = {"id": uuid.uuid4().hex[:12], "ts": int(time.time()), "topic": topic.strip()[:200], "note": note.strip()[:500], "via": via}
    config.append_jsonl(config.RECS_PATH, rec)
    return rec


def pending_recommendations() -> list[dict]:
    consumed = set(config.read_json(config.RECS_CONSUMED_PATH, []))
    return [r for r in config.read_jsonl(config.RECS_PATH) if r.get("id") not in consumed and r.get("topic", "").strip()]


def mark_consumed(rec_id: str) -> None:
    consumed = config.read_json(config.RECS_CONSUMED_PATH, [])
    if rec_id not in consumed:
        consumed.append(rec_id)
        config.write_json(config.RECS_CONSUMED_PATH, consumed)


# ---- ratings ---------------------------------------------------------------
def rating_by_slug() -> dict[str, tuple[float, int]]:
    agg: dict[str, list[int]] = {}
    for r in config.read_jsonl(config.RATINGS_PATH):
        try:
            v = int(r.get("rating", 0))
        except (TypeError, ValueError):
            continue
        if 1 <= v <= 5:
            agg.setdefault(r.get("slug", ""), []).append(v)
    return {k: (sum(v) / len(v), len(v)) for k, v in agg.items()}


def category_weights() -> dict[str, float]:
    """Average rating per category -> weight (3.0 = neutral = 1.0)."""
    ratings = rating_by_slug()
    cat_scores: dict[str, list[float]] = {}
    for e in history():
        r = ratings.get(e.get("slug", ""))
        if not r:
            continue
        for c in e.get("categories", []):
            cat_scores.setdefault(c, []).append(r[0])
    return {c: max(0.35, (sum(v) / len(v)) / 3.0) for c, v in cat_scores.items()}


# ---- topic pool ------------------------------------------------------------
def _pool() -> list[dict]:
    p = config.read_json(config.POOL_PATH, None)
    if p is None:
        p = []
        if config.READING_QUEUE.exists():
            for line in config.READING_QUEUE.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if line and not line.startswith("#"):
                    p.append({"topic": line, "categories": [], "origin": "reading-queue"})
        config.write_json(config.POOL_PATH, p)
    return p


IDEAS_PROMPT = """Propose {n} advanced, specific technical deep-dive topics for a weekly engineering blog.
Readers are strong engineers. Mix systems, data structures/algorithms, databases, networking, compilers,
concurrency, GPUs/ML systems, security internals. Favor topics with great public engineering write-ups.
Lean towards these categories the readers rated highly: {liked}.
Avoid anything similar to these past topics: {past}
Return JSON only: {{"topics": [{{"topic": "<specific title-like topic>", "categories": ["<category>", ...]}}]}}"""


def refill_pool(min_size: int = 10, n: int = 12) -> None:
    p = _pool()
    if len([t for t in p if not is_duplicate(t["topic"])]) >= min_size:
        return
    weights = category_weights()
    liked = ", ".join(sorted(weights, key=lambda c: -weights[c])[:5]) or "(no ratings yet)"
    past = "; ".join(used_topics()[-40:] + [t["topic"] for t in p][-20:]) or "(none)"
    try:
        res = pool().json_chat([{"role": "user", "content": IDEAS_PROMPT.format(n=n, liked=liked, past=past)}],
                               config.LIGHT_MODELS, max_tokens=2500, temperature=0.9)
    except LLMError as e:
        log.warning("could not refill topic pool: %s", e)
        return
    added = 0
    for t in res.get("topics", []):
        topic = str(t.get("topic", "")).strip()
        if topic and not is_duplicate(topic) and not any(similar(topic, x["topic"]) for x in p):
            p.append({"topic": topic, "categories": [str(c).lower() for c in t.get("categories", [])][:4], "origin": "llm"})
            added += 1
    config.write_json(config.POOL_PATH, p)
    log.info("topic pool refilled with %d new topics (size %d)", added, len(p))


def random_topic() -> dict:
    refill_pool()
    p = [t for t in _pool() if not is_duplicate(t["topic"])]
    if not p:
        raise RuntimeError("topic pool is empty; add topics to reading-queue.txt or recommend one")
    weights = category_weights()
    w = []
    for t in p:
        cs = [weights.get(c, 1.0) for c in t.get("categories", [])]
        w.append(sum(cs) / len(cs) if cs else 1.0)
    choice = random.choices(p, weights=w, k=1)[0]
    return choice


def remove_from_pool(topic: str) -> None:
    p = [t for t in _pool() if t["topic"] != topic]
    config.write_json(config.POOL_PATH, p)


def choose_topic() -> dict:
    """Return {topic, note, origin, rec_id?}."""
    for rec in pending_recommendations():
        if is_duplicate(rec["topic"]):
            log.info("skipping recommendation %r: already covered", rec["topic"])
            mark_consumed(rec["id"])
            continue
        return {"topic": rec["topic"], "note": rec.get("note", ""), "origin": "recommendation", "rec_id": rec["id"]}
    t = random_topic()
    return {"topic": t["topic"], "note": "", "origin": f"random ({t.get('origin', 'pool')})"}

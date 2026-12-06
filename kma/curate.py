"""Score candidate sources for technical depth and condense the best into dense notes.

One light-model call per source returns both a score and dense notes, so the heavy
model later only needs the notes (keeps synthesis well under per-minute token limits).
"""
from __future__ import annotations

import logging
from pathlib import Path

from . import config
from .extract import download_image, extract
from .llm import LLMError, RequestTooLarge, estimate_tokens, pool
from .search import domain_of, search_candidates

log = logging.getLogger("kma.curate")

SCORE_PROMPT = """You are a strict senior engineer curating reading material on: "{topic}".
{note_line}
Judge the SOURCE below. Score 0-10 for TECHNICAL DEPTH on this topic:
 9-10: original deep engineering content (internals, code, benchmarks, math, design trade-offs)
 6-8 : solid technical explanation with concrete details
 3-5 : introductory/overview, generic, or marketing-ish
 0-2 : off-topic, SEO spam, listicle, paywall stub, or mostly navigation
Then write dense NOTES capturing everything useful for writing an expert article:
key mechanisms, algorithms, data structures, exact numbers, important code (verbatim, short),
pitfalls and trade-offs. No fluff. Max ~{notes_words} words.

Return JSON only: {{"score": <0-10 number>, "reason": "<one sentence>", "notes": "<markdown notes>"}}

SOURCE TITLE: {title}
SOURCE URL: {url}
SOURCE TEXT:
{text}
"""


def _score_one(topic: str, note: str, doc: dict) -> dict | None:
    p = pool()
    models = config.LIGHT_MODELS
    max_out = 1500  # includes the model's hidden reasoning tokens
    header = SCORE_PROMPT.format(topic=topic, note_line=f"Reader's focus: {note}" if note else "",
                                 notes_words=450, title=doc["title"], url=doc["url"], text="")
    budget = p.input_budget(models[0], max_out) - estimate_tokens(header)
    text = doc["text"][: min(14000, max(2000, int(budget * 3.3)))]
    for _ in range(2):
        prompt = SCORE_PROMPT.format(topic=topic, note_line=f"Reader's focus: {note}" if note else "",
                                     notes_words=450, title=doc["title"], url=doc["url"], text=text)
        try:
            res = p.json_chat([{"role": "user", "content": prompt}], models, max_tokens=max_out, temperature=0.1)
            score = float(res.get("score", 0))
            return {**doc, "score": score, "reason": str(res.get("reason", ""))[:300], "notes": str(res.get("notes", ""))}
        except RequestTooLarge:
            text = text[: int(len(text) * 0.7)]
        except (LLMError, ValueError, TypeError) as e:
            log.warning("scoring failed for %s: %s", doc["url"], e)
            return None
    return None


def gather_sources(topic: str, note: str, exclude_urls: set[str], img_dir: Path) -> list[dict]:
    """Search, extract, score; return 3..MAX_SOURCES best sources with notes and downloaded images."""
    scored: list[dict] = []
    tried: set[str] = set()
    for wide in (False, True):
        cands = search_candidates(topic, exclude_urls | tried, wide=wide)
        extracted = 0
        for c in cands:
            if extracted >= (10 if not wide else 8):
                break
            tried.add(c["url"])
            doc = extract(c["url"])
            if not doc:
                continue
            extracted += 1
            s = _score_one(topic, note, doc)
            if s:
                s["score"] += 0.5 * c.get("boost", 0)  # small nudge for known engineering blogs
                log.info("  score %.1f  %s  (%s)", s["score"], c["url"], s["reason"][:90])
                scored.append(s)
        good = [s for s in scored if s["score"] >= config.SOURCE_MIN_SCORE]
        if len(good) >= 3:
            break
        log.info("only %d sources >= %.1f, widening search", len(good), config.SOURCE_MIN_SCORE)

    scored.sort(key=lambda s: -s["score"])
    chosen = [s for s in scored if s["score"] >= config.SOURCE_MIN_SCORE][: config.MAX_SOURCES]
    if len(chosen) < 2:
        chosen = [s for s in scored if s["score"] >= 4.0][:3]  # degrade gracefully
    if not chosen:
        raise RuntimeError(f"no usable technical sources found for topic {topic!r}")

    # Download images from chosen sources (round-robin so several sources are represented).
    n_img, i = 0, 0
    queues = [list(s["images"]) for s in chosen]
    for s in chosen:
        s["local_images"] = []
    while n_img < config.MAX_IMAGES and any(queues):
        q = queues[i % len(queues)]
        if q:
            img = q.pop(0)
            rel = download_image(img["url"], img_dir, prefix=f"s{i % len(queues) + 1}")
            if rel:
                chosen[i % len(queues)]["local_images"].append({"file": rel, "alt": img["alt"], "src": img["url"]})
                n_img += 1
        i += 1
    for s in chosen:
        s["domain"] = domain_of(s["url"])
    log.info("chose %d sources, %d images", len(chosen), n_img)
    return chosen

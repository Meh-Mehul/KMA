"""End-to-end generation of one post into articles/<YYYY-Www[-n]>/."""
from __future__ import annotations

import datetime as dt
import json
import logging
import shutil
import time

from filelock import FileLock, Timeout

from . import config, mailer, topics
from .curate import gather_sources
from .synthesize import judge, tag, write_article

log = logging.getLogger("kma.pipeline")


def week_label(slug: str) -> str:
    year, wk = slug[:4], slug[6:8]
    try:
        sunday = dt.date.fromisocalendar(int(year), int(wk), 7)
        return f"Week {int(wk)}, {year} (Sun {sunday:%d %b})"
    except ValueError:
        return slug


def article_exists(slug: str) -> bool:
    return (config.ARTICLES_DIR / slug / "article.md").exists()


def next_extra_slug(base: str) -> str:
    if not article_exists(base):
        return base
    n = 2
    while article_exists(f"{base}-{n}"):
        n += 1
    return f"{base}-{n}"


def run(slug: str, topic: str | None = None, note: str | None = None, send_mail: bool = True, force: bool = False) -> dict:
    if not config.SLUG_RE.match(slug):
        raise ValueError(f"bad slug {slug!r}; expected YYYY-Www or YYYY-Www-<suffix>")
    lock = FileLock(str(config.PIPELINE_LOCK))
    try:
        lock.acquire(timeout=5)
    except Timeout:
        raise RuntimeError("another generation is already running (state/pipeline.lock)")
    try:
        return _run(slug, topic, note, send_mail, force)
    finally:
        lock.release()


def _run(slug, topic, note, send_mail, force) -> dict:
    t0 = time.time()
    final_dir = config.ARTICLES_DIR / slug
    if article_exists(slug) and not force:
        raise RuntimeError(f"{slug} already exists (use --force to overwrite)")

    if topic:
        chosen = {"topic": topic, "note": note or "", "origin": "manual"}
        if topics.is_duplicate(topic):
            log.warning("topic %r looks similar to a past post; generating anyway (manual request)", topic)
    else:
        chosen = topics.choose_topic()
    log.info("=== %s: topic %r (%s) ===", slug, chosen["topic"], chosen["origin"])

    work = config.ARTICLES_DIR / f".tmp-{slug}"
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True)

    sources = gather_sources(chosen["topic"], chosen["note"], topics.used_urls(), work / "images")

    article, model = write_article(chosen["topic"], chosen["note"], sources, work)
    verdict = judge(chosen["topic"], article)
    log.info("judge: %.1f/10 (%s)", verdict["overall"], verdict.get("judge_model"))
    if verdict["overall"] < config.JUDGE_MIN_SCORE and verdict.get("critique"):
        log.info("below %.1f, regenerating once with critique", config.JUDGE_MIN_SCORE)
        try:
            article2, model2 = write_article(chosen["topic"], chosen["note"], sources, work, critique=str(verdict["critique"]))
            verdict2 = judge(chosen["topic"], article2)
            log.info("judge (retry): %.1f/10", verdict2["overall"])
            if verdict2["overall"] >= verdict["overall"]:
                article, model, verdict = article2, model2, verdict2
        except Exception as e:
            log.warning("regeneration failed, keeping first draft: %s", e)

    # Remove images the article didn't use.
    img_dir = work / "images"
    used_imgs = []
    if img_dir.exists():
        for f in img_dir.iterdir():
            if f"images/{f.name}" in article:
                used_imgs.append(f"images/{f.name}")
            else:
                f.unlink()

    title = article.splitlines()[0].lstrip("# ").strip()
    tags = tag(title, article)
    words = len(article.split())
    meta = {
        "title": title,
        "slug": slug,
        "date": slug,
        "week_label": week_label(slug),
        "topic": chosen["topic"],
        "user_note": chosen["note"],
        "origin": chosen["origin"],
        "categories": tags["categories"],
        "excerpt": tags["summary"],
        "word_count": words,
        "read_time_minutes": max(1, round(words / 220)),
        "model": model,
        "judge": {k: verdict.get(k) for k in ("overall", "depth", "accuracy", "structure", "originality", "judge_model")},
        "primary_url": sources[0]["url"],
        "sources": [{"url": s["url"], "title": s["title"], "domain": s["domain"], "score": round(s["score"], 1)} for s in sources],
        "images_included": used_imgs,
        "generated_at": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "generation_seconds": int(time.time() - t0),
    }
    (work / "article.md").write_text(article, encoding="utf-8")
    config.write_json(work / "meta.json", meta)
    config.write_json(work / "sources.json", [{k: s.get(k) for k in ("url", "title", "score", "reason", "notes")} for s in sources])

    if final_dir.exists():
        shutil.rmtree(final_dir)
    work.rename(final_dir)
    log.info("published %s -> %s (%d words, %ds)", slug, final_dir, words, meta["generation_seconds"])

    topics.add_history({"slug": slug, "topic": chosen["topic"], "title": title, "categories": tags["categories"],
                        "sources": [s["url"] for s in sources], "score": verdict.get("overall"), "origin": chosen["origin"]})
    if chosen.get("rec_id"):
        topics.mark_consumed(chosen["rec_id"])
    topics.remove_from_pool(chosen["topic"])

    if send_mail:
        subject, body = mailer.article_mail(meta)
        meta["mailed"] = mailer.send(subject, body)
        config.write_json(final_dir / "meta.json", meta)
    return meta


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="Generate one KMA post")
    ap.add_argument("--slug", required=True)
    ap.add_argument("--topic")
    ap.add_argument("--note")
    ap.add_argument("--no-mail", action="store_true")
    ap.add_argument("--force", action="store_true")
    a = ap.parse_args()
    config.setup_logging(config.LOGS_DIR / f"pipeline-{a.slug}.log")
    m = run(a.slug, a.topic, a.note, not a.no_mail, a.force)
    print(json.dumps({"slug": m["slug"], "title": m["title"], "url": f"{config.PUBLIC_BASE_URL}/articles/{m['slug']}"}))

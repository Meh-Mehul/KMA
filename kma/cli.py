"""Command-line entry used by ./kmactl."""
from __future__ import annotations

import argparse
import json
import sys
import time

from . import config, topics


def cmd_generate(a):
    from .pipeline import next_extra_slug, run
    base = a.week or config.week_slug()
    slug = base if a.force else next_extra_slug(base)
    config.setup_logging(config.LOGS_DIR / f"pipeline-{slug}.log")
    meta = run(slug, a.topic, a.note, send_mail=not a.no_mail, force=a.force)
    print(f"\nPublished: {config.PUBLIC_BASE_URL}/articles/{meta['slug']}  ({meta['title']})")


def cmd_run_now(a):
    from .pipeline import run
    slug = config.week_slug()
    config.setup_logging(config.LOGS_DIR / f"pipeline-{slug}.log")
    meta = run(slug, None, None, send_mail=not a.no_mail, force=a.force)
    print(f"\nPublished: {config.PUBLIC_BASE_URL}/articles/{meta['slug']}  ({meta['title']})")


def cmd_recommend(a):
    rec = topics.add_recommendation(a.topic, a.note or "", via="cli")
    print(f"queued recommendation {rec['id']}: {rec['topic']}")


def cmd_status(a):
    print(f"Base dir      : {config.BASE_DIR}")
    print(f"Public URL    : {config.PUBLIC_BASE_URL}")
    print(f"Schedule      : weekday {config.PUBLISH_DAY} (6=Sun) at {config.PUBLISH_HOUR:02d}:00 {config.env('TZ', '(system tz)')}")
    print(f"This week     : {config.week_slug()}")
    last = config.read_json(config.LAST_RUN_PATH, {})
    if last:
        print(f"Last run      : {last.get('slug')} {last.get('status')} (attempt {last.get('attempts')}, {time.strftime('%Y-%m-%d %H:%M', time.localtime(last.get('ts', 0)))})")
    recs = topics.pending_recommendations()
    print(f"Pending recs  : {len(recs)}" + (f"  next: {recs[0]['topic']!r}" if recs else "  (next post will be a random pick)"))
    h = topics.history()
    print(f"Published     : {len(h)} posts" + (f", latest {h[-1]['slug']}: {h[-1]['title']}" if h else ""))
    r = topics.rating_by_slug()
    if r:
        print("Ratings       : " + ", ".join(f"{k} {v[0]:.1f}★({v[1]})" for k, v in sorted(r.items())[-5:]))
    print(f"Models        : heavy={','.join(config.HEAVY_MODELS)} light={",".join(config.LIGHT_MODELS)}")
    keys = config.load_keys()
    print(f"Groq keys     : {len(keys)} in {config.KEYS_PATH}")
    if keys:
        try:
            from .llm import pool
            print("Usage today (UTC):")
            for line in pool().status_lines():
                print("  " + line)
        except Exception as e:
            print(f"  (could not read usage: {e})")


def cmd_selftest(a):
    from .llm import _selftest
    _selftest()


def cmd_pool(a):
    if a.refill:
        config.setup_logging()
        topics.refill_pool(min_size=10**6 if a.force else 10)
    p = topics._pool()
    for t in p:
        dup = " (covered)" if topics.is_duplicate(t["topic"]) else ""
        print(f"- {t['topic']}  [{', '.join(t.get('categories', []))}] {t.get('origin', '')}{dup}")
    print(f"{len(p)} topics in pool; category weights: {json.dumps(topics.category_weights())}")


def main(argv=None):
    ap = argparse.ArgumentParser(prog="kmactl")
    sub = ap.add_subparsers(dest="cmd", required=True)
    g = sub.add_parser("generate", help="generate a post for a topic now (extra post this week)")
    g.add_argument("topic")
    g.add_argument("--note", default="")
    g.add_argument("--week", help="slug base, e.g. 2026-W49 (default: current week)")
    g.add_argument("--no-mail", action="store_true")
    g.add_argument("--force", action="store_true", help="overwrite the exact slug instead of adding -2, -3 ...")
    g.set_defaults(fn=cmd_generate)
    r = sub.add_parser("run-now", help="run this week's scheduled job now (recommendation or random topic)")
    r.add_argument("--no-mail", action="store_true")
    r.add_argument("--force", action="store_true")
    r.set_defaults(fn=cmd_run_now)
    c = sub.add_parser("recommend", help="queue a topic for an upcoming week")
    c.add_argument("topic")
    c.add_argument("--note", default="")
    c.set_defaults(fn=cmd_recommend)
    sub.add_parser("status").set_defaults(fn=cmd_status)
    sub.add_parser("selftest").set_defaults(fn=cmd_selftest)
    p = sub.add_parser("pool", help="show (and optionally refill) the random-topic pool")
    p.add_argument("--refill", action="store_true")
    p.add_argument("--force", action="store_true")
    p.set_defaults(fn=cmd_pool)
    a = ap.parse_args(argv)
    try:
        a.fn(a)
    except KeyboardInterrupt:
        sys.exit(130)
    except Exception as e:
        print(f"ERROR: {e}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()

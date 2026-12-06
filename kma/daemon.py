"""Scheduler daemon: publishes the weekly post every PUBLISH_DAY (Sunday) at PUBLISH_HOUR.

* Catch-up: if the machine was off on Sunday, last week's post is generated as soon as
  the daemon is up again (only for weeks after the daemon was first started).
* Retries failed runs with backoff (RETRY_BACKOFF_MINUTES), then sends an alert mail.
* Each run happens in a child process so a crash never kills the daemon.
"""
from __future__ import annotations

import datetime as dt
import logging
import os
import signal
import subprocess
import sys
import time

from . import config, mailer
from .pipeline import article_exists

log = logging.getLogger("kma.daemon")
_child: subprocess.Popen | None = None
_stop = False


def _on_term(signum, frame):
    global _stop
    _stop = True
    if _child and _child.poll() is None:
        log.info("stopping running generation (pid %s)", _child.pid)
        _child.terminate()


def due_slug(now: dt.datetime) -> str | None:
    """Week whose post should exist by now, or None."""
    this_week = config.week_slug(now)
    publish_today = now.weekday() == config.PUBLISH_DAY and now.hour >= config.PUBLISH_HOUR
    past_publish_day = now.weekday() > config.PUBLISH_DAY
    if publish_today or past_publish_day:
        return this_week
    # Before this week's publish time: last week's post should exist (catch-up).
    return config.week_slug(now - dt.timedelta(days=7))


def tick() -> None:
    global _child
    now = config.now()
    meta = config.read_json(config.DAEMON_META_PATH, {})
    if "first_week" not in meta:
        meta["first_week"] = config.week_slug(now)
        meta["started"] = now.isoformat()
        config.write_json(config.DAEMON_META_PATH, meta)
        log.info("first start: scheduling posts from %s onward", meta["first_week"])
    slug = due_slug(now)
    if not slug or slug < meta["first_week"] or article_exists(slug):
        return

    last = config.read_json(config.LAST_RUN_PATH, {})
    if last.get("slug") == slug and last.get("status") == "failed":
        attempts = last.get("attempts", 1)
        if attempts > len(config.RETRY_BACKOFF_MIN):
            return  # gave up for this week; alert already sent
        wait_min = config.RETRY_BACKOFF_MIN[attempts - 1]
        if time.time() - last.get("ts", 0) < wait_min * 60:
            return
    attempts = (last.get("attempts", 0) if last.get("slug") == slug else 0) + 1

    log.info("generating weekly post %s (attempt %d)", slug, attempts)
    logfile = config.LOGS_DIR / f"pipeline-{slug}.log"
    with open(logfile, "a") as lf:
        _child = subprocess.Popen([sys.executable, "-m", "kma.pipeline", "--slug", slug], cwd=config.BASE_DIR,
                                  stdout=lf, stderr=subprocess.STDOUT)
        rc = _child.wait()
        _child = None
    if _stop:
        return
    status = "ok" if rc == 0 and article_exists(slug) else "failed"
    config.write_json(config.LAST_RUN_PATH, {"slug": slug, "status": status, "attempts": attempts, "ts": time.time(), "rc": rc})
    log.info("run %s finished: %s (rc=%s)", slug, status, rc)
    if status == "failed" and attempts > len(config.RETRY_BACKOFF_MIN):
        tail = "\n".join(logfile.read_text(errors="replace").splitlines()[-40:])
        mailer.alert(f"weekly post {slug} failed after {attempts} attempts",
                     f"Generation of **{slug}** failed. Last log lines:\n\n```\n{tail}\n```\n\nRun `./kmactl run-now` after fixing.")


def main():
    config.setup_logging(config.LOGS_DIR / "daemon.log")
    signal.signal(signal.SIGTERM, _on_term)
    signal.signal(signal.SIGINT, _on_term)
    pidfile = config.STATE_DIR / "daemon.pid"
    pidfile.write_text(str(os.getpid()))
    log.info("daemon started (pid %d); publish day=%d hour=%d tz=%s", os.getpid(), config.PUBLISH_DAY, config.PUBLISH_HOUR, config.env("TZ", "system"))
    try:
        while not _stop:
            try:
                tick()
            except Exception:
                log.exception("tick failed")
            for _ in range(config.CHECK_INTERVAL_S):
                if _stop:
                    break
                time.sleep(1)
    finally:
        if pidfile.exists() and pidfile.read_text().strip() == str(os.getpid()):
            pidfile.unlink()
        log.info("daemon stopped")


if __name__ == "__main__":
    main()

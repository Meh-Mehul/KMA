import argparse
import datetime
import os
from pathlib import Path
import random
import re
import subprocess
import sys
import time


def log(message):
    timestamp = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    formatted = f"[{timestamp}] {message}"
    print(formatted)

    # Append to cron.log
    log_file = Path(__file__).resolve().parent / "cron.log"
    try:
        with open(log_file, "a", encoding="utf-8") as f:
            f.write(formatted + "\n")
    except Exception:
        pass


def parse_queue(queue_path):
    """
    Parses queue-order.txt and extracts active URLs and user instructions.
    """
    path = Path(queue_path)
    if not path.exists():
        log(f"[WARN] Queue file not found at: {path}")
        return []

    entries = []
    content = path.read_text(encoding="utf-8")

    for line in content.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue

        match = re.match(r"^(?:Link:\s*)?(\S+)(?:\s*(?:\\n|\n|\t)\s*(.*))?$", line)
        if match:
            url = match.group(1).strip()
            note = match.group(2).strip() if match.group(2) else ""
            entries.append({
                "url": url,
                "note": note
            })

    return entries


class WeeklyPipelineRunner:
    def __init__(
        self,
        base_dir=None,
        queue_path=None,
        articles_dir=None,
        groq_model="llama-3.1-8b-instant",
        api_key=None
    ):
        if base_dir is None:
            self.base_dir = Path(__file__).resolve().parent.parent
        else:
            self.base_dir = Path(base_dir)

        self.queue_path = Path(queue_path) if queue_path else (self.base_dir / "queue-order.txt")
        self.articles_dir = Path(articles_dir) if articles_dir else (self.base_dir / "articles")
        self.groq_model = groq_model
        self.api_key = api_key or os.environ.get("GROQ_API_KEY")

        self.crawler_script = self.base_dir / "resource-aggregator" / "crawler.py"
        self.synthesizer_script = self.base_dir / "article-synthesizer" / "synthesizer.py"
        self.staging_dir = self.base_dir / "cron-job" / "staging_crawl"

    def run_weekly_job(
        self,
        target_url=None,
        user_note=None,
        pick_mode="random",
        date_str=None
    ):
        """
        Executes the full weekly cycle:
          1. Select topic from queue-order.txt (or target_url)
          2. Run crawler to aggregate pages and download images
          3. Run Groq synthesizer to produce 10-minute markdown article
          4. Store in articles/YYYY-MM-DD/
        """
        if date_str is None:
            date_str = datetime.date.today().strftime("%Y-%m-%d")

        log("=" * 60)
        log(f"[CRON] Starting weekly KMA article aggregation job for date: {date_str}")
        log("=" * 60)

        # 1. Topic selection
        selected_url = target_url
        selected_note = user_note or ""

        if not selected_url:
            entries = parse_queue(self.queue_path)
            if not entries:
                log("[ERROR] No valid topics found in queue-order.txt. Aborting job.")
                return False

            if pick_mode == "first":
                item = entries[0]
            else:
                item = random.choice(entries)

            selected_url = item["url"]
            if not selected_note:
                selected_note = item.get("note", "")

        log(f"[STAGE 1/2] Selected Topic: {selected_url}")
        if selected_note:
            log(f"[STAGE 1/2] Topic Directives: {selected_note}")

        # 2. Run Crawler
        self.staging_dir.mkdir(parents=True, exist_ok=True)
        log(f"[CRAWLER] Launching crawler into staging directory: {self.staging_dir}")

        crawl_cmd = [
            sys.executable,
            str(self.crawler_script),
            "--url", selected_url,
            "-o", str(self.staging_dir),
            "-k", "4",
            "-d", "1"
        ]
        if selected_note:
            crawl_cmd.extend(["--note", selected_note])

        crawl_result = subprocess.run(
            crawl_cmd,
            cwd=str(self.base_dir),
            capture_output=True,
            text=True
        )

        if crawl_result.returncode != 0:
            log(f"[ERROR] Crawler failed with returncode {crawl_result.returncode}")
            log(f"[ERROR] Output: {crawl_result.stderr or crawl_result.stdout}")
            return False

        manifest_file = self.staging_dir / "manifest.json"
        if not manifest_file.exists():
            log(f"[ERROR] manifest.json was not produced in {self.staging_dir}")
            return False

        log(f"[CRAWLER] Crawl complete. Manifest verified.")

        # 3. Run Groq Synthesizer
        log(f"[STAGE 2/2] Launching Groq synthesizer with model '{self.groq_model}'...")

        synth_cmd = [
            sys.executable,
            str(self.synthesizer_script),
            "--input", str(self.staging_dir),
            "--out", str(self.articles_dir),
            "--date", date_str,
            "--model", self.groq_model
        ]
        if selected_note:
            synth_cmd.extend(["--note", selected_note])
        if self.api_key:
            synth_cmd.extend(["--api-key", self.api_key])

        synth_result = subprocess.run(
            synth_cmd,
            cwd=str(self.base_dir),
            capture_output=True,
            text=True
        )

        if synth_result.returncode != 0:
            log(f"[ERROR] Synthesizer failed with returncode {synth_result.returncode}")
            log(f"[ERROR] Output: {synth_result.stderr or synth_result.stdout}")
            return False

        target_article_folder = self.articles_dir / date_str
        article_file = target_article_folder / "article.md"

        if article_file.exists():
            log(f"[SUCCESS] 10-Minute Article successfully published at: {article_file}")
            log(f"[SUCCESS] View live on your Go web server at http://localhost:8080/articles/{date_str}")
            return True
        else:
            log(f"[WARN] Job finished, but {article_file} was not detected.")
            return False

    def run_daemon(self, interval_days=7):
        """
        Runs continuously, triggering a weekly job every N days.
        Useful when OS cron or systemd timers are not preferred.
        """
        log(f"[DAEMON] Starting recurring scheduler. Interval: {interval_days} days.")
        while True:
            self.run_weekly_job()
            sleep_seconds = interval_days * 86400
            log(f"[DAEMON] Sleeping for {interval_days} days ({sleep_seconds}s)...")
            time.sleep(sleep_seconds)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="KMA Weekly Cron Job & Pipeline Runner")
    parser.add_argument("--url", type=str, default=None, help="Crawl specific URL instead of random queue topic")
    parser.add_argument("--note", type=str, default=None, help="User instructions or pedagogical notes")
    parser.add_argument("--queue", type=str, default=None, help="Custom path to queue-order.txt")
    parser.add_argument("--out", type=str, default=None, help="Custom articles output directory")
    parser.add_argument("--date", type=str, default=None, help="Folder date string (default: YYYY-MM-DD)")
    parser.add_argument("--model", type=str, default="llama-3.1-8b-instant", help="Groq model (default: llama-3.1-8b-instant)")
    parser.add_argument("--first", action="store_true", help="Pick first queue topic instead of random")
    parser.add_argument("--daemon", action="store_true", help="Run as background daemon with weekly sleep loop")
    parser.add_argument("--interval-days", type=int, default=7, help="Days between runs in daemon mode (default: 7)")
    parser.add_argument("--api-key", type=str, default=None, help="Groq API Key (defaults to GROQ_API_KEY env)")

    args = parser.parse_args()

    runner = WeeklyPipelineRunner(
        queue_path=args.queue,
        articles_dir=args.out,
        groq_model=args.model,
        api_key=args.api_key
    )

    if args.daemon:
        runner.run_daemon(interval_days=args.interval_days)
    else:
        pick_mode = "first" if args.first else "random"
        success = runner.run_weekly_job(
            target_url=args.url,
            user_note=args.note,
            pick_mode=pick_mode,
            date_str=args.date
        )
        sys.exit(0 if success else 1)

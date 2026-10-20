import argparse
import datetime
import json
import os
from pathlib import Path
import random
import re
import smtplib
import subprocess
import sys
import time
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

try:
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).resolve().parent.parent / ".env")
except ImportError:
    pass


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


def send_article_email(article_path, meta, smtp_config):
    """
    Convert article.md to HTML email and send via SMTP.
    Tries to use the markdown package for HTML conversion; falls back to plain text.
    """
    article_path = Path(article_path)
    if not article_path.exists():
        log("[EMAIL] Article file not found, skipping email.")
        return False

    raw_md = article_path.read_text(encoding="utf-8")

    # Try HTML conversion
    html_body = None
    try:
        import markdown as md_lib
        html_body = md_lib.markdown(raw_md, extensions=["tables", "fenced_code"])
    except ImportError:
        pass

    subject = f"[KMA] {meta.get('title', 'New Technical Article')} — {meta.get('date', '')}"

    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"] = smtp_config.get("MAIL_FROM", smtp_config.get("SMTP_USER", "kma@localhost"))
    msg["To"] = smtp_config["MAIL_TO"]

    # Plain text part
    part_text = MIMEText(raw_md, "plain", "utf-8")
    msg.attach(part_text)

    # HTML part if available
    if html_body:
        full_html = f"""<!DOCTYPE html>
<html><head><meta charset="utf-8">
<style>
body {{ font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif; max-width: 780px; margin: 0 auto; padding: 24px; color: #1e293b; line-height: 1.7; }}
pre {{ background: #0f172a; color: #e2e8f0; padding: 16px; border-radius: 8px; overflow-x: auto; font-size: 13px; }}
code {{ background: #f1f5f9; padding: 2px 5px; border-radius: 4px; font-size: 0.9em; }}
pre code {{ background: transparent; color: inherit; }}
h1, h2, h3 {{ color: #0f172a; }}
h2 {{ border-bottom: 1px solid #e2e8f0; padding-bottom: 6px; }}
a {{ color: #2563eb; }}
blockquote {{ border-left: 4px solid #e2e8f0; margin: 0; padding-left: 16px; color: #64748b; }}
table {{ border-collapse: collapse; width: 100%; }}
th, td {{ border: 1px solid #e2e8f0; padding: 8px 12px; }}
th {{ background: #f8fafc; font-weight: 600; }}
</style></head><body>{html_body}</body></html>"""
        part_html = MIMEText(full_html, "html", "utf-8")
        msg.attach(part_html)

    try:
        host = smtp_config.get("SMTP_HOST", "smtp.gmail.com")
        port = int(smtp_config.get("SMTP_PORT", 587))
        user = smtp_config.get("SMTP_USER", "")
        password = smtp_config.get("SMTP_PASS", "")

        with smtplib.SMTP(host, port, timeout=30) as server:
            server.ehlo()
            server.starttls()
            if user and password:
                server.login(user, password)
            server.sendmail(msg["From"], [msg["To"]], msg.as_string())

        log(f"[EMAIL] Article emailed successfully to {msg['To']}")
        return True

    except Exception as e:
        log(f"[EMAIL] Warning: Failed to send email: {e}")
        return False


class WeeklyPipelineRunner:
    def __init__(
        self,
        base_dir=None,
        queue_path=None,
        reading_queue_path=None,
        articles_dir=None,
        groq_model=None,
        api_key=None,
        email_config=None
    ):
        if base_dir is None:
            self.base_dir = Path(__file__).resolve().parent.parent
        else:
            self.base_dir = Path(base_dir)

        self.queue_path = Path(queue_path) if queue_path else (self.base_dir / "queue-order.txt")
        self.reading_queue_path = Path(reading_queue_path) if reading_queue_path else (self.base_dir / "reading-queue.txt")
        self.articles_dir = Path(articles_dir) if articles_dir else (self.base_dir / "articles")
        self.groq_model = groq_model or os.environ.get("GROQ_MODEL", "llama-3.3-70b-versatile")
        self.api_key = api_key or os.environ.get("GROQ_API_KEY")
        self.email_config = email_config  # Optional: dict with SMTP settings

        self.crawler_script = self.base_dir / "resource-aggregator" / "crawler.py"
        self.synthesizer_script = self.base_dir / "article-synthesizer" / "synthesizer.py"
        self.staging_dir = self.base_dir / "cron-job" / "staging_crawl"

    def _find_best_url_for_topic(self, topic):
        """Use Groq to suggest the single best URL for a plain topic string."""
        try:
            from groq import Groq
            client = Groq(api_key=self.api_key)
        except ImportError:
            log("[WARN] Groq not installed, cannot auto-find URL for topic.")
            return None

        prompt = f"""Given the technical topic: "{topic}"

Suggest the single BEST URL to crawl for a deep technical article. Prefer in this order:
1. Official documentation (kernel.org, docs.rs, man7.org, etc.)
2. High-quality academic/research papers (arxiv.org, acm.org, dl.acm.org)
3. Well-known CS blogs (brendangregg.com, aphyr.com, jvns.ca, etc.)
4. Wikipedia (as last resort for foundational topics)

Respond with ONLY the URL, nothing else. No explanation."""

        try:
            response = client.chat.completions.create(
                model=self.groq_model,
                messages=[{"role": "user", "content": prompt}],
                temperature=0.1,
                max_tokens=100
            )
            url = response.choices[0].message.content.strip()
            # Remove any surrounding quotes or markdown formatting
            url = url.strip('"\'`')
            if url.startswith("http"):
                log(f"[TOPIC] Groq suggested URL for '{topic}': {url}")
                return url
            log(f"[WARN] Groq returned non-URL response for topic '{topic}': {url}")
            return None
        except Exception as e:
            log(f"[WARN] Failed to get URL from Groq for topic '{topic}': {e}")
            return None

    def parse_reading_queue(self):
        """
        Parses reading-queue.txt for plain topic strings.
        Returns list of topic strings (ignores comments and blank lines).
        """
        if not self.reading_queue_path.exists():
            return []
        content = self.reading_queue_path.read_text(encoding="utf-8")
        topics = []
        for line in content.splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            topics.append(line)
        return topics

    def run_weekly_job(
        self,
        target_url=None,
        user_note=None,
        topic=None,
        pick_mode="random",
        date_str=None
    ):
        """
        Executes the full weekly cycle:
          1. Select topic from reading-queue.txt or queue-order.txt (or target_url/topic)
          2. Run crawler to aggregate pages and download images
          3. Run Groq synthesizer to produce 10-minute markdown article
          4. Store in articles/YYYY-MM-DD/
          5. Optionally email the article
        """
        if date_str is None:
            date_str = datetime.date.today().strftime("%Y-%m-%d")

        log("=" * 60)
        log(f"[CRON] Starting weekly KMA article aggregation job for date: {date_str}")
        log("=" * 60)

        # 1. Topic selection
        selected_url = target_url
        selected_note = user_note or ""

        # Handle plain topic string: look up best URL via Groq
        if topic and not selected_url:
            log(f"[STAGE 0] Plain topic provided: {topic}")
            selected_url = self._find_best_url_for_topic(topic)
            if not selected_url:
                log(f"[ERROR] Could not find a URL for topic: {topic}")
                return False
            if not selected_note:
                selected_note = topic

        if not selected_url:
            # Try reading-queue.txt first (plain topics resolved via Groq)
            rq_topics = self.parse_reading_queue()
            if rq_topics:
                if pick_mode == "first":
                    chosen_topic = rq_topics[0]
                else:
                    chosen_topic = random.choice(rq_topics)
                log(f"[STAGE 1/2] Selected topic from reading-queue.txt: {chosen_topic}")
                selected_url = self._find_best_url_for_topic(chosen_topic)
                if not selected_note:
                    selected_note = chosen_topic

            # Fall back to queue-order.txt if reading-queue didn't yield a URL
            if not selected_url:
                entries = parse_queue(self.queue_path)
                if not entries:
                    log("[ERROR] No valid topics found in queue-order.txt or reading-queue.txt. Aborting job.")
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

            # 4. Send email if configured
            if self.email_config and self.email_config.get("MAIL_TO"):
                meta_file = target_article_folder / "meta.json"
                meta = {}
                if meta_file.exists():
                    try:
                        meta = json.loads(meta_file.read_text(encoding="utf-8"))
                    except Exception:
                        pass
                send_article_email(article_file, meta, self.email_config)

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
    parser.add_argument("--topic", type=str, default=None, help="Plain topic string (Groq will find the best URL to crawl)")
    parser.add_argument("--note", type=str, default=None, help="User instructions or pedagogical notes")
    parser.add_argument("--queue", type=str, default=None, help="Custom path to queue-order.txt")
    parser.add_argument("--reading-queue", type=str, default=None, help="Custom path to reading-queue.txt")
    parser.add_argument("--out", type=str, default=None, help="Custom articles output directory")
    parser.add_argument("--date", type=str, default=None, help="Folder date string (default: YYYY-MM-DD)")
    parser.add_argument("--model", type=str, default=None, help="Groq model (default: llama-3.3-70b-versatile or GROQ_MODEL env)")
    parser.add_argument("--first", action="store_true", help="Pick first queue topic instead of random")
    parser.add_argument("--daemon", action="store_true", help="Run as background daemon with weekly sleep loop")
    parser.add_argument("--interval-days", type=int, default=7, help="Days between runs in daemon mode (default: 7)")
    parser.add_argument("--api-key", type=str, default=None, help="Groq API Key (defaults to GROQ_API_KEY env)")
    parser.add_argument("--email", action="store_true", help="Send generated article via email (requires SMTP env vars)")

    args = parser.parse_args()

    # Build email config if --email flag is set
    email_config = None
    if args.email:
        email_config = {
            "SMTP_HOST": os.environ.get("SMTP_HOST", "smtp.gmail.com"),
            "SMTP_PORT": os.environ.get("SMTP_PORT", "587"),
            "SMTP_USER": os.environ.get("SMTP_USER", ""),
            "SMTP_PASS": os.environ.get("SMTP_PASS", ""),
            "MAIL_FROM": os.environ.get("MAIL_FROM", os.environ.get("SMTP_USER", "")),
            "MAIL_TO": os.environ.get("MAIL_TO", ""),
        }
        if not email_config["MAIL_TO"]:
            log("[WARN] --email flag set but MAIL_TO env var not configured. Email will be skipped.")

    runner = WeeklyPipelineRunner(
        queue_path=args.queue,
        reading_queue_path=args.reading_queue,
        articles_dir=args.out,
        groq_model=args.model,
        api_key=args.api_key,
        email_config=email_config
    )

    if args.daemon:
        runner.run_daemon(interval_days=args.interval_days)
    else:
        pick_mode = "first" if args.first else "random"
        success = runner.run_weekly_job(
            target_url=args.url,
            user_note=args.note,
            topic=args.topic,
            pick_mode=pick_mode,
            date_str=args.date
        )
        sys.exit(0 if success else 1)

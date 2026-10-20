This is the Weekly Cron Job Orchestrator for the KMA-engine.
It automates the end-to-end pipeline once a week:
  1. Selects a random topic (or next topic) from queue-order.txt
  2. Runs the web crawler in `resource-aggregator/` to scrape clean text and images
  3. Invokes the Groq synthesizer in `article-synthesizer/` to generate a 10-minute read
  4. Saves the completed article and visual assets into `articles/YYYY-MM-DD/`

Architecture Separation:
  - This scheduler/cron script is completely separate from the web server.
  - The web server in `web-server/` runs continuously as a standalone Go service,
    automatically serving new articles as soon as they are placed into `articles/`.

Parameters:
  --url            Direct URL override to crawl
  --note           Pedagogical directive or user prompt override
  --model          Groq model (default: llama-3.1-8b-instant for free-tier token safety)
  --first          Pick first topic from queue rather than random
  --daemon         Run continuously in background with sleep interval
  --interval-days  Number of days between runs when using --daemon (default: 7)

Usage:
  # 1. Run weekly job once manually for a random topic:
  export GROQ_API_KEY="your_api_key_here"
  python weekly_runner.py

  # 2. Run for the first topic in the queue:
  python weekly_runner.py --first

  # 3. Run for a specific URL:
  python weekly_runner.py --url "https://example.com/topic" --note "Teach clearly with examples"

  # 4. Run as an internal persistent daemon (every 7 days):
  python weekly_runner.py --daemon --interval-days 7

Scheduling with Linux / VPS Crontab:
  Edit crontab:
    crontab -e

  Add weekly execution every Sunday at 08:00 AM:
    0 8 * * 0 cd /path/to/KMA/cron-job && GROQ_API_KEY="your_key" python3 weekly_runner.py >> cron.log 2>&1

Scheduling with Windows Task Scheduler:
  Command:
    schtasks /create /tn "KMA_Weekly_Article" /tr "python C:\path\to\KMA\cron-job\weekly_runner.py" /sc weekly /d SUN /st 08:00

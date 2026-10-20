This is the resource aggregator for the KMA-engine.
Simply speaking, it's a webcrawler and content aggregator.
It takes a topic from the queue (or a direct link), discovers relevant deep links
via TF-IDF cosine similarity, and aggregates cleaned content and images into a single directory.

Parameters:
  K  -- Num. of related links to explore per page (-k / --links, default: 5)
  I  -- Boolean whether to download images or not (--no-images flag)
  D  -- Maximum BFS exploration depth (-d / --depth, default: 2)

Key Features:
  - BFS Crawling: Explores primary article first, then highest relevance child links.
  - Queue Parser: Reads queue-order.txt ignoring comments (#) and extracts user prompts/notes.
  - Mobile View: Generates clean, responsive reader-mode HTML for each page with dark/light mode.
  - Local Image Handling: Saves images locally and rewrites HTML references for offline/mobile viewing.
  - Mobile Portal (index.html): Generates a table-of-contents dashboard for the aggregated topic.
  - Manifest (manifest.json): Machine-readable catalog with metadata, titles, relevance scores, and file paths.

Output Directory Structure:
  scraped_data/
  ├── manifest.json                        # Full crawl metadata and linkage
  ├── index.html                           # Mobile-friendly portal dashboard
  ├── page_<hash>.html                     # Clean reader-mode HTML with local images
  ├── page_<hash>.txt                      # Clean plain text for LLM digest generation
  └── page_<hash>_<num>_<desc>.<ext>       # Downloaded local images

Usage:
  # 1. Crawl random topic from queue (default):
  python crawler.py

  # 2. Crawl first topic from queue:
  python crawler.py --first

  # 3. Crawl specific URL:
  python crawler.py --url "https://example.com" -k 3 -d 1

  # 4. Crawl without images:
  python crawler.py --no-images

Pipeline Integration:
  - This component acts solely as the content & asset collector.
  - Downstream, `article-synthesizer` ingests this scraped data and writes a 10-minute
    markdown article into `articles/YYYY-MM-DD/`.
  - The Go webserver in `web-server/` serves and parses markdown to HTML.
  - The scheduled weekly crawl and synthesis is automated via `cron-job/weekly_runner.py`.

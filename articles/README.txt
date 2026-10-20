This is the core articles repository for the KMA-engine.
Articles synthesized by the Groq agent are deposited here, organized by date.
Each date directory represents a complete, self-contained 10-minute technical article.

Directory Structure:
  articles/
  ├── README.txt
  └── YYYY-MM-DD/
      ├── article.md                     # Markdown article source
      ├── meta.json                      # Article metadata (title, read time, date, word count)
      └── page_<hash>_<num>_<desc>.<ext> # Local visual assets embedded in article.md

Serving:
  These directories are served directly by the Go web server located in `web-server/`.
  The server dynamically parses markdown to responsive HTML (md -> html) and serves
  local images with no rebuild or restart required.

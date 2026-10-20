This is the standalone Markdown Web Server for the KMA-engine.
It is an always-running Go web service that serves synthesized 10-minute
articles from the core `articles/` directory, converting Markdown into
responsive, reader-mode HTML on the fly.

Key Features:
  - Markdown to HTML: Uses high-performance Goldmark with GitHub-Flavored Markdown
    (tables, task lists, strikethrough, definition lists, typographer).
  - Dynamic Article Discovery: Automatically detects new articles and date directories
    in `articles/` without requiring any server restart or rebuild.
  - Image & Asset Serving: Transparently serves locally downloaded images and media
    embedded in the markdown from their respective date folders.
  - Reader View Features:
      * Top scroll-linked reading progress bar
      * Dark & Light theme toggle (persisted in localStorage + auto OS detection)
      * Floating sticky Table of Contents parsed from headings
      * Code blocks with clean typography
      * GitHub-style callouts ([!NOTE], [!TIP], [!WARNING], [!IMPORTANT])
      * Search and filter bar on index homepage
  - API & Health Check: Exposes `/api/articles` JSON catalog and `/health` probe.

Endpoints:
  GET /                         Index homepage listing all published articles
  GET /articles/{date}          Reader view for the article of the given date (e.g. /articles/2026-09-11)
  GET /articles/{date}/{file}   Image or media asset associated with the article
  GET /api/articles             JSON metadata list of all available articles
  GET /health                   Health check endpoint (returns 200 OK)

Compilation & Execution:
  # 1. Run directly with Go:
  go run main.go

  # 2. Build single self-contained binary:
  go build -o server .

  # 3. Run with custom port or articles directory:
  ./server -port 8080 -dir ../articles -host 0.0.0.0

VPS / Production Deployment:
  Run as a systemd service (e.g. /etc/systemd/system/kma-server.service):
    [Unit]
    Description=KMA Markdown Serving Web Server
    After=network.target

    [Service]
    Type=simple
    User=www-data
    WorkingDirectory=/path/to/KMA/web-server
    ExecStart=/path/to/KMA/web-server/server -port 8080 -dir /path/to/KMA/articles
    Restart=always

    [Install]
    WantedBy=multi-user.target

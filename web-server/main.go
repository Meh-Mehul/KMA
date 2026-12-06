package main

import (
	"bytes"
	"encoding/json"
	"flag"
	"fmt"
	"html/template"
	"log"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"runtime"
	"sort"
	"strings"
	"sync/atomic"
	"time"

	"github.com/yuin/goldmark"
	"github.com/yuin/goldmark/extension"
	"github.com/yuin/goldmark/parser"
	"github.com/yuin/goldmark/renderer/html"
)

// ArticleMetadata represents metadata stored in meta.json or inferred from markdown
type ArticleMetadata struct {
	Title           string   `json:"title"`
	Date            string   `json:"date"`
	WordCount       int      `json:"word_count"`
	ReadTimeMinutes int      `json:"read_time_minutes"`
	PrimaryURL      string   `json:"primary_url"`
	UserNote        string   `json:"user_note"`
	Model           string   `json:"model"`
	ImagesIncluded  []string `json:"images_included"`
	GeneratedAt     string   `json:"generated_at"`
	Excerpt         string   `json:"excerpt,omitempty"`
	Slug            string   `json:"slug,omitempty"`
	WeekLabel       string   `json:"week_label,omitempty"`
	Topic           string   `json:"topic,omitempty"`
	Categories      []string `json:"categories,omitempty"`
	Sources         []struct {
		URL    string  `json:"url"`
		Title  string  `json:"title"`
		Domain string  `json:"domain"`
		Score  float64 `json:"score"`
	} `json:"sources,omitempty"`
	AvgRating   float64 `json:"avg_rating,omitempty"`
	RatingCount int     `json:"rating_count,omitempty"`
}

// Server holds the configuration and markdown renderer
type Server struct {
	articlesDir string
	baseDir     string // KMA base directory (parent of web-server/, articles/, cron-job/, etc.)
	pythonBin   string // python executable path
	mdRenderer  goldmark.Markdown
	generating  int32 // atomic bool: 1 if generation is in progress
}

func NewServer(articlesDir string, baseDir string, pythonBin string) *Server {
	md := goldmark.New(
		goldmark.WithExtensions(
			extension.GFM,
			extension.DefinitionList,
			extension.Footnote,
			extension.Typographer,
		),
		goldmark.WithParserOptions(
			parser.WithAutoHeadingID(),
		),
		goldmark.WithRendererOptions(
			html.WithHardWraps(),
			html.WithUnsafe(),
		),
	)

	return &Server{
		articlesDir: articlesDir,
		baseDir:     baseDir,
		pythonBin:   pythonBin,
		mdRenderer:  md,
	}
}

// listArticles scans the articles directory and returns all articles sorted newest first
func (s *Server) listArticles() ([]ArticleMetadata, error) {
	entries, err := os.ReadDir(s.articlesDir)
	if err != nil {
		return nil, err
	}

	var articles []ArticleMetadata
	ratings := s.ratings()

	for _, entry := range entries {
		if !entry.IsDir() || !isValidSlug(entry.Name()) {
			continue
		}

		folderName := entry.Name()
		folderPath := filepath.Join(s.articlesDir, folderName)
		articlePath := filepath.Join(folderPath, "article.md")

		// Verify that article.md exists
		if _, err := os.Stat(articlePath); os.IsNotExist(err) {
			continue
		}

		meta := ArticleMetadata{
			Date: folderName,
			Slug: folderName,
		}

		// Try loading meta.json if present
		metaPath := filepath.Join(folderPath, "meta.json")
		if metaBytes, err := os.ReadFile(metaPath); err == nil {
			_ = json.Unmarshal(metaBytes, &meta)
		}

		// Fallback: extract title and excerpt from article.md if missing
		if meta.Title == "" || meta.Excerpt == "" {
			if content, err := os.ReadFile(articlePath); err == nil {
				text := string(content)
				if meta.Title == "" {
					titleRegex := regexp.MustCompile(`(?m)^#\s+(.+)$`)
					if matches := titleRegex.FindStringSubmatch(text); len(matches) > 1 {
						meta.Title = strings.TrimSpace(matches[1])
					} else {
						meta.Title = "Article: " + folderName
					}
				}

				if meta.Excerpt == "" {
					// Grab first substantial paragraph after headers
					lines := strings.Split(text, "\n")
					for _, line := range lines {
						line = strings.TrimSpace(line)
						if line != "" && !strings.HasPrefix(line, "#") && !strings.HasPrefix(line, ">") && !strings.HasPrefix(line, "!") {
							if len(line) > 200 {
								meta.Excerpt = line[:197] + "..."
							} else {
								meta.Excerpt = line
							}
							break
						}
					}
				}

				if meta.WordCount == 0 {
					meta.WordCount = len(strings.Fields(text))
					meta.ReadTimeMinutes = meta.WordCount / 200
					if meta.ReadTimeMinutes < 1 {
						meta.ReadTimeMinutes = 1
					}
				}
			}
		}

		if meta.Date == "" {
			meta.Date = folderName
		}
		meta.Slug = folderName
		if meta.WeekLabel == "" {
			meta.WeekLabel = folderName
		}
		if rt, ok := ratings[folderName]; ok {
			meta.AvgRating, meta.RatingCount = rt[0], int(rt[1])
		}

		articles = append(articles, meta)
	}

	// Sort articles descending by date/slug (newest first)
	sort.Slice(articles, func(i, j int) bool {
		return articles[i].Slug > articles[j].Slug
	})

	return articles, nil
}

// transformCallouts converts markdown blockquotes like `> [!NOTE]` into styled HTML divs
func transformCallouts(htmlContent string) string {
	calloutMap := map[string]string{
		"[!NOTE]":      "callout-note",
		"[!TIP]":       "callout-tip",
		"[!IMPORTANT]": "callout-important",
		"[!WARNING]":   "callout-warning",
		"[!CAUTION]":   "callout-caution",
	}

	for tag, className := range calloutMap {
		pattern := `<blockquote>\s*<p>` + regexp.QuoteMeta(tag) + `\s*`
		re := regexp.MustCompile(pattern)
		replacement := `<div class="callout ` + className + `"><p class="callout-title">` + strings.Trim(tag, "[!]") + `</p><p>`
		htmlContent = re.ReplaceAllString(htmlContent, replacement)
	}

	// Close callout divs if they replaced blockquotes
	htmlContent = strings.ReplaceAll(htmlContent, `</blockquote>`, `</div>`)
	return htmlContent
}

// Handler: Index / Dashboard of all articles
func (s *Server) handleIndex(w http.ResponseWriter, r *http.Request) {
	if r.URL.Path != "/" {
		// Fallback to article view if path matches /YYYY-MM-DD
		pathTrimmed := strings.Trim(r.URL.Path, "/")
		parts := strings.Split(pathTrimmed, "/")
		if len(parts) >= 1 && parts[0] != "" {
			s.handleArticle(w, r)
			return
		}
		http.NotFound(w, r)
		return
	}

	articles, err := s.listArticles()
	if err != nil {
		http.Error(w, fmt.Sprintf("Failed to list articles: %v", err), http.StatusInternalServerError)
		return
	}

	tmpl := template.Must(template.New("index").Parse(indexHTMLTemplate))
	w.Header().Set("Content-Type", "text/html; charset=utf-8")
	_ = tmpl.Execute(w, map[string]interface{}{
		"Articles": articles,
		"Count":    len(articles),
	})
}

// Handler: Render 10-minute read Markdown article as HTML
func (s *Server) handleArticle(w http.ResponseWriter, r *http.Request) {
	trimmed := strings.Trim(r.URL.Path, "/")
	parts := strings.Split(trimmed, "/")

	// Support /articles/{date} or /{date}
	var dateSlug string
	var assetName string

	if parts[0] == "articles" && len(parts) > 1 {
		dateSlug = parts[1]
		if len(parts) > 2 {
			assetName = strings.Join(parts[2:], "/")
		}
	} else {
		dateSlug = parts[0]
		if len(parts) > 1 {
			assetName = strings.Join(parts[1:], "/")
		}
	}

	if !isValidSlug(dateSlug) {
		http.NotFound(w, r)
		return
	}
	articleDir := filepath.Join(s.articlesDir, dateSlug)

	// If request is for an asset (image, file) in this article's directory
	if assetName != "" {
		assetPath := filepath.Join(articleDir, filepath.Clean("/"+assetName))
		if !strings.HasPrefix(assetPath, articleDir+string(os.PathSeparator)) {
			http.NotFound(w, r)
			return
		}
		if st, err := os.Stat(assetPath); err == nil && !st.IsDir() {
			w.Header().Set("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; sandbox")
			w.Header().Set("X-Content-Type-Options", "nosniff")
			http.ServeFile(w, r, assetPath)
			return
		}
		http.NotFound(w, r)
		return
	}

	articlePath := filepath.Join(articleDir, "article.md")
	mdBytes, err := os.ReadFile(articlePath)
	if err != nil {
		http.Error(w, fmt.Sprintf("Article not found for date '%s'", dateSlug), http.StatusNotFound)
		return
	}

	// Render Markdown -> HTML
	var htmlBuf bytes.Buffer
	if err := s.mdRenderer.Convert(mdBytes, &htmlBuf); err != nil {
		http.Error(w, fmt.Sprintf("Markdown parsing error: %v", err), http.StatusInternalServerError)
		return
	}

	renderedHTML := transformCallouts(htmlBuf.String())

	// Rewrite image paths so relative images load from /articles/{dateSlug}/<image>
	renderedHTML = rewriteImageSources(renderedHTML, dateSlug)

	// Extract Table of Contents from headings
	toc := extractTableOfContents(renderedHTML)

	// Load meta.json
	meta := ArticleMetadata{
		Date: dateSlug,
		Slug: dateSlug,
	}
	metaPath := filepath.Join(articleDir, "meta.json")
	if metaBytes, err := os.ReadFile(metaPath); err == nil {
		_ = json.Unmarshal(metaBytes, &meta)
	}

	if meta.Title == "" {
		titleRegex := regexp.MustCompile(`(?m)^#\s+(.+)$`)
		if matches := titleRegex.FindStringSubmatch(string(mdBytes)); len(matches) > 1 {
			meta.Title = strings.TrimSpace(matches[1])
		} else {
			meta.Title = "Article " + dateSlug
		}
	}

	if meta.WeekLabel == "" {
		meta.WeekLabel = dateSlug
	}
	rt := s.ratings()[dateSlug]

	tmpl := template.Must(template.New("article").Parse(articleHTMLTemplate))
	w.Header().Set("Content-Type", "text/html; charset=utf-8")
	_ = tmpl.Execute(w, map[string]interface{}{
		"Token":       formToken(dateSlug),
		"WeekLabel":   meta.WeekLabel,
		"Categories":  meta.Categories,
		"Sources":     meta.Sources,
		"AvgRating":   fmt.Sprintf("%.1f", rt[0]),
		"RatingCount": int(rt[1]),
		"Title":       meta.Title,
		"Date":        meta.Date,
		"ReadTime":    meta.ReadTimeMinutes,
		"WordCount":   meta.WordCount,
		"PrimaryURL":  meta.PrimaryURL,
		"UserNote":    meta.UserNote,
		"Model":       meta.Model,
		"Body":        template.HTML(renderedHTML),
		"TOC":         toc,
		"DateSlug":    dateSlug,
		"GeneratedAt": meta.GeneratedAt,
	})
}

// rewriteImageSources adjusts <img src="filename.ext"> to <img src="/articles/{dateSlug}/filename.ext">
func rewriteImageSources(htmlContent, dateSlug string) string {
	imgRegex := regexp.MustCompile(`<img\s+([^>]*?)src=["']([^"']+)["']([^>]*?)>`)
	return imgRegex.ReplaceAllStringFunc(htmlContent, func(imgTag string) string {
		matches := imgRegex.FindStringSubmatch(imgTag)
		if len(matches) < 4 {
			return imgTag
		}
		prefix := matches[1]
		src := matches[2]
		suffix := matches[3]

		// Only rewrite relative URLs (not external http/https or data URIs)
		if !strings.HasPrefix(src, "http://") && !strings.HasPrefix(src, "https://") && !strings.HasPrefix(src, "data:") && !strings.HasPrefix(src, "/") {
			newSrc := fmt.Sprintf("/articles/%s/%s", dateSlug, src)
			return fmt.Sprintf(`<img %ssrc="%s"%s loading="lazy">`, prefix, newSrc, suffix)
		}
		return imgTag
	})
}

// TOCItem holds an entry in the Table of Contents
type TOCItem struct {
	ID    string
	Text  string
	Level int
}

// extractTableOfContents finds H2 and H3 elements and builds TOC items
func extractTableOfContents(htmlContent string) []TOCItem {
	re := regexp.MustCompile(`(?i)<h([23])[^>]*id=["']([^"']+)["'][^>]*>(.*?)</h[23]>`)
	matches := re.FindAllStringSubmatch(htmlContent, -1)

	var items []TOCItem
	for _, m := range matches {
		level := 2
		if m[1] == "3" {
			level = 3
		}
		cleanText := regexp.MustCompile(`<[^>]+>`).ReplaceAllString(m[3], "")
		cleanText = strings.TrimSpace(cleanText)
		items = append(items, TOCItem{
			ID:    m[2],
			Text:  cleanText,
			Level: level,
		})
	}
	return items
}

// handleAPIArticles returns JSON catalog of articles
func (s *Server) handleAPIArticles(w http.ResponseWriter, r *http.Request) {
	articles, err := s.listArticles()
	if err != nil {
		http.Error(w, err.Error(), http.StatusInternalServerError)
		return
	}
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	_ = json.NewEncoder(w).Encode(articles)
}

// handleHealth check endpoint
func (s *Server) handleHealth(w http.ResponseWriter, r *http.Request) {
	w.Header().Set("Content-Type", "text/plain")
	w.WriteHeader(http.StatusOK)
	_, _ = w.Write([]byte("OK"))
}

// handleGenerateStatus returns whether a generation pipeline is currently running
func (s *Server) handleGenerateStatus(w http.ResponseWriter, r *http.Request) {
	busy := atomic.LoadInt32(&s.generating) == 1
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	_ = json.NewEncoder(w).Encode(map[string]bool{"busy": busy})
}

// handleGenerate triggers the article generation pipeline asynchronously
func (s *Server) handleGenerate(w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodPost {
		http.Error(w, "Method not allowed", http.StatusMethodNotAllowed)
		return
	}

	if !checkAdmin(r) {
		http.Error(w, "admin token required", http.StatusUnauthorized)
		return
	}
	// Only allow one generation at a time
	if !atomic.CompareAndSwapInt32(&s.generating, 0, 1) {
		w.Header().Set("Content-Type", "application/json; charset=utf-8")
		w.WriteHeader(http.StatusConflict)
		_ = json.NewEncoder(w).Encode(map[string]interface{}{
			"status":  "busy",
			"message": "A generation is already in progress. Please wait for it to finish.",
		})
		return
	}

	_ = r.ParseForm()
	topic := strings.TrimSpace(r.FormValue("topic"))
	url := strings.TrimSpace(r.FormValue("url"))
	note := strings.TrimSpace(r.FormValue("note"))

	if topic == "" && url == "" {
		atomic.StoreInt32(&s.generating, 0)
		http.Error(w, "topic or url is required", http.StatusBadRequest)
		return
	}

	label := topic
	if url != "" {
		label = url
	}

	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	w.WriteHeader(http.StatusAccepted)
	_ = json.NewEncoder(w).Encode(map[string]interface{}{
		"status":  "queued",
		"message": fmt.Sprintf("Generation started for: %s — refresh in a few minutes.", label),
	})

	go func() {
		defer atomic.StoreInt32(&s.generating, 0)

		args := []string{"-m", "kma.cli", "generate", topic + url}
		if note != "" {
			args = append(args, "--note", note)
		}

		cmd := exec.Command(s.pythonBin, args...)
		cmd.Dir = s.baseDir
		output, err := cmd.CombinedOutput()
		if err != nil {
			log.Printf("[GENERATE] Pipeline failed: %v\nOutput:\n%s", err, string(output))
		} else {
			log.Printf("[GENERATE] Pipeline completed successfully.\nOutput:\n%s", string(output))
		}
	}()
}

// handleQueue appends a new topic or URL to the appropriate queue file
func (s *Server) handleQueue(w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodPost {
		http.Error(w, "Method not allowed", http.StatusMethodNotAllowed)
		return
	}
	if !checkAdmin(r) {
		http.Error(w, "admin token required", http.StatusUnauthorized)
		return
	}
	_ = r.ParseForm()
	topic := strings.TrimSpace(r.FormValue("topic") + " " + r.FormValue("url"))
	if topic == "" || len(topic) > 300 {
		http.Error(w, "topic is required", http.StatusBadRequest)
		return
	}
	id := fmt.Sprintf("adm%x", time.Now().UnixNano())
	if err := s.appendState("recommendations.jsonl", map[string]interface{}{"id": id, "ts": time.Now().Unix(), "topic": topic, "note": r.FormValue("note"), "via": "admin"}); err != nil {
		http.Error(w, err.Error(), http.StatusInternalServerError)
		return
	}
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	_ = json.NewEncoder(w).Encode(map[string]interface{}{"status": "added", "message": "Queued: " + topic})
}

// HTML Templates with modern styling, dark/light theme, progress bar, responsive layout
const indexHTMLTemplate = `<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>KMA | Technical Articles &amp; Deep Dives</title>
    <style>
        :root {
            --bg-color: #f8fafc;
            --surface-color: #ffffff;
            --text-main: #0f172a;
            --text-muted: #64748b;
            --border-color: #e2e8f0;
            --primary: #2563eb;
            --primary-hover: #1d4ed8;
            --badge-bg: #eff6ff;
            --badge-text: #1e40af;
            --card-shadow: 0 1px 3px 0 rgba(0, 0, 0, 0.1), 0 1px 2px -1px rgba(0, 0, 0, 0.1);
            --card-hover-shadow: 0 10px 15px -3px rgba(0, 0, 0, 0.1), 0 4px 6px -4px rgba(0, 0, 0, 0.1);
        }
        @media (prefers-color-scheme: dark) {
            :root {
                --bg-color: #0b0f19;
                --surface-color: #111827;
                --text-main: #f3f4f6;
                --text-muted: #9ca3af;
                --border-color: #1f2937;
                --primary: #3b82f6;
                --primary-hover: #60a5fa;
                --badge-bg: #1e293b;
                --badge-text: #93c5fd;
                --card-shadow: 0 1px 3px 0 rgba(0, 0, 0, 0.4);
                --card-hover-shadow: 0 10px 15px -3px rgba(0, 0, 0, 0.5);
            }
        }
        [data-theme="dark"] {
            --bg-color: #0b0f19;
            --surface-color: #111827;
            --text-main: #f3f4f6;
            --text-muted: #9ca3af;
            --border-color: #1f2937;
            --primary: #3b82f6;
            --primary-hover: #60a5fa;
            --badge-bg: #1e293b;
            --badge-text: #93c5fd;
        }
        [data-theme="light"] {
            --bg-color: #f8fafc;
            --surface-color: #ffffff;
            --text-main: #0f172a;
            --text-muted: #64748b;
            --border-color: #e2e8f0;
            --primary: #2563eb;
            --primary-hover: #1d4ed8;
            --badge-bg: #eff6ff;
            --badge-text: #1e40af;
        }
        * { box-sizing: border-box; margin: 0; padding: 0; }
        body {
            font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
            background-color: var(--bg-color);
            color: var(--text-main);
            line-height: 1.6;
            padding: 32px 16px;
        }
        .container { max-width: 860px; margin: 0 auto; }
        header {
            display: flex;
            justify-content: space-between;
            align-items: center;
            margin-bottom: 36px;
            padding-bottom: 20px;
            border-bottom: 1px solid var(--border-color);
        }
        .brand h1 { font-size: 26px; font-weight: 800; letter-spacing: -0.5px; }
        .brand p { color: var(--text-muted); font-size: 14px; margin-top: 4px; }
        .theme-btn {
            background: var(--surface-color);
            border: 1px solid var(--border-color);
            color: var(--text-main);
            padding: 8px 14px;
            border-radius: 8px;
            cursor: pointer;
            font-size: 13px;
            font-weight: 600;
        }
        .search-bar {
            width: 100%;
            padding: 12px 16px;
            border: 1px solid var(--border-color);
            border-radius: 10px;
            background: var(--surface-color);
            color: var(--text-main);
            font-size: 15px;
            margin-bottom: 28px;
            outline: none;
        }
        .search-bar:focus { border-color: var(--primary); }
        .articles-list { display: grid; gap: 20px; }
        .article-card {
            background: var(--surface-color);
            border: 1px solid var(--border-color);
            border-radius: 12px;
            padding: 24px;
            box-shadow: var(--card-shadow);
            text-decoration: none;
            color: inherit;
            display: block;
            transition: transform 0.15s ease, box-shadow 0.15s ease, border-color 0.15s ease;
        }
        .article-card:hover {
            transform: translateY(-2px);
            box-shadow: var(--card-hover-shadow);
            border-color: var(--primary);
        }
        .card-meta {
            display: flex;
            align-items: center;
            gap: 12px;
            font-size: 13px;
            color: var(--text-muted);
            margin-bottom: 10px;
        }
        .badge {
            background: var(--badge-bg);
            color: var(--badge-text);
            padding: 2px 8px;
            border-radius: 6px;
            font-weight: 600;
            font-size: 12px;
        }
        .card-title {
            font-size: 20px;
            font-weight: 700;
            line-height: 1.35;
            margin-bottom: 8px;
            color: var(--text-main);
        }
        .card-excerpt {
            color: var(--text-muted);
            font-size: 14.5px;
            line-height: 1.55;
            display: -webkit-box;
            -webkit-line-clamp: 2;
            -webkit-box-orient: vertical;
            overflow: hidden;
        }
        .empty-state {
            text-align: center;
            padding: 60px 20px;
            color: var(--text-muted);
        }
        /* Generate Article Section */
        .generate-section {
            margin-top: 48px;
            padding-top: 32px;
            border-top: 1px solid var(--border-color);
        }
        .gen-title {
            font-size: 20px;
            font-weight: 700;
            margin-bottom: 6px;
        }
        .gen-subtitle {
            color: var(--text-muted);
            font-size: 14px;
            margin-bottom: 20px;
        }
        .gen-form {
            display: flex;
            flex-direction: column;
            gap: 12px;
            max-width: 640px;
        }
        .gen-input {
            width: 100%;
            padding: 11px 14px;
            border: 1px solid var(--border-color);
            border-radius: 8px;
            background: var(--surface-color);
            color: var(--text-main);
            font-size: 15px;
            outline: none;
        }
        .gen-input:focus { border-color: var(--primary); }
        .gen-textarea {
            width: 100%;
            padding: 10px 14px;
            border: 1px solid var(--border-color);
            border-radius: 8px;
            background: var(--surface-color);
            color: var(--text-main);
            font-size: 14px;
            resize: vertical;
            outline: none;
            font-family: inherit;
        }
        .gen-textarea:focus { border-color: var(--primary); }
        .gen-buttons { display: flex; gap: 10px; flex-wrap: wrap; }
        .gen-btn {
            padding: 10px 20px;
            border-radius: 8px;
            font-size: 14px;
            font-weight: 600;
            cursor: pointer;
            border: none;
            transition: opacity 0.15s;
        }
        .gen-btn:hover { opacity: 0.85; }
        .gen-btn:disabled { opacity: 0.5; cursor: not-allowed; }
        .gen-btn-primary { background: var(--primary); color: #fff; }
        .gen-btn-secondary { background: var(--surface-color); color: var(--text-main); border: 1px solid var(--border-color); }
        .gen-toast {
            margin-top: 12px;
            padding: 12px 16px;
            border-radius: 8px;
            font-size: 14px;
            font-weight: 500;
        }
        .gen-toast.success { background: #dcfce7; color: #166534; border: 1px solid #bbf7d0; }
        .gen-toast.error { background: #fef2f2; color: #991b1b; border: 1px solid #fecaca; }
        .gen-toast.info { background: #eff6ff; color: #1e40af; border: 1px solid #bfdbfe; }
    </style>
</head>
<body>
    <div class="container">
        <header>
            <div class="brand">
                <h1>📚 KMA Technical Library</h1>
                <p>Curated 10-minute long reads synthesized weekly by AI research agents</p>
            </div>
            <button class="theme-btn" onclick="toggleTheme()">🌓 Toggle Mode</button>
        </header>

        <input type="text" class="search-bar" id="searchInput" placeholder="Search deep dives by title, keyword, or date..." oninput="filterArticles()">

        <div class="articles-list" id="articlesList">
            {{range .Articles}}
            <a href="/articles/{{.Slug}}" class="article-card" data-title="{{.Title}}" data-date="{{.Date}}">
                <div class="card-meta">
                    <span class="badge">{{.WeekLabel}}</span>
                    <span>⏱️ {{if .ReadTimeMinutes}}{{.ReadTimeMinutes}}{{else}}10{{end}} min read</span>
                    {{if .WordCount}}<span>• {{.WordCount}} words</span>{{end}}
                    {{if .RatingCount}}<span>• {{printf "%.1f" .AvgRating}}★ ({{.RatingCount}})</span>{{end}}
                    {{range .Categories}}<span class="badge">{{.}}</span>{{end}}
                </div>
                <h2 class="card-title">{{.Title}}</h2>
                {{if .Excerpt}}<p class="card-excerpt">{{.Excerpt}}</p>{{end}}
            </a>
            {{else}}
            <div class="empty-state">
                <h3>No articles published yet</h3>
                <p>The first post appears on Sunday, or run <code>./kmactl run-now</code>.</p>
            </div>
            {{end}}
        </div>

        <div class="generate-section">
            <h2 class="gen-title">📬 One deep dive every Sunday</h2>
            <p class="gen-subtitle">Suggest next week's topic and rate posts using the form at the end of any article. Subscribe via <a href="/feed.xml">RSS</a>.</p>
        </div>
    </div>

    <script>
        function toggleTheme() {
            const current = document.documentElement.getAttribute('data-theme') || (window.matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light');
            const next = current === 'dark' ? 'light' : 'dark';
            document.documentElement.setAttribute('data-theme', next);
            localStorage.setItem('kma-theme', next);
        }
        (function() {
            const saved = localStorage.getItem('kma-theme');
            if (saved) document.documentElement.setAttribute('data-theme', saved);
        })();

        function filterArticles() {
            const query = document.getElementById('searchInput').value.toLowerCase();
            const cards = document.querySelectorAll('.article-card');
            cards.forEach(card => {
                const title = card.getAttribute('data-title').toLowerCase();
                const date = card.getAttribute('data-date').toLowerCase();
                const text = card.textContent.toLowerCase();
                if (title.includes(query) || date.includes(query) || text.includes(query)) {
                    card.style.display = 'block';
                } else {
                    card.style.display = 'none';
                }
            });
        }

        async function triggerGenerate() {
            const topic = document.getElementById('genTopic').value.trim();
            const note = document.getElementById('genNote').value.trim();
            if (!topic) { showToast('Please enter a topic or URL.', 'error'); return; }

            // Check status first
            try {
                const statusRes = await fetch('/api/generate-status');
                const status = await statusRes.json();
                if (status.busy) {
                    showToast('⏳ Generation already in progress. Please wait...', 'info');
                    return;
                }
            } catch(e) {}

            const body = new FormData();
            if (topic.startsWith('http://') || topic.startsWith('https://')) {
                body.append('url', topic);
            } else {
                body.append('topic', topic);
            }
            if (note) body.append('note', note);

            try {
                const res = await fetch('/generate', { method: 'POST', body });
                const data = await res.json();
                if (res.status === 202) {
                    showToast('⚡ ' + data.message, 'success');
                } else if (res.status === 409) {
                    showToast('⏳ ' + data.message, 'info');
                } else {
                    showToast('Error: ' + (data.message || 'Unknown error'), 'error');
                }
            } catch(e) {
                showToast('Network error: ' + e.message, 'error');
            }
        }

        async function addToQueue() {
            const topic = document.getElementById('genTopic').value.trim();
            if (!topic) { showToast('Please enter a topic or URL.', 'error'); return; }

            const body = new FormData();
            if (topic.startsWith('http://') || topic.startsWith('https://')) {
                body.append('url', topic);
            } else {
                body.append('topic', topic);
            }

            try {
                const res = await fetch('/queue', { method: 'POST', body });
                const data = await res.json();
                showToast('📋 ' + data.message, 'success');
            } catch(e) {
                showToast('Network error: ' + e.message, 'error');
            }
        }

        function showToast(message, type) {
            const toast = document.getElementById('genToast');
            toast.textContent = message;
            toast.className = 'gen-toast ' + type;
            toast.style.display = 'block';
            setTimeout(() => { toast.style.display = 'none'; }, 7000);
        }
    </script>
</body>
</html>`

const articleHTMLTemplate = `<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>{{.Title}} | KMA</title>
    <style>
        :root {
            --bg-color: #ffffff;
            --surface-color: #f8fafc;
            --text-main: #1e293b;
            --text-muted: #64748b;
            --border-color: #e2e8f0;
            --primary: #2563eb;
            --primary-hover: #1d4ed8;
            --link-color: #0284c7;
            --code-bg: #f1f5f9;
            --pre-bg: #0f172a;
            --pre-text: #e2e8f0;
            --card-shadow: 0 4px 6px -1px rgba(0, 0, 0, 0.05);
        }
        @media (prefers-color-scheme: dark) {
            :root {
                --bg-color: #0d1117;
                --surface-color: #161b22;
                --text-main: #e6edf3;
                --text-muted: #8b949e;
                --border-color: #30363d;
                --primary: #58a6ff;
                --primary-hover: #79c0ff;
                --link-color: #58a6ff;
                --code-bg: #1f2937;
                --pre-bg: #161b22;
                --pre-text: #f0f6fc;
            }
        }
        [data-theme="dark"] {
            --bg-color: #0d1117;
            --surface-color: #161b22;
            --text-main: #e6edf3;
            --text-muted: #8b949e;
            --border-color: #30363d;
            --primary: #58a6ff;
            --primary-hover: #79c0ff;
            --link-color: #58a6ff;
            --code-bg: #1f2937;
            --pre-bg: #161b22;
            --pre-text: #f0f6fc;
        }
        [data-theme="light"] {
            --bg-color: #ffffff;
            --surface-color: #f8fafc;
            --text-main: #1e293b;
            --text-muted: #64748b;
            --border-color: #e2e8f0;
            --primary: #2563eb;
            --primary-hover: #1d4ed8;
            --link-color: #0284c7;
            --code-bg: #f1f5f9;
            --pre-bg: #0f172a;
            --pre-text: #e2e8f0;
        }
        * { box-sizing: border-box; margin: 0; padding: 0; }
        body {
            font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
            background-color: var(--bg-color);
            color: var(--text-main);
            line-height: 1.75;
            font-size: 17px;
            word-wrap: break-word;
        }
        /* Top reading progress bar */
        #progress-bar {
            position: fixed;
            top: 0;
            left: 0;
            height: 4px;
            background: linear-gradient(90deg, #3b82f6, #8b5cf6);
            width: 0%;
            z-index: 999;
            transition: width 0.1s ease-out;
        }
        .page-wrapper {
            max-width: 1100px;
            margin: 0 auto;
            padding: 24px 20px 80px 20px;
            display: grid;
            grid-template-columns: minmax(0, 740px) 280px;
            gap: 40px;
            justify-content: center;
        }
        @media (max-width: 992px) {
            .page-wrapper {
                grid-template-columns: minmax(0, 100%);
            }
            .sidebar { display: none; }
        }
        nav.nav-bar {
            grid-column: 1 / -1;
            display: flex;
            justify-content: space-between;
            align-items: center;
            padding-bottom: 16px;
            margin-bottom: 20px;
            border-bottom: 1px solid var(--border-color);
            font-size: 14px;
        }
        nav.nav-bar a {
            color: var(--primary);
            text-decoration: none;
            font-weight: 600;
        }
        .theme-toggle-btn {
            background: none;
            border: 1px solid var(--border-color);
            color: var(--text-main);
            padding: 6px 12px;
            border-radius: 6px;
            cursor: pointer;
            font-size: 13px;
        }
        /* Article Header */
        .article-header {
            margin-bottom: 32px;
            padding-bottom: 24px;
            border-bottom: 1px solid var(--border-color);
        }
        .article-header h1 {
            font-size: 34px;
            line-height: 1.25;
            margin-bottom: 16px;
            letter-spacing: -0.5px;
        }
        .meta-strip {
            display: flex;
            flex-wrap: wrap;
            gap: 16px;
            font-size: 13.5px;
            color: var(--text-muted);
        }
        .meta-badge {
            background: var(--surface-color);
            border: 1px solid var(--border-color);
            padding: 2px 10px;
            border-radius: 6px;
            font-weight: 600;
        }
        .user-note-callout {
            background: var(--surface-color);
            border-left: 4px solid var(--primary);
            padding: 12px 16px;
            border-radius: 6px;
            margin: 20px 0;
            font-size: 14.5px;
            color: var(--text-muted);
        }
        .user-note-callout strong { color: var(--text-main); }
        /* Markdown Content Styling */
        .markdown-body h2 {
            font-size: 24px;
            margin-top: 36px;
            margin-bottom: 16px;
            padding-bottom: 8px;
            border-bottom: 1px solid var(--border-color);
        }
        .markdown-body h3 {
            font-size: 20px;
            margin-top: 28px;
            margin-bottom: 12px;
        }
        .markdown-body p { margin-bottom: 20px; }
        .markdown-body ul, .markdown-body ol {
            margin-bottom: 20px;
            padding-left: 28px;
        }
        .markdown-body li { margin-bottom: 6px; }
        .markdown-body a { color: var(--link-color); text-decoration: none; }
        .markdown-body a:hover { text-decoration: underline; }
        .markdown-body blockquote {
            border-left: 4px solid var(--border-color);
            padding-left: 16px;
            color: var(--text-muted);
            margin: 20px 0;
        }
        .markdown-body pre {
            background-color: var(--pre-bg);
            color: var(--pre-text);
            padding: 16px;
            border-radius: 8px;
            overflow-x: auto;
            margin: 24px 0;
            font-size: 14px;
            line-height: 1.5;
            border: 1px solid var(--border-color);
        }
        .markdown-body code {
            font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
            background-color: var(--code-bg);
            padding: 2px 6px;
            border-radius: 4px;
            font-size: 14.5px;
        }
        .markdown-body pre code {
            background-color: transparent;
            padding: 0;
            font-size: 14px;
            color: inherit;
        }
        /* Callouts */
        .callout {
            border-radius: 8px;
            padding: 16px;
            margin: 24px 0;
            border-left: 5px solid;
            background: var(--surface-color);
        }
        .callout-title { font-weight: 700; font-size: 13px; text-transform: uppercase; margin-bottom: 6px; letter-spacing: 0.5px; }
        .callout-note { border-color: #3b82f6; }
        .callout-tip { border-color: #10b981; }
        .callout-important { border-color: #8b5cf6; }
        .callout-warning { border-color: #f59e0b; }
        .callout-caution { border-color: #ef4444; }
        /* Images */
        .markdown-body img {
            max-width: 100%;
            height: auto;
            border-radius: 8px;
            display: block;
            margin: 24px auto;
            box-shadow: 0 4px 6px -1px rgba(0, 0, 0, 0.1);
            border: 1px solid var(--border-color);
        }
        .markdown-body table {
            width: 100%;
            border-collapse: collapse;
            margin: 24px 0;
            font-size: 15px;
        }
        .markdown-body th, .markdown-body td {
            border: 1px solid var(--border-color);
            padding: 10px 14px;
            text-align: left;
        }
        .markdown-body th { background: var(--surface-color); font-weight: 600; }
        /* Table of contents sidebar */
        .sidebar {
            position: sticky;
            top: 24px;
            align-self: start;
            max-height: calc(100vh - 48px);
            overflow-y: auto;
            background: var(--surface-color);
            border: 1px solid var(--border-color);
            border-radius: 10px;
            padding: 18px;
            font-size: 13.5px;
        }
        .sidebar h4 {
            font-size: 14px;
            font-weight: 700;
            margin-bottom: 12px;
            text-transform: uppercase;
            letter-spacing: 0.5px;
            color: var(--text-muted);
        }
        .sidebar ul { list-style: none; padding: 0; }
        .sidebar li { margin-bottom: 8px; }
        .sidebar li.lvl-3 { padding-left: 14px; font-size: 12.5px; }
        .sidebar a {
            color: var(--text-muted);
            text-decoration: none;
            display: block;
            transition: color 0.15s;
        }
        .sidebar a:hover { color: var(--primary); }
        /* End-of-article Recommendation / Mini Form */
        .generate-section {
            margin-top: 48px;
            padding: 28px 24px;
            background: var(--surface-color);
            border: 1px solid var(--border-color);
            border-radius: 12px;
        }
        .gen-title {
            font-size: 20px;
            font-weight: 700;
            margin-bottom: 6px;
        }
        .gen-subtitle {
            color: var(--text-muted);
            font-size: 14px;
            margin-bottom: 18px;
        }
        .gen-form {
            display: flex;
            flex-direction: column;
            gap: 12px;
        }
        .gen-input {
            width: 100%;
            padding: 11px 14px;
            border: 1px solid var(--border-color);
            border-radius: 8px;
            background: var(--bg-color);
            color: var(--text-main);
            font-size: 15px;
            outline: none;
        }
        .gen-input:focus { border-color: var(--primary); }
        .gen-textarea {
            width: 100%;
            padding: 10px 14px;
            border: 1px solid var(--border-color);
            border-radius: 8px;
            background: var(--bg-color);
            color: var(--text-main);
            font-size: 14px;
            resize: vertical;
            outline: none;
            font-family: inherit;
        }
        .gen-textarea:focus { border-color: var(--primary); }
        .gen-buttons { display: flex; gap: 10px; flex-wrap: wrap; }
        .gen-btn {
            padding: 10px 20px;
            border-radius: 8px;
            font-size: 14px;
            font-weight: 600;
            cursor: pointer;
            border: none;
            transition: opacity 0.15s;
        }
        .gen-btn:hover { opacity: 0.85; }
        .gen-btn:disabled { opacity: 0.5; cursor: not-allowed; }
        .gen-btn-primary { background: var(--primary); color: #fff; }
        .gen-btn-secondary { background: var(--surface-color); color: var(--text-main); border: 1px solid var(--border-color); }
        .gen-toast {
            margin-top: 12px;
            padding: 12px 16px;
            border-radius: 8px;
            font-size: 14px;
            font-weight: 500;
        }
        .stars { display: flex; gap: 8px; flex-wrap: wrap; }
        .stars label { padding: 6px 12px; border: 1px solid var(--border-color); border-radius: 8px; cursor: pointer; font-size: 14px; }
        .stars input { margin-right: 4px; }
        .sources-list { font-size: 14px; color: var(--text-muted); }
        .gen-toast.success { background: #dcfce7; color: #166534; border: 1px solid #bbf7d0; }
        .gen-toast.error { background: #fef2f2; color: #991b1b; border: 1px solid #fecaca; }
        .gen-toast.info { background: #eff6ff; color: #1e40af; border: 1px solid #bfdbfe; }
    </style>
</head>
<body>
    <div id="progress-bar"></div>

    <div class="page-wrapper">
        <nav class="nav-bar">
            <a href="/">← All Articles</a>
            <button class="theme-toggle-btn" onclick="toggleTheme()">🌓 Theme</button>
        </nav>

        <main>
            <div class="article-header">
                <h1>{{.Title}}</h1>
                <div class="meta-strip">
                    <span class="meta-badge">📅 {{.WeekLabel}}</span>
                    <span>⏱️ {{if .ReadTime}}{{.ReadTime}}{{else}}10{{end}} min read</span>
                    {{if .WordCount}}<span>• {{.WordCount}} words</span>{{end}}
                    {{if .Model}}<span>• Synthesized via {{.Model}}</span>{{end}}
                </div>
                {{if .UserNote}}
                <div class="user-note-callout">
                    <strong>Task Directive:</strong> {{.UserNote}}
                </div>
                {{end}}
            </div>

            <article class="markdown-body">
                {{.Body}}
            </article>

            <!-- Recommendation + rating form -->
            <div class="generate-section">
                <h3 class="gen-title">🎯 Rate this post &amp; pick next week's topic</h3>
                <p class="gen-subtitle">{{if .RatingCount}}Readers rated this {{.AvgRating}}★ ({{.RatingCount}}). {{end}}Leave the topic empty and next Sunday's post will be a random topic, chosen to lean towards what readers rated highly.</p>
                <form class="gen-form" id="recForm" method="POST" action="/recommend">
                    <input type="hidden" name="slug" value="{{.DateSlug}}">
                    <input type="hidden" name="token" value="{{.Token}}">
                    <div class="stars" role="radiogroup" aria-label="Rating">
                        <label><input type="radio" name="rating" value="1">1★</label>
                        <label><input type="radio" name="rating" value="2">2★</label>
                        <label><input type="radio" name="rating" value="3">3★</label>
                        <label><input type="radio" name="rating" value="4">4★</label>
                        <label><input type="radio" name="rating" value="5">5★</label>
                    </div>
                    <input type="text" name="topic" maxlength="200" class="gen-input" placeholder="Next topic (optional): e.g. io_uring internals, Raft log compaction, B-epsilon trees">
                    <textarea name="note" maxlength="500" class="gen-textarea" placeholder="Optional: what to focus on (code, math, benchmarks, beginner-friendly...)" rows="2"></textarea>
                    <div class="gen-buttons">
                        <button type="submit" class="gen-btn gen-btn-primary">Submit</button>
                    </div>
                </form>
                <div id="genToast" class="gen-toast" style="display:none;"></div>
            </div>
        </main>

        {{if .TOC}}
        <aside class="sidebar">
            <h4>Table of Contents</h4>
            <ul>
                {{range .TOC}}
                <li class="lvl-{{.Level}}">
                    <a href="#{{.ID}}">{{.Text}}</a>
                </li>
                {{end}}
            </ul>
        </aside>
        {{end}}
    </div>

    <script>
        // Reading progress bar
        window.addEventListener('scroll', () => {
            const doc = document.documentElement;
            const top = doc.scrollTop || document.body.scrollTop;
            const height = doc.scrollHeight - doc.clientHeight;
            const progress = (top / height) * 100;
            document.getElementById('progress-bar').style.width = progress + '%';
        });

        // Theme toggle
        function toggleTheme() {
            const current = document.documentElement.getAttribute('data-theme') || (window.matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light');
            const next = current === 'dark' ? 'light' : 'dark';
            document.documentElement.setAttribute('data-theme', next);
            localStorage.setItem('kma-theme', next);
        }
        (function() {
            const saved = localStorage.getItem('kma-theme');
            if (saved) document.documentElement.setAttribute('data-theme', saved);
        })();

        // Recommendation form (progressive enhancement; works without JS too)
        document.getElementById('recForm').addEventListener('submit', async (ev) => {
            ev.preventDefault();
            const form = ev.target;
            const body = new URLSearchParams(new FormData(form));
            if (!body.get('rating') && !body.get('topic').trim()) { showToast('Pick a rating or suggest a topic.', 'error'); return; }
            try {
                const res = await fetch('/recommend', { method: 'POST', body, headers: { 'Accept': 'application/json' } });
                if (res.ok) {
                    const data = await res.json();
                    showToast('✅ Thanks! Saved ' + data.saved.join(' and ') + '.', 'success');
                    form.reset();
                } else {
                    showToast('Error: ' + (await res.text()), 'error');
                }
            } catch (e) { showToast('Network error: ' + e.message, 'error'); }
        });

        function showToast(message, type) {
            const toast = document.getElementById('genToast');
            toast.textContent = message;
            toast.className = 'gen-toast ' + type;
            toast.style.display = 'block';
            setTimeout(() => { toast.style.display = 'none'; }, 7000);
        }
    </script>
</body>
</html>`

func main() {
	port := flag.Int("port", 8080, "Port to serve web traffic on")
	host := flag.String("host", "0.0.0.0", "Host interface to bind to")
	articlesPath := flag.String("dir", "", "Path to articles root directory (default: KMA_BASE_DIR/articles)")
	flag.Parse()

	// Load ../.env (next to the KMA root) without overriding the real environment.
	if execPath, err := os.Executable(); err == nil {
		loadDotEnv(filepath.Join(filepath.Dir(filepath.Dir(execPath)), ".env"))
	}
	loadDotEnv(".env")
	loadDotEnv("../.env")
	if h := os.Getenv("KMA_HOST"); h != "" {
		*host = h
	}

	// KMA_BASE_DIR: root of the KMA repo containing articles/, cron-job/, etc.
	baseDir := os.Getenv("KMA_BASE_DIR")
	if baseDir == "" {
		// Default: parent of the directory containing this binary
		execPath, err := os.Executable()
		if err == nil {
			baseDir = filepath.Dir(filepath.Dir(execPath))
		} else {
			baseDir = ".."
		}
	}
	baseDir, _ = filepath.Abs(baseDir)

	// Articles directory
	if *articlesPath == "" {
		*articlesPath = filepath.Join(baseDir, "articles")
	}
	absArticlesPath, err := filepath.Abs(*articlesPath)
	if err != nil {
		log.Fatalf("Invalid articles directory: %v", err)
	}

	// Python binary
	pythonBin := os.Getenv("PYTHON_BIN")
	if pythonBin == "" {
		if runtime.GOOS == "windows" {
			pythonBin = "python"
		} else {
			pythonBin = "python3"
		}
	}

	// Port override from KMA_PORT env var
	if portEnv := os.Getenv("KMA_PORT"); portEnv != "" {
		var envPort int
		if n, _ := fmt.Sscanf(portEnv, "%d", &envPort); n == 1 && envPort > 0 {
			*port = envPort
		}
	}

	// Ensure articles directory exists
	if err := os.MkdirAll(absArticlesPath, 0755); err != nil {
		log.Fatalf("Failed to create articles directory: %v", err)
	}

	server := NewServer(absArticlesPath, baseDir, pythonBin)

	mux := http.NewServeMux()
	mux.HandleFunc("/", server.handleIndex)
	mux.HandleFunc("/articles/", server.handleArticle)
	mux.HandleFunc("/api/articles", server.handleAPIArticles)
	mux.HandleFunc("/api/generate-status", server.handleGenerateStatus)
	mux.HandleFunc("/generate", server.handleGenerate)
	mux.HandleFunc("/queue", server.handleQueue)
	mux.HandleFunc("/health", server.handleHealth)
	mux.HandleFunc("/recommend", server.handleRecommend)
	mux.HandleFunc("/feed.xml", server.handleFeed)
	_ = formSecret()

	addr := fmt.Sprintf("%s:%d", *host, *port)
	fmt.Printf("[SERVER] KMA Markdown Web Server running\n")
	fmt.Printf("[SERVER] Base directory: %s\n", baseDir)
	fmt.Printf("[SERVER] Serving articles from: %s\n", absArticlesPath)
	fmt.Printf("[SERVER] Python binary: %s\n", pythonBin)
	fmt.Printf("[SERVER] Listening at http://%s/\n", addr)
	fmt.Printf("[SERVER] Visit http://localhost:%d/ in your browser\n", *port)

	if err := http.ListenAndServe(addr, mux); err != nil {
		log.Fatalf("[SERVER] Fatal server error: %v", err)
	}
}

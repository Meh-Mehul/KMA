package main

// Recommender extensions: .env loading, week slugs, signed recommendation form,
// ratings, RSS feed and admin token checks.

import (
	"bufio"
	"crypto/hmac"
	"crypto/rand"
	"crypto/sha256"
	"crypto/subtle"
	"encoding/hex"
	"encoding/json"
	"encoding/xml"
	"fmt"
	"html/template"
	"log"
	"net"
	"net/http"
	"os"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"
	"sync"
	"time"
)

var slugRe = regexp.MustCompile(`^\d{4}-W\d{2}(-[0-9a-z]+)?$`)

func isValidSlug(s string) bool { return slugRe.MatchString(s) }

// loadDotEnv sets variables from a KEY=VALUE file without overriding existing env.
func loadDotEnv(path string) {
	f, err := os.Open(path)
	if err != nil {
		return
	}
	defer f.Close()
	sc := bufio.NewScanner(f)
	for sc.Scan() {
		line := strings.TrimSpace(sc.Text())
		if line == "" || strings.HasPrefix(line, "#") {
			continue
		}
		line = strings.TrimPrefix(line, "export ")
		k, v, ok := strings.Cut(line, "=")
		if !ok {
			continue
		}
		k, v = strings.TrimSpace(k), strings.TrimSpace(v)
		if len(v) >= 2 && (v[0] == '"' || v[0] == '\'') && v[len(v)-1] == v[0] {
			v = v[1 : len(v)-1]
		}
		if strings.HasPrefix(v, "~/") {
			if home, err := os.UserHomeDir(); err == nil {
				v = filepath.Join(home, v[2:])
			}
		}
		if _, exists := os.LookupEnv(k); !exists {
			os.Setenv(k, v)
		}
	}
}

func formSecret() []byte {
	s := os.Getenv("FORM_SECRET")
	if s == "" {
		b := make([]byte, 32)
		_, _ = rand.Read(b)
		s = hex.EncodeToString(b)
		os.Setenv("FORM_SECRET", s)
		log.Printf("[WARN] FORM_SECRET not set; using a random one (tokens reset on restart)")
	}
	return []byte(s)
}

func formToken(slug string) string {
	m := hmac.New(sha256.New, formSecret())
	m.Write([]byte("rec:" + slug))
	return hex.EncodeToString(m.Sum(nil))[:32]
}

func checkAdmin(r *http.Request) bool {
	want := os.Getenv("ADMIN_TOKEN")
	if want == "" {
		return false
	}
	got := r.URL.Query().Get("token")
	if h := r.Header.Get("Authorization"); strings.HasPrefix(h, "Bearer ") {
		got = strings.TrimPrefix(h, "Bearer ")
	}
	return subtle.ConstantTimeCompare([]byte(got), []byte(want)) == 1
}

// ---- simple per-IP rate limiter for the public form -------------------------
type ipLimiter struct {
	mu   sync.Mutex
	hits map[string][]time.Time
}

var formLimiter = &ipLimiter{hits: map[string][]time.Time{}}

func (l *ipLimiter) allow(ip string, max int, per time.Duration) bool {
	l.mu.Lock()
	defer l.mu.Unlock()
	now := time.Now()
	var kept []time.Time
	for _, t := range l.hits[ip] {
		if now.Sub(t) < per {
			kept = append(kept, t)
		}
	}
	if len(kept) >= max {
		l.hits[ip] = kept
		return false
	}
	l.hits[ip] = append(kept, now)
	return true
}

func clientIP(r *http.Request) string {
	if os.Getenv("TRUST_PROXY") == "1" {
		if xf := r.Header.Get("X-Forwarded-For"); xf != "" {
			return strings.TrimSpace(strings.Split(xf, ",")[0])
		}
	}
	host, _, err := net.SplitHostPort(r.RemoteAddr)
	if err != nil {
		return r.RemoteAddr
	}
	return host
}

var stateMu sync.Mutex

func (s *Server) appendState(file string, obj map[string]interface{}) error {
	stateMu.Lock()
	defer stateMu.Unlock()
	dir := filepath.Join(s.baseDir, "state")
	_ = os.MkdirAll(dir, 0755)
	b, _ := json.Marshal(obj)
	f, err := os.OpenFile(filepath.Join(dir, file), os.O_APPEND|os.O_CREATE|os.O_WRONLY, 0644)
	if err != nil {
		return err
	}
	defer f.Close()
	_, err = f.Write(append(b, '\n'))
	return err
}

// ratings returns slug -> (avg, count)
func (s *Server) ratings() map[string][2]float64 {
	out := map[string][2]float64{}
	f, err := os.Open(filepath.Join(s.baseDir, "state", "ratings.jsonl"))
	if err != nil {
		return out
	}
	defer f.Close()
	sum := map[string]float64{}
	cnt := map[string]float64{}
	sc := bufio.NewScanner(f)
	for sc.Scan() {
		var r struct {
			Slug   string `json:"slug"`
			Rating int    `json:"rating"`
		}
		if json.Unmarshal(sc.Bytes(), &r) == nil && r.Rating >= 1 && r.Rating <= 5 {
			sum[r.Slug] += float64(r.Rating)
			cnt[r.Slug]++
		}
	}
	for k, c := range cnt {
		out[k] = [2]float64{sum[k] / c, c}
	}
	return out
}

// POST /recommend  fields: slug, token, topic?, note?, rating?
func (s *Server) handleRecommend(w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodPost {
		http.Error(w, "Method not allowed", http.StatusMethodNotAllowed)
		return
	}
	r.Body = http.MaxBytesReader(w, r.Body, 8<<10)
	if err := r.ParseForm(); err != nil {
		http.Error(w, "bad form", http.StatusBadRequest)
		return
	}
	slug := r.FormValue("slug")
	token := r.FormValue("token")
	if !isValidSlug(slug) || subtle.ConstantTimeCompare([]byte(token), []byte(formToken(slug))) != 1 {
		http.Error(w, "invalid form token", http.StatusForbidden)
		return
	}
	ip := clientIP(r)
	if !formLimiter.allow(ip, 10, time.Hour) {
		http.Error(w, "too many submissions, try later", http.StatusTooManyRequests)
		return
	}
	topic := strings.TrimSpace(r.FormValue("topic"))
	note := strings.TrimSpace(r.FormValue("note"))
	rating, _ := strconv.Atoi(r.FormValue("rating"))
	if len(topic) > 200 || len(note) > 500 {
		http.Error(w, "topic max 200 chars, note max 500 chars", http.StatusBadRequest)
		return
	}
	if topic == "" && (rating < 1 || rating > 5) {
		http.Error(w, "nothing to submit", http.StatusBadRequest)
		return
	}
	now := time.Now().Unix()
	ipHash := fmt.Sprintf("%x", sha256.Sum256([]byte(ip+string(formSecret()))))[:12]
	saved := []string{}
	if rating >= 1 && rating <= 5 {
		if err := s.appendState("ratings.jsonl", map[string]interface{}{"ts": now, "slug": slug, "rating": rating, "ip": ipHash}); err != nil {
			http.Error(w, "could not save", http.StatusInternalServerError)
			return
		}
		saved = append(saved, fmt.Sprintf("rating %d★", rating))
	}
	if topic != "" {
		b := make([]byte, 6)
		_, _ = rand.Read(b)
		if err := s.appendState("recommendations.jsonl", map[string]interface{}{
			"id": hex.EncodeToString(b), "ts": now, "topic": topic, "note": note, "via": "web:" + slug, "ip": ipHash,
		}); err != nil {
			http.Error(w, "could not save", http.StatusInternalServerError)
			return
		}
		saved = append(saved, "topic recommendation")
	}
	log.Printf("[RECOMMEND] %s from %s: rating=%d topic=%q", slug, ipHash, rating, topic)
	if strings.Contains(r.Header.Get("Accept"), "application/json") {
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(map[string]interface{}{"status": "ok", "saved": saved})
		return
	}
	w.Header().Set("Content-Type", "text/html; charset=utf-8")
	fmt.Fprintf(w, `<!doctype html><meta name=viewport content="width=device-width,initial-scale=1"><body style="font-family:system-ui;max-width:560px;margin:80px auto;padding:0 20px"><h2>Thanks!</h2><p>Saved your %s.</p><p><a href="/articles/%s">← back to the article</a></p>`,
		template.HTMLEscapeString(strings.Join(saved, " and ")), slug)
}

// GET /feed.xml
func (s *Server) handleFeed(w http.ResponseWriter, r *http.Request) {
	arts, err := s.listArticles()
	if err != nil {
		http.Error(w, err.Error(), http.StatusInternalServerError)
		return
	}
	base := strings.TrimRight(os.Getenv("PUBLIC_BASE_URL"), "/")
	type item struct {
		Title   string `xml:"title"`
		Link    string `xml:"link"`
		GUID    string `xml:"guid"`
		PubDate string `xml:"pubDate,omitempty"`
		Desc    string `xml:"description"`
	}
	type channel struct {
		Title string `xml:"title"`
		Link  string `xml:"link"`
		Desc  string `xml:"description"`
		Items []item `xml:"item"`
	}
	type rss struct {
		XMLName xml.Name `xml:"rss"`
		Version string   `xml:"version,attr"`
		Channel channel  `xml:"channel"`
	}
	ch := channel{Title: "KMA Weekly Deep Dives", Link: base + "/", Desc: "One deep technical long-read every Sunday"}
	for i, a := range arts {
		if i >= 50 {
			break
		}
		pub := ""
		if t, err := time.Parse("2006-01-02T15:04:05Z", a.GeneratedAt); err == nil {
			pub = t.Format(time.RFC1123Z)
		}
		link := base + "/articles/" + a.Slug
		ch.Items = append(ch.Items, item{Title: a.Title, Link: link, GUID: link, PubDate: pub, Desc: a.Excerpt})
	}
	w.Header().Set("Content-Type", "application/rss+xml; charset=utf-8")
	_, _ = w.Write([]byte(xml.Header))
	enc := xml.NewEncoder(w)
	enc.Indent("", "  ")
	_ = enc.Encode(rss{Version: "2.0", Channel: ch})
}

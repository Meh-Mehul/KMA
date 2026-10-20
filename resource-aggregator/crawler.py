import argparse
import base64
import hashlib
import json
from pathlib import Path
import random
import re
import sys
import time
from collections import deque
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup
from playwright.sync_api import sync_playwright
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.metrics.pairwise import cosine_similarity

try:
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).resolve().parent.parent / ".env")
except ImportError:
    pass


def parse_queue_file(queue_path=None):
    """
    Parses the queue-order.txt file.
    Supports comments starting with # and extracts URL and user instructions.
    Format: Link: <url>   \\n<instruction> (or simply <url>)
    """
    if queue_path is None:
        candidates = [
            Path("queue-order.txt"),
            Path(__file__).resolve().parent.parent / "queue-order.txt",
            Path(__file__).resolve().parent / "queue-order.txt"
        ]
        for candidate in candidates:
            if candidate.exists():
                queue_path = candidate
                break

    if queue_path is None or not Path(queue_path).exists():
        print("Warning: queue-order.txt not found.")
        return []

    entries = []
    content = Path(queue_path).read_text(encoding="utf-8")

    for line in content.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue

        # Extract url and optional user instruction/note
        match = re.match(r"^(?:Link:\s*)?(\S+)(?:\s*(?:\\n|\n|\t)\s*(.*))?$", line)
        if match:
            url = match.group(1).strip()
            note = match.group(2).strip() if match.group(2) else ""
            entries.append({
                "url": url,
                "note": note
            })

    return entries


class WebCrawler:
    def __init__(
        self,
        out_dir="scraped_data",
        max_depth=2,
        links_per_page=5,
        timeout=30,
        get_images=True,
        k=None,
        i=None,
        output_dir=None
    ):
        if output_dir is not None:
            out_dir = output_dir

        if k is not None:
            links_per_page = k

        if i is not None:
            get_images = i

        self.out_dir = Path(out_dir)
        self.output_dir = self.out_dir
        self.max_depth = max_depth
        self.links_per_page = links_per_page
        self.timeout = timeout
        self.get_images = get_images

        self.visited = set()
        self.manifest = {}

        self.out_dir.mkdir(
            parents=True,
            exist_ok=True
        )

        self.playwright = None
        self.browser = None
        self.page = None

    def _normalize_url(self, url):
        parsed = urlparse(url)
        parsed = parsed._replace(fragment="")
        return parsed.geturl()

    def _make_page_id(self, url):
        hash_value = hashlib.sha1(
            url.encode("utf-8")
        ).hexdigest()[:10]

        return f"page_{hash_value}"

    ## Main for starting bfs
    def crawl(self, start_url, user_note=None):
        start_url = self._normalize_url(start_url)
        print(f"[CRAWLER] Starting BFS crawl for: {start_url}")
        if user_note:
            print(f"[CRAWLER] User note: {user_note}")

        self.playwright = sync_playwright().start()

        self.browser = self.playwright.chromium.launch(
            headless=True
        )

        self.page = self.browser.new_page()

        # BFS queue storing: (url, depth, parent_url, relevance)
        queue = deque([
            (start_url, 0, None, 1.0)
        ])

        try:
            while queue:
                url, depth, parent_url, relevance = queue.popleft()

                url = self._normalize_url(url)

                if url in self.visited:
                    continue

                related_links = self._crawl_page(
                    url=url,
                    depth=depth,
                    parent_url=parent_url,
                    relevance=relevance,
                    user_note=user_note if depth == 0 else None
                )

                if depth < self.max_depth and related_links:
                    for link, score in related_links:
                        if link not in self.visited:
                            queue.append((
                                link,
                                depth + 1,
                                url,
                                score
                            ))

        finally:
            self._save_manifest()
            self._generate_index_html(user_note=user_note)

            self.browser.close()
            self.playwright.stop()
            print(f"[CRAWLER] Crawl completed. Artifacts saved in: {self.out_dir}")
            return self.out_dir

    def _crawl_page(
        self,
        url,
        depth,
        parent_url,
        relevance,
        user_note=None
    ):
        if depth > self.max_depth:
            return []

        url = self._normalize_url(url)

        if url in self.visited:
            return []

        self.visited.add(url)

        print(
            f"[Depth {depth}] {url}"
        )

        html = self._download_page(url)

        if html is None:
            return []

        soup = BeautifulSoup(
            html,
            "html.parser"
        )

        # Extract page title before decomposing elements
        page_title = soup.title.string.strip() if (soup.title and soup.title.string) else url

        # Remove elements that don't contain useful
        # readable page content.
        for element in soup([
            "script",
            "style",
            "noscript",
            "svg",
            "nav",
            "footer",
            "aside",
            "iframe"
        ]):
            element.decompose()

        page_text = self._extract_text(soup)

        page_id = self._make_page_id(url)

        text_filename = f"{page_id}.txt"

        self._save_text(
            text_filename,
            url,
            page_text
        )

        image_files = []
        if self.get_images:
            image_files = self._download_images(
                soup=soup,
                page_url=url,
                page_id=page_id
            )

        html_filename = f"{page_id}.html"
        self._save_mobile_html(
            page_id=page_id,
            url=url,
            title=page_title,
            soup=soup,
            image_files=image_files,
            depth=depth,
            user_note=user_note
        )

        related_links = self._find_related_links(
            soup=soup,
            page_url=url,
            page_text=page_text
        )

        related_link_data = []

        for link, score in related_links:
            related_link_data.append({
                "url": link,
                "relevance": score
            })

        self.manifest[url] = {
            "page_id": page_id,
            "url": url,
            "title": page_title,
            "depth": depth,
            "parent_url": parent_url,
            "relevance": relevance,
            "user_note": user_note,
            "text_file": text_filename,
            "html_file": html_filename,
            "images": image_files,
            "related_links": related_link_data
        }

        self._save_manifest()

        for link, score in related_links:
            print(
                f"  -> related "
                f"{score:.3f}: {link}"
            )

        return related_links

    def _download_page(self, url):
        try:
            response = self.page.goto(
                url,
                wait_until="domcontentloaded",
                timeout=self.timeout * 1000
            )

            if response is None:
                return None

            # Give client-side rendering a chance to finish.
            try:
                self.page.wait_for_load_state(
                    "networkidle",
                    timeout=min(self.timeout, 10) * 1000
                )
            except Exception:
                pass

        except Exception as error:
            print(
                f"Failed to load {url}: {error}"
            )
            return None

        try:
            return self.page.content()

        except Exception as error:
            print(
                f"Failed to get HTML for {url}: {error}"
            )
            return None

    def _extract_text(self, soup):
        main = (
            soup.find("main")
            or soup.find("article")
            or soup.find(id=re.compile(r"content|article|main", re.I))
            or soup.find(class_=re.compile(r"content|article|post|entry", re.I))
        )

        if main:
            text = main.get_text(
                separator=" ",
                strip=True
            )
        else:
            text = soup.get_text(
                separator=" ",
                strip=True
            )

        text = re.sub(
            r"\s+",
            " ",
            text
        )

        return text.strip()

    def _save_text(
        self,
        filename,
        url,
        text
    ):
        path = self.out_dir / filename

        content = (
            f"URL: {url}\n\n"
            f"{text}"
        )

        path.write_text(
            content,
            encoding="utf-8"
        )

        print(
            f"  [TEXT] {filename}"
        )

    def _save_mobile_html(
        self,
        page_id,
        url,
        title,
        soup,
        image_files,
        depth=0,
        user_note=None
    ):
        """
        Generates a clean, mobile-first responsive HTML reader view.
        Serves images locally and strips web clutter.
        """
        url_to_local_image = {
            item["url"]: item["filename"] for item in image_files
        }

        # Clone or select main content block
        main_content = (
            soup.find("main")
            or soup.find("article")
            or soup.find(id=re.compile(r"content|article|main", re.I))
            or soup.find(class_=re.compile(r"content|article|post|entry", re.I))
            or soup.find("body")
        )

        content_html = ""
        if main_content:
            # Map remote images to locally saved images
            for img in main_content.find_all("img"):
                src = self._get_image_url(img)
                if src:
                    full_src = urljoin(url, src)
                    if full_src in url_to_local_image:
                        img["src"] = url_to_local_image[full_src]
                        if img.has_attr("srcset"):
                            del img["srcset"]
                        if img.has_attr("data-src"):
                            del img["data-src"]

            content_html = str(main_content)
        else:
            content_html = f"<p>{title}</p>"

        user_note_html = ""
        if user_note:
            user_note_html = f"""
            <div class="note-box">
                <span class="note-badge">Task Note</span> {user_note}
            </div>
            """

        mobile_html = f"""<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0, maximum-scale=5.0">
    <title>{title}</title>
    <style>
        :root {{
            --bg-color: #ffffff;
            --text-color: #1f2328;
            --muted-color: #656d76;
            --border-color: #d0d7de;
            --card-bg: #f6f8fa;
            --link-color: #0969da;
            --code-bg: #f6f8fa;
        }}
        @media (prefers-color-scheme: dark) {{
            :root {{
                --bg-color: #0d1117;
                --text-color: #e6edf3;
                --muted-color: #8b949e;
                --border-color: #30363d;
                --card-bg: #161b22;
                --link-color: #58a6ff;
                --code-bg: #161b22;
            }}
        }}
        * {{
            box-sizing: border-box;
        }}
        body {{
            font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
            line-height: 1.68;
            color: var(--text-color);
            background-color: var(--bg-color);
            margin: 0;
            padding: 16px;
            font-size: 17px;
            word-wrap: break-word;
        }}
        .container {{
            max-width: 720px;
            margin: 0 auto;
        }}
        header {{
            margin-bottom: 24px;
            padding-bottom: 16px;
            border-bottom: 1px solid var(--border-color);
        }}
        .nav-bar {{
            display: flex;
            justify-content: space-between;
            align-items: center;
            font-size: 14px;
            margin-bottom: 12px;
        }}
        .nav-bar a {{
            color: var(--link-color);
            text-decoration: none;
            font-weight: 500;
        }}
        h1 {{
            font-size: 24px;
            line-height: 1.3;
            margin: 12px 0;
        }}
        .meta-bar {{
            font-size: 13px;
            color: var(--muted-color);
            word-break: break-all;
        }}
        .note-box {{
            background: var(--card-bg);
            border-left: 4px solid var(--link-color);
            padding: 10px 14px;
            margin: 14px 0;
            border-radius: 4px;
            font-size: 15px;
        }}
        .note-badge {{
            background: var(--link-color);
            color: #fff;
            padding: 2px 6px;
            border-radius: 3px;
            font-size: 11px;
            font-weight: bold;
            text-transform: uppercase;
            margin-right: 6px;
        }}
        img {{
            max-width: 100%;
            height: auto;
            border-radius: 6px;
            display: block;
            margin: 20px auto;
            box-shadow: 0 1px 3px rgba(0,0,0,0.12);
        }}
        pre, code {{
            font-family: ui-monospace, SFMono-Regular, Consolas, monospace;
            background-color: var(--code-bg);
            border-radius: 6px;
        }}
        pre {{
            padding: 14px;
            overflow-x: auto;
            font-size: 14px;
            line-height: 1.45;
            border: 1px solid var(--border-color);
        }}
        code {{
            padding: 2px 5px;
            font-size: 0.9em;
        }}
        blockquote {{
            margin: 16px 0;
            padding: 0 16px;
            color: var(--muted-color);
            border-left: 4px solid var(--border-color);
        }}
        a {{
            color: var(--link-color);
        }}
    </style>
</head>
<body>
    <div class="container">
        <header>
            <div class="nav-bar">
                <a href="index.html">&larr; Back to Digest Index</a>
                <span>Depth {depth}</span>
            </div>
            <h1>{title}</h1>
            <div class="meta-bar">
                Original: <a href="{url}" target="_blank" rel="noopener">{url}</a>
            </div>
            {user_note_html}
        </header>
        <main class="article-body">
            {content_html}
        </main>
    </div>
</body>
</html>
"""
        html_path = self.out_dir / f"{page_id}.html"
        html_path.write_text(mobile_html, encoding="utf-8")
        print(f"  [HTML] {page_id}.html (mobile view)")

    def _generate_index_html(self, user_note=None):
        """
        Generates an index.html file in the output directory.
        Serves as a mobile-optimized portal for the article and its explored links.
        """
        cards_html = []

        # Sort pages by depth then relevance
        sorted_pages = sorted(
            self.manifest.values(),
            key=lambda item: (item.get("depth", 0), -(item.get("relevance") or 0))
        )

        for page in sorted_pages:
            depth = page.get("depth", 0)
            depth_badge = "Root Article" if depth == 0 else f"Related Depth {depth}"
            relevance = page.get("relevance")
            relevance_str = f"Relevance: {relevance:.2f}" if relevance is not None else "Root"
            images_count = len(page.get("images", []))
            html_file = page.get("html_file", "#")
            title = page.get("title", page.get("url"))

            cards_html.append(f"""
            <div class="card">
                <div class="card-header">
                    <span class="badge badge-depth">{depth_badge}</span>
                    <span class="badge badge-score">{relevance_str}</span>
                    <span class="badge badge-images">{images_count} images</span>
                </div>
                <h3><a href="{html_file}">{title}</a></h3>
                <div class="card-url"><a href="{page.get('url')}" target="_blank">{page.get('url')}</a></div>
            </div>
            """)

        user_note_block = ""
        if user_note:
            user_note_block = f"""
            <div class="task-card">
                <strong>Target Instruction:</strong> {user_note}
            </div>
            """

        index_html = f"""<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>KMA Article Digest - Portal</title>
    <style>
        :root {{
            --bg: #f8fafc;
            --card-bg: #ffffff;
            --text: #0f172a;
            --muted: #64748b;
            --primary: #2563eb;
            --border: #e2e8f0;
        }}
        @media (prefers-color-scheme: dark) {{
            :root {{
                --bg: #0f172a;
                --card-bg: #1e293b;
                --text: #f8fafc;
                --muted: #94a3b8;
                --primary: #38bdf8;
                --border: #334155;
            }}
        }}
        body {{
            font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
            background: var(--bg);
            color: var(--text);
            margin: 0;
            padding: 16px;
        }}
        .container {{
            max-width: 720px;
            margin: 0 auto;
        }}
        h1 {{
            font-size: 22px;
            margin-bottom: 8px;
        }}
        .task-card {{
            background: var(--card-bg);
            border-left: 4px solid var(--primary);
            padding: 12px 16px;
            margin: 16px 0;
            border-radius: 6px;
            font-size: 15px;
            box-shadow: 0 1px 3px rgba(0,0,0,0.05);
        }}
        .card {{
            background: var(--card-bg);
            border: 1px solid var(--border);
            border-radius: 8px;
            padding: 16px;
            margin-bottom: 12px;
            box-shadow: 0 1px 2px rgba(0,0,0,0.05);
        }}
        .card h3 {{
            margin: 8px 0;
            font-size: 18px;
        }}
        .card h3 a {{
            color: var(--primary);
            text-decoration: none;
        }}
        .card-header {{
            display: flex;
            gap: 8px;
            flex-wrap: wrap;
        }}
        .badge {{
            font-size: 12px;
            padding: 3px 8px;
            border-radius: 9999px;
            font-weight: 500;
        }}
        .badge-depth {{
            background: #e0e7ff;
            color: #3730a3;
        }}
        .badge-score {{
            background: #dcfce7;
            color: #166534;
        }}
        .badge-images {{
            background: #fef3c7;
            color: #92400e;
        }}
        .card-url {{
            font-size: 13px;
            color: var(--muted);
            word-break: break-all;
        }}
        .card-url a {{
            color: var(--muted);
        }}
    </style>
</head>
<body>
    <div class="container">
        <h1>KMA Article Digest Portal</h1>
        <p style="color: var(--muted); font-size: 14px; margin-top: 0;">Total articles aggregated: {len(sorted_pages)}</p>
        {user_note_block}
        <div class="cards-list">
            {"".join(cards_html)}
        </div>
    </div>
</body>
</html>
"""
        index_path = self.out_dir / "index.html"
        index_path.write_text(index_html, encoding="utf-8")
        print(f"  [PORTAL] Generated mobile index: {index_path.name}")

    def _find_related_links(
        self,
        soup,
        page_url,
        page_text
    ):
        candidates = []

        current_domain = urlparse(
            page_url
        ).netloc

        for anchor in soup.find_all(
            "a",
            href=True
        ):
            href = anchor["href"].strip()

            if not href:
                continue

            if href.startswith((
                "#",
                "mailto:",
                "javascript:",
                "tel:"
            )):
                continue

            link_url = urljoin(
                page_url,
                href
            )

            parsed_url = urlparse(
                link_url
            )

            if parsed_url.scheme not in (
                "http",
                "https"
            ):
                continue

            # Stay on the same domain.
            if parsed_url.netloc != current_domain:
                continue

            # Filter out non-article and static asset files
            non_article_exts = (
                ".pdf", ".zip", ".gz", ".tar", ".mp4", ".mp3",
                ".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".bmp", ".ico",
                ".css", ".js", ".json", ".xml", ".rss", ".atom",
                ".woff", ".woff2", ".ttf", ".eot", ".map"
            )
            if parsed_url.path.lower().endswith(non_article_exts):
                continue

            link_url = self._normalize_url(
                link_url
            )

            if link_url in self.visited:
                continue

            link_text = anchor.get_text(
                " ",
                strip=True
            )

            # Also enrich link text with path words for better TF-IDF
            path_tokens = re.sub(r"[/_-]+", " ", parsed_url.path).strip()
            combined_text = f"{link_text} {path_tokens}".strip()

            if len(combined_text) < 3:
                continue

            candidates.append(
                (link_url, combined_text)
            )

        if not candidates:
            return []

        # Deduplicate candidates by URL while retaining longest text
        candidate_dict = {}
        for l_url, l_txt in candidates:
            if l_url not in candidate_dict or len(l_txt) > len(candidate_dict[l_url]):
                candidate_dict[l_url] = l_txt

        unique_candidates = list(candidate_dict.items())

        documents = [page_text]

        for _, link_text in unique_candidates:
            documents.append(link_text)

        try:
            vectorizer = TfidfVectorizer(
                stop_words="english"
            )

            vectors = vectorizer.fit_transform(
                documents
            )

            page_vector = vectors[0]

            scores = cosine_similarity(
                page_vector,
                vectors[1:]
            ).flatten()

        except ValueError:
            return []

        scored_links = []

        for index, (link_url, _) in enumerate(
            unique_candidates
        ):
            score = float(scores[index])
            scored_links.append(
                (
                    link_url,
                    score
                )
            )

        scored_links.sort(
            key=lambda item: item[1],
            reverse=True
        )

        return scored_links[
            :self.links_per_page
        ]

    def _download_images(
        self,
        soup,
        page_url,
        page_id
    ):
        image_files = []

        images = soup.find_all("img")

        image_number = 0

        for image in images:
            image_url = self._get_image_url(
                image
            )

            if not image_url:
                continue

            # Handle base64 data URIs directly
            if image_url.startswith("data:image/"):
                try:
                    match = re.search(r"data:image/([a-zA-Z0-9\+\-]+);base64,(.*)", image_url)
                    if not match:
                        continue
                    ext_part = match.group(1).lower()
                    b64_data = match.group(2)
                    extension = ".png" if "png" in ext_part else (".jpg" if "jpeg" in ext_part else f".{ext_part}")

                    image_number += 1
                    nearby_text = self._get_nearby_text(image)
                    name = self._sanitize_filename(nearby_text) or "data_image"
                    filename = f"{page_id}_{image_number:03d}_{name}{extension}"

                    image_path = self.out_dir / filename
                    image_path.write_bytes(base64.b64decode(b64_data))

                    image_files.append({
                        "url": image_url,
                        "filename": filename,
                        "nearby_text": nearby_text
                    })
                    print(f"  [IMAGE] {filename} (data URI)")
                    continue
                except Exception as e:
                    continue

            image_url = urljoin(
                page_url,
                image_url
            )

            try:
                response = self.page.request.get(
                    image_url,
                    timeout=self.timeout * 1000
                )

                if not response.ok:
                    continue

                content_type = response.headers.get(
                    "content-type",
                    ""
                )

                if not (content_type.startswith("image/") or self._get_extension(image_url) != ".img"):
                    continue

                image_number += 1

                nearby_text = (
                    self._get_nearby_text(
                        image
                    )
                )

                filename = (
                    self._make_image_filename(
                        page_id=page_id,
                        image_number=image_number,
                        nearby_text=nearby_text,
                        image_url=image_url
                    )
                )

                image_path = (
                    self.out_dir / filename
                )

                image_path.write_bytes(
                    response.body()
                )

                image_files.append({
                    "url": image_url,
                    "filename": filename,
                    "nearby_text": nearby_text
                })

                print(
                    f"  [IMAGE] {filename}"
                )

            except Exception as error:
                print(
                    f"  Failed image "
                    f"{image_url}: {error}"
                )

        return image_files

    def _get_image_url(self, image):
        # Check src
        src = image.get("src")
        if src and not src.startswith("data:image/gif;base64,R0lGOD"):
            return src

        # Common lazy-loading attributes
        for attribute in [
            "data-src",
            "data-lazy-src",
            "data-original",
            "data-actualsrc"
        ]:
            value = image.get(attribute)
            if value:
                return value

        # srcset fallback
        srcset = image.get("srcset")
        if srcset:
            first_image = srcset.split(",")[0]
            return first_image.strip().split(" ")[0]

        if src:
            return src

        return None

    def _get_nearby_text(self, image):
        # 1. alt text
        alt = image.get(
            "alt",
            ""
        ).strip()

        if alt:
            return alt

        # 2. Figure caption
        figure = image.find_parent(
            "figure"
        )

        if figure:
            caption = figure.find(
                "figcaption"
            )

            if caption:
                text = caption.get_text(
                    " ",
                    strip=True
                )

                if text:
                    return text

        # 3. Parent element
        parent = image.parent

        if parent:
            text = parent.get_text(
                " ",
                strip=True
            )

            if text:
                return text[:80]

        # 4. Nearby paragraph/heading
        previous = image.find_previous(
            [
                "p",
                "h1",
                "h2",
                "h3",
                "h4",
                "h5",
                "figcaption"
            ]
        )

        if previous:
            return previous.get_text(
                " ",
                strip=True
            )[:80]

        return "image"

    def _make_image_filename(
        self,
        page_id,
        image_number,
        nearby_text,
        image_url
    ):
        name = self._sanitize_filename(
            nearby_text
        )

        if not name:
            name = "image"

        extension = self._get_extension(
            image_url
        )

        return (
            f"{page_id}_"
            f"{image_number:03d}_"
            f"{name}"
            f"{extension}"
        )

    def _get_extension(self, url):
        path = urlparse(url).path

        extension = Path(
            path
        ).suffix.lower()

        valid_extensions = {
            ".jpg",
            ".jpeg",
            ".png",
            ".gif",
            ".webp",
            ".bmp",
            ".svg"
        }

        if extension in valid_extensions:
            return extension

        return ".img"

    def _sanitize_filename(self, text):
        text = text.lower()

        text = re.sub(
            r"[^a-z0-9]+",
            "_",
            text
        )

        text = text.strip("_")

        return text[:80]

    def _save_manifest(self):
        manifest_path = (
            self.out_dir / "manifest.json"
        )

        manifest_path.write_text(
            json.dumps(
                self.manifest,
                indent=4,
                ensure_ascii=False
            ),
            encoding="utf-8"
        )

    def crawl_from_queue(self, queue_path=None, pick="random"):
        """
        Picks a topic from the queue and executes the crawl.
        """
        entries = parse_queue_file(queue_path)
        if not entries:
            print("[QUEUE] No valid items found in queue.")
            return

        if pick == "random":
            selected = random.choice(entries)
        else:
            selected = entries[0]

        url = selected["url"]
        note = selected.get("note", "")

        print(f"[QUEUE] Selected: {url}")
        if note:
            print(f"[QUEUE] Instructions: {note}")

        return self.crawl(start_url=url, user_note=note)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="KMA Resource Aggregator Web Crawler")
    parser.add_argument("--url", type=str, help="Direct URL to crawl")
    parser.add_argument("--note", type=str, default=None, help="User instruction or prompt for the article")
    parser.add_argument("--queue", type=str, default=None, help="Path to queue-order.txt")
    parser.add_argument("-k", "--links", type=int, default=5, help="Number of related links to explore per page")
    parser.add_argument("-d", "--depth", type=int, default=2, help="Max depth for BFS exploration")
    parser.add_argument("-t", "--timeout", type=int, default=30, help="Page request timeout in seconds")
    parser.add_argument("-o", "--out", type=str, default="scraped_data", help="Output directory for aggregated files")
    parser.add_argument("--no-images", action="store_true", help="Disable downloading images (I flag)")
    parser.add_argument("--first", action="store_true", help="Pick first queue item instead of random")

    args = parser.parse_args()

    crawler = WebCrawler(
        out_dir=args.out,
        max_depth=args.depth,
        links_per_page=args.links,
        timeout=args.timeout,
        get_images=not args.no_images
    )

    if args.url:
        crawler.crawl(start_url=args.url, user_note=args.note)
    else:
        pick_mode = "first" if args.first else "random"
        crawler.crawl_from_queue(queue_path=args.queue, pick=pick_mode)

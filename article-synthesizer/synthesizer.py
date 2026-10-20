import argparse
import datetime
import json
import os
from pathlib import Path
import re
import shutil
import sys
import time

try:
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).resolve().parent.parent / ".env")
except ImportError:
    pass

try:
    from groq import Groq
except ImportError:
    Groq = None


# Detailed master instruction prompt template for Groq
SYSTEM_PROMPT = """CRITICAL DIRECTIVE: You are NOT an AI assistant writing a tutorial. You are a senior engineer/researcher who has spent years in the trenches with this technology. Write like a human expert, not like a language model. NEVER use phrases like "In this article, we will explore...", "In conclusion...", "It's worth noting that...", "As we can see...", "Let's dive into...", "In summary...", "To summarize...", or any other AI-flavored filler. Write with the confidence, specificity, and occasional frustration of someone who has actually debugged this at 2am.

You are an elite technical educator, principal engineer, and master technical writer.
Your job is to read raw research notes, scraped web content, and an image catalog, and transform them into an authoritative, deeply educational, and complete "10-minute long read" technical article formatted in clean GitHub-Flavored Markdown.

Core Editorial Directives:
1. DEPTH AND SUBSTANCE:
   - Target length: a substantial, comprehensive 10-minute read (~2,000 to 2,500 words).
   - Do NOT produce a superficial summary, short bulleted digest, or generic overview.
   - Teach the topic from first principles up to practical implementation nuances.
   - Explain *why* things are designed the way they are, not just *what* they are.
   - Use first-person plural naturally where it fits: "We allocate...", "Let's trace through...", "The trick here is..."
   - Include opinionated statements where warranted: "The decision to use X here was frankly brilliant because...", "Most tutorials get this wrong..."
   - Reference real paper names, authors, and years when applicable (e.g., "as Lamport showed in his 1978 paper on Time, Clocks, and the Ordering of Events...")
   - Use em-dashes and parentheticals naturally, the way a thoughtful writer would.
   - Frame complex sections with "war stories" style context: what breaks in production, what surprised you, what the documentation doesn't tell you.

2. USER TASK / PEDAGOGICAL DIRECTIVE:
   - If the user provides a specific task note or pedagogical instruction, it is your PRIMARY instruction.
   - Adhere strictly to the requested teaching style (e.g. step-by-step with easy examples, chronological chapters, intuitive mental models, etc.).

3. INTEGRATION OF LOCAL IMAGES:
   - You are provided with an IMAGE CATALOG containing available local image filenames, alt text, and nearby captions.
   - You MUST embed relevant images directly into the article body using standard markdown syntax:
     ![Descriptive Caption](filename)
   - Place each image inside the exact conceptual section where it illustrates the text.
   - Immediately follow each image with an italicized explanation (*Figure: ...*) clarifying what the visual conveys.
   - Use ONLY filenames that exist in the provided Image Catalog. Never invent image names.
   - If an image is a generic logo, social icon, or non-informative badge, omit it. Feature all architectural diagrams, data flow charts, formulas, graphs, and conceptual schematics.

4. ARTICLE ARCHITECTURE:
   - # Comprehensive & Engaging Title (no "A Deep Dive Into..." or "Everything You Need to Know About...")
   - Metadata Block:
     > ⏱️ **Read Time**: ~10 min read | 🎯 **Target Level**: Practitioner / Intermediate to Advanced | 📅 **Topic Deep-Dive**
   - **Table of Contents**: Linked anchor list for easy navigation.
   - **Section 1: The Problem This Solves**:
     - The real-world pain point, not a textbook definition. What broke? What was slow? What was impossible before?
     - Historical context if relevant — who invented this and why were they frustrated enough to do so?
   - **Section 2: First Principles & Core Architecture**:
     - Deconstruction of the fundamental concepts, data structures, or theoretical foundations.
     - Do NOT start with "In this section, we will..." — just start explaining.
   - **Section 3: Deep Technical Mechanics (The Meat)**:
     - Exhaustive step-by-step breakdown of how the system/algorithm/technology actually works.
     - Concrete diagrams (using local images or text diagrams) and clear mathematical / algorithmic reasoning.
     - Well-commented code blocks with syntax highlighting (e.g. ```python, ```cpp, ```go).
   - **Section 4: Hands-On Walkthrough & Practical Examples**:
     - Concrete, worked-out examples that demonstrate the concept end-to-end.
   - **Section 5: Real-World Pitfalls, Trade-Offs & Edge Cases**:
     - Performance benchmarks, memory overhead, scaling bottlenecks, and engineering compromises.
     - Common beginner mistakes and how production systems mitigate them.
   - **Section 6: Cheat Sheet & Key Takeaways**:
     - High-density bullet list summarizing the most critical points.
   - **Section 7: References & Attribution**:
     - Clean list linking back to the source research URLs.

5. FORMATTING & STYLE:
   - Use GitHub-Flavored Markdown: headers (##, ###), tables, bold text, code blocks, and quote callouts (> [!NOTE], > [!TIP], > [!IMPORTANT]).
   - Maintain a confident, direct, and highly technical tone throughout. No hedging, no filler.
"""


USER_PROMPT_TEMPLATE = """Please synthesize the following research materials into a comprehensive, complete 10-minute read technical article.

=============================
USER INSTRUCTION / TASK NOTE
=============================
{user_note}

=============================
PRIMARY RESEARCH SOURCE
=============================
Title: {primary_title}
URL: {primary_url}

=============================
AVAILABLE IMAGE CATALOG
=============================
{image_catalog}

=============================
RESEARCH EXCERPTS & CONTENT
=============================
{research_content}

=============================
FINAL INSTRUCTIONS
=============================
Write the full, complete, in-depth markdown article now.
Do NOT start sections with generic phrases like "In this section..." or "Now let's look at...". Write like an engineer who has actually implemented this, not like a tutorial writer.
Ensure you embed the appropriate images from the catalog using ![Alt text](filename).
Target a rich, deep ~2,000 - 2,500 word read that thoroughly explains the material.
Do NOT abbreviate, truncate, or leave sections as "exercise for reader". Teach it fully.
"""


class ArticleSynthesizer:
    def __init__(
        self,
        api_key=None,
        model=None,
        articles_root="../articles",
        max_input_tokens=18000,
        max_output_tokens=6144
    ):
        """
        Initializes the article synthesizer.
        Default model: llama-3.3-70b-versatile (better writing quality).
        Override with GROQ_MODEL env var or --model argument.
        """
        self.api_key = api_key or os.environ.get("GROQ_API_KEY")
        self.model = model or os.environ.get("GROQ_MODEL", "llama-3.3-70b-versatile")
        self.articles_root = Path(articles_root)
        self.max_input_tokens = max_input_tokens
        self.max_output_tokens = max_output_tokens

        self.articles_root.mkdir(
            parents=True,
            exist_ok=True
        )

        if not self.api_key:
            print("[WARN] GROQ_API_KEY not found in environment or arguments.")
            print("[WARN] Groq synthesis will require GROQ_API_KEY to execute.")

        self.client = None
        if Groq and self.api_key:
            self.client = Groq(api_key=self.api_key)

    def load_scraped_data(self, scraped_dir):
        """
        Loads manifest and parsed content from the crawler output folder.
        """
        scraped_path = Path(scraped_dir)
        manifest_path = scraped_path / "manifest.json"

        if not manifest_path.exists():
            raise FileNotFoundError(f"Manifest not found in {scraped_path}")

        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))

        pages = []
        all_images = []
        primary_page = None
        user_note = ""

        # Gather pages sorted by depth, then relevance
        for url, data in manifest.items():
            text_file = data.get("text_file")
            text_content = ""
            if text_file and (scraped_path / text_file).exists():
                text_content = (scraped_path / text_file).read_text(encoding="utf-8")

            page_info = {
                "url": url,
                "title": data.get("title", url),
                "depth": data.get("depth", 0),
                "relevance": data.get("relevance", 1.0),
                "user_note": data.get("user_note") or "",
                "text": text_content,
                "images": data.get("images", [])
            }

            if page_info["user_note"] and not user_note:
                user_note = page_info["user_note"]

            if page_info["depth"] == 0 and primary_page is None:
                primary_page = page_info

            pages.append(page_info)

            # Collect image candidates
            for img in data.get("images", []):
                filename = img.get("filename")
                if filename and (scraped_path / filename).exists():
                    all_images.append({
                        "filename": filename,
                        "nearby_text": img.get("nearby_text", ""),
                        "url": img.get("url", ""),
                        "page_title": data.get("title", "")
                    })

        if primary_page is None and pages:
            primary_page = pages[0]

        # Sort remaining pages by relevance descending
        pages.sort(key=lambda p: (p["depth"], -p["relevance"]))

        return {
            "scraped_path": scraped_path,
            "manifest": manifest,
            "primary_page": primary_page,
            "pages": pages,
            "images": all_images,
            "user_note": user_note
        }

    def _format_image_catalog(self, images):
        """
        Formats available images into a catalog for the LLM prompt.
        """
        if not images:
            return "No local images available for this crawl."

        lines = []
        for i, img in enumerate(images, 1):
            desc = img["nearby_text"].strip() if img["nearby_text"] else "Diagram/Illustration"
            lines.append(
                f"- Filename: `{img['filename']}`\n"
                f"  Caption/Context: {desc}\n"
                f"  From Page: {img['page_title']}"
            )

        return "\n".join(lines)

    def _budget_research_content(self, pages):
        """
        Trims and budgets text from pages to prevent exceeding Groq TPM limits.
        Prioritizes primary page (depth 0), followed by top relevant child pages.
        """
        sections = []
        estimated_words = 0
        max_words = int(self.max_input_tokens * 0.70)  # Conservative word budget

        for page in pages:
            url = page["url"]
            title = page["title"]
            depth = page["depth"]
            text = page["text"]

            # Remove URL header line if present
            text = re.sub(r"^URL:\s*\S+\s*", "", text)
            words = text.split()

            if depth == 0:
                # Primary page: allocate up to 2,500 words
                chunk = " ".join(words[:2500])
                sections.append(
                    f"### Primary Article: {title} (URL: {url})\n{chunk}\n"
                )
                estimated_words += len(words[:2500])
            else:
                # Child pages: allocate up to 800 words each until budget reached
                remaining = max_words - estimated_words
                if remaining <= 200:
                    break

                allowance = min(800, remaining)
                chunk = " ".join(words[:allowance])
                sections.append(
                    f"### Related Deep Link: {title} (URL: {url}, Relevance: {page['relevance']:.2f})\n{chunk}\n"
                )
                estimated_words += len(words[:allowance])

        return "\n\n".join(sections)

    def synthesize(
        self,
        scraped_dir,
        date_str=None,
        target_dir=None,
        user_note_override=None
    ):
        """
        Main method: loads scraped resources, calls Groq agent,
        creates dated directory, saves article.md, and copies images.
        """
        if date_str is None:
            date_str = datetime.date.today().strftime("%Y-%m-%d")

        print(f"[SYNTHESIZER] Ingesting scraped resources from: {scraped_dir}")
        data = self.load_scraped_data(scraped_dir)

        primary = data["primary_page"]
        user_note = user_note_override or data["user_note"] or "Synthesize an in-depth, complete technical explanation."
        images = data["images"]
        pages = data["pages"]

        print(f"[SYNTHESIZER] Primary topic: {primary['title']}")
        print(f"[SYNTHESIZER] Found {len(pages)} scraped pages and {len(images)} local images.")
        if user_note:
            print(f"[SYNTHESIZER] Guiding instruction: {user_note}")

        # Format prompt inputs
        image_catalog_str = self._format_image_catalog(images)
        research_content_str = self._budget_research_content(pages)

        user_prompt = USER_PROMPT_TEMPLATE.format(
            user_note=user_note,
            primary_title=primary["title"],
            primary_url=primary["url"],
            image_catalog=image_catalog_str,
            research_content=research_content_str
        )

        print(f"[GROQ] Requesting article synthesis using model '{self.model}'...")

        markdown_article = self._call_groq_with_fallback(
            system_prompt=SYSTEM_PROMPT,
            user_prompt=user_prompt
        )

        # Determine target output directory: articles/YYYY-MM-DD
        if target_dir:
            out_folder = Path(target_dir)
        else:
            out_folder = self.articles_root / date_str

        out_folder.mkdir(parents=True, exist_ok=True)

        # Save markdown article
        article_file = out_folder / "article.md"
        article_file.write_text(markdown_article, encoding="utf-8")
        print(f"[OUTPUT] Article markdown saved to: {article_file}")

        # Copy referenced and available images to the date folder
        copied_images = self._copy_images_to_output(
            markdown_content=markdown_article,
            scraped_path=data["scraped_path"],
            out_folder=out_folder,
            all_images=images
        )

        # Count words and estimate reading time (~200 words per minute)
        word_count = len(markdown_article.split())
        read_time_min = max(1, round(word_count / 200))

        # Extract title from article header if available
        title_match = re.search(r"^#\s+(.+)$", markdown_article, re.MULTILINE)
        article_title = title_match.group(1).strip() if title_match else primary["title"]

        # Save metadata file
        meta = {
            "title": article_title,
            "date": date_str,
            "word_count": word_count,
            "read_time_minutes": read_time_min,
            "primary_url": primary["url"],
            "user_note": user_note,
            "model": self.model,
            "images_included": copied_images,
            "generated_at": datetime.datetime.now().isoformat()
        }

        meta_file = out_folder / "meta.json"
        meta_file.write_text(
            json.dumps(meta, indent=2, ensure_ascii=False),
            encoding="utf-8"
        )
        print(f"[OUTPUT] Metadata saved to: {meta_file}")
        print(f"[SUCCESS] 10-Minute Article generated successfully! ({word_count} words, {len(copied_images)} images)")

        return out_folder

    def _call_groq_with_fallback(self, system_prompt, user_prompt):
        """
        Calls Groq chat completion. Handles rate limits with backoff
        and falls back to llama-3.3-70b-versatile if primary model hits token limits.
        """
        if not self.client:
            raise RuntimeError(
                "Groq client is not initialized. Please set the GROQ_API_KEY environment variable."
            )

        models_to_try = [self.model]
        if self.model != "llama-3.3-70b-versatile":
            # Fallback to the default high-quality model if different was specified
            models_to_try.append("llama-3.3-70b-versatile")

        for model_name in models_to_try:
            for attempt in range(3):
                try:
                    print(f"[GROQ] Sending generation request to {model_name} (Attempt {attempt + 1}/3)...")
                    response = self.client.chat.completions.create(
                        model=model_name,
                        messages=[
                            {"role": "system", "content": system_prompt},
                            {"role": "user", "content": user_prompt}
                        ],
                        temperature=0.4,
                        max_tokens=self.max_output_tokens
                    )

                    content = response.choices[0].message.content
                    if content and len(content.strip()) > 100:
                        return content
                    else:
                        print(f"[WARN] Received short or empty response from {model_name}, retrying...")

                except Exception as error:
                    err_str = str(error)
                    print(f"[ERROR] Groq API call failed with {model_name}: {err_str}")

                    # Check for rate limit or token expiration
                    if "429" in err_str or "rate_limit" in err_str.lower() or "tokens" in err_str.lower():
                        wait_seconds = 10 * (attempt + 1)
                        print(f"[RATE-LIMIT] Rate limit encountered. Sleeping for {wait_seconds}s...")
                        time.sleep(wait_seconds)
                    else:
                        time.sleep(2)

            print(f"[WARN] Exhausted attempts for model {model_name}. Trying fallback if available...")

        raise RuntimeError("Failed to generate article from Groq after retrying with available models.")

    def _copy_images_to_output(
        self,
        markdown_content,
        scraped_path,
        out_folder,
        all_images
    ):
        """
        Copies images referenced in the markdown (or all informative scraped images)
        into the date-named article folder so the directory is fully self-contained.
        """
        # Find all markdown images: ![...](filename)
        referenced = set(re.findall(r"!\[.*?\]\(([^)]+)\)", markdown_content))

        copied = []
        # Copy explicitly referenced images
        for img in all_images:
            fname = img["filename"]
            src_file = scraped_path / fname
            dst_file = out_folder / fname

            if fname in referenced or not referenced:
                if src_file.exists():
                    shutil.copy2(src_file, dst_file)
                    copied.append(fname)
                    print(f"  [IMAGE COPIED] {fname} -> {dst_file.name}")

        return copied


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="KMA Groq Article Synthesizer")
    parser.add_argument(
        "--input",
        "-i",
        type=str,
        default="resource-aggregator/scraped_data",
        help="Path to crawler scraped_data directory containing manifest.json"
    )
    parser.add_argument(
        "--out",
        "-o",
        type=str,
        default="../articles",
        help="Root articles directory where date folders will be stored"
    )
    parser.add_argument(
        "--date",
        type=str,
        default=None,
        help="Date string for folder (default: YYYY-MM-DD)"
    )
    parser.add_argument(
        "--model",
        type=str,
        default=None,
        help="Groq model (default: llama-3.3-70b-versatile or GROQ_MODEL env var)"
    )
    parser.add_argument(
        "--note",
        type=str,
        default=None,
        help="User instruction or pedagogical prompt override"
    )
    parser.add_argument(
        "--api-key",
        type=str,
        default=None,
        help="Groq API key (defaults to GROQ_API_KEY environment variable)"
    )

    args = parser.parse_args()

    # Resolve paths relative to working directory or script location
    input_path = Path(args.input)
    if not input_path.exists() and (Path(__file__).resolve().parent.parent / args.input).exists():
        input_path = Path(__file__).resolve().parent.parent / args.input

    articles_out = Path(args.out)
    if not articles_out.is_absolute():
        articles_out = Path(__file__).resolve().parent.parent / "articles"

    synthesizer = ArticleSynthesizer(
        api_key=args.api_key,
        model=args.model,
        articles_root=articles_out
    )

    synthesizer.synthesize(
        scraped_dir=input_path,
        date_str=args.date,
        user_note_override=args.note
    )

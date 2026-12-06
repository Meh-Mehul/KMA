"""Heavy-model article synthesis, quality judging, and tagging."""
from __future__ import annotations

import logging
import re
from pathlib import Path

from . import config
from .llm import LLMError, estimate_tokens, pool

log = logging.getLogger("kma.synth")

SYSTEM_PROMPT = """You are a principal engineer and outstanding technical writer. Write like a human expert who has built and debugged this technology, not like a language model. Never use filler such as "In this article, we will explore", "Let's dive into", "It's worth noting", "In conclusion", "In summary".

Turn the research notes into ONE authoritative, deeply technical long-read in GitHub-Flavored Markdown.

Rules:
1. Depth: ~1,800-2,500 words. Teach from first principles up to production nuances. Explain WHY designs are the way they are. Include concrete numbers, complexity, trade-offs, failure modes, and well-commented code blocks with language tags.
2. Reader's note: if a reader instruction is given, it is your primary directive for focus and style.
3. Originality: SYNTHESIZE across sources in your own words. Never copy more than a sentence verbatim from a source. Attribute specific claims inline, e.g. "(per Cloudflare's write-up)".
4. Images: you get an IMAGE CATALOG of local files. Embed 2-4 of the most informative ones (diagrams, charts, plots, screenshots of code/output) with ![Short caption](images/filename.ext) using the path EXACTLY as listed (including the "images/" prefix), placed in the section they illustrate, followed by an italic line "*Figure: ... (source: domain)*". Never invent filenames. Skip images that look decorative.
5. Structure (use your own descriptive headings, not these labels):
   - "# Title" (specific and compelling; no "A Deep Dive Into" / "Everything You Need to Know")
   - A 2-3 sentence hook stating the real problem.
   - Core concepts and architecture.
   - Detailed mechanics (the bulk): algorithms, data structures, step-by-step behaviour, code.
   - A worked example end-to-end.
   - Pitfalls, trade-offs, performance, when NOT to use it.
   - "## Key Takeaways" (dense bullets).
   - "## Sources" listing every source as a markdown link.
6. Use callouts where useful: "> [!NOTE]", "> [!TIP]", "> [!WARNING]". Use tables for comparisons.
7. Output ONLY the markdown article. No preamble, no closing remarks."""

USER_TEMPLATE = """TOPIC: {topic}
READER INSTRUCTION: {note}

IMAGE CATALOG (filename | alt text | source):
{catalog}

RESEARCH NOTES FROM CURATED SOURCES:
{notes}
{critique}
Write the complete article now."""


def _catalog(sources: list[dict]) -> str:
    rows = []
    for s in sources:
        for img in s.get("local_images", []):
            rows.append(f"- {img['file']} | {img['alt'] or '(no alt text)'} | {s['domain']}")
    return "\n".join(rows) or "(no images available; do not embed any)"


def _notes_block(sources: list[dict], char_budget: int) -> str:
    total_w = sum(max(s["score"], 1) for s in sources)
    parts = []
    for i, s in enumerate(sources, 1):
        share = int(char_budget * max(s["score"], 1) / total_w)
        notes = s.get("notes") or s["text"]
        if len(notes) < share * 0.6:  # notes are short: top up with raw text
            notes = notes + "\n\nRAW EXCERPT:\n" + s["text"][: share - len(notes)]
        parts.append(f"### Source {i}: {s['title']}\nURL: {s['url']} (depth score {s['score']:.1f})\n{notes[:share]}")
    return "\n\n".join(parts)


def _build(topic, note, sources, critique):
    def build(model: str, budget_tokens: int):
        fixed = SYSTEM_PROMPT + USER_TEMPLATE.format(topic=topic, note=note or "(none)", catalog=_catalog(sources), notes="", critique=critique)
        room = budget_tokens - estimate_tokens(fixed)
        if room < 1000:
            return None
        notes = _notes_block(sources, int(room * 3.4))
        user = USER_TEMPLATE.format(topic=topic, note=note or "(none)", catalog=_catalog(sources), notes=notes, critique=critique)
        return [{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": user}]
    return build


def _clean(md: str, sources: list[dict], out_dir: Path) -> str:
    md = md.strip()
    md = re.sub(r"^```(?:markdown|md)?\s*\n", "", md)
    md = re.sub(r"\n```\s*$", "", md)
    md = re.sub(r"<think>.*?</think>", "", md, flags=re.S).strip()
    if not md.startswith("# "):
        m = re.search(r"^# .+$", md, re.M)
        md = md[m.start():] if m else "# Untitled\n\n" + md
    # Drop references to images that don't exist locally.
    def fix(m):
        name = m.group(2).strip("<>").split("/")[-1].split("?")[0]
        if name and (out_dir / "images" / name).is_file():
            return f"![{m.group(1)}](images/{name})"
        log.info("dropping image reference to unknown file %r", m.group(2))
        return ""
    md = re.sub(r"!\[([^\]]*)\]\(([^)\s]+)\)", fix, md)
    if not re.search(r"^##\s+Sources", md, re.M | re.I):
        md += "\n\n## Sources\n\n" + "\n".join(f"- [{s['title']}]({s['url']})" for s in sources)
    return md.strip() + "\n"


CONTINUE_PROMPT = """You were writing a technical article about "{topic}" and hit the length limit.
Here is the END of what you wrote so far:

<<<
{tail}
>>>

Continue EXACTLY from where it stops (mid-sentence if needed). Do not repeat anything.
Finish all remaining sections, including "## Key Takeaways" and "## Sources" (sources: {sources}).
Output only the continuation markdown."""


def write_article(topic: str, note: str, sources: list[dict], out_dir: Path, critique: str = "") -> tuple[str, str]:
    p = pool()
    crit = f"\nEDITOR CRITIQUE OF YOUR PREVIOUS DRAFT (fix all of it):\n{critique}\n" if critique else ""
    text, model = p.chat_models(_build(topic, note, sources, crit), config.HEAVY_MODELS,
                                max_tokens=config.SYNTH_MAX_TOKENS, temperature=0.5)
    # Free-tier TPM caps output per call: stitch continuations if the draft was cut off.
    for i in range(2):
        if p.last_finish != "length":
            break
        log.info("draft truncated at %d words, requesting continuation %d", len(text.split()), i + 1)
        srcs = "; ".join(f"[{s['title']}]({s['url']})" for s in sources)
        msg = CONTINUE_PROMPT.format(topic=topic, tail=text[-6000:], sources=srcs)
        try:
            more = p.chat([{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": msg}],
                          model, max_tokens=config.SYNTH_MAX_TOKENS, temperature=0.5)
        except LLMError as e:
            log.warning("continuation failed: %s", e)
            break
        text = text.rstrip() + ("" if text.endswith((" ", "\n")) else " ") + more.lstrip()
    return _clean(text, sources, out_dir), model


JUDGE_PROMPT = """You are a demanding technical editor. Rate this article about "{topic}" for an expert engineering audience.
Score each 1-10: depth (internals, mechanisms, numbers, code), accuracy (no hand-waving or likely errors),
structure (flow, headings, examples), originality (not generic, not padded).
Return JSON only: {{"depth": n, "accuracy": n, "structure": n, "originality": n, "overall": n,
"critique": "<concrete list of what to fix: missing mechanisms, wrong claims, shallow sections>"}}

ARTICLE:
{article}"""


def judge(topic: str, article: str) -> dict:
    p = pool()
    for model in p.usable(config.HEAVY_MODELS):
        budget = p.input_budget(model, 1200)
        body = article[: int((budget - 300) * 3.4)]
        try:
            res = p.json_chat([{"role": "user", "content": JUDGE_PROMPT.format(topic=topic, article=body)}], model, max_tokens=1200, temperature=0.1)
            res["overall"] = float(res.get("overall", 0))
            res["judge_model"] = model
            return res
        except (LLMError, ValueError, TypeError) as e:
            log.warning("judge with %s failed: %s", model, e)
    return {"overall": 0.0, "critique": "", "judge_model": None}


TAG_PROMPT = """Classify this technical article. Return JSON only:
{{"categories": [2-4 short lowercase categories like "operating-systems", "data-structures", "distributed-systems", "networking", "databases", "compilers", "gpu", "machine-learning", "algorithms", "security", "concurrency"],
"summary": "<2 sentences, max 50 words, for an email teaser>"}}

TITLE: {title}
ARTICLE START:
{body}"""


def tag(title: str, article: str) -> dict:
    try:
        res = pool().json_chat([{"role": "user", "content": TAG_PROMPT.format(title=title, body=article[:7000])}], config.LIGHT_MODELS, max_tokens=800, temperature=0.1)
        cats = [str(c).strip().lower().replace(" ", "-") for c in res.get("categories", []) if str(c).strip()][:4]
        return {"categories": cats, "summary": str(res.get("summary", "")).strip()}
    except (LLMError, ValueError, TypeError) as e:
        log.warning("tagging failed: %s", e)
        return {"categories": [], "summary": ""}

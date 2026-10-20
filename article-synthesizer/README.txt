This is the Groq Article Synthesizer for the KMA-engine.
It takes scraped resources (clean text, images, and manifest metadata) from
the resource-aggregator and uses Groq to synthesize an authoritative, deeply
educational, 10-minute read (~2,000 to 2,500 words) technical article.

Key Features:
  - Deep 10-Minute Read: Generates long-form, rigorous technical deep dives with
    intuition, architectural teardown, math/code walkthroughs, and trade-offs.
  - Image Integration: Embeds local images (![Caption](filename)) dynamically at
    the most relevant conceptual sections, then copies them to the date folder.
  - Prompt Alignment: Treats user instructions from queue-order.txt (or CLI) as
    the prime pedagogical directive guiding the tone, structure, and pacing.
  - Token Budgeting & Free Tier Safety: Smartly budgets input context so that Groq
    free tier TPM limits (e.g. 30k TPM on llama-3.1-8b-instant) are never expired.
  - Date-Based Article Storage: Saves self-contained articles in `articles/YYYY-MM-DD/`
    with `article.md`, `meta.json`, and all visual assets.

Groq Free Tier Models:
  - llama-3.1-8b-instant (default): 30,000 TPM, 14,400 RPM, 128k context window.
    Extremely reliable for long-form synthesis without hitting rate limit ceilings.
  - llama-3.3-70b-versatile: 6,000 TPM limit on free tier. Usable via --model flag,
    with automatic retry backoff and fallback to 8b if rate limits are reached.

Output Directory Structure:
  articles/
  └── YYYY-MM-DD/
      ├── article.md                     # Full 10-minute read markdown article
      ├── meta.json                      # Metadata (word count, reading time, date, sources)
      └── page_<hash>_<num>_<desc>.<ext> # Local images referenced in the markdown

Usage:
  # 1. Synthesize from default scraped_data:
  export GROQ_API_KEY="your_api_key_here"
  python synthesizer.py

  # 2. Synthesize with custom input folder:
  python synthesizer.py --input /path/to/scraped_data

  # 3. Specify custom date folder name:
  python synthesizer.py --date 2026-09-11

  # 4. Override user pedagogical instruction:
  python synthesizer.py --note "Explain with simple step-by-step visual intuition"

  # 5. Use specific Groq model:
  python synthesizer.py --model llama-3.1-8b-instant

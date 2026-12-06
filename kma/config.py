"""Central configuration: paths, .env, keys.txt, model limits."""
from __future__ import annotations

import datetime as _dt
import json
import logging
import os
import re
import sys
from pathlib import Path

try:
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover
    load_dotenv = None

BASE_DIR = Path(__file__).resolve().parent.parent
ENV_PATH = BASE_DIR / ".env"
KEYS_PATH = BASE_DIR / "keys.txt"

if load_dotenv and ENV_PATH.exists():
    load_dotenv(ENV_PATH, override=False)


def env(name: str, default: str | None = None) -> str | None:
    val = os.environ.get(name)
    if val is None or val.strip() == "":
        return default
    return val.strip()


def env_int(name: str, default: int) -> int:
    try:
        return int(env(name, str(default)))
    except (TypeError, ValueError):
        return default


def env_float(name: str, default: float) -> float:
    try:
        return float(env(name, str(default)))
    except (TypeError, ValueError):
        return default


def env_bool(name: str, default: bool) -> bool:
    v = env(name)
    if v is None:
        return default
    return v.lower() in ("1", "true", "yes", "on")


ARTICLES_DIR = BASE_DIR / "articles"
STATE_DIR = BASE_DIR / "state"
LOGS_DIR = BASE_DIR / "logs"
for _d in (ARTICLES_DIR, STATE_DIR, LOGS_DIR):
    _d.mkdir(parents=True, exist_ok=True)

RECS_PATH = STATE_DIR / "recommendations.jsonl"      # appended by web server + CLI
RECS_CONSUMED_PATH = STATE_DIR / "recs_consumed.json"  # ids already used (never rewrite the jsonl)
RATINGS_PATH = STATE_DIR / "ratings.jsonl"
HISTORY_PATH = STATE_DIR / "history.json"
POOL_PATH = STATE_DIR / "topic_pool.json"
USAGE_PATH = STATE_DIR / "usage.json"
LAST_RUN_PATH = STATE_DIR / "last_run.json"
DAEMON_META_PATH = STATE_DIR / "daemon_meta.json"
PIPELINE_LOCK = STATE_DIR / "pipeline.lock"
READING_QUEUE = BASE_DIR / "reading-queue.txt"

# ---- Models -------------------------------------------------------------
# Heavy = synthesis + judging; light = scoring/notes/tags/topic ideas. Each is an
# ordered list; models Groq no longer serves are skipped automatically, and light work
# is spread over all listed light models (each model has its own per-minute budget).
def _models(var: str, default: str) -> list[str]:
    return [m.strip() for m in (env(var) or default).split(",") if m.strip()]


HEAVY_MODELS = _models("GROQ_MODEL_HEAVY", env("GROQ_MODEL") or "openai/gpt-oss-120b")
for _fb in _models("GROQ_MODEL_FALLBACK", "qwen/qwen3.8-27b,openai/gpt-oss-20b"):
    if _fb not in HEAVY_MODELS:
        HEAVY_MODELS.append(_fb)
LIGHT_MODELS = _models("GROQ_MODEL_LIGHT", "openai/gpt-oss-20b,qwen/qwen3.8-27b")
LIGHT_MODEL = LIGHT_MODELS[0]

# Free-tier limits (conservative defaults; real values are learned from Groq's
# x-ratelimit-* headers at runtime and stored in state/usage.json).
# rpm, rpd = requests per minute/day; tpm, tpd = tokens per minute/day.
# Verified Dec 2026 from headers: all three chat models = 8000 TPM, 1000 RPD.
DEFAULT_LIMITS = {
    "openai/gpt-oss-120b":      {"rpm": 30, "rpd": 1000,  "tpm": 8000,  "tpd": 200000},
    "openai/gpt-oss-20b":       {"rpm": 30, "rpd": 1000,  "tpm": 8000,  "tpd": 200000},
    "qwen/qwen3.8-27b":         {"rpm": 30, "rpd": 1000,  "tpm": 8000,  "tpd": 200000},
    "_default":                 {"rpm": 30, "rpd": 1000,  "tpm": 6000,  "tpd": 100000},
}


def model_limits(model: str) -> dict:
    base = dict(DEFAULT_LIMITS.get(model, DEFAULT_LIMITS["_default"]))
    # .env overrides, e.g. LIMIT_TPM__llama_3_3_70b_versatile=12000
    slug = re.sub(r"[^A-Za-z0-9]", "_", model)
    for k in ("rpm", "rpd", "tpm", "tpd"):
        v = env(f"LIMIT_{k.upper()}__{slug}")
        if v and v.isdigit():
            base[k] = int(v)
    return base


# Groq counts prompt + max_tokens against TPM when admitting a request.
COUNT_MAX_TOKENS_IN_TPM = env_bool("GROQ_COUNT_MAX_TOKENS_IN_TPM", True)
LLM_DEADLINE_S = env_int("LLM_DEADLINE_SECONDS", 3600)  # give up a single call after this
SYNTH_MAX_TOKENS = env_int("SYNTH_MAX_TOKENS", 3800)
JUDGE_MIN_SCORE = env_float("JUDGE_MIN_SCORE", 7.0)
SOURCE_MIN_SCORE = env_float("SOURCE_MIN_SCORE", 6.0)
MAX_SOURCES = env_int("MAX_SOURCES", 5)
MAX_IMAGES = env_int("MAX_IMAGES", 8)

# ---- Web / mail / schedule ---------------------------------------------
PUBLIC_BASE_URL = (env("PUBLIC_BASE_URL", "http://localhost:8090") or "").rstrip("/")
MAILING_SERVICE_URL = (env("MAILING_SERVICE_URL", "http://127.0.0.1:9000") or "").rstrip("/")
MAIL_TO = [m.strip() for m in (env("MAIL_TO", "") or "").split(",") if m.strip()]
ALERT_TO = [m.strip() for m in (env("ALERT_TO", "") or "").split(",") if m.strip()] or MAIL_TO
PUBLISH_DAY = env_int("PUBLISH_DAY", 6)     # 0=Mon ... 6=Sun
PUBLISH_HOUR = env_int("PUBLISH_HOUR", 8)   # local hour (TZ)
CHECK_INTERVAL_S = env_int("DAEMON_CHECK_SECONDS", 300)
RETRY_BACKOFF_MIN = [int(x) for x in (env("RETRY_BACKOFF_MINUTES", "30,60,120") or "30,60,120").split(",")]

SLUG_RE = re.compile(r"^\d{4}-W\d{2}(-[0-9a-z]+)?$")


def tz():
    name = env("TZ")
    if name:
        try:
            from zoneinfo import ZoneInfo
            return ZoneInfo(name)
        except Exception:
            pass
    return None


def now() -> _dt.datetime:
    return _dt.datetime.now(tz()) if tz() else _dt.datetime.now().astimezone()


def week_slug(d: _dt.date | _dt.datetime | None = None) -> str:
    d = d or now()
    iso = d.isocalendar()
    return f"{iso[0]}-W{iso[1]:02d}"


def load_keys() -> list[str]:
    keys: list[str] = []
    if KEYS_PATH.exists():
        for line in KEYS_PATH.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#"):
                keys.append(line)
    if not keys and env("GROQ_API_KEY") and not env("GROQ_API_KEY", "").startswith("your_"):
        keys.append(env("GROQ_API_KEY"))
    # dedupe, keep order
    seen, out = set(), []
    for k in keys:
        if k not in seen:
            seen.add(k)
            out.append(k)
    return out


# ---- small JSON helpers -------------------------------------------------
def read_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def write_json(path: Path, data) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def read_jsonl(path: Path) -> list[dict]:
    out = []
    if not path.exists():
        return out
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return out


def append_jsonl(path: Path, obj: dict) -> None:
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(obj, ensure_ascii=False) + "\n")


def setup_logging(logfile: Path | None = None, level=logging.INFO) -> logging.Logger:
    root = logging.getLogger()
    root.setLevel(level)
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s", "%Y-%m-%d %H:%M:%S")
    if not any(isinstance(h, logging.StreamHandler) and getattr(h, "stream", None) is sys.stdout for h in root.handlers):
        sh = logging.StreamHandler(sys.stdout)
        sh.setFormatter(fmt)
        root.addHandler(sh)
    if logfile is not None:
        fh = logging.FileHandler(logfile, encoding="utf-8")
        fh.setFormatter(fmt)
        root.addHandler(fh)
    for noisy in ("httpx", "httpcore", "urllib3", "trafilatura", "primp", "ddgs"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    return logging.getLogger("kma")

"""Groq client pool: multiple API keys, rate-limit aware scheduling, retries, usage ledger.

How usage is planned
--------------------
* Every key x model pair has its own sliding 60 s window (requests + tokens) and a
  per-day counter. Before a call we estimate tokens (prompt chars/3.5 + max_tokens)
  and only pick a key that has room under RPM / TPM / RPD / TPD.
* Limits start from config.DEFAULT_LIMITS and are corrected from Groq's
  x-ratelimit-* response headers and from 413/429 error messages.
* On 429 the key is cooled down for exactly the time Groq asks (retry-after /
  x-ratelimit-reset-*), and the call moves to the next key immediately. When all
  keys are cooling down we sleep until the earliest one frees up.
* Daily exhaustion of every key raises BudgetExhausted so callers can fall back to
  another model.
"""
from __future__ import annotations

import argparse
import json
import logging
import random
import re
import threading
import time
from dataclasses import dataclass, field

from . import config

log = logging.getLogger("kma.llm")

try:
    import groq
    from groq import Groq
except ImportError:  # pragma: no cover
    groq = None
    Groq = None


class LLMError(RuntimeError):
    pass


class BudgetExhausted(LLMError):
    """No key has daily budget left for this model."""


class RequestTooLarge(LLMError):
    def __init__(self, msg: str, limit: int | None = None):
        super().__init__(msg)
        self.limit = limit


def estimate_tokens(text: str) -> int:
    # Conservative for code-heavy technical text.
    return int(len(text) / 3.5) + 8


_DUR_RE = re.compile(r"(\d+(?:\.\d+)?)(ms|h|m|s)")


def parse_duration(s: str | None) -> float | None:
    """Parse Groq durations like '7.66s', '2m59.56s', '1h2m', '120ms', or plain seconds."""
    if not s:
        return None
    s = str(s).strip()
    try:
        return float(s)
    except ValueError:
        pass
    total, found = 0.0, False
    for num, unit in _DUR_RE.findall(s):
        found = True
        n = float(num)
        total += {"ms": n / 1000, "s": n, "m": n * 60, "h": n * 3600}[unit]
    return total if found else None


def _today() -> str:
    return time.strftime("%Y-%m-%d", time.gmtime())  # Groq daily limits reset on UTC days


@dataclass
class _ModelState:
    window: list = field(default_factory=list)  # [(ts, tokens)]
    cooldown_until: float = 0.0
    day: str = ""
    day_tokens: int = 0
    day_requests: int = 0
    day_exhausted_until: float = 0.0
    learned: dict = field(default_factory=dict)  # tpm/rpd/... learned from headers

    def roll_day(self):
        d = _today()
        if self.day != d:
            self.day, self.day_tokens, self.day_requests = d, 0, 0

    def prune(self, now: float):
        self.window = [(t, n) for (t, n) in self.window if now - t < 60.0]


class KeyPool:
    def __init__(self, keys: list[str] | None = None, ledger_path=config.USAGE_PATH):
        if Groq is None:
            raise LLMError("groq package not installed (pip install groq)")
        self.keys = keys if keys is not None else config.load_keys()
        if not self.keys:
            raise LLMError(f"No Groq API keys found. Put one key per line in {config.KEYS_PATH}")
        self.ledger_path = ledger_path
        self.clients = [Groq(api_key=k, max_retries=0, timeout=180.0) for k in self.keys]
        self.labels = [f"key{i + 1}…{k[-4:]}" for i, k in enumerate(self.keys)]
        self.disabled: set[int] = set()
        self.state: dict[tuple[int, str], _ModelState] = {}
        self._lock = threading.Lock()
        self._available: set[str] | None = None
        self.last_model: str | None = None
        self.last_finish: str | None = None
        self._load_ledger()

    # ---------------- model availability ----------------
    def available(self) -> set[str] | None:
        if self._available is None:
            for c in self.clients:
                try:
                    self._available = {m.id for m in c.models.list().data}
                    break
                except Exception as e:
                    log.warning("could not list models: %s", e)
        return self._available

    def usable(self, models: list[str]) -> list[str]:
        av = self.available()
        out = [m for m in models if av is None or m in av]
        dropped = [m for m in models if m not in out]
        if dropped:
            log.warning("models not served by Groq (skipped): %s", ", ".join(dropped))
        if not out:
            raise LLMError(f"none of the configured models are available: {models}; available: {sorted(av or [])}")
        return out

    # ---------------- ledger ----------------
    def _load_ledger(self):
        data = config.read_json(self.ledger_path, {})
        for label, models in data.get("keys", {}).items():
            if label not in self.labels:
                continue
            idx = self.labels.index(label)
            for model, st in models.items():
                ms = self._st(idx, model)
                ms.day = st.get("day", "")
                ms.day_tokens = st.get("day_tokens", 0)
                ms.day_requests = st.get("day_requests", 0)
                ms.day_exhausted_until = st.get("day_exhausted_until", 0.0)
                ms.cooldown_until = st.get("cooldown_until", 0.0)
                ms.learned = st.get("learned", {})
                ms.roll_day()

    def _save_ledger(self):
        out = {"updated": time.strftime("%Y-%m-%dT%H:%M:%S"), "keys": {}}
        for (idx, model), ms in self.state.items():
            ms.roll_day()
            out["keys"].setdefault(self.labels[idx], {})[model] = {
                "day": ms.day,
                "day_tokens": ms.day_tokens,
                "day_requests": ms.day_requests,
                "day_exhausted_until": ms.day_exhausted_until,
                "cooldown_until": ms.cooldown_until,
                "learned": ms.learned,
            }
        try:
            config.write_json(self.ledger_path, out)
        except OSError as e:
            log.warning("could not write usage ledger: %s", e)

    def _st(self, idx: int, model: str) -> _ModelState:
        key = (idx, model)
        if key not in self.state:
            self.state[key] = _ModelState()
        return self.state[key]

    # ---------------- limits ----------------
    def limits(self, model: str) -> dict:
        """Effective limits for a model: the minimum learned across keys, else defaults."""
        lim = config.model_limits(model)
        for idx in range(len(self.keys)):
            learned = self._st(idx, model).learned
            for k in ("tpm", "rpd"):
                if learned.get(k):
                    lim[k] = min(lim[k], int(learned[k])) if k in lim else int(learned[k])
        return lim

    def input_budget(self, model: str, max_tokens: int, safety: float = 0.92) -> int:
        """Max prompt tokens that fit one request under the model's TPM."""
        tpm = self.limits(model)["tpm"]
        reserve = max_tokens if config.COUNT_MAX_TOKENS_IN_TPM else 0
        return int(tpm * safety) - reserve

    def remaining_today(self, model: str) -> int:
        lim = self.limits(model)
        total = 0
        for idx in range(len(self.keys)):
            if idx in self.disabled:
                continue
            ms = self._st(idx, model)
            ms.roll_day()
            if ms.day_exhausted_until > time.time():
                continue
            total += max(0, lim["tpd"] - ms.day_tokens)
        return total

    # ---------------- scheduling ----------------
    def _pick(self, model: str, need: int) -> tuple[int | None, float]:
        """Return (key index, 0) or (None, seconds_to_wait). Raises BudgetExhausted."""
        now = time.time()
        lim = self.limits(model)
        best, best_used, wait = None, None, float("inf")
        any_day_ok = False
        for idx in range(len(self.keys)):
            if idx in self.disabled:
                continue
            ms = self._st(idx, model)
            ms.roll_day()
            ms.prune(now)
            if ms.day_exhausted_until > now or ms.day_tokens + need > lim["tpd"] or ms.day_requests >= lim["rpd"]:
                continue
            any_day_ok = True
            if ms.cooldown_until > now:
                wait = min(wait, ms.cooldown_until - now)
                continue
            win_tokens = sum(n for _, n in ms.window)
            if len(ms.window) >= lim["rpm"] or win_tokens + need > lim["tpm"]:
                # time until enough of the window expires
                acc, t_free = win_tokens, 60.0
                for t, n in sorted(ms.window):
                    acc -= n
                    if acc + need <= lim["tpm"] and len(ms.window) < lim["rpm"]:
                        t_free = 60.0 - (now - t)
                        break
                wait = min(wait, max(0.5, t_free))
                continue
            if best is None or ms.day_tokens < best_used:
                best, best_used = idx, ms.day_tokens
        if best is not None:
            return best, 0.0
        if not any_day_ok:
            raise BudgetExhausted(f"all keys exhausted their daily budget for {model}")
        return None, (wait if wait != float("inf") else 5.0)

    def _learn_headers(self, ms: _ModelState, headers) -> None:
        if not headers:
            return
        try:
            h = {k.lower(): v for k, v in dict(headers).items()}
        except Exception:
            return
        if h.get("x-ratelimit-limit-tokens", "").isdigit():
            ms.learned["tpm"] = int(h["x-ratelimit-limit-tokens"])
        if h.get("x-ratelimit-limit-requests", "").isdigit():
            ms.learned["rpd"] = int(h["x-ratelimit-limit-requests"])
        rem_tok = h.get("x-ratelimit-remaining-tokens", "")
        if rem_tok.isdigit() and int(rem_tok) < 300:
            reset = parse_duration(h.get("x-ratelimit-reset-tokens"))
            if reset:
                ms.cooldown_until = max(ms.cooldown_until, time.time() + reset + 0.5)
        rem_req = h.get("x-ratelimit-remaining-requests", "")
        if rem_req.isdigit() and int(rem_req) == 0:
            reset = parse_duration(h.get("x-ratelimit-reset-requests"))
            if reset:
                ms.day_exhausted_until = time.time() + reset + 1

    # ---------------- main API ----------------
    @staticmethod
    def _model_extra(model: str) -> dict:
        if model.startswith("openai/gpt-oss"):
            return {"reasoning_effort": config.env("GPT_OSS_REASONING", "low")}
        if model.startswith("qwen/"):
            return {"reasoning_format": "hidden"}
        return {}

    def chat(
        self,
        messages: list[dict],
        model: str | list[str],
        max_tokens: int = 1024,
        temperature: float = 0.4,
        json_mode: bool = False,
        deadline_s: float | None = None,
        **extra,
    ) -> str:
        """Run one completion on the first key x model with capacity (models tried in order)."""
        models = self.usable([model] if isinstance(model, str) else list(model))
        prompt_text = "".join(m.get("content", "") for m in messages)
        need = estimate_tokens(prompt_text) + (max_tokens if config.COUNT_MAX_TOKENS_IN_TPM else 0)
        fitting = [m for m in models if need <= self.limits(m)["tpm"]]
        if not fitting:
            lim = min(self.limits(m)["tpm"] for m in models)
            raise RequestTooLarge(f"request needs ~{need} tokens > TPM {lim} for {models}", lim)
        models = fitting

        deadline = time.time() + (deadline_s or config.LLM_DEADLINE_S)
        backoff = 2.0
        attempt = 0
        while True:
            if time.time() > deadline:
                raise LLMError(f"deadline exceeded waiting for {models}")
            idx, wait, model = None, float("inf"), None
            with self._lock:
                exhausted = 0
                for m in models:
                    try:
                        i, w = self._pick(m, need)
                    except BudgetExhausted:
                        exhausted += 1
                        continue
                    if i is not None:
                        idx, model = i, m
                        ms = self._st(idx, model)
                        ms.window.append((time.time(), need))  # reserve
                        break
                    wait = min(wait, w)
                if idx is None and exhausted == len(models):
                    raise BudgetExhausted(f"all keys exhausted their daily budget for {models}")
            if idx is None:
                wait = min(wait, max(1.0, deadline - time.time()))
                log.info("[rate] all keys busy for %s, sleeping %.1fs", "/".join(models), wait)
                time.sleep(wait)
                continue

            attempt += 1
            label = self.labels[idx]
            kwargs = dict(model=model, messages=messages, temperature=temperature, max_tokens=max_tokens,
                          **{**self._model_extra(model), **extra})
            if json_mode:
                kwargs["response_format"] = {"type": "json_object"}
            try:
                raw = self.clients[idx].chat.completions.with_raw_response.create(**kwargs)
                resp = raw.parse()
                used = getattr(getattr(resp, "usage", None), "total_tokens", None) or need
                with self._lock:
                    ms.window[-1] = (ms.window[-1][0], max(used, 1))
                    ms.day_tokens += used
                    ms.day_requests += 1
                    self._learn_headers(ms, raw.headers)
                    self._save_ledger()
                content = (resp.choices[0].message.content or "").strip()
                content = re.sub(r"^<think>.*?</think>\s*", "", content, flags=re.S)
                finish = resp.choices[0].finish_reason
                self.last_model, self.last_finish = model, finish
                log.info("[groq] %s %s ok: %d tokens, finish=%s", label, model, used, finish)
                if not content:
                    raise LLMError("empty completion")
                return content

            except Exception as e:  # classify
                status = getattr(e, "status_code", None)
                headers = getattr(getattr(e, "response", None), "headers", None)
                msg = str(e)
                with self._lock:
                    if ms.window:
                        ms.window.pop()  # release reservation; Groq did not count it
                if groq and isinstance(e, groq.RateLimitError) or status == 429:
                    retry = parse_duration(headers.get("retry-after") if headers else None)
                    if retry is None and headers:
                        retry = parse_duration(headers.get("x-ratelimit-reset-tokens")) or parse_duration(headers.get("x-ratelimit-reset-requests"))
                    m = re.search(r"try again in ([0-9hms.]+)", msg)
                    if retry is None and m:
                        retry = parse_duration(m.group(1))
                    retry = retry or 15.0
                    daily = bool(re.search(r"per day|\(TPD\)|\(RPD\)", msg))
                    with self._lock:
                        if daily:
                            ms.day_exhausted_until = time.time() + retry + 1
                        else:
                            ms.cooldown_until = time.time() + retry + 0.5
                        self._learn_headers(ms, headers)
                        self._save_ledger()
                    log.warning("[rate] 429 on %s/%s (%s); cooling %.1fs, rotating key", label, model, "daily" if daily else "minute", retry)
                    continue
                if status == 413:
                    m = re.search(r"Limit (\d+)", msg)
                    limit = int(m.group(1)) if m else None
                    if limit:
                        with self._lock:
                            ms.learned["tpm"] = limit
                            self._save_ledger()
                    models = [x for x in models if x != model]
                    if not models:
                        raise RequestTooLarge(msg, limit) from e
                    continue
                if status in (401, 403):
                    log.error("[auth] %s rejected (%s); disabling this key for the run", label, status)
                    self.disabled.add(idx)
                    if len(self.disabled) == len(self.keys):
                        raise LLMError("all Groq keys were rejected (401/403)") from e
                    continue
                if status == 404 or (status == 400 and "model" in msg.lower() and ("decommission" in msg.lower() or "does not exist" in msg.lower())):
                    models = [x for x in models if x != model]
                    log.warning("model %s unavailable; remaining %s", model, models)
                    if not models:
                        raise LLMError(f"model {model} unavailable: {msg}") from e
                    continue
                if status == 400 and json_mode and "json" in msg.lower() and attempt < 3:
                    log.warning("[retry] %s produced invalid JSON (%s); retrying", model, msg[:120])
                    continue
                if status == 400:
                    raise LLMError(f"bad request to {model}: {msg}") from e
                # 5xx, timeouts, connection errors, empty completions
                sleep = min(60.0, backoff) * (0.7 + random.random() * 0.6)
                backoff *= 2
                log.warning("[retry] %s/%s attempt %d failed (%s); sleeping %.1fs", label, model, attempt, msg[:200], sleep)
                if attempt >= 8:
                    raise LLMError(f"giving up on {model} after {attempt} attempts: {msg}") from e
                time.sleep(sleep)

    def chat_models(self, build_messages, models: list[str], max_tokens: int, **kw) -> tuple[str, str]:
        """Try models in order. build_messages(model, input_budget_tokens) -> messages or None (skip)."""
        last: Exception | None = None
        for model in self.usable(models):
            budget = self.input_budget(model, max_tokens)
            msgs = build_messages(model, budget)
            if msgs is None:
                log.info("[plan] skipping %s: input budget %d too small", model, budget)
                continue
            for _ in range(2):
                try:
                    return self.chat(msgs, model, max_tokens=max_tokens, **kw), model
                except RequestTooLarge as e:
                    last = e
                    log.warning("[plan] %s too large (%s); shrinking", model, e)
                    budget = int(budget * 0.75) if not e.limit else min(int(budget * 0.75), self.input_budget(model, max_tokens))
                    msgs = build_messages(model, budget)
                    if msgs is None:
                        break
                except (BudgetExhausted, LLMError) as e:
                    last = e
                    log.warning("[plan] %s failed: %s; trying next model", model, e)
                    break
        raise LLMError(f"all models failed: {last}")

    def json_chat(self, messages, model, max_tokens=800, **kw) -> dict:
        txt = self.chat(messages, model, max_tokens=max_tokens, json_mode=True, **kw)
        return parse_json_loose(txt)

    def status_lines(self) -> list[str]:
        lines = []
        models = sorted({m for (_, m) in self.state} | set(config.HEAVY_MODELS) | set(config.LIGHT_MODELS))
        av = self.available()
        if av is not None:
            models = [m for m in models if m in av]
        for idx, label in enumerate(self.labels):
            parts = []
            for m in models:
                ms = self._st(idx, m)
                ms.roll_day()
                lim = self.limits(m)
                flag = ""
                if ms.day_exhausted_until > time.time():
                    flag = " (daily limit hit)"
                elif ms.cooldown_until > time.time():
                    flag = f" (cooling {int(ms.cooldown_until - time.time())}s)"
                parts.append(f"{m}: {ms.day_tokens}/{lim['tpd']} tok, {ms.day_requests} req{flag}")
            lines.append(f"{label}{' [disabled]' if idx in self.disabled else ''}\n    " + "\n    ".join(parts))
        return lines


def parse_json_loose(txt: str) -> dict:
    txt = txt.strip()
    txt = re.sub(r"^```(?:json)?\s*|\s*```$", "", txt)
    try:
        return json.loads(txt)
    except json.JSONDecodeError:
        m = re.search(r"\{.*\}", txt, re.S)
        if m:
            try:
                return json.loads(m.group(0))
            except json.JSONDecodeError:
                pass
    raise LLMError(f"could not parse JSON from model output: {txt[:200]}")


_POOL: KeyPool | None = None


def pool() -> KeyPool:
    global _POOL
    if _POOL is None:
        _POOL = KeyPool()
    return _POOL


def _selftest():
    config.setup_logging()
    p = pool()
    print(f"{len(p.keys)} key(s) loaded: {', '.join(p.labels)}")
    for idx, c in enumerate(p.clients):
        try:
            ids = sorted(m.id for m in c.models.list().data)
            print(f"  {p.labels[idx]}: OK, {len(ids)} models available")
            for m in dict.fromkeys(config.HEAVY_MODELS + config.LIGHT_MODELS):
                print(f"     {m}: {'available' if m in ids else 'NOT AVAILABLE'}")
        except Exception as e:
            print(f"  {p.labels[idx]}: FAILED ({e})")
    out = p.chat([{"role": "user", "content": "Reply with the single word: pong"}], config.LIGHT_MODELS, max_tokens=300, temperature=0)
    print(f"{p.last_model} replied: {out!r}")
    print("\n".join(p.status_lines()))


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args()
    _selftest()

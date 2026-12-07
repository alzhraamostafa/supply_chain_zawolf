"""Which AI model the agent may use, and how it is called. The ONLY file that knows model names.

The agent uses an LLM in exactly three places, all guarded:
  * rephrasing a supplier letter  (drafter.py) -> rejected if it adds any number that is not in the template
  * reading a messy supplier reply (quotes.py) -> rejected if price / MOQ / lead time are not in the email;
    a person confirms
  * searching the web for companies (discover.py, Gemini + Google Search) -> only written to a CSV of
    CANDIDATES with the page where each was found; a person checks each row before it can be imported
An LLM never sets a quantity, price, date, approval or send.

Choosing the provider (environment variables, read at call time):
  LLM_PROVIDER       gemini | anthropic | none.  Unset = Gemini if GEMINI_API_KEY is set, else Claude if
                     ANTHROPIC_API_KEY is set, else none (templates and the rule-based parser only).
  GEMINI_API_KEY     Google AI Studio key (never put it in a file in the project)
  GEMINI_MODEL       default gemini-3.8-flash (the model your anchor project uses)
  GEMINI_MODEL_FAST  fallback when the main model is overloaded / fails; default gemini-3.5-flash-lite
                     ("none" = no fallback)
  GEMINI_THINKING_LEVEL   Gemini 3+: MINIMAL | LOW | MEDIUM | HIGH, default LOW ('' = omit)
  GEMINI_BASE_URL    default https://generativelanguage.googleapis.com/v1beta
  LLM_TIMEOUT_S      default 20
  ANTHROPIC_API_KEY, CLAUDE_MODEL   for Claude (needs: pip install anthropic)
Any failure raises LLMError; callers catch it and fall back to the template / parser, so the agent keeps working.
"""
from __future__ import annotations
import os, re

DEFAULT_GEMINI_MODEL = "gemini-3.8-flash"
DEFAULT_GEMINI_FAST = "gemini-3.5-flash-lite"
DEFAULT_CLAUDE_MODEL = "claude-sonnet-5-5"
RETRY_STATUS = {429, 500, 502, 503, 504}


class LLMError(Exception):
    pass


def provider() -> str | None:
    p = (os.environ.get("LLM_PROVIDER") or "").strip().lower()
    if p in ("none", "off", "0"):
        return None
    if p in ("gemini", "anthropic"):
        return p
    if os.environ.get("GEMINI_API_KEY"):
        return "gemini"
    if os.environ.get("ANTHROPIC_API_KEY"):
        return "anthropic"
    return None


def gemini_models() -> list[str]:
    main = os.environ.get("GEMINI_MODEL") or DEFAULT_GEMINI_MODEL
    fast = os.environ.get("GEMINI_MODEL_FAST", DEFAULT_GEMINI_FAST)
    return [main] + ([fast] if fast and fast.lower() != "none" and fast != main else [])


def _thinking(model: str) -> dict | None:
    """Gemini 3+ takes thinkingLevel (thinking cannot be switched off); Gemini 2.x takes thinkingBudget 0."""
    m = re.match(r"gemini-(\d+)", model)
    if m and int(m.group(1)) >= 3:
        level = os.environ.get("GEMINI_THINKING_LEVEL", "LOW").strip()
        return {"thinkingLevel": level.upper()} if level else None
    if m:
        return {"thinkingBudget": 0}
    return None


def _gemini(prompt: str, max_tokens: int, post=None, tools=None) -> tuple[str, dict]:
    """POST generateContent; tries GEMINI_MODEL then GEMINI_MODEL_FAST. Returns (text, raw response)."""
    key = os.environ.get("GEMINI_API_KEY")
    if not key:
        raise LLMError("GEMINI_API_KEY is not set")
    if post is None:
        import requests
        post = requests.post
    base = (os.environ.get("GEMINI_BASE_URL") or "https://generativelanguage.googleapis.com/v1beta").rstrip("/")
    timeout = float(os.environ.get("LLM_TIMEOUT_S", 60 if tools else 20))
    errors = []
    for model in gemini_models():
        gen = {"maxOutputTokens": max_tokens, "temperature": 0.2}
        th = _thinking(model)
        if th:
            gen["thinkingConfig"] = th
        body = {"contents": [{"role": "user", "parts": [{"text": prompt}]}], "generationConfig": gen}
        if tools:
            body["tools"] = tools
        try:
            r = post(f"{base}/models/{model}:generateContent", timeout=timeout,
                     headers={"Content-Type": "application/json", "x-goog-api-key": key}, json=body)
        except Exception as e:                       # network down, timeout
            errors.append(f"{model}: {e}")
            continue
        if r.status_code != 200:
            errors.append(f"{model}: HTTP {r.status_code} {r.text[:200]}")
            if r.status_code in RETRY_STATUS or r.status_code == 404:
                continue                             # overloaded / unknown model -> try the fallback
            break                                    # bad key, bad request: the fallback would fail the same way
        data = r.json()
        cand = (data.get("candidates") or [{}])[0]
        text = "".join(p.get("text", "") for p in (cand.get("content") or {}).get("parts", []) if not p.get("thought"))
        if text.strip():
            return text, data
        errors.append(f"{model}: empty answer (finishReason {cand.get('finishReason')})")
    raise LLMError("; ".join(errors) or "no Gemini model configured")


def call_gemini(prompt: str, max_tokens: int = 1500, post=None) -> str:
    """One prompt -> text, through the REST generateContent endpoint (no SDK). Tries GEMINI_MODEL, then
    GEMINI_MODEL_FAST when the first is overloaded or fails. post: injectable for tests (requests.post)."""
    return _gemini(prompt, max_tokens, post)[0]


def gemini_search(prompt: str, max_tokens: int = 4000, post=None) -> tuple[str, list[dict]]:
    """Gemini with Google Search grounding: the model searches the web before answering.
    Returns (text, sources) where sources = [{uri, title}] are the pages Google says the answer used."""
    text, data = _gemini(prompt, max_tokens, post, tools=[{"google_search": {}}])
    meta = ((data.get("candidates") or [{}])[0].get("groundingMetadata") or {})
    sources = [dict(uri=(c.get("web") or {}).get("uri"), title=(c.get("web") or {}).get("title"))
               for c in meta.get("groundingChunks", []) if (c.get("web") or {}).get("uri")]
    return text, sources


def call_claude(prompt: str, max_tokens: int = 1500) -> str:
    try:
        import anthropic
    except ImportError:
        raise LLMError("pip install anthropic to use Claude")
    msg = anthropic.Anthropic().messages.create(model=os.environ.get("CLAUDE_MODEL", DEFAULT_CLAUDE_MODEL),
                                                max_tokens=max_tokens, messages=[{"role": "user", "content": prompt}])
    return "".join(b.text for b in msg.content if getattr(b, "text", None))


def default():
    """The callable the agent uses when none was passed in: prompt -> text, or None (no LLM configured)."""
    p = provider()
    if p == "gemini":
        return call_gemini
    if p == "anthropic":
        return call_claude
    return None


def describe() -> str:
    p = provider()
    if p == "gemini":
        return "gemini (" + " -> ".join(gemini_models()) + ")"
    if p == "anthropic":
        return f"anthropic ({os.environ.get('CLAUDE_MODEL', DEFAULT_CLAUDE_MODEL)})"
    return "none (templates and rule-based parser only)"

"""
LLM CLIENT WITH FALLBACK: free tiers have rate limits, so we use several
providers in order. If one says "429 Too Many Requests" (or is down), we
switch to the next one.

All providers below speak the same "OpenAI-compatible" API, so ONE piece of
code (the `openai` Python package) talks to all of them. Only the URL, key and
model name change.

Configure in the .env file (see .env.example):
    LLM_PROVIDERS=gemini,groq          # order = priority
    GEMINI_API_KEY=...   GEMINI_MODEL=...
    GROQ_API_KEY=...     GROQ_MODEL=...

List the models your keys can use:
    docker compose exec incident-agent python llm.py
"""
import logging
import os
import time
from dataclasses import dataclass, field

from openai import (APIConnectionError, APIStatusError, APITimeoutError, InternalServerError,
                    OpenAI, RateLimitError)

log = logging.getLogger("incident-agent.llm")
logging.getLogger("httpx").setLevel(logging.WARNING)  # hide one log line per HTTP request

# name -> (base URL, env var with the key, env var with the model, default model)
KNOWN_PROVIDERS = {
    "gemini": ("https://generativelanguage.googleapis.com/v1beta/openai/", "GEMINI_API_KEY",
               "GEMINI_MODEL", "gemini-flash-latest"),
    "groq": ("https://api.groq.com/openai/v1", "GROQ_API_KEY", "GROQ_MODEL", "openai/gpt-oss-120b"),
    "openrouter": ("https://openrouter.ai/api/v1", "OPENROUTER_API_KEY", "OPENROUTER_MODEL", ""),
    # Local and free, no key needed (install Ollama on your laptop, then: ollama pull qwen2.5:7b)
    "ollama": ("http://host.docker.internal:11434/v1", "OLLAMA_API_KEY", "OLLAMA_MODEL", "qwen2.5:7b"),
}
COOLDOWN_S = 60  # after a failure, skip that provider for this long (a simple "circuit breaker")


@dataclass
class Provider:
    name: str
    client: OpenAI
    model: str
    cooldown_until: float = 0.0


@dataclass
class LLMReply:
    message: dict              # the assistant message, ready to append to the conversation
    provider: str
    model: str
    seconds: float
    input_tokens: int = 0
    output_tokens: int = 0
    failures: list = field(default_factory=list)  # providers that failed before this one answered


class AllProvidersFailed(RuntimeError):
    pass


def _load_providers() -> list[Provider]:
    providers = []
    for name in [p.strip() for p in os.getenv("LLM_PROVIDERS", "gemini,groq").split(",") if p.strip()]:
        if name not in KNOWN_PROVIDERS:
            log.warning("unknown LLM provider %r, skipping", name)
            continue
        base_url, key_env, model_env, default_model = KNOWN_PROVIDERS[name]
        key = os.getenv(key_env) or ("ollama" if name == "ollama" else "")
        model = os.getenv(model_env) or default_model
        if not key or not model:
            log.warning("provider %s has no API key or model configured, skipping", name)
            continue
        # max_retries=0: WE decide about retries/fallback, not the SDK.
        providers.append(Provider(name, OpenAI(base_url=base_url, api_key=key, timeout=60, max_retries=0), model))
    return providers


def _for_provider(messages: list[dict], provider: str) -> list[dict]:
    """Providers disagree on extra fields. Gemini attaches a 'thought signature' to its tool calls
    and wants it back; others reject unknown fields. So we adapt the history per provider."""
    out = []
    for m in messages:
        m = dict(m)
        if m.get("tool_calls"):
            calls = []
            for c in m["tool_calls"]:
                c = {k: v for k, v in c.items() if k in ("id", "type", "function", "extra_content")}
                if provider == "gemini":
                    # A tool call made by ANOTHER provider has no Gemini signature. This documented
                    # placeholder tells Gemini to accept it anyway.
                    c.setdefault("extra_content", {"google": {"thought_signature": "skip_thought_signature_validator"}})
                else:
                    c.pop("extra_content", None)
                calls.append(c)
            m["tool_calls"] = calls
        # Gemini wants the function name on tool results; strict providers reject the extra field.
        allowed = ("role", "content", "tool_calls", "tool_call_id") + (("name",) if provider == "gemini" else ())
        out.append({k: v for k, v in m.items() if k in allowed})
    return out


class LLM:
    def __init__(self):
        self.providers = _load_providers()
        if not self.providers:
            raise AllProvidersFailed("No LLM provider configured. Put GEMINI_API_KEY and/or GROQ_API_KEY in .env")

    def chat(self, messages: list[dict], tools: list[dict]) -> LLMReply:
        failures = []
        for p in self.providers:
            if time.time() < p.cooldown_until:
                failures.append(f"{p.name}: skipped (cooling down after a recent failure)")
                continue
            for attempt in (1, 2):
                started = time.time()
                try:
                    resp = p.client.chat.completions.create(
                        model=p.model, messages=_for_provider(messages, p.name), tools=tools, temperature=0.1)
                    msg = resp.choices[0].message.model_dump(exclude_none=True)  # keeps provider extras
                    msg["role"] = "assistant"
                    msg.setdefault("content", "")
                    usage = resp.usage
                    return LLMReply(msg, p.name, p.model, round(time.time() - started, 1),
                                    getattr(usage, "prompt_tokens", 0) or 0,
                                    getattr(usage, "completion_tokens", 0) or 0, failures)
                except RateLimitError as e:
                    wait = _retry_after(e)
                    if attempt == 1 and wait <= 15:      # short wait: worth retrying the same provider
                        log.info("%s rate-limited, retrying in %.0fs", p.name, wait)
                        time.sleep(wait)
                        continue
                    failures.append(f"{p.name}: rate limited (429)")
                except (APIConnectionError, APITimeoutError, InternalServerError) as e:
                    if attempt == 1:
                        time.sleep(2)
                        continue
                    failures.append(f"{p.name}: {type(e).__name__}")
                except APIStatusError as e:              # 400/401/404...: retrying will not help
                    failures.append(f"{p.name}: HTTP {e.status_code}: {str(e)[:200]}")
                break
            # Circuit breaker: do not waste time on this provider for the next steps.
            p.cooldown_until = time.time() + COOLDOWN_S
            log.warning("LLM provider failed, falling back: %s", failures[-1])
        raise AllProvidersFailed("; ".join(failures))


def _retry_after(e: RateLimitError) -> float:
    try:
        return float(e.response.headers.get("retry-after", 10))
    except (TypeError, ValueError, AttributeError):
        return 10.0


if __name__ == "__main__":
    # Helper: show which providers are configured and which models each key can use.
    logging.basicConfig(level=logging.INFO)
    for p in _load_providers():
        print(f"\n== {p.name} (configured model: {p.model})")
        try:
            names = sorted(m.id for m in p.client.models.list())
            print("  available:", ", ".join(names[:60]))
            print("  configured model found:", any(n.endswith(p.model) for n in names))
        except Exception as e:  # noqa: BLE001
            print("  could not list models:", type(e).__name__, str(e)[:200])
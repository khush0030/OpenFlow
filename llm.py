"""Cleanup LLM providers behind one interface, chosen by [cleanup] in config.

Sarvam (sarvam-105b) is the default, but it is a reasoning model and takes
~2s even for "ok". Groq (gpt-oss-120b, low reasoning effort) and Claude Haiku answer a cleanup prompt in
a few hundred ms. Everything is a cloud call; nothing runs on the laptop.

Keys are looked up like the Sarvam key (env → Keychain → ~/.openflow/.env)
under OpenFlow-specific names, so a GROQ_API_KEY / ANTHROPIC_API_KEY that a
shell exports for other tools never silently starts receiving dictations:

    provider   env var                       Keychain account (service "openflow")
    groq       OPENFLOW_GROQ_API_KEY         groq_api_key
    anthropic  OPENFLOW_ANTHROPIC_API_KEY    anthropic_api_key
"""
from __future__ import annotations

import threading
import time
from typing import Any, Protocol

import httpx

from sarvam import CHAT_URL, _http, chat_complete, find_api_key, resolve_api_key


class LLMError(RuntimeError):
    def __init__(self, message: str, status_code: int | None = None,
                 retry_after: float | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.retry_after = retry_after    # seconds, from a 429's header

    @property
    def model_missing(self) -> bool:
        """The provider says the model doesn't exist / isn't available to
        this key (Groq retires models: llama-3.3-70b-versatile went 404)."""
        msg = str(self).lower()
        return self.status_code == 404 or "model_not_found" in msg or \
            "does not exist" in msg


class ChatProvider(Protocol):
    """One system + user turn in, the reply text out. Raises on failure."""
    name: str
    model: str
    url: str        # endpoint; its host is pre-connected at key-down

    def complete(self, system: str, user: str, *, max_tokens: int) -> str: ...


class SarvamChat:
    name = "sarvam"
    url = CHAT_URL

    def __init__(self, model: str = "sarvam-105b",
                 api_key_env: str = "SARVAM_API_KEY") -> None:
        self.model = model
        self.api_key_env = api_key_env
        self._api_key: str | None = None

    def complete(self, system: str, user: str, *, max_tokens: int) -> str:
        if not self._api_key:
            self._api_key = resolve_api_key(self.api_key_env)
        return chat_complete(
            [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            api_key=self._api_key,
            model=self.model,
            max_tokens=max_tokens,
        )


def _retry_after(resp) -> float | None:
    try:
        return max(0.0, float(resp.headers.get("retry-after")))
    except (AttributeError, TypeError, ValueError):
        return None


# A 429 that clears within this long is retried; past it the caller moves on.
RETRY_429_MAX_S = 0.5


def _post_json(label: str, url: str, headers: dict[str, str],
               payload: dict[str, Any], timeout: float, retries: int = 2) -> dict:
    """POST on the shared keep-alive client; retry 429/5xx/transport errors."""
    last: Exception | None = None
    for attempt in range(retries):
        try:
            resp = _http().post(url, headers=headers, json=payload, timeout=timeout)
        except httpx.TransportError as e:   # includes timeouts
            last = e
        else:
            if resp.status_code == 429 or resp.status_code >= 500:
                wait = _retry_after(resp)
                last = LLMError(f"{label} {resp.status_code}: {resp.text[:300]}",
                                resp.status_code, wait)
                if resp.status_code == 429 and wait is not None and wait > RETRY_429_MAX_S:
                    raise last      # out of quota: asking again can't help
            elif resp.status_code >= 400:
                raise LLMError(f"{label} {resp.status_code}: {resp.text[:300]}",
                               resp.status_code)
            else:
                return resp.json()
        if attempt + 1 < retries:
            time.sleep(0.3 * (attempt + 1))
    raise LLMError(f"{label} request failed after retries: {last}",
                   getattr(last, "status_code", None), getattr(last, "retry_after", None))


# Reasoning models on Groq (gpt-oss): think briefly, keep the thinking out of
# the reply, and leave room for it, since reasoning tokens are counted in the
# completion budget. Only message.content is ever read, never .reasoning.
REASONING_MODEL_PREFIXES = ("openai/gpt-oss",)
REASONING_HEADROOM_TOKENS = 512


def is_reasoning_model(model: str) -> bool:
    return str(model).lower().startswith(REASONING_MODEL_PREFIXES)


# Hybrid models on Groq (qwen3) think only when asked; say so explicitly.
NO_THINK_MODEL_PREFIXES = ("qwen/qwen3",)


class OpenAICompatChat:
    """Any OpenAI-style /chat/completions endpoint (Groq)."""

    def __init__(self, name: str, url: str, model: str, api_key: str,
                 timeout: float = 15.0) -> None:
        self.name = name
        self.url = url
        self.model = model
        self._api_key = api_key
        self.timeout = timeout

    def with_model(self, model: str) -> "OpenAICompatChat":
        """The same endpoint and key, another model."""
        return OpenAICompatChat(self.name, self.url, model, self._api_key, self.timeout)

    def complete(self, system: str, user: str, *, max_tokens: int) -> str:
        reasoning = is_reasoning_model(self.model)
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "max_tokens": max_tokens,
            "temperature": 0.2,
        }
        if reasoning:
            payload.update(max_tokens=max_tokens + REASONING_HEADROOM_TOKENS,
                           reasoning_effort="low", include_reasoning=False)
        elif str(self.model).lower().startswith(NO_THINK_MODEL_PREFIXES):
            payload["reasoning_effort"] = "none"
        body = _post_json(
            self.name, self.url,
            {"Authorization": f"Bearer {self._api_key}",
             "Content-Type": "application/json"},
            payload,
            self.timeout,
        )
        try:
            choice = body["choices"][0]
            text = choice["message"]["content"] or ""
        except (KeyError, IndexError, TypeError) as e:
            raise LLMError(f"Unexpected {self.name} response: {body!r}"[:400]) from e
        if reasoning and choice.get("finish_reason") == "length":
            # Thinking ate the budget: the reply may stop mid-sentence.
            raise LLMError(f"{self.name} reply cut off at the token limit")
        text = text.strip()
        if not text:
            raise LLMError(f"{self.name} returned empty content")
        return text


class AnthropicChat:
    name = "anthropic"
    URL = "https://api.anthropic.com/v1/messages"
    url = URL

    def __init__(self, model: str, api_key: str, timeout: float = 15.0) -> None:
        self.model = model
        self._api_key = api_key
        self.timeout = timeout

    def complete(self, system: str, user: str, *, max_tokens: int) -> str:
        body = _post_json(
            "anthropic", self.URL,
            {"x-api-key": self._api_key, "anthropic-version": "2023-06-01",
             "content-type": "application/json"},
            {
                "model": self.model,
                "max_tokens": max_tokens,
                "temperature": 0.2,
                "system": system,
                "messages": [{"role": "user", "content": user}],
            },
            self.timeout,
        )
        blocks = body.get("content") if isinstance(body, dict) else None
        if not isinstance(blocks, list):
            raise LLMError(f"Unexpected anthropic response: {body!r}"[:400])
        text = "".join(b.get("text") or "" for b in blocks
                       if isinstance(b, dict) and b.get("type") == "text").strip()
        if not text:
            raise LLMError("anthropic returned empty content")
        return text


# Fast providers, in the order "auto" tries them.
FAST_PROVIDERS: dict[str, dict[str, str]] = {
    "groq": {
        "env": "OPENFLOW_GROQ_API_KEY",
        "keyring_user": "groq_api_key",
        "model_key": "groq_model",
        "url": "https://api.groq.com/openai/v1/chat/completions",
    },
    "anthropic": {
        "env": "OPENFLOW_ANTHROPIC_API_KEY",
        "keyring_user": "anthropic_api_key",
        "model_key": "anthropic_model",
    },
}
PROVIDER_CHOICES = ("auto", "sarvam", *FAST_PROVIDERS, "local")


class OllamaChat:
    """Ollama on this Mac ([local]): the offline cleanup provider. Native
    /api/chat, so keep_alive holds the model in memory and qwen3 skips
    thinking (think: false)."""
    name = "local"

    def __init__(self, url: str, model: str, keep_alive: str = "30m",
                 timeout: float = 30.0) -> None:
        self.url = url.rstrip("/")
        self.model = model
        self.keep_alive = keep_alive
        self.timeout = timeout

    def complete(self, system: str, user: str, *, max_tokens: int) -> str:
        body = _post_json("local", f"{self.url}/api/chat", {}, {
            "model": self.model,
            "messages": [{"role": "system", "content": system},
                         {"role": "user", "content": user}],
            "stream": False,
            "think": False,
            "keep_alive": self.keep_alive,
            "options": {"temperature": 0, "num_predict": max_tokens},
        }, self.timeout)
        try:
            text = str(body["message"]["content"])
        except Exception as e:
            raise LLMError(f"local: unexpected response {str(body)[:200]}") from e
        if "</think>" in text:
            text = text.split("</think>", 1)[1]
        return text.strip()


def make_local_provider(cfg: dict[str, Any] | None) -> OllamaChat | None:
    """Ollama per [local], or None when it is off."""
    import local_stt
    if not local_stt.enabled(cfg):
        return None
    l = local_stt.settings(cfg)
    return OllamaChat(str(l["ollama_url"]), str(l["model"]), str(l["keep_alive"]))


def _fast(name: str, model: str, key: str) -> ChatProvider:
    if name == "anthropic":
        return AnthropicChat(model, key)
    return OpenAICompatChat(name, FAST_PROVIDERS[name]["url"], model, key)


def make_cleanup_provider(cfg: dict[str, Any], *, find_key=find_api_key) -> ChatProvider:
    """The provider [cleanup] asks for. "auto" (the default) takes the first
    fast provider whose key is set, else Sarvam. A named fast provider with
    no key falls back to Sarvam too, so cleanup keeps working."""
    from config import DEFAULTS
    c = {**DEFAULTS["cleanup"], **(cfg.get("cleanup") or {})}
    s = {**DEFAULTS["sarvam"], **(cfg.get("sarvam") or {})}
    sarvam = SarvamChat(model=s["chat_model"], api_key_env=s["api_key_env"])
    choice = str(c.get("provider") or "auto").lower()
    import local_stt
    if local_stt.local_only(cfg):
        choice = "local"
    if choice == "sarvam":
        return sarvam
    if choice == "local":
        local = make_local_provider(cfg)
        if local is not None:
            return local
        print("[llm] [cleanup] provider = local but [local] is off — using Sarvam", flush=True)
        return sarvam
    if choice == "auto":
        names = list(FAST_PROVIDERS)
    elif choice in FAST_PROVIDERS:
        names = [choice]
    else:
        print(f"[llm] unknown [cleanup] provider {choice!r} — using Sarvam", flush=True)
        return sarvam
    for name in names:
        spec = FAST_PROVIDERS[name]
        key = find_key(c.get(f"{name}_api_key_env") or spec["env"], spec["keyring_user"])
        if key:
            return _fast(name, str(c[spec["model_key"]]), key)
    if choice != "auto":
        print(f"[llm] no {choice} API key found — cleanup uses Sarvam", flush=True)
    return sarvam


def make_verbatim_provider(cfg: dict[str, Any], primary: ChatProvider, *,
                           find_key=find_api_key) -> ChatProvider | None:
    """Verbatim's own Groq model ([cleanup] groq_verbatim_model) on
    `primary`'s key (make_cleanup_provider), in the failover chain with
    `primary` tried first after it; None when cleanup isn't on Groq or no
    such model is set (Verbatim then uses the cleanup provider)."""
    from config import DEFAULTS
    c = {**DEFAULTS["cleanup"], **(cfg.get("cleanup") or {})}
    model = str(c.get("groq_verbatim_model") or "").strip()
    import local_stt
    if local_stt.local_only(cfg):
        return None
    if (not model or not isinstance(primary, OpenAICompatChat) or primary.name != "groq"
            or model == primary.model):
        return None
    return FailoverChat(primary.with_model(model), cfg, find_key=find_key,
                        fallbacks=[primary])


def make_smart_provider(cfg: dict[str, Any], primary: ChatProvider) -> ChatProvider | None:
    """Smart's model for a messy take: cleanup's own Groq model, then
    Verbatim's, then a spare. Each has its own daily quota on Groq (100 requests on
    the free tier, 2026-12-22), so one running out doesn't stop cleanup. No
    slow provider behind them: the take has already had its local cleanup.
    None when cleanup isn't on Groq."""
    from config import DEFAULTS
    c = {**DEFAULTS["cleanup"], **(cfg.get("cleanup") or {})}
    import local_stt
    if (local_stt.local_only(cfg) or not isinstance(primary, OpenAICompatChat)
            or primary.name != "groq"):
        return None
    models: list[str] = []
    for m in (primary.model, c.get("groq_verbatim_model"), c.get("groq_spare_model")):
        m = str(m or "").strip()
        if m and m not in models:
            models.append(m)
    chain = [primary.with_model(m) for m in models]
    return FailoverChat(chain[0], cfg, fallbacks=chain[1:], own_only=True)


# -- Failover (spec 2026-10-02-provider-failover) -------------------------------

# Seconds a provider gets before the next one is tried: base + per 1000
# characters of input (longer dictations take longer to rewrite). From
# history: healthy sarvam-105b cleanup p99 1.3 s, max 2.3 s on a 1017-character
# paragraph call; Groq / Haiku answer in a few hundred ms.
CLEANUP_BUDGET_S: dict[str, tuple[float, float]] = {
    "sarvam": (4.0, 2.0),
    "groq": (2.5, 1.0),
    "anthropic": (3.0, 1.0),
    # A cold model load takes seconds; warm qwen3:8b answers in ~1 s.
    "local": (12.0, 3.0),
}
CLEANUP_BUDGET_MAX_S = 20.0
FALLBACK_ORDER = ("groq", "anthropic", "sarvam")

# Which provider answered the LLM calls of one dictation, per thread: the
# daemon starts a trace before cleanup and reads it for the history row.
_trace = threading.local()


def trace_start() -> None:
    _trace.names = []


def trace_note(name: str) -> None:
    names = getattr(_trace, "names", None)
    if names is not None:
        names.append(name)


def trace_result() -> str:
    """'skipped' (no LLM call), 'none' (a call no provider answered: the
    text went out uncleaned), else the provider that answered last."""
    names = getattr(_trace, "names", None) or []
    _trace.names = None
    if not names:
        return "skipped"
    if "none" in names:
        return "none"
    return names[-1]


def budget_s(name: str, user: str) -> float:
    base, per_k = CLEANUP_BUDGET_S.get(name, CLEANUP_BUDGET_S["sarvam"])
    return min(CLEANUP_BUDGET_MAX_S, base + per_k * len(user or "") / 1000.0)


def failover_enabled(cfg: dict[str, Any] | None) -> bool:
    from config import DEFAULTS
    f = {**DEFAULTS["failover"], **((cfg or {}).get("failover") or {})}
    return str(f.get("cleanup", "auto")).strip().lower() not in ("off", "false", "no", "0")


def fallback_providers(cfg: dict[str, Any], exclude: str, *,
                       find_key=find_api_key) -> list[ChatProvider]:
    """Every other provider with a key, in FALLBACK_ORDER."""
    from config import DEFAULTS
    c = {**DEFAULTS["cleanup"], **(cfg.get("cleanup") or {})}
    s = {**DEFAULTS["sarvam"], **(cfg.get("sarvam") or {})}
    out: list[ChatProvider] = []
    import local_stt
    if local_stt.local_only(cfg):
        return out          # Local only: never fall back to the cloud
    for name in FALLBACK_ORDER:
        if name == exclude:
            continue
        if name == "sarvam":
            if find_key(s["api_key_env"], "sarvam_api_key"):
                out.append(SarvamChat(model=s["chat_model"], api_key_env=s["api_key_env"]))
            continue
        spec = FAST_PROVIDERS[name]
        key = find_key(c.get(f"{name}_api_key_env") or spec["env"], spec["keyring_user"])
        if key:
            out.append(_fast(name, str(c[spec["model_key"]]), key))
    if exclude != "local":
        local = make_local_provider(cfg)
        if local is not None:
            out.append(local)   # last: works with no network
    return out


def _deadline_call(fn, limit: float, name: str):
    from failover import call_with_deadline
    return call_with_deadline(fn, limit, name=f"llm-{name}")


# Models out of quota, (provider, model) -> when to ask again. Shared by every
# chain, so one take's 429 spares the next take the wasted request.
_cooling: dict[tuple[str, str], float] = {}
COOL_DEFAULT_S = 30.0
COOL_MAX_S = 900.0


def _cool_key(p) -> tuple[str, str]:
    return (p.name, str(getattr(p, "model", "")))


def cooling(p, now: float | None = None) -> bool:
    until = _cooling.get(_cool_key(p))
    return until is not None and (time.monotonic() if now is None else now) < until


def _cool(p, e: LLMError) -> float:
    secs = min(COOL_MAX_S, COOL_DEFAULT_S if e.retry_after is None else e.retry_after)
    _cooling[_cool_key(p)] = time.monotonic() + secs
    return secs


class FailoverChat:
    """The chosen provider with a time budget, then each other provider
    with a key, each with its own budget. Raises LLMError when none
    answered; callers then paste the transcript uncleaned. The fallbacks
    are looked up (Keychain) only when the chosen provider fails."""
    traces = True     # notes the answering provider itself (trace_note)

    def __init__(self, primary: ChatProvider, cfg: dict[str, Any] | None = None, *,
                 find_key=find_api_key, budget=budget_s, call=_deadline_call,
                 fallbacks: list[ChatProvider] = (), own_only: bool = False) -> None:
        self.primary = primary
        self._own_only = own_only           # never look past `fallbacks`
        self._fallbacks = list(fallbacks)   # tried before the other providers
        self._cfg = cfg if cfg is not None else {}
        self._find_key = find_key
        self._budget = budget
        self._call = call

    @property
    def name(self) -> str:
        return self.primary.name

    @property
    def model(self) -> str:
        return self.primary.model

    @property
    def url(self) -> str | None:
        return getattr(self.primary, "url", None)

    def _chain(self):
        yield self.primary
        if not failover_enabled(self._cfg):
            return
        yield from self._fallbacks
        if self._own_only:
            return
        try:
            yield from fallback_providers(self._cfg, self.primary.name,
                                          find_key=self._find_key)
        except Exception as e:
            print(f"[llm] fallback lookup failed: {e}", flush=True)

    def complete(self, system: str, user: str, *, max_tokens: int) -> str:
        errors: list[str] = []
        for p in self._chain():
            if cooling(p):
                errors.append(f"{p.name}: {getattr(p, 'model', '?')} is out of quota")
                continue
            limit = self._budget(p.name, user)
            try:
                out = self._call(lambda p=p: p.complete(system, user, max_tokens=max_tokens),
                                 limit, p.name)
            except Exception as e:
                errors.append(f"{p.name}: {e}")
                if isinstance(e, LLMError) and e.status_code == 429:
                    secs = _cool(p, e)
                    print(f"[llm] {p.name} {getattr(p, 'model', '?')} rate limited: not asked "
                          f"again for {secs:.0f}s ({str(e)[-260:]})", flush=True)
                    continue
                if isinstance(e, LLMError) and e.model_missing:
                    print(f"[llm] {p.name} model {getattr(p, 'model', '?')!r} not found or "
                          f"not available to this key ({e.status_code or 'error'}) "
                          "— trying the next provider", flush=True)
                    continue
                print(f"[llm] {p.name} failed (budget {limit:.1f}s; {str(e)[:120]}) "
                      "— trying the next provider", flush=True)
                continue
            if errors:
                print(f"[llm] answered by {p.name} (fallback)", flush=True)
            trace_note(p.name)
            return out
        trace_note("none")
        raise LLMError("no cleanup provider answered: " + "; ".join(errors))


def with_failover(primary: ChatProvider, cfg: dict[str, Any] | None = None, *,
                  find_key=find_api_key) -> ChatProvider:
    """`primary` (make_cleanup_provider) wrapped in the failover chain."""
    if isinstance(primary, FailoverChat):
        return primary
    return FailoverChat(primary, cfg, find_key=find_key)

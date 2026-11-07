"""LLM clients for the Analyst. A missing key means no client: the desk never substitutes another provider,
because each provider and model is scored as its own trial.

xAI Grok   POST https://api.x.ai/v1/responses  (Responses API; store=false so prompts are not retained)
           XAI_API_KEY, model XAI_MODEL (default grok-4.7)
Groq       POST https://api.groq.com/openai/v1/chat/completions  (Llama; what the old "Grok" analyzer really called)
           GROQ_API_KEY, model GROQ_MODEL
Claude     Anthropic SDK. ANTHROPIC_API_KEY, model APEX_CLAUDE_MODEL (default claude-opus-5-5)
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Callable, Mapping, Optional

import requests

XAI_URL = "https://api.x.ai/v1/responses"
GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"
DEFAULT_XAI_MODEL = "grok-4.7"
DEFAULT_GROQ_MODEL = "llama-3.3-70b-versatile"
DEFAULT_CLAUDE_MODEL = "claude-opus-5-5"
ABLITERATION_URL = "https://api.abliteration.ai/v1/chat/completions"
DEFAULT_ABLITERATION_MODEL = "abliterated-model"


class LLMError(RuntimeError):
    """Carries status and a short body excerpt only, never the key."""


@dataclass
class LLMReply:
    text: str
    provider: str
    model: str
    usage: dict = field(default_factory=dict)


class _Client:
    provider = "llm"

    def __init__(self, key: str, model: str, post: Callable = requests.post, timeout: float = 120.0):
        self.key, self.model, self._post, self.timeout = key, model, post, timeout

    def _call(self, url: str, body: dict) -> dict:
        try:
            r = self._post(url, json=body, headers={"Authorization": f"Bearer {self.key}"}, timeout=self.timeout)
        except requests.RequestException as e:
            raise LLMError(f"{self.provider}: network error {type(e).__name__}") from None
        if r.status_code != 200:
            raise LLMError(f"{self.provider}: HTTP {r.status_code}: {r.text[:300]}")
        return r.json()


class GrokClient(_Client):
    provider = "xai-grok"

    def complete(self, system: str, user: str, search: bool = False) -> LLMReply:
        body = {"model": self.model, "store": False, "input": [{"role": "system", "content": system}, {"role": "user", "content": user}]}
        if search:
            body["tools"] = [{"type": "web_search"}, {"type": "x_search"}]
        d = self._call(XAI_URL, body)
        texts = [c.get("text", "") for item in d.get("output", []) if item.get("type") == "message"
                 for c in item.get("content", []) if c.get("type") == "output_text"]
        if not texts:
            raise LLMError(f"{self.provider}: reply had no output_text")
        return LLMReply("".join(texts), self.provider, d.get("model", self.model), d.get("usage", {}))


class GroqClient(_Client):
    provider = "groq-llama"

    def complete(self, system: str, user: str, search: bool = False) -> LLMReply:
        if search:
            raise LLMError(f"{self.provider}: web search is not wired for this provider")
        d = self._call(GROQ_URL, {"model": self.model, "temperature": 0.2,
                                  "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]})
        try:
            text = d["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError):
            raise LLMError(f"{self.provider}: unexpected reply shape") from None
        return LLMReply(text, self.provider, d.get("model", self.model), d.get("usage", {}))


class AbliterationClient(_Client):
    """abliteration.ai's OpenAI-shaped endpoint. Only the idea mill uses it, so make_client leaves it out and the Analyst's scoring is unchanged."""
    provider = "abliteration"

    def __init__(self, key: str, model: str = DEFAULT_ABLITERATION_MODEL, post: Callable = requests.post, timeout: float = 300.0,
                 temperature: float = 0.9, max_tokens: int = 12000):
        super().__init__(key, model, post, timeout)
        self.temperature, self.max_tokens = temperature, max_tokens

    def complete(self, system: str, user: str, search: bool = False) -> LLMReply:
        if search:
            raise LLMError(f"{self.provider}: web search is not wired for this provider")
        d = self._call(ABLITERATION_URL, {"model": self.model, "temperature": self.temperature, "max_tokens": self.max_tokens,
                                          "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]})
        try:
            choice = d["choices"][0]
            text = choice["message"]["content"]
        except (KeyError, IndexError, TypeError):
            raise LLMError(f"{self.provider}: unexpected reply shape") from None
        if choice.get("finish_reason") == "length":
            raise LLMError(f"{self.provider}: reply cut off at max_tokens")     # most of the budget can go on hidden reasoning
        if not text or not text.strip():
            raise LLMError(f"{self.provider}: reply had no text")
        return LLMReply(text.strip(), self.provider, d.get("model", self.model), d.get("usage", {}))


class ClaudeClient:
    """Anthropic through its SDK. Refusals raise LLMError, and a server-side fallback model is enabled, so `model` in a reply can
    differ from the one asked for: replies are scored under the model that really answered. `search=True` lets the model use web search."""
    provider = "anthropic-claude"
    MAX_TURNS = 4

    def __init__(self, key: str, model: str, client=None, effort: str = "medium", max_searches: int = 3):
        if client is None:
            import anthropic
            client = anthropic.Anthropic(api_key=key, timeout=180.0)
        self.client, self.model, self.effort, self.max_searches = client, model, effort, max_searches

    def complete(self, system: str, user: str, search: bool = False) -> LLMReply:
        import anthropic
        messages = [{"role": "user", "content": user}]
        kw = {"tools": [{"type": "web_search_20260209", "name": "web_search", "max_uses": self.max_searches}]} if search else {}
        usage = {"input_tokens": 0, "output_tokens": 0, "searches": 0}
        try:
            for _ in range(self.MAX_TURNS):
                r = self.client.beta.messages.create(model=self.model, max_tokens=16000, system=system, messages=messages,
                                                     betas=["server-side-fallback-2026-07-01"],
                                                     extra_body={"fallbacks": "default", "output_config": {"effort": self.effort}}, **kw)
                u = r.usage
                usage["input_tokens"] += int(getattr(u, "input_tokens", 0) or 0)
                usage["output_tokens"] += int(getattr(u, "output_tokens", 0) or 0)
                st = getattr(u, "server_tool_use", None)
                usage["searches"] += int(getattr(st, "web_search_requests", 0) or 0)
                if r.stop_reason != "pause_turn":
                    break
                messages = messages + [{"role": "assistant", "content": r.content}]    # a long server-side search paused: resume it
        except anthropic.APIConnectionError as e:
            raise LLMError(f"{self.provider}: network error {type(e).__name__}") from None
        except anthropic.APIStatusError as e:
            raise LLMError(f"{self.provider}: HTTP {e.status_code}: {str(e.message)[:300]}") from None
        if r.stop_reason == "refusal":
            raise LLMError(f"{self.provider}: refused")
        if r.stop_reason == "max_tokens":
            raise LLMError(f"{self.provider}: reply cut off at max_tokens")
        text = "".join(b.text for b in r.content if getattr(b, "type", "") == "text")
        if not text:
            raise LLMError(f"{self.provider}: reply had no text")
        return LLMReply(text, self.provider, r.model, usage)


def make_client(provider: Optional[str] = None, env: Mapping[str, str] = os.environ):
    """The configured client, or None when its key is not set. APEX_ANALYST_PROVIDER: grok (default) | groq | claude."""
    provider = (provider or env.get("APEX_ANALYST_PROVIDER") or "grok").lower()
    if provider == "claude":
        key = env.get("ANTHROPIC_API_KEY", "").strip()
        return ClaudeClient(key, env.get("APEX_CLAUDE_MODEL") or DEFAULT_CLAUDE_MODEL) if key else None
    if provider == "grok":
        key = env.get("XAI_API_KEY", "").strip()
        return GrokClient(key, env.get("XAI_MODEL") or DEFAULT_XAI_MODEL) if key else None
    if provider == "groq":
        key = env.get("GROQ_API_KEY", "").strip()
        return GroqClient(key, env.get("GROQ_MODEL") or DEFAULT_GROQ_MODEL) if key else None
    raise ValueError(f"unknown analyst provider {provider!r}; use grok, groq or claude")

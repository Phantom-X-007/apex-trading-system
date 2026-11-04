"""LLM clients for the Analyst. A missing key means no client: the desk never substitutes another provider,
because each provider and model is scored as its own trial.

xAI Grok   POST https://api.x.ai/v1/responses  (Responses API; store=false so prompts are not retained)
           XAI_API_KEY, model XAI_MODEL (default grok-4.7)
Groq       POST https://api.groq.com/openai/v1/chat/completions  (Llama; what the old "Grok" analyzer really called)
           GROQ_API_KEY, model GROQ_MODEL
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

    def complete(self, system: str, user: str) -> LLMReply:
        d = self._call(XAI_URL, {"model": self.model, "store": False,
                                 "input": [{"role": "system", "content": system}, {"role": "user", "content": user}]})
        texts = [c.get("text", "") for item in d.get("output", []) if item.get("type") == "message"
                 for c in item.get("content", []) if c.get("type") == "output_text"]
        if not texts:
            raise LLMError(f"{self.provider}: reply had no output_text")
        return LLMReply("".join(texts), self.provider, d.get("model", self.model), d.get("usage", {}))


class GroqClient(_Client):
    provider = "groq-llama"

    def complete(self, system: str, user: str) -> LLMReply:
        d = self._call(GROQ_URL, {"model": self.model, "temperature": 0.2,
                                  "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]})
        try:
            text = d["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError):
            raise LLMError(f"{self.provider}: unexpected reply shape") from None
        return LLMReply(text, self.provider, d.get("model", self.model), d.get("usage", {}))


def make_client(provider: Optional[str] = None, env: Mapping[str, str] = os.environ):
    """The configured client, or None when its key is not set. APEX_ANALYST_PROVIDER: grok (default) | groq."""
    provider = (provider or env.get("APEX_ANALYST_PROVIDER") or "grok").lower()
    if provider == "grok":
        key = env.get("XAI_API_KEY", "").strip()
        return GrokClient(key, env.get("XAI_MODEL") or DEFAULT_XAI_MODEL) if key else None
    if provider == "groq":
        key = env.get("GROQ_API_KEY", "").strip()
        return GroqClient(key, env.get("GROQ_MODEL") or DEFAULT_GROQ_MODEL) if key else None
    raise ValueError(f"unknown analyst provider {provider!r}; use grok or groq")

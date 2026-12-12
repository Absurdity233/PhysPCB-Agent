"""Model-agnostic LLM provider adapter covering 14+ global/domestic/local vendors.

Supports three wire protocols via httpx (zero heavy vendor SDK lock-in):
1. openai_compatible: OpenAI, DeepSeek, Qwen/DashScope, Zhipu GLM, Kimi/Moonshot,
   MiniMax, Volcengine Ark (Doubao), xAI Grok, Mistral, Baidu Qianfan, Ollama local
2. anthropic: Anthropic Claude Messages API
3. gemini: Google Gemini generateContent API

Security: API keys are read strictly from environment variables and never persisted or logged.
"""

from __future__ import annotations

import json
import os
import re
import socket
import time
from dataclasses import dataclass
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

import httpx


@dataclass
class ProviderSpec:
    vendor: str
    protocol: str  # "openai_compatible" | "anthropic" | "gemini"
    base_url: str
    model: str
    api_key_env: str


BUILTIN_PROVIDERS: Dict[str, ProviderSpec] = {
    "openai": ProviderSpec("OpenAI", "openai_compatible", "https://api.openai.com/v1", "gpt-4.1-mini", "OPENAI_API_KEY"),
    "anthropic": ProviderSpec("Anthropic", "anthropic", "https://api.anthropic.com/v1", "claude-sonnet-4-20250514", "ANTHROPIC_API_KEY"),
    "gemini": ProviderSpec("Google Gemini", "gemini", "https://generativelanguage.googleapis.com/v1beta", "gemini-3.8-flash", "GEMINI_API_KEY"),
    "deepseek": ProviderSpec("DeepSeek", "openai_compatible", "https://api.deepseek.com/v1", "deepseek-chat", "DEEPSEEK_API_KEY"),
    "qwen": ProviderSpec("Alibaba Qwen", "openai_compatible", "https://dashscope.aliyuncs.com/compatible-mode/v1", "qwen-plus", "DASHSCOPE_API_KEY"),
    "glm": ProviderSpec("Zhipu GLM", "openai_compatible", "https://open.bigmodel.cn/api/paas/v4", "glm-4.7", "ZHIPU_API_KEY"),
    "kimi": ProviderSpec("Moonshot Kimi", "openai_compatible", "https://api.moonshot.cn/v1", "kimi-k3", "MOONSHOT_API_KEY"),
    "minimax": ProviderSpec("MiniMax", "openai_compatible", "https://api.minimaxi.com/v1", "MiniMax-M4-Highspeed", "MINIMAX_API_KEY"),
    "doubao": ProviderSpec("Volcengine Doubao", "openai_compatible", "https://ark.cn-beijing.volces.com/api/v3", "doubao-seed-2-1-pro-260628", "ARK_API_KEY"),
    "xai": ProviderSpec("xAI Grok", "openai_compatible", "https://api.x.ai/v1", "grok-3-mini", "XAI_API_KEY"),
    "mistral": ProviderSpec("Mistral", "openai_compatible", "https://api.mistral.ai/v1", "mistral-large-latest", "MISTRAL_API_KEY"),
    "qianfan": ProviderSpec("Baidu Qianfan", "openai_compatible", "https://qianfan.baidubce.com/v2", "ernie-5.1", "QIANFAN_API_KEY"),
    "spark": ProviderSpec("iFlytek Spark", "openai_compatible", "https://spark-api-open.xf-yun.com/v1", "generalv3.5", "SPARK_API_KEY"),
    "ollama": ProviderSpec("Ollama Local", "openai_compatible", "http://127.0.0.1:11434/v1", "qwen2.5-coder:7b", "OLLAMA_API_KEY"),
}


def _extract_json_block(text: str) -> Optional[Dict[str, Any]]:
    def _coerce(obj: Any) -> Optional[Dict[str, Any]]:
        if isinstance(obj, dict):
            return obj
        if isinstance(obj, list) and obj and isinstance(obj[0], dict):
            return obj[0]
        return None

    text = (text or "").strip()
    if not text:
        return None
    try:
        res = _coerce(json.loads(text))
        if res is not None:
            return res
    except json.JSONDecodeError:
        pass
    m = re.search(r"```(?:json)?\s*([\{\[].*?[\}\]])\s*```", text, re.DOTALL)
    if m:
        try:
            res = _coerce(json.loads(m.group(1)))
            if res is not None:
                return res
        except json.JSONDecodeError:
            pass
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end > start:
        try:
            res = _coerce(json.loads(text[start : end + 1]))
            if res is not None:
                return res
        except json.JSONDecodeError:
            pass
    return None


class UnifiedLLMClient:
    """Calls any configured vendor and enforces structured JSON responses with retry."""

    def __init__(
        self,
        provider_name: str = "openai",
        *,
        model: Optional[str] = None,
        base_url: Optional[str] = None,
        api_key_env: Optional[str] = None,
        timeout: float = 90.0,
    ) -> None:
        base_spec = BUILTIN_PROVIDERS.get(provider_name.lower())
        if base_spec is None:
            base_spec = ProviderSpec(provider_name, "openai_compatible", base_url or "https://api.openai.com/v1", model or "gpt-4.1-mini", api_key_env or "PHYSPCB_LLM_KEY")
        self.spec = ProviderSpec(
            vendor=base_spec.vendor,
            protocol=base_spec.protocol,
            base_url=(base_url or os.environ.get("PHYSPCB_LLM_BASE") or base_spec.base_url).rstrip("/"),
            model=model or os.environ.get("PHYSPCB_LLM_MODEL") or base_spec.model,
            api_key_env=api_key_env or base_spec.api_key_env,
        )
        self.provider_key = provider_name.lower()
        self.timeout = timeout

    def _get_api_key(self) -> Optional[str]:
        if self.provider_key == "ollama":
            # Only report configured if local Ollama daemon port is actually listening
            parsed = urlparse(self.spec.base_url)
            host = parsed.hostname or "127.0.0.1"
            port = parsed.port or 11434
            try:
                with socket.create_connection((host, port), timeout=0.4):
                    return os.environ.get(self.spec.api_key_env, "ollama-local")
            except OSError:
                return None
        return os.environ.get(self.spec.api_key_env) or os.environ.get("PHYSPCB_LLM_KEY")

    @property
    def configured(self) -> bool:
        return bool(self._get_api_key())

    def status(self) -> Dict[str, Any]:
        return {
            "provider_key": self.provider_key,
            "vendor": self.spec.vendor,
            "protocol": self.spec.protocol,
            "model": self.spec.model,
            "base_url": self.spec.base_url,
            "api_key_env": self.spec.api_key_env,
            "configured": self.configured,
        }

    def _call_once(self, system_prompt: str, user_prompt: str) -> str:
        api_key = self._get_api_key()
        if not api_key:
            raise RuntimeError(f"Missing API key in env {self.spec.api_key_env} or PHYSPCB_LLM_KEY")

        with httpx.Client(timeout=self.timeout) as client:
            if self.spec.protocol == "anthropic":
                resp = None
                for net_attempt in range(5):
                    try:
                        resp = client.post(
                            f"{self.spec.base_url}/messages",
                            headers={
                                "x-api-key": api_key,
                                "anthropic-version": "2023-06-01",
                                "content-type": "application/json",
                            },
                            json={
                                "model": self.spec.model,
                                "max_tokens": 2048,
                                "system": system_prompt,
                                "messages": [{"role": "user", "content": user_prompt}],
                            },
                        )
                    except httpx.TransportError:
                        if net_attempt < 4:
                            time.sleep(2.0 * (net_attempt + 1))
                            continue
                        raise
                    sc = getattr(resp, "status_code", 200)
                    if sc in (429, 500, 502, 503, 504) and net_attempt < 4:
                        time.sleep(8.0 * (net_attempt + 1) if sc == 429 else 2.0 * (net_attempt + 1))
                        continue
                    break
                assert resp is not None
                resp.raise_for_status()
                data = resp.json()
                return "".join(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text")

            if self.spec.protocol == "gemini":
                url = f"{self.spec.base_url}/models/{self.spec.model}:generateContent?key={api_key}"
                gen_cfg: Dict[str, Any] = {"temperature": 0.1, "responseMimeType": "application/json"}
                if "3.8" in self.spec.model or "2.5" in self.spec.model:
                    gen_cfg["thinkingConfig"] = {"thinkingBudget": 0}
                g_payload: Dict[str, Any] = {
                    "systemInstruction": {"parts": [{"text": system_prompt}]},
                    "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
                    "generationConfig": gen_cfg,
                }
                resp = None
                for net_attempt in range(5):
                    try:
                        resp = client.post(url, json=g_payload)
                    except httpx.TransportError:
                        if net_attempt < 4:
                            time.sleep(2.0 * (net_attempt + 1))
                            continue
                        raise
                    sc = getattr(resp, "status_code", 200)
                    if sc == 400 and "thinkingConfig" in gen_cfg:
                        gen_cfg.pop("thinkingConfig", None)
                        continue
                    if sc in (429, 500, 502, 503, 504) and net_attempt < 4:
                        time.sleep(10.0 * (net_attempt + 1) if sc == 429 else 2.5 * (net_attempt + 1))
                        continue
                    break
                assert resp is not None
                resp.raise_for_status()
                data = resp.json()
                parts = data["candidates"][0]["content"]["parts"]
                non_thought = [p.get("text", "") for p in parts if not p.get("thought")]
                return "".join(non_thought) if non_thought else parts[0].get("text", "")

            # Default: OpenAI-compatible chat completions
            model_lower = self.spec.model.lower()
            payload: Dict[str, Any] = {
                "model": self.spec.model,
                "temperature": 0.1,
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
            }
            # Kimi K2.5/K3 & Zhipu GLM-4.5/4.6/4.7 support fast structured JSON mode with thinking disabled
            if model_lower.startswith(("kimi-k2.5", "kimi-k3")):
                payload["temperature"] = 0.6
                payload["thinking"] = {"type": "disabled"}
                payload["response_format"] = {"type": "json_object"}
            elif model_lower.startswith(("glm-4.5", "glm-4.6", "glm-4.7", "doubao-seed-")):
                payload["thinking"] = {"type": "disabled"}
                payload["response_format"] = {"type": "json_object"}
            elif model_lower.startswith(("gpt-5", "gpt-6", "o1", "o3", "o4")):
                payload.pop("temperature", None)
                payload["reasoning_effort"] = "low"
            resp = None
            for net_attempt in range(5):
                try:
                    resp = client.post(
                        f"{self.spec.base_url}/chat/completions",
                        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                        json=payload,
                    )
                except httpx.TransportError:
                    if net_attempt < 4:
                        time.sleep(2.0 * (net_attempt + 1))
                        continue
                    raise
                sc = getattr(resp, "status_code", 200)
                # Adaptive fallback for reasoning models that strictly require temperature=1
                if sc == 400 and "temperature" in str(getattr(resp, "text", "")).lower():
                    payload["temperature"] = 1
                    payload.pop("thinking", None)
                    continue
                # Automatic rate-limit (HTTP 429) & transient gateway (5xx) backoff
                if sc == 429 and net_attempt < 4:
                    headers = getattr(resp, "headers", {}) or {}
                    retry_after = headers.get("retry-after") or headers.get("Retry-After")
                    try:
                        wait_s = min(max(float(retry_after), 5.0), 45.0) if retry_after else (14.0 + 8.0 * net_attempt)
                    except (TypeError, ValueError):
                        wait_s = 14.0 + 8.0 * net_attempt
                    time.sleep(wait_s)
                    continue
                if sc in (500, 502, 503, 504) and net_attempt < 4:
                    time.sleep(2.0 * (net_attempt + 1))
                    continue
                break
            assert resp is not None
            resp.raise_for_status()
            data = resp.json()
            return data["choices"][0]["message"]["content"]

    def complete_json(self, system_prompt: str, user_prompt: str, max_retries: int = 2) -> Dict[str, Any]:
        """Request structured JSON decision with automatic schema self-correction retry."""
        prompt = user_prompt
        last_raw = ""
        for attempt in range(max_retries + 1):
            try:
                last_raw = self._call_once(system_prompt, prompt)
            except httpx.TransportError:
                if attempt < max_retries:
                    time.sleep(0.8 * (attempt + 1))
                    continue
                raise
            parsed = _extract_json_block(last_raw)
            if parsed is not None:
                return parsed
            prompt = (
                user_prompt
                + f"\n\n[Format Correction Attempt {attempt + 1}] Your previous reply was not valid JSON. "
                + "Return ONLY a single valid JSON object with no markdown prose."
            )
        raise ValueError(f"Model {self.spec.vendor}/{self.spec.model} failed to emit valid JSON: {last_raw[:200]}")


def list_builtin_providers() -> List[Dict[str, Any]]:
    return [UnifiedLLMClient(k).status() for k in BUILTIN_PROVIDERS]

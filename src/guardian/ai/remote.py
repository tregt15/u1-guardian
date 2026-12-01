"""Non-local AI through an API key (owner asked, 2026-11-10). Off unless the user picks it.

Two kinds of service:
- "openai": anything that speaks the OpenAI chat completions API (OpenAI, OpenRouter, Groq, Google Gemini's
  OpenAI-compatible endpoint, LM Studio, and more). POST {url}/chat/completions, images as data URLs.
- "anthropic": Anthropic's Messages API (Claude). POST https://api.anthropic.com/v1/messages.

The key comes from an environment variable (or the .env file), never from a config file.
PRIVACY: with these, the camera pictures and printer logs Guardian sends for a check go to that company.
The settings page says so before it is turned on. Request shapes follow each company's public API docs.
They have only been tested here against a fake server (UNVERIFIED against the real services).
"""

from __future__ import annotations

import base64
import json
import os
import re
import subprocess
from dataclasses import dataclass, field

import httpx

from guardian.ai.ollama import OllamaError, explain_failure

ANTHROPIC_URL = "https://api.anthropic.com/v1"
ANTHROPIC_VERSION = "2023-06-01"
FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$", re.I)
# Claude model names with a family and a version, like claude-haiku-5-5 or claude-sonnet-4-5-20250929.
CLAUDE_RE = re.compile(r"claude-(opus|sonnet|haiku|fable|mythos)-(\d+)(?:-(\d{1,2}))?(?!\d)")


def media_type(data: bytes) -> str:
    """The picture format from its first bytes. The simulated picture is a PNG, camera pictures are JPEG."""
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data[:3] == b"GIF":
        return "image/gif"
    return "image/jpeg"


def shrink_picture(ffmpeg: str, data: bytes, max_px: int) -> bytes | None:
    """The same picture as a JPEG no wider or taller than max_px, made with FFmpeg. None if FFmpeg failed.
    Online services charge by picture size: a 1920x1080 camera picture costs about 4 times the tokens of a 768x432 one."""
    vf = f"scale='min({max_px},iw)':'min({max_px},ih)':force_original_aspect_ratio=decrease"
    cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-i", "pipe:0", "-frames:v", "1", "-vf", vf,
           "-q:v", "4", "-f", "image2pipe", "-vcodec", "mjpeg", "pipe:1"]
    try:
        r = subprocess.run(cmd, input=data, capture_output=True, timeout=20, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return r.stdout if r.returncode == 0 and r.stdout[:2] == b"\xff\xd8" else None


def claude_is_new(model: str) -> bool:
    """True for Claude 4.6 and later. Those take an effort level and refuse a temperature (HTTP 400) on the newest
    models. Older or unknown names keep the old request (temperature 0, no effort)."""
    m = CLAUDE_RE.search(model or "")
    if not m:
        return False
    family, major, minor = m.group(1), int(m.group(2)), int(m.group(3) or 0)
    return family in ("fable", "mythos") or (major, minor) >= (4, 6)


class RemoteAiError(OllamaError):
    """Same handling as a local AI error: the check is skipped and the reason is shown."""


def api_key(env_name: str) -> str:
    return os.environ.get(env_name, "").strip()


def _parse_json(text: str) -> dict:
    text = FENCE_RE.sub("", (text or "").strip())
    try:
        data = json.loads(text)
    except ValueError:
        m = re.search(r"\{.*\}", text, re.S)  # some models add a sentence around the JSON
        if not m:
            raise RemoteAiError("the model did not answer with JSON") from None
        try:
            data = json.loads(m.group(0))
        except ValueError as exc:
            raise RemoteAiError("the model did not answer with JSON") from exc
    if not isinstance(data, dict):
        raise RemoteAiError("the model did not answer with a JSON object")
    return data


@dataclass
class RemoteAI:
    kind: str  # "openai" or "anthropic"
    url: str
    key: str
    transport: httpx.AsyncBaseTransport | None = None
    # Tokens the last answer used, as (input, output). None if the service did not say.
    last_usage: tuple[int, int] | None = field(default=None, init=False)

    def _base(self) -> str:
        return (ANTHROPIC_URL if self.kind == "anthropic" else self.url).rstrip("/")

    def _headers(self) -> dict[str, str]:
        if self.kind == "anthropic":
            return {"x-api-key": self.key, "anthropic-version": ANTHROPIC_VERSION, "content-type": "application/json"}
        return {"Authorization": f"Bearer {self.key}", "content-type": "application/json"}

    async def check(self, model: str) -> tuple[bool, str]:
        """(ok, message). Lists the service's models with the key. Never raises."""
        if not self.key:
            return False, "no API key found"
        try:
            async with httpx.AsyncClient(timeout=15.0, transport=self.transport) as c:
                r = await c.get(self._base() + "/models", headers=self._headers())
        except httpx.HTTPError as exc:
            return False, f"could not reach the AI service ({type(exc).__name__})"
        if r.status_code in (401, 403):
            return False, "the AI service refused the API key"
        if r.status_code == 404:
            return True, "connected (this service does not list its models)"
        if r.status_code != 200:
            return False, f"the AI service answered HTTP {r.status_code}"
        try:
            ids = {m.get("id") for m in r.json().get("data", []) if isinstance(m, dict)}
        except (ValueError, AttributeError):
            ids = set()
        if ids and model not in ids:
            return False, f"the service does not offer the model '{model}'"
        return True, "connected"

    async def chat_json(self, model: str, prompt: str, images: list[bytes] | None = None, *,
                        system: str | None = None, timeout: float = 180.0, num_ctx: int = 8192,
                        max_tokens: int = 1024, low_effort: bool = False) -> dict:
        """Ask and get a JSON object back. Raises RemoteAiError. low_effort asks newer Claude models to think less,
        which uses fewer (paid) output tokens. num_ctx is only for Ollama and is ignored here."""
        pics = [(media_type(b), base64.b64encode(b).decode("ascii")) for b in images or []]
        self.last_usage = None
        if self.kind == "anthropic":
            # The question goes after the pictures, as Anthropic's docs suggest.
            content = [{"type": "image", "source": {"type": "base64", "media_type": mt, "data": d}}
                       for mt, d in pics] + [{"type": "text", "text": prompt}]
            body: dict = {"model": model, "max_tokens": max_tokens, "messages": [{"role": "user", "content": content}]}
            if claude_is_new(model):
                if low_effort:
                    body["output_config"] = {"effort": "low"}
            else:
                body["temperature"] = 0
            if system:
                body["system"] = system
            path = "/messages"
        else:
            content = [{"type": "text", "text": prompt}] + [
                {"type": "image_url", "image_url": {"url": f"data:{mt};base64,{d}"}} for mt, d in pics]
            messages = ([{"role": "system", "content": system}] if system else []) + \
                [{"role": "user", "content": content}]
            body = {"model": model, "messages": messages, "temperature": 0,
                    "response_format": {"type": "json_object"}}
            path = "/chat/completions"
        try:
            async with httpx.AsyncClient(timeout=timeout, transport=self.transport) as c:
                r = await c.post(self._base() + path, headers=self._headers(), json=body)
        except httpx.HTTPError as exc:
            raise RemoteAiError(explain_failure(exc, timeout, "the AI service")) from exc
        if r.status_code in (401, 403):
            raise RemoteAiError("The AI service refused the API key. Check the key in the AI box in Settings. "
                                f"(HTTP {r.status_code})")
        if r.status_code != 200:
            raise RemoteAiError(f"the AI service answered HTTP {r.status_code}: {r.text[:200]}")
        try:
            data = r.json()
            if self.kind == "anthropic":
                text = "".join(part.get("text", "") for part in data["content"] if part.get("type") == "text")
            else:
                text = data["choices"][0]["message"]["content"]
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            raise RemoteAiError("the AI service sent an answer Guardian could not read") from exc
        self.last_usage = _usage(data, self.kind)
        if self.kind == "anthropic" and data.get("stop_reason") == "max_tokens" and not text.strip().endswith("}"):
            raise RemoteAiError("the answer was cut off at the token limit")
        return _parse_json(text)


def _usage(data: dict, kind: str) -> tuple[int, int] | None:
    u = data.get("usage") if isinstance(data, dict) else None
    if not isinstance(u, dict):
        return None
    try:
        if kind == "anthropic":
            used_in = sum(int(u.get(k) or 0) for k in ("input_tokens", "cache_creation_input_tokens",
                                                        "cache_read_input_tokens"))
            return used_in, int(u.get("output_tokens") or 0)
        return int(u.get("prompt_tokens") or 0), int(u.get("completion_tokens") or 0)
    except (TypeError, ValueError):
        return None

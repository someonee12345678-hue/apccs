"""Transport: the only module that talks to Google. Everything else sees a NormalizedResponse.

Why a separate layer:
- Google now calls generateContent "legacy (fully supported)" and points new work at the
  Interactions API. Swapping transports must not touch retries, validation or the ledger.
- Tests run with FakeTransport and no key.

GenerateContentTransport is the default: stateless (nothing kept server-side by design) and the
best documented finish reasons. An Interactions transport can be added later with store=False.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol


@dataclass
class ApiError(Exception):
    code: int
    status: str | None
    message: str | None
    details: dict | None = None

    def __str__(self) -> str:
        return f"HTTP {self.code} {self.status}: {self.message}"


@dataclass
class Request:
    model: str
    prompt: str
    system: str | None = None
    max_output_tokens: int | None = None
    thinking_level: str | None = None
    json_schema: dict | None = None
    use_search: bool = False
    use_url_context: bool = False
    sampling: dict | None = None          # temperature etc, only sent to models that accept them
    timeout_s: int = 180


@dataclass
class NormalizedResponse:
    text: str
    finish_reason: str | None
    block_reason: str | None
    usage: dict = field(default_factory=dict)          # prompt/output/thought/tool tokens
    grounding: dict = field(default_factory=dict)      # {"queries": [], "chunks": [{uri,title}], "supports": []}
    url_context: list = field(default_factory=list)
    model_version: str | None = None
    raw: Any = None


class Transport(Protocol):
    def generate(self, req: Request) -> NormalizedResponse: ...
    def count_tokens(self, model: str, text: str) -> int: ...


class GenerateContentTransport:
    """google-genai SDK, models.generate_content. SDK retries are switched OFF: the harness owns retries."""

    def __init__(self, api_key: str | None = None):
        from google import genai
        from google.genai import types
        self.types = types
        self.genai = genai
        # api_key=None -> SDK reads GEMINI_API_KEY / GOOGLE_API_KEY from the environment.
        self.client = genai.Client(
            api_key=api_key,
            http_options=types.HttpOptions(retry_options=types.HttpRetryOptions(attempts=1)),
        )

    def _config(self, req: Request):
        t = self.types
        kw: dict[str, Any] = {
            "http_options": t.HttpOptions(timeout=req.timeout_s * 1000,
                                          retry_options=t.HttpRetryOptions(attempts=1)),
        }
        if req.system:
            kw["system_instruction"] = req.system
        if req.max_output_tokens:
            kw["max_output_tokens"] = req.max_output_tokens
        if req.thinking_level:
            kw["thinking_config"] = t.ThinkingConfig(thinking_level=req.thinking_level.upper())
        if req.json_schema is not None:
            kw["response_mime_type"] = "application/json"
            kw["response_json_schema"] = req.json_schema
        tools = []
        if req.use_search:
            tools.append(t.Tool(google_search=t.GoogleSearch()))
        if req.use_url_context:
            tools.append(t.Tool(url_context=t.UrlContext()))
        if tools:
            kw["tools"] = tools
        if req.sampling:
            kw.update(req.sampling)
        return t.GenerateContentConfig(**kw)

    def generate(self, req: Request) -> NormalizedResponse:
        from google.genai import errors
        try:
            resp = self.client.models.generate_content(model=req.model, contents=req.prompt,
                                                       config=self._config(req))
        except errors.APIError as e:  # ClientError (4xx) and ServerError (5xx)
            raise ApiError(int(e.code or 0), e.status, e.message, e.details if isinstance(e.details, dict) else None)
        except Exception as e:  # network drop, timeout raised by httpx, etc.
            name = type(e).__name__.lower()
            code = 504 if "timeout" in name else 503
            raise ApiError(code, "TRANSPORT", f"{type(e).__name__}: {e}")
        return self._normalize(resp)

    def _normalize(self, resp) -> NormalizedResponse:
        um = resp.usage_metadata
        usage = {
            "prompt_tokens": getattr(um, "prompt_token_count", 0) or 0,
            "output_tokens": getattr(um, "candidates_token_count", 0) or 0,
            "thought_tokens": getattr(um, "thoughts_token_count", 0) or 0,
            "tool_tokens": getattr(um, "tool_use_prompt_token_count", 0) or 0,
            "cached_tokens": getattr(um, "cached_content_token_count", 0) or 0,
        } if um else {}
        block = None
        if resp.prompt_feedback and resp.prompt_feedback.block_reason:
            block = resp.prompt_feedback.block_reason.name
        if not resp.candidates:
            return NormalizedResponse("", None, block, usage, model_version=resp.model_version, raw=resp)
        cand = resp.candidates[0]
        text = ""
        if cand.content and cand.content.parts:
            # Skip thought parts; keep only answer text.
            text = "".join(p.text for p in cand.content.parts if p.text and not getattr(p, "thought", False))
        grounding: dict = {}
        gm = cand.grounding_metadata
        if gm:
            grounding = {
                "queries": list(gm.web_search_queries or []),
                "chunks": [{"uri": c.web.uri, "title": c.web.title} for c in (gm.grounding_chunks or []) if c.web],
                "supports": [
                    {"start": s.segment.start_index if s.segment else None,
                     "end": s.segment.end_index if s.segment else None,
                     "text": s.segment.text if s.segment else None,
                     "chunks": list(s.grounding_chunk_indices or [])}
                    for s in (gm.grounding_supports or [])
                ],
            }
        urlc = []
        if cand.url_context_metadata and cand.url_context_metadata.url_metadata:
            urlc = [{"url": m.retrieved_url, "status": str(m.url_retrieval_status)}
                    for m in cand.url_context_metadata.url_metadata]
        fr = cand.finish_reason.name if cand.finish_reason else None
        return NormalizedResponse(text, fr, block, usage, grounding, urlc, resp.model_version, resp)

    def count_tokens(self, model: str, text: str) -> int:
        return int(self.client.models.count_tokens(model=model, contents=text).total_tokens or 0)


def estimate_tokens(text: str) -> int:
    """Cheap, offline estimate (~4 characters per token for English). Use count_tokens when it matters."""
    return max(1, len(text) // 4 + 1)

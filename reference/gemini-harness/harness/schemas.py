"""Output schemas (Pydantic). The JSON schema sent to Gemini is generated from these, and the same
models validate the answer in code, because Gemini guarantees JSON *shape*, not correct *content*,
and silently ignores minLength/maxLength/uniqueItems (structured-output docs).

Keep schemas flat and short-named: deep nesting, long enums and big maxItems make the API refuse
the schema with 400 ("too many states").
"""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, field_validator


class Finding(BaseModel):
    claim: str = Field(description="One factual statement, in plain words.")
    source_url: str = Field(description="Full https URL of the page the claim comes from.")
    quote: str = Field(description="Exact words copied from that page that support the claim. At most 60 words.")
    jurisdiction: str = Field(description="e.g. BC, Canada (federal), Ontario, or 'n/a'.")
    confidence: Literal["high", "medium", "low"]

    # Enforced in code because the API ignores length limits.
    @field_validator("quote")
    @classmethod
    def quote_size(cls, v: str) -> str:
        words = len(v.split())
        if words == 0:
            raise ValueError("quote is empty")
        if words > 80:
            raise ValueError(f"quote has {words} words; max 80")
        return v

    @field_validator("source_url")
    @classmethod
    def url_shape(cls, v: str) -> str:
        if not v.startswith(("http://", "https://")):
            raise ValueError("source_url must start with http:// or https://")
        return v


class ResearchAnswer(BaseModel):
    question: str
    answer: str = Field(description="Direct answer in 2 to 6 sentences. Say 'not found' if the sources do not answer it.")
    findings: list[Finding] = Field(description="Each claim the answer relies on, with its source and quote.", max_length=20)
    gaps: list[str] = Field(description="What could not be confirmed from the sources.", max_length=10)


class SupportVerdict(BaseModel):
    verdict: Literal["supported", "partial", "unsupported"]
    reason: str = Field(description="One sentence.")


class DocSection(BaseModel):
    """For the Oracle Prime primer: section a legal document."""
    heading: str
    start_marker: str = Field(description="First 8 to 12 words of the section, copied exactly.")
    purpose: str
    key_points: list[str] = Field(max_length=8)


class DocMap(BaseModel):
    doc_type: str
    sections: list[DocSection] = Field(max_length=40)


SCHEMAS: dict[str, type[BaseModel]] = {
    "research_answer": ResearchAnswer,
    "support_verdict": SupportVerdict,
    "doc_map": DocMap,
}

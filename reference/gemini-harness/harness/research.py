"""Research pipeline: ask -> validate -> verify every citation -> optional support check -> report.

The answer is only marked 'checked' when every finding's quote was found on a fetched page from a
trusted domain and (if enabled) a second model agreed the quote supports the claim. Anything else
is marked for human review, which UCLRCDE requires for legal content anyway.
"""
from __future__ import annotations

import json
from pathlib import Path

from .client import GeminiHarness, Job
from .verify import Fetched, http_fetch, summarise, verify_findings

SYSTEM = (
    "You are a careful research assistant for Canadian legal information (not legal advice). "
    "Use only sources you actually read. Every claim needs a source_url and an exact quote copied from that page. "
    "Prefer official sources: CanLII, BC Laws, Justice Laws, court and government sites. "
    "If the sources do not answer the question, say 'not found' and explain what is missing in gaps. "
    "Never invent a case name, citation, section number, URL or quote."
)


def build_prompt(question: str, source_text: str | None = None) -> str:
    if source_text:
        return (f"{source_text}\n\n---\nBased only on the material above, answer: {question}\n"
                "Each finding's source_url must be the URL given for the material it quotes.")
    return f"Research question: {question}"


def gather_sources(urls: list[str], fetch, max_chars_per_source: int = 120_000) -> tuple[str, list[str]]:
    """Deterministic retrieval: the harness fetches the pages itself and hands Gemini the text.
    Works on the free tier (no Search grounding needed) and makes every citation checkable."""
    parts, notes = [], []
    for u in urls:
        page = fetch(u)
        if page.error or page.status >= 400 or not page.text:
            notes.append(f"source not fetched: {u} ({page.error or 'HTTP ' + str(page.status)})")
            continue
        text = page.text.strip()
        if len(text) > max_chars_per_source:
            notes.append(f"source cut to {max_chars_per_source} characters: {page.final_url} (use chunker for full text)")
            text = text[:max_chars_per_source]
        parts.append(f"SOURCE URL: {page.final_url}\n{text}")
    return "\n\n=====\n\n".join(parts), notes


def research(h: GeminiHarness, question: str, *, source_text: str | None = None, use_search: bool = True,
             data_class: str = "public", support_check: bool = True, fetch=None,
             source_urls: list[str] | None = None) -> dict:
    fetch = fetch or (lambda u: http_fetch(u, h.cfg.fetch_timeout_s, h.cfg.user_agent))
    source_notes: list[str] = []
    if source_urls:
        fetched, source_notes = gather_sources(source_urls, fetch)
        source_text = "\n\n".join(x for x in (source_text, fetched) if x) or None
        if not source_text:
            raise ValueError("none of the source_urls could be fetched: " + "; ".join(source_notes))
    job = Job(prompt=build_prompt(question, source_text), system=SYSTEM, schema="research_answer",
              chain="research", kind="research", data_class=data_class,
              use_search=use_search and source_text is None, thinking_level="medium")
    res = h.run(job)
    findings = (res.parsed or {}).get("findings", [])
    checked = verify_findings(findings, trusted=h.cfg.trusted_domains, threshold=h.cfg.fuzzy_threshold,
                              fetch=fetch)

    if support_check:
        for c in checked:
            if c["status"] not in ("verified", "near_match"):
                continue
            sj = Job(prompt=(f"Claim: {c['claim']}\nQuote from {c['final_url']}:\n\"{c['quote']}\"\n\n"
                             "Does the quote, read on its own, support the claim? Answer with the schema."),
                     schema="support_verdict", chain="verify", kind="support_check", data_class=data_class,
                     thinking_level="low")
            try:
                v = h.run(sj).parsed or {}
                c["support"] = v.get("verdict", "unchecked")
                c["support_reason"] = v.get("reason", "")
            except Exception as e:  # a failed check leaves the citation 'unchecked', never 'supported'
                c["support"] = "unchecked"
                c["support_reason"] = f"check failed: {e}"

    for c in checked:
        h.ledger.log_citation(res.job_id, c)
    summary = summarise(checked)
    if support_check and any(c["support"] != "supported" for c in checked):
        summary["needs_human_review"] = True
    return {
        "job_id": res.job_id,
        "model": res.model,
        "answer": (res.parsed or {}).get("answer", res.text),
        "gaps": (res.parsed or {}).get("gaps", []),
        "citations": checked,
        "summary": summary,
        "grounding_sources": res.grounding.get("chunks", []),
        "notes": source_notes + res.notes,
        "cost_usd": res.cost_usd,
        "status": "needs_human_review" if summary["needs_human_review"] else "checked",
    }


def write_report(report: dict, results_dir: Path) -> Path:
    results_dir.mkdir(parents=True, exist_ok=True)
    p = results_dir / f"{report['job_id']}.json"
    p.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    md = [f"# Research result {report['job_id']}", "", f"Status: **{report['status']}**  ",
          f"Model: {report['model']}  Cost: ${report['cost_usd']:.4f}", "", "## Answer", "", report["answer"], "",
          "## Citations", "", "| Status | Support | Trusted | Source | Claim |", "|---|---|---|---|---|"]
    for c in report["citations"]:
        md.append(f"| {c['status']} | {c['support']} | {'yes' if c['trusted'] else 'no'} | {c['final_url'] or c['url']} | "
                  f"{(c['claim'] or '').replace('|', '/')} |")
    if report["gaps"]:
        md += ["", "## Gaps", ""] + [f"- {g}" for g in report["gaps"]]
    if report["notes"]:
        md += ["", "## Harness notes", ""] + [f"- {n}" for n in report["notes"]]
    (results_dir / f"{report['job_id']}.md").write_text("\n".join(md) + "\n", encoding="utf-8")
    return p

"""Load config.toml into typed objects. Pure standard library (tomllib, Python 3.11+)."""
from __future__ import annotations

import tomllib
from dataclasses import dataclass, field
from pathlib import Path


@dataclass(frozen=True)
class Limits:
    rpm: int
    tpm: int
    rpd: int

    @property
    def available(self) -> bool:
        return self.rpd > 0 and self.rpm > 0


@dataclass(frozen=True)
class ModelProfile:
    name: str
    max_input: int
    max_output: int
    sampling_params: bool
    thinking_levels: tuple[str, ...]
    default_thinking: str
    price_in: float
    price_out: float
    search_on_free: bool
    search_on_paid: bool
    limits: dict[str, Limits]

    def limits_for(self, tier: str) -> Limits:
        return self.limits.get(tier, Limits(0, 0, 0))

    def search_allowed(self, tier: str) -> bool:
        return self.search_on_paid if tier == "paid" else self.search_on_free

    def cost_usd(self, prompt_tokens: int, output_tokens: int, thought_tokens: int) -> float:
        # Thinking tokens are billed as output tokens.
        return (prompt_tokens * self.price_in + (output_tokens + thought_tokens) * self.price_out) / 1_000_000

    def lower_thinking(self, level: str | None) -> str | None:
        """One step down the thinking ladder, or None if already at the bottom."""
        lvl = level or self.default_thinking
        if lvl not in self.thinking_levels:
            return self.thinking_levels[0]
        i = self.thinking_levels.index(lvl)
        return self.thinking_levels[i - 1] if i > 0 else None


@dataclass(frozen=True)
class HarnessConfig:
    tier: str
    ledger_path: Path
    results_dir: Path
    daily_budget_usd: float
    timeout_s: int
    max_attempts_per_model: int
    backoff_base_s: float
    backoff_max_s: float
    overload_switch_after: int
    max_repair_passes: int
    allow_private_on_free: bool
    store: bool
    quota_timezone: str
    chains: dict[str, list[str]]
    models: dict[str, ModelProfile]
    trusted_domains: tuple[str, ...] = field(default_factory=tuple)
    fuzzy_threshold: float = 0.9
    fetch_timeout_s: int = 30
    user_agent: str = "research-harness/0.1"

    def chain(self, name: str) -> list[ModelProfile]:
        if name not in self.chains:
            raise KeyError(f"unknown chain {name!r}; known: {sorted(self.chains)}")
        missing = [m for m in self.chains[name] if m not in self.models]
        if missing:
            raise KeyError(f"chain {name!r} names models with no profile: {missing}")
        return [self.models[m] for m in self.chains[name]]


def load_config(path: str | Path = "config.toml") -> HarnessConfig:
    path = Path(path)
    raw = tomllib.loads(path.read_text(encoding="utf-8"))
    base = path.parent
    h = raw["harness"]
    if h["tier"] not in ("free", "paid"):
        raise ValueError("harness.tier must be 'free' or 'paid'")
    models = {}
    for name, m in raw["models"].items():
        models[name] = ModelProfile(
            name=name,
            max_input=int(m["max_input"]),
            max_output=int(m["max_output"]),
            sampling_params=bool(m["sampling_params"]),
            thinking_levels=tuple(m["thinking_levels"]),
            default_thinking=m["default_thinking"],
            price_in=float(m["price_in"]),
            price_out=float(m["price_out"]),
            search_on_free=bool(m.get("search_on_free", False)),
            search_on_paid=bool(m.get("search_on_paid", True)),
            limits={t: Limits(int(v["rpm"]), int(v["tpm"]), int(v["rpd"])) for t, v in m["limits"].items()},
        )
    v = raw.get("verify", {})
    return HarnessConfig(
        tier=h["tier"],
        ledger_path=(base / h["ledger_path"]),
        results_dir=(base / h["results_dir"]),
        daily_budget_usd=float(h["daily_budget_usd"]),
        timeout_s=int(h["timeout_s"]),
        max_attempts_per_model=int(h["max_attempts_per_model"]),
        backoff_base_s=float(h["backoff_base_s"]),
        backoff_max_s=float(h["backoff_max_s"]),
        overload_switch_after=int(h["overload_switch_after"]),
        max_repair_passes=int(h["max_repair_passes"]),
        allow_private_on_free=bool(h["allow_private_on_free"]),
        store=bool(h["store"]),
        quota_timezone=h["quota_timezone"],
        chains={k: list(vv) for k, vv in raw["chains"].items()},
        models=models,
        trusted_domains=tuple(v.get("trusted_domains", ())),
        fuzzy_threshold=float(v.get("fuzzy_threshold", 0.9)),
        fetch_timeout_s=int(v.get("fetch_timeout_s", 30)),
        user_agent=v.get("user_agent", "research-harness/0.1"),
    )

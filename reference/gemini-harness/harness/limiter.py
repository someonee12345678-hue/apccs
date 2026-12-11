"""Quota-aware scheduler. Waits before Google would say 429, instead of after.

- RPM and input TPM: sliding 60-second windows kept in memory (one runner process at a time).
- RPD: counted in the ledger per Pacific day, so it survives restarts and scheduled runs.
- Limits are per PROJECT, not per key (Google rate-limit page), so two keys in one project share them.
"""
from __future__ import annotations

import time
from collections import deque
from typing import Callable

from .config import Limits
from .ledger import Ledger

# Leave headroom: Google says its stated limits are not guaranteed.
SAFETY_MARGIN = 0.9


class Limiter:
    def __init__(self, ledger: Ledger, sleep: Callable[[float], None] = time.sleep,
                 clock: Callable[[], float] = time.monotonic):
        self.ledger = ledger
        self.sleep = sleep
        self.clock = clock
        self._req: dict[str, deque[float]] = {}
        self._tok: dict[str, deque[tuple[float, int]]] = {}

    def day_left(self, model: str, limits: Limits) -> int:
        used, _, exhausted = self.ledger.quota_used(model)
        if exhausted:
            return 0
        return max(0, int(limits.rpd * SAFETY_MARGIN) - used) if limits.rpd > 1 else max(0, limits.rpd - used)

    def acquire(self, model: str, limits: Limits, est_tokens: int) -> bool:
        """Block until a request fits the minute windows. False if the day's allowance is gone."""
        if not limits.available or self.day_left(model, limits) <= 0:
            return False
        rpm = max(1, int(limits.rpm * SAFETY_MARGIN))
        tpm = max(1, int(limits.tpm * SAFETY_MARGIN)) if limits.tpm else 0
        reqs = self._req.setdefault(model, deque())
        toks = self._tok.setdefault(model, deque())
        while True:
            now = self.clock()
            while reqs and now - reqs[0] >= 60:
                reqs.popleft()
            while toks and now - toks[0][0] >= 60:
                toks.popleft()
            used_tok = sum(t for _, t in toks)
            wait = 0.0
            if len(reqs) >= rpm:
                wait = max(wait, 60 - (now - reqs[0]) + 0.05)
            if tpm and toks and used_tok + est_tokens > tpm:
                wait = max(wait, 60 - (now - toks[0][0]) + 0.05)
            if wait <= 0:
                reqs.append(now)
                toks.append((now, est_tokens))
                self.ledger.quota_add(model, 1, est_tokens)
                return True
            self.sleep(wait)

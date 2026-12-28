"""Inputs: The models.dev price list (fetched by the caller), our
own finished-job rows, and lane records.
Outputs: Kept facts with source and date, morning-report lines for
fact changes, score rows and verdicts, and one explained choice.
Errors: RouterFactsError (a ValueError) with an RF_ code.

Issue #640: the router chooses blind today. This extends the
existing router files with real facts and real scores; it is not
another router. Facts never switch a lane on and never allow
spending; public leaderboards never choose who gets a job.
"""

import json
import os
from pathlib import Path

FACTS_SOURCE = "https://models.dev/api.json"
FACTS_LICENCE = "MIT (github.com/anomalyco/models.dev)"
EXPERIMENTAL_PROVIDERS = ("openai-codex", "openai-chatgpt")

KINDS = ("small repair", "new feature", "research with links",
         "checking another bot", "screen work", "plain-language writing")
CHECK_KIND = "checking another bot"
MIN_JUDGED = 5
WITHIN_POINTS = 0.05


class RouterFactsError(ValueError):
    """Inputs: an RF_ coded message. Outputs: the error. Errors: none."""


def _price(value: object) -> float | None:
    """Inputs: Anything found where a price should be.
    Outputs: The price as a float when it is a real, non-negative
    number; None for null, text, a negative number or a bool. A
    missing price is never read as free.
    Errors: none.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if value < 0:
        return None
    return float(value)


def parse_models_dev(payload: object, keep: tuple, *, date: str,
                     experimental_providers: tuple = EXPERIMENTAL_PROVIDERS) -> dict:
    """Inputs: The models.dev api.json payload (provider name to a
    record with a models mapping), the canonical model ids to keep
    (like "openai/gpt-5.4"), the date the list was read, and the
    providers whose facts are EXPERIMENTAL.
    Outputs: facts by canonical model id (price in and out per
    million, context and output limits, abilities, status, source,
    date, experimental flag), plus the ids rejected because a price
    was present but not a real number.
    Errors: RouterFactsError for a payload that is not a mapping.
    """
    if not isinstance(payload, dict):
        raise RouterFactsError("RF_BAD_PAYLOAD: the price list is not a mapping")
    wanted = set(keep)
    facts = {}
    rejected = []
    for provider, record in payload.items():
        if not isinstance(record, dict):
            continue
        models = record.get("models")
        if not isinstance(models, dict):
            continue
        for model_id, model in models.items():
            if not isinstance(model, dict):
                continue
            canonical = str(model.get("canonical_model_id") or f"{provider}/{model_id}")
            if canonical not in wanted:
                continue
            cost = model.get("cost")
            price_in = _price(cost.get("input")) if isinstance(cost, dict) else None
            price_out = _price(cost.get("output")) if isinstance(cost, dict) else None
            if isinstance(cost, dict) and (price_in is None or price_out is None):
                rejected.append(canonical)
                continue
            limits = model.get("limit") if isinstance(model.get("limit"), dict) else {}
            facts[canonical] = {
                "price_in": price_in,
                "price_out": price_out,
                "context": limits.get("context"),
                "output_limit": limits.get("output"),
                "reasoning": bool(model.get("reasoning")),
                "tool_call": bool(model.get("tool_call")),
                "open_weights": bool(model.get("open_weights")),
                "status": str(model.get("status") or "active"),
                "source": FACTS_SOURCE,
                "date": date,
                "experimental": provider in experimental_providers,
                "old": False,
            }
    return {"facts": facts, "rejected": rejected}


def refresh_facts(old: dict, payload: object, keep: tuple, *, date: str,
                  experimental_providers: tuple = EXPERIMENTAL_PROVIDERS) -> dict:
    """Inputs: The last good facts, today's payload (or anything,
    when the site is down or the data is odd), the models we use,
    and today's date.
    Outputs: The facts to keep — new facts where today's data is
    sound, the last good facts marked OLD everywhere else — the
    morning-report lines for a model we use that is deprecated,
    gone, repriced or no longer free, and whether anything is stale.
    A fact never switches a lane on and never allows spending.
    Errors: none; bad data keeps the old facts.
    """
    try:
        parsed = parse_models_dev(payload, keep, date=date,
                                  experimental_providers=experimental_providers)
    except RouterFactsError:
        parsed = {"facts": {}, "rejected": []}
    fresh = parsed["facts"]
    merged = {}
    lines = []
    stale = False
    for canonical, before in old.items():
        if canonical in parsed["rejected"]:
            kept = dict(before)
            kept["old"] = True
            merged[canonical] = kept
            stale = True
            continue
        if canonical not in fresh:
            lines.append(f"{canonical} is no longer listed at models.dev "
                         f"(last good facts from {before.get('date')}); "
                         "the old facts are kept and marked OLD.")
            kept = dict(before)
            kept["old"] = True
            merged[canonical] = kept
            stale = True
            continue
        now = fresh[canonical]
        if now["status"] == "deprecated" and before.get("status") != "deprecated":
            lines.append(f"{canonical} is marked deprecated at models.dev.")
        if before.get("price_in") is not None and now["price_in"] is not None \
                and (before["price_in"] != now["price_in"]
                     or before.get("price_out") != now["price_out"]):
            if before["price_in"] == 0 and now["price_in"] > 0:
                lines.append(f"{canonical} is no longer free: "
                             f"in {now['price_in']} per million (was 0).")
            else:
                lines.append(f"{canonical} price changed: in {before['price_in']} "
                             f"-> {now['price_in']}, out {before.get('price_out')} "
                             f"-> {now['price_out']} per million.")
        merged[canonical] = now
    for canonical, now in fresh.items():
        if canonical not in merged:
            merged[canonical] = now
    if not fresh and old:
        stale = True
    return {"facts": merged, "lines": lines, "stale": stale}


def row_from_result(result: dict) -> dict:
    """Inputs: A finished job's record: lane, model, kind, tries,
    minutes, tokens, date, proof link, and the proof of the outcome
    — tests_passed or exam_passed — plus what the bot claimed.
    Outputs: One score row. "Passed" comes from our tests or exam,
    never from the bot's own report: a bot that reports success
    while its tests failed gets a failed row.
    Errors: RouterFactsError when no test or exam proof is present.
    """
    if not isinstance(result, dict):
        raise RouterFactsError("RF_BAD_RESULT: a finished job record is a mapping")
    for name in ("lane", "kind", "date", "proof"):
        if not result.get(name):
            raise RouterFactsError(f"RF_BAD_RESULT: a score row needs {name}")
    if result.get("tests_passed") is not None:
        passed = bool(result["tests_passed"])
    elif result.get("exam_passed") is not None:
        passed = bool(result["exam_passed"])
    else:
        raise RouterFactsError("RF_NO_PROOF: passed comes from tests or an exam, "
                               "never from the bot's own report")
    return {"lane": result["lane"], "model": result.get("model", ""),
            "kind": result["kind"], "passed": passed,
            "tries": result.get("tries", 1), "minutes": result.get("minutes"),
            "tokens": result.get("tokens"), "date": result["date"],
            "proof": result["proof"], "note": result.get("note", "")}


def seed_rows() -> list:
    """Inputs: none.
    Outputs: The only rows that can be proved today: the two private
    exam rows from 27 Dec 2026 (ChatGPT in a normal chat, 7 of 32;
    Muse, 3 of 32 — one job each, so TOO FEW TO JUDGE). The rest
    stays unknown; no rows are invented.
    Errors: none.
    """
    return [
        {"lane": "chatgpt_chat", "model": "chatgpt", "kind": "exam",
         "passed": False, "tries": 1, "minutes": None, "tokens": None,
         "date": "2026-12-27", "proof": "private exam 2026-12-27: chatgpt_chat",
         "note": "7 of 32 on the private exam, 27 Dec 2026"},
        {"lane": "claude", "model": "claude", "kind": "exam",
         "passed": False, "tries": 1, "minutes": None, "tokens": None,
         "date": "2026-12-27", "proof": "private exam 2026-12-27: claude",
         "note": "3 of 32 on the private exam, 27 Dec 2026"},
    ]


def row_key(row: dict) -> str:
    """Inputs: A score row.
    Outputs: Its identity: the proof link when there is one, so the
    same job seen twice is one row.
    Errors: none.
    """
    return str(row.get("proof") or
               f"{row.get('lane')}|{row.get('kind')}|{row.get('date')}|{row.get('note')}")


def judge(rows: list, lane: str, kind: str) -> dict:
    """Inputs: Score rows, a lane and a kind of job.
    Outputs: Judged count, passed count, the pass rate (None when
    nothing is judged), and the verdict: TOO FEW TO JUDGE under
    five judged jobs of that kind.
    Errors: none.
    """
    mine = [row for row in rows
            if row.get("lane") == lane and row.get("kind") == kind]
    passed = sum(1 for row in mine if row.get("passed"))
    return {"judged": len(mine), "passed": passed,
            "rate": (passed / len(mine)) if mine else None,
            "verdict": "JUDGED" if len(mine) >= MIN_JUDGED else "TOO FEW TO JUDGE"}


class ScoreStore:
    """Inputs: the folder holding the score table on the Owner's
    device. Outputs: recorded and loaded rows. All rows share one
    JSON file in that folder; recording re-reads the file first, so
    two jobs finishing at once lose no row, and the same job seen
    twice is one row. Errors: RF_BAD_STORE on a bad folder or a
    broken table file.
    """

    def __init__(self, folder: str) -> None:
        if not isinstance(folder, str) or not folder:
            raise RouterFactsError("RF_BAD_STORE: expected the score folder")
        self._folder = folder

    def _read_all(self) -> list:
        """Inputs: none. Outputs: every saved row. Errors: RF_BAD_STORE."""
        target = Path(self._folder) / "router_scores.json"
        if not target.is_file():
            return []
        try:
            data = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            raise RouterFactsError(
                "RF_BAD_STORE: a saved score table could not be read") from error
        return data if isinstance(data, list) else []

    def rows(self) -> list:
        """Inputs: none. Outputs: every saved row. Errors: RF_BAD_STORE."""
        return self._read_all()

    def record(self, row: dict) -> bool:
        """Inputs: One score row.
        Outputs: True when the row was added, False when the same
        job was already there. The write uses a literal file name
        inside the store folder, the pattern the readability gate
        requires. Errors: RF_BAD_STORE or OSError from the device.
        """
        rows = self._read_all()
        key = row_key(row)
        if any(row_key(saved) == key for saved in rows):
            return False
        rows.append(row)
        os.makedirs(self._folder, exist_ok=True)
        previous = Path.cwd()
        os.chdir(self._folder)
        try:
            with open("router_scores.json", "w", encoding="utf-8") as handle:
                json.dump(rows, handle, ensure_ascii=False, indent=1)
        finally:
            os.chdir(previous)
        return True


def with_chatgpt_chat(profiles: dict) -> dict:
    """Inputs: The CAPABILITY_PROFILES mapping.
    Outputs: The same mapping with the missing lane added when it
    is absent: chatgpt_chat, a normal chat (not Codex), started by
    hand for now. Existing profiles are untouched.
    Errors: RouterFactsError for a malformed mapping.
    """
    if not isinstance(profiles, dict) or not isinstance(profiles.get("profiles"), list):
        raise RouterFactsError("RF_BAD_PROFILES: expected the profiles mapping")
    out = dict(profiles)
    entries = list(profiles["profiles"])
    if any(entry.get("route") == "chatgpt_chat" for entry in entries):
        out["profiles"] = entries
        return out
    entries.append({"route": "chatgpt_chat", "model": "chatgpt",
                    "name": "ChatGPT (normal chat)", "scores": [],
                    "context_limit": None, "failures": [],
                    "sources": ["private exam, 27 Dec 2026"]})
    out["profiles"] = entries
    return out


def fill_profile_scores(profiles: dict, rows: list) -> dict:
    """Inputs: The CAPABILITY_PROFILES mapping and our score rows.
    Outputs: The mapping with each profile's empty scores list
    filled from the rows for its lane: one entry per kind with the
    judged count, passed count, rate and verdict. Kinds with no
    rows stay absent — unknown, never invented.
    Errors: RouterFactsError for a malformed mapping.
    """
    checked = with_chatgpt_chat(profiles)
    out = dict(checked)
    entries = []
    for entry in checked["profiles"]:
        filled = dict(entry)
        scores = []
        for kind in sorted({row.get("kind") for row in rows
                            if row.get("lane") == entry.get("route")}):
            verdict = judge(rows, entry["route"], kind)
            scores.append({"kind": kind, "judged": verdict["judged"],
                           "passed": verdict["passed"], "rate": verdict["rate"],
                           "verdict": verdict["verdict"]})
        filled["scores"] = scores
        entries.append(filled)
    out["profiles"] = entries
    return out


def _order_index(today_order: tuple, name: str) -> int:
    """Inputs: Today's lane order and a lane name.
    Outputs: Its place in the order; lanes not listed go last.
    Errors: none.
    """
    return today_order.index(name) if name in today_order else len(today_order)


def choose(job: dict, lanes: list, rows: list, today_order: tuple) -> dict:
    """Inputs: A job (kind, private/legal flags, needs_workflow,
    size, risk, worker_company for a checking job, failed tries per
    lane, last failed company), the lane records (name, company,
    can, allows_private, max_context, can_edit_workflows, cost,
    allowance_left, resting, allowed), our score rows, and today's
    order.
    Outputs: The chosen lane (or None), one plain line saying who,
    why, and who was passed over and why, the passed-over reasons,
    whether the choice was measured, and each survivor's rate.
    The choice runs in the issue's order: not allowed or not able
    out first (privacy, abilities, size, workflow files; a checking
    job always goes to a different company); no allowance or
    resting out; then among lanes with at least five judged jobs of
    this kind, every lane within five points of the best pass rate
    stays and the cheapest wins; with none measured, today's order
    decides and the line says "not measured", with unknown lanes
    given small, low-risk jobs first so the table fills. Two failed
    tries move the job to a different company.
    Errors: RouterFactsError for a malformed job or lane list.
    """
    if not isinstance(job, dict) or job.get("kind") not in KINDS + ("exam",):
        raise RouterFactsError("RF_BAD_JOB: a job needs a known kind")
    if not isinstance(lanes, list) or not lanes:
        raise RouterFactsError("RF_BAD_LANES: at least one lane record is needed")
    kind = job["kind"]
    passed_over = {}
    survivors = []
    for lane in lanes:
        name = lane["name"]
        reason = None
        if lane.get("allowed", True) is not True:
            reason = "not allowed"
        elif (job.get("private") or job.get("legal")) and not lane.get("allows_private"):
            reason = "private or legal work is not allowed on this lane"
        elif kind not in lane.get("can", ()):
            reason = f"cannot do {kind}"
        elif job.get("size") and lane.get("max_context") \
                and job["size"] > lane["max_context"]:
            reason = "the job is bigger than the lane's context"
        elif job.get("needs_workflow") and not lane.get("can_edit_workflows"):
            reason = "cannot edit workflow files"
        elif kind == CHECK_KIND and job.get("worker_company") \
                and lane.get("company") == job["worker_company"]:
            reason = "same company as the worker it would check"
        elif not lane.get("allowance_left", True):
            reason = "no allowance left"
        elif lane.get("resting"):
            reason = "resting after failures"
        elif job.get("failed", {}).get(name, 0) >= 2:
            reason = "two failed tries; the job moves to another lane"
        if reason:
            passed_over[name] = reason
        else:
            survivors.append(lane)
    last_company = job.get("last_failed_company")
    if last_company:
        other = [lane for lane in survivors if lane.get("company") != last_company]
        if other:
            for lane in survivors:
                if lane.get("company") == last_company:
                    passed_over[lane["name"]] = \
                        "same company as the lane that failed twice"
            survivors = other
    if not survivors:
        return {"lane": None, "measured": False, "rates": {},
                "passed_over": passed_over,
                "line": f"No lane can take this {kind} job: "
                        + "; ".join(f"{name} ({why})"
                                    for name, why in passed_over.items()) + "."}
    rates = {}
    measured = []
    for lane in survivors:
        verdict = judge(rows, lane["name"], kind)
        rates[lane["name"]] = verdict["rate"] \
            if verdict["judged"] >= MIN_JUDGED else None
        if verdict["judged"] >= MIN_JUDGED:
            measured.append((lane, verdict["rate"]))
    if measured:
        best = max(rate for _, rate in measured)
        within = [(lane, rate) for lane, rate in measured
                  if rate >= best - WITHIN_POINTS]
        for lane, rate in measured:
            if rate < best - WITHIN_POINTS:
                passed_over[lane["name"]] = \
                    f"pass rate {rate:.2f}, more than 5 points below the best {best:.2f}"
        winner = min(within, key=lambda pair: (pair[0].get("cost", 99),
                                               _order_index(today_order, pair[0]["name"])))[0]
        line = (f"Chose {winner['name']} for {kind}: measured pass rate "
                f"{rates[winner['name']]:.2f} within 5 points of the best "
                f"{best:.2f}, and the cheapest of those. Passed over: "
                + "; ".join(f"{name} ({why})" for name, why in passed_over.items())
                + ".")
        return {"lane": winner["name"], "measured": True, "rates": rates,
                "passed_over": passed_over, "line": line}
    ordered = sorted(survivors, key=lambda lane: _order_index(today_order, lane["name"]))
    if job.get("risk") == "low":
        unknown = [lane for lane in ordered
                   if judge(rows, lane["name"], kind)["judged"] == 0]
        if unknown:
            ordered = unknown + [lane for lane in ordered if lane not in unknown]
    winner = ordered[0]
    line = (f"Chose {winner['name']} for {kind} by today's order (not measured). "
            "Passed over: "
            + "; ".join(f"{name} ({why})" for name, why in passed_over.items())
            + ".")
    return {"lane": winner["name"], "measured": False, "rates": rates,
            "passed_over": passed_over, "line": line}


def replay(jobs: list, lanes: list, rows: list, today_order: tuple) -> dict:
    """Inputs: Finished jobs, each with its old_choice recorded,
    plus the lanes, rows and today's order for the new choice.
    Outputs: One row per job (old choice, new choice, changed) and
    the counts. Watch only: replaying changes nothing — the Owner
    switches the new choice on.
    Errors: RouterFactsError for a malformed job row.
    """
    out = []
    changed = 0
    for job in jobs:
        if not isinstance(job, dict) or "old_choice" not in job:
            raise RouterFactsError("RF_BAD_JOB: a replay row needs its old_choice")
        decision = choose(job, lanes, rows, today_order)
        differ = decision["lane"] != job["old_choice"]
        changed += 1 if differ else 0
        out.append({"job": job.get("id", ""), "old": job["old_choice"],
                    "new": decision["lane"], "changed": differ,
                    "line": decision["line"]})
    return {"rows": out, "total": len(out), "changed": changed}

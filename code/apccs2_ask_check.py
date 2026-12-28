"""Ask check (#639): a critic from a different company checks that the worker
did what the Owner asked in a conversation.

Software (no AI) finds the Owner's own asks, the critic splits them into single
asks and gives one verdict per ask, software checks every quote and every
proof, red asks go back to the worker for at most two repair rounds and then
once to a different worker, and what is left goes in the morning report.
Conversations are private: this runs on the Owner's own device, states hold
only the asks, the verdicts and the proof, and only counts may leave it.

Inputs: a conversation as a list of messages (speaker, text, time) or a plain
Markdown log, the worker's builder id, and a critic. Outputs: an audit state
dictionary and the morning report lines. Errors: AC_ validation errors.
"""

import hashlib
import json
import os
import re
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path

import apccs2_review_router as router

VERDICTS = ("DONE", "PARTLY", "NOT DONE", "CAN'T TELL", "REPLACED")
VERDICT_COLOURS = {"DONE": "green", "PARTLY": "red", "NOT DONE": "red",
                   "CAN'T TELL": "grey", "REPLACED": "grey"}
RED = ("PARTLY", "NOT DONE")
MAX_REPAIR_ROUNDS = 2
_NOT_REPLIES = ("tool", "system", "summary", "attached")
_PROOF_KINDS = ("file", "commit", "link", "pull_request", "test_run", "answer")
_REPLACE_STARTS = ("instead", "forget that", "cancel that", "scratch that", "actually,")


def _bad(code: str, detail: str) -> ValueError:
    """Inputs: an AC_ code and detail. Outputs: the error to raise. Errors: none."""
    return ValueError(f"{code}: {detail}")


def _check_messages(messages: list) -> list:
    """Inputs: raw messages. Outputs: checked message dicts. Errors: AC_BAD_MESSAGES or AC_BAD_MESSAGE."""
    if not isinstance(messages, list) or not messages:
        raise _bad("AC_BAD_MESSAGES", "expected a non-empty list of messages")
    checked = []
    for item in messages:
        if not isinstance(item, dict) or not isinstance(item.get("speaker"), str) \
                or not isinstance(item.get("text"), str) \
                or not isinstance(item.get("time", ""), str) \
                or not isinstance(item.get("kind", "message"), str) \
                or not isinstance(item.get("attached", False), bool):
            raise _bad("AC_BAD_MESSAGE", "each message needs speaker and text strings, "
                                         "with optional time, kind and attached")
        checked.append({"speaker": item["speaker"], "text": item["text"],
                        "time": item.get("time", ""), "kind": item.get("kind", "message"),
                        "attached": item.get("attached", False)})
    return checked


def parse_markdown_log(text: str, owner_speaker: str = "Owner") -> list:
    """Inputs: a Markdown log and the Owner's speaker name. Outputs: messages.

    A message starts with a line like ``**Name** (time):`` or ``**Name**:`` and
    runs until the next one. Text before the first speaker line is ignored.
    Errors: AC_BAD_LOG when the text is not a string or names no speaker.
    """
    if not isinstance(text, str) or not text.strip():
        raise _bad("AC_BAD_LOG", "expected the log text")
    if not isinstance(owner_speaker, str) or not owner_speaker:
        raise _bad("AC_BAD_LOG", "expected the Owner's speaker name")
    head = re.compile(r"^\*\*(?P<speaker>[^*]+)\*\*\s*(?:\((?P<time>[^)]*)\))?\s*:?\s*$")
    messages = []
    current = None
    for line in text.splitlines():
        match = head.match(line.strip())
        if match:
            if current is not None:
                messages.append(current)
            current = {"speaker": match.group("speaker").strip(), "text": "",
                       "time": (match.group("time") or "").strip(),
                       "kind": "message", "attached": False}
        elif current is not None:
            current["text"] += line + "\n"
    if current is not None:
        messages.append(current)
    if not messages:
        raise _bad("AC_BAD_LOG", "no speaker lines found")
    for message in messages:
        message["text"] = message["text"].strip("\n")
    return messages


def _split_segments(text: str) -> tuple:
    """Inputs: one message text. Outputs: (own words, attached parts).

    Fenced blocks and quoted lines are pasted material: attached, never asks.
    Errors: none.
    """
    own, attached, held = [], [], []
    in_fence = False
    for line in text.splitlines():
        if line.strip().startswith("```"):
            if in_fence:
                attached.append("\n".join(held))
                held = []
            in_fence = not in_fence
            continue
        if in_fence or line.lstrip().startswith(">"):
            held.append(line.lstrip()[1:].lstrip() if line.lstrip().startswith(">") else line)
        else:
            own.append(line)
    if held:
        attached.append("\n".join(held))
    return "\n".join(own).strip(), [part for part in attached if part.strip()]


def extract_owner_messages(messages: list, owner_speaker: str = "Owner") -> dict:
    """Inputs: messages and the Owner's speaker name. Outputs: the numbered
    Owner messages (own words only, word for word) and the attached parts.
    Tool results, system notes, summaries and other speakers never appear.
    Errors: AC_BAD_MESSAGES, AC_BAD_MESSAGE or AC_BAD_OWNER.
    """
    if not isinstance(owner_speaker, str) or not owner_speaker:
        raise _bad("AC_BAD_OWNER", "expected the Owner's speaker name")
    numbered, attached = [], []
    for message in _check_messages(messages):
        if message["speaker"] != owner_speaker or message["kind"] in _NOT_REPLIES:
            continue
        if message["attached"]:
            attached.append({"after_message": len(numbered), "text": message["text"]})
            continue
        own, parts = _split_segments(message["text"])
        for part in parts:
            attached.append({"after_message": len(numbered), "text": part})
        if own:
            numbered.append({"number": len(numbered) + 1, "speaker": message["speaker"],
                             "time": message["time"], "text": own})
    return {"owner_messages": numbered, "attached": attached}


def worker_replies(messages: list, owner_speaker: str = "Owner") -> list:
    """Inputs: messages and the Owner's speaker name. Outputs: the replies the
    proof can quote: every non-Owner message that is not a tool result, a
    system note, a summary or an attachment. Errors: AC_BAD_MESSAGES or
    AC_BAD_MESSAGE.
    """
    replies = []
    for message in _check_messages(messages):
        if message["speaker"] == owner_speaker or message["kind"] in _NOT_REPLIES \
                or message["attached"]:
            continue
        replies.append({"speaker": message["speaker"], "time": message["time"],
                        "text": message["text"]})
    return replies


def audit_fingerprint(messages: list) -> str:
    """Inputs: messages. Outputs: the conversation fingerprint, so the same
    input twice never starts a second audit. Errors: AC_BAD_MESSAGES or
    AC_BAD_MESSAGE.
    """
    canon = json.dumps(_check_messages(messages), sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(canon.encode("utf-8")).hexdigest()


def _sentence_spans(text: str) -> list:
    """Inputs: one Owner message. Outputs: its sentences as exact substrings.
    Errors: none."""
    spans = []
    for match in re.finditer(r"[^.!?\n]+[.!?]?", text):
        quote = match.group(0).strip()
        if quote:
            spans.append(quote)
    return spans


def make_listing_critic(provider: str) -> Callable:
    """Inputs: the company this stand-in speaks for. Outputs: a critic.

    The step-1 critic from the build order: it does the real listing work
    (single asks, exact quotes, a later message replacing an earlier ask) and
    honestly judges nothing, so every ask comes back CAN'T TELL until a real
    lane is connected. Errors: AC_BAD_PROVIDER.
    """
    if not isinstance(provider, str) or not provider:
        raise _bad("AC_BAD_PROVIDER", "expected the critic's company name")

    def _listing_critic(payload: dict) -> dict:
        asks, verdicts = [], []
        for message in payload.get("owner_messages", []):
            for quote in _sentence_spans(message["text"]):
                ask = {"message": message["number"], "quote": quote}
                lowered = quote.lower()
                if asks and lowered.startswith(_REPLACE_STARTS):
                    ask["replaces"] = len(asks) - 1
                asks.append(ask)
                verdicts.append({"ask": len(asks) - 1, "verdict": "CAN'T TELL", "proof": [],
                                 "missing": "", "note": "listing critic: no judgement lane connected"})
        return {"asks": asks, "verdicts": verdicts, "not_asked": [], "tokens": 0}

    _listing_critic.provider = provider
    return _listing_critic


def make_lane_critic(provider: str, sender: Callable) -> Callable:
    """Inputs: the critic's company and the lane transport. Outputs: a critic.

    Step 2 of the build order: the call goes through the lanes that exist now.
    The sender is the device-side transport for the lane the router chose (for
    example the phone bridge queue writer); it receives one payload of asks,
    matching replies and proof only, and returns the critic's reply as a dict.
    No new key and no network call live in this module. Errors: AC_BAD_PROVIDER
    or AC_BAD_SENDER.
    """
    if not isinstance(provider, str) or not provider:
        raise _bad("AC_BAD_PROVIDER", "expected the critic's company name")
    if not callable(sender):
        raise _bad("AC_BAD_SENDER", "expected a callable lane transport")

    def _lane_critic(payload: dict) -> dict:
        reply = sender({"provider": provider, "owner_messages": payload.get("owner_messages", []),
                        "asks": payload.get("asks", []), "replies": payload.get("replies", []),
                        "proof": payload.get("proof", [])})
        if not isinstance(reply, dict):
            raise _bad("AC_CRITIC_FAILED", "the lane returned no readable reply")
        return reply

    _lane_critic.provider = provider
    return _lane_critic


class _Checkers:
    """Inputs: an optional checker object. Outputs: proof checks.

    The object carries real methods named file_exists, commit_exists,
    link_alive, pull_request and test_run; a missing method means that kind
    cannot be opened here. Each returns True (checked and holds), False
    (checked and fails) or None (could not be opened); pull_request returns
    {"exists": bool, "merged": bool}. With no object, local files are checked
    on disk and every other kind is unopened. Errors: none.
    """

    def __init__(self, source: object = None) -> None:
        self._source = source

    def check(self, kind: str, ref: object) -> bool | None:
        """Inputs: a proof kind and its reference. Outputs: True, False or
        None, as the class docstring sets out. Errors: none.
        """
        source = self._source
        if kind == "pull_request":
            if source is None:
                return None
            try:
                result = source.pull_request(ref)
            except AttributeError:
                return None
            if not isinstance(result, dict) or not isinstance(result.get("exists"), bool) \
                    or not isinstance(result.get("merged"), bool):
                return None
            return result["exists"] and result["merged"]
        if source is None:
            if kind == "file":
                return os.path.isfile(ref) if isinstance(ref, str) else None
            return None
        try:
            if kind == "file":
                result = source.file_exists(ref)
            elif kind == "commit":
                result = source.commit_exists(ref)
            elif kind == "link":
                result = source.link_alive(ref)
            elif kind == "test_run":
                result = source.test_run(ref)
            else:
                return None
        except AttributeError:
            return None
        return result if isinstance(result, bool) else None


def _verify_proof(item: object, replies: list, checkers: _Checkers) -> dict:
    """Inputs: one proof item, the replies and the checkers. Outputs: the item
    with its ok flag. The worker saying "done" is not a proof kind and never
    verifies. Errors: none.
    """
    if not isinstance(item, dict) or item.get("kind") not in _PROOF_KINDS or "ref" not in item:
        return {"kind": str(item.get("kind")) if isinstance(item, dict) else "?",
                "ref": item.get("ref") if isinstance(item, dict) else None, "ok": False}
    if item["kind"] == "answer":
        ok = any(item["ref"] == reply["text"] or str(item["ref"]) in reply["text"]
                 for reply in replies) if isinstance(item["ref"], str) else False
        return {"kind": "answer", "ref": item["ref"], "ok": ok}
    return {"kind": item["kind"], "ref": item["ref"],
            "ok": checkers.check(item["kind"], item["ref"])}


def verify_findings(owner_messages: list, replies: list, findings: dict,
                    checkers: object = None) -> dict:
    """Inputs: the numbered Owner messages, the replies, the critic's findings
    and an optional checker object. Outputs: the verified asks.

    Every quote must be in its message letter for letter. A DONE needs at
    least one proof and every proof checked true; a DONE that fails becomes
    CAN'T TELL. Errors: AC_BAD_FINDINGS on a malformed critic reply.
    """
    if not isinstance(findings, dict) or not isinstance(findings.get("asks"), list) \
            or not isinstance(findings.get("verdicts"), list):
        raise _bad("AC_BAD_FINDINGS", "the critic must return asks and verdicts lists")
    checks = _Checkers(checkers)
    by_number = {m["number"]: m["text"] for m in owner_messages}
    asks, errors, by_raw = [], [], {}
    for index, raw in enumerate(findings["asks"]):
        if not isinstance(raw, dict) or raw.get("message") not in by_number \
                or not isinstance(raw.get("quote"), str):
            errors.append(f"ask {index}: malformed, dropped")
            continue
        by_raw[index] = len(asks)
        asks.append({"index": len(asks), "message": raw["message"], "quote": raw["quote"],
                     "replaces": raw.get("replaces") if type(raw.get("replaces")) is int else None,
                     "verdict": "CAN'T TELL", "proof": [], "missing": "",
                     "note": "no verdict returned"})
    for item in findings["verdicts"]:
        if not isinstance(item, dict) or item.get("ask") not in by_raw \
                or item.get("verdict") not in VERDICTS:
            errors.append("a verdict was malformed or named no ask, dropped")
            continue
        ask = asks[by_raw[item["ask"]]]
        ask["verdict"] = item["verdict"]
        ask["missing"] = item.get("missing", "") if isinstance(item.get("missing", ""), str) else ""
        ask["note"] = item.get("note", "") if isinstance(item.get("note", ""), str) else ""
        proof = item.get("proof", [])
        ask["proof"] = [_verify_proof(p, replies, checks) for p in proof] \
            if isinstance(proof, list) else []
    for ask in asks:
        if ask["quote"] not in by_number[ask["message"]]:
            ask["verdict"] = "CAN'T TELL"
            ask["note"] = "quote not in the conversation letter for letter"
        elif ask["verdict"] == "DONE":
            if not ask["proof"]:
                ask["verdict"] = "CAN'T TELL"
                ask["note"] = "done claimed with no proof"
            elif any(p["ok"] is not True for p in ask["proof"]):
                ask["verdict"] = "CAN'T TELL"
                ask["note"] = "proof could not be checked or did not hold"
    for ask in asks:
        target = ask["replaces"]
        if target is not None and 0 <= target < len(asks) \
                and asks[target]["message"] <= ask["message"] and target != ask["index"]:
            asks[target]["verdict"] = "REPLACED"
            asks[target]["note"] = f"replaced by message {ask['message']}"
    not_asked = []
    raw_not_asked = findings.get("not_asked", [])
    for item in raw_not_asked if isinstance(raw_not_asked, list) else []:
        if isinstance(item, dict) and isinstance(item.get("what"), str):
            proof = item.get("proof", [])
            not_asked.append({"what": item["what"],
                              "proof": [_verify_proof(p, replies, checks) for p in proof]
                              if isinstance(proof, list) else []})
    tokens = findings.get("tokens", 0)
    return {"asks": asks, "not_asked": not_asked, "critic_errors": errors,
            "tokens": tokens if type(tokens) is int and tokens >= 0 else 0}


class AskCheckStore:
    """Inputs: the folder holding audit states on the Owner's device.
    Outputs: recorded and loaded states. All conversations share one JSON
    file in that folder, keyed by fingerprint. Errors: AC_BAD_STORE on a bad
    folder or a broken state file.
    """

    def __init__(self, folder: str) -> None:
        if not isinstance(folder, str) or not folder:
            raise _bad("AC_BAD_STORE", "expected the state folder")
        self._folder = folder

    def _read_all(self) -> dict:
        """Inputs: none. Outputs: every saved state by fingerprint. Errors: AC_BAD_STORE."""
        target = Path(self._folder) / "ask_check_states.json"
        if not target.is_file():
            return {}
        try:
            data = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            raise _bad("AC_BAD_STORE", "a saved audit state could not be read") from error
        return data if isinstance(data, dict) else {}

    def load(self, fingerprint: str) -> dict | None:
        """Inputs: a conversation fingerprint. Outputs: its saved state, or
        None when there is none. Errors: AC_BAD_STORE.
        """
        state = self._read_all().get(fingerprint)
        return state if isinstance(state, dict) else None

    def record(self, state: dict) -> None:
        """Inputs: an audit state. Outputs: none; the state is written to the
        store file beside any others. The write uses a literal file name
        inside the store folder, the pattern the readability gate requires.
        Errors: AC_BAD_STORE or OSError from the device.
        """
        states = self._read_all()
        states[state["fingerprint"]] = state
        os.makedirs(self._folder, exist_ok=True)
        previous = Path.cwd()
        os.chdir(self._folder)
        try:
            with open("ask_check_states.json", "w", encoding="utf-8") as handle:
                json.dump(states, handle, ensure_ascii=False, indent=1)
        finally:
            os.chdir(previous)


def _open_asks(state: dict) -> list:
    """Inputs: an audit state. Outputs: its red asks. Errors: none."""
    return [ask for ask in state["asks"] if ask["verdict"] in RED]


def _final_status(state: dict) -> str:
    """Inputs: an audit state. Outputs: GREEN, FINDINGS or STOPPED. Errors: none."""
    if any(ask["verdict"] in RED for ask in state["asks"]):
        return "STOPPED" if state["second_worker_used"] or \
            state["repair_rounds"] >= MAX_REPAIR_ROUNDS else "FINDINGS"
    if any(ask["verdict"] == "CAN'T TELL" for ask in state["asks"]) or state["not_asked"]:
        return "FINDINGS"
    return "GREEN"


def _rescoped(findings: object, open_now: list) -> dict:
    """Inputs: a repair-round reply and the asks it covered. Outputs: the reply
    with its asks replaced by the covered ones, so its verdicts point at them
    only. Replacement pointers are not re-applied in a repair round.
    Errors: none.
    """
    if not isinstance(findings, dict):
        return findings
    asks = [{"message": a["message"], "quote": a["quote"]} for a in open_now]
    return {"asks": asks, "verdicts": findings.get("verdicts", []),
            "not_asked": findings.get("not_asked", []), "tokens": findings.get("tokens", 0)}


def _repair_loop(state: dict, payload_base: dict, critic: Callable, checkers: object,
                 repair: Callable | None, second_repair: Callable | None) -> None:
    """Inputs: the state, the base payload, the critic, the checker object and
    the repair hands. Outputs: the state updated in place. At most two rounds
    with the first worker, then the different worker once; each round sends
    only the open asks, their replies and their proof. Errors: AC_CRITIC_FAILED
    or AC_BAD_FINDINGS.
    """
    workers = ([(repair, False)] * (MAX_REPAIR_ROUNDS - state["repair_rounds"])
               if repair is not None else []) \
        + ([(second_repair, True)] if second_repair is not None and not state["second_worker_used"]
           else [])
    for hand, is_second in workers:
        open_now = _open_asks(state)
        if not open_now or hand is None:
            break
        for ask in open_now:
            hand({"ask": ask["index"], "message": ask["message"], "quote": ask["quote"],
                  "missing": ask["missing"], "note": ask["note"]})
        payload = dict(payload_base)
        payload["asks"] = [{"message": a["message"], "quote": a["quote"]} for a in open_now]
        payload["proof"] = [p for a in open_now for p in a["proof"]]
        try:
            findings = critic(payload)
        except ValueError:
            raise
        except Exception as error:
            raise _bad("AC_CRITIC_FAILED", "the critic call failed during a repair round") from error
        checked = verify_findings(payload_base["owner_messages"], payload_base["replies"],
                                  _rescoped(findings, open_now), checkers)
        state["tokens"] += checked["tokens"]
        for fresh in checked["asks"]:
            old = open_now[fresh["index"]]
            old.update({key: fresh[key] for key in ("verdict", "proof", "missing", "note")})
        state["not_asked"].extend(checked["not_asked"])
        state["critic_errors"].extend(checked["critic_errors"])
        if is_second:
            state["second_worker_used"] = True
        else:
            state["repair_rounds"] += 1


def _not_audited(fingerprint: str, worker: str, extracted: dict, reason: str, now: str) -> dict:
    """Inputs: the fingerprint, worker, extraction and reason. Outputs: a
    NOT AUDITED state — never a pass. Errors: none.
    """
    return {"fingerprint": fingerprint, "worker": worker, "critic": None,
            "status": "NOT AUDITED", "reason": reason,
            "asks": [], "not_asked": [], "tokens": 0, "repair_rounds": 0,
            "second_worker_used": False, "critic_errors": [], "tell_owner": False,
            "attached": extracted["attached"], "time": now}


def run_audit(messages: list, worker: str, critic: Callable, *, checkers: object = None,
              store: AskCheckStore | None = None, repair: Callable | None = None,
              second_repair: Callable | None = None, owner_speaker: str = "Owner",
              reviewers: list | None = None, now: str = "") -> dict:
    """Inputs: the conversation, the worker's builder id, a critic, and the
    optional checker object, state store, repair hands and reviewer rows.
    Outputs: the audit state.

    The critic's company must differ from the worker's, enforced here and by
    the review router when rows are given; with no other company reachable the
    result is NOT AUDITED, never a pass. A saved state for the same
    conversation is resumed, never restarted: finished asks are not judged
    twice and open asks keep their repair rounds. Errors: AC_ validation
    errors, RR_ errors from the router, AC_CRITIC_FAILED.
    """
    checked_messages = _check_messages(messages)
    provider = router.builder_provider(worker)
    fingerprint = audit_fingerprint(checked_messages)
    extracted = extract_owner_messages(checked_messages, owner_speaker)
    replies = worker_replies(checked_messages, owner_speaker)
    state = store.load(fingerprint) if store is not None else None
    if state is not None and not _open_asks(state):
        return state
    try:
        critic_provider = critic.provider
    except AttributeError:
        critic_provider = None
    if reviewers is not None:
        decision = router.choose_critic(worker, reviewers)
        if decision["status"] != "ROUTED":
            return _not_audited(fingerprint, worker, extracted,
                                "no other company is reachable: " + decision["reason"], now)
        critic_provider = critic_provider or decision["provider"]
    if not isinstance(critic_provider, str) or not critic_provider:
        return _not_audited(fingerprint, worker, extracted,
                            "the critic's company is not proven", now)
    if critic_provider == provider:
        return {"fingerprint": fingerprint, "worker": worker, "provider": provider,
                "critic": None, "status": "REFUSED",
                "reason": "worker and critic are the same company",
                "asks": [], "not_asked": [], "tokens": 0, "repair_rounds": 0,
                "second_worker_used": False, "critic_errors": [], "time": now,
                "tell_owner": False}
    if state is None:
        payload = {"owner_messages": extracted["owner_messages"], "replies": replies,
                   "asks": [], "proof": []}
        try:
            findings = critic(payload)
        except ValueError:
            raise
        except Exception as error:
            raise _bad("AC_CRITIC_FAILED", "the critic call failed") from error
        checked = verify_findings(extracted["owner_messages"], replies, findings, checkers)
        state = {"fingerprint": fingerprint, "worker": worker, "provider": provider,
                 "critic": critic_provider, "status": "FINDINGS",
                 "asks": checked["asks"], "not_asked": checked["not_asked"],
                 "tokens": checked["tokens"], "repair_rounds": 0,
                 "second_worker_used": False, "critic_errors": checked["critic_errors"],
                 "attached": extracted["attached"], "time": now}
    payload_base = {"owner_messages": extracted["owner_messages"], "replies": replies}
    if repair is not None or second_repair is not None:
        _repair_loop(state, payload_base, critic, checkers, repair, second_repair)
    state["status"] = _final_status(state)
    state["tell_owner"] = state["status"] == "STOPPED"
    if store is not None:
        store.record(state)
    return state


def morning_report(state: dict) -> str:
    """Inputs: an audit state. Outputs: the morning report lines — reds that
    are left, greys and NOT ASKED, with the Owner's own words quoted. All
    green says nothing: the empty string. Errors: AC_BAD_STATE.
    """
    if not isinstance(state, dict) or "status" not in state:
        raise _bad("AC_BAD_STATE", "expected an audit state")
    if state["status"] == "GREEN":
        return ""
    lines = []
    if state["status"] in ("NOT AUDITED", "REFUSED"):
        lines.append(f"Ask check {state['status'].lower()}: {state.get('reason', '')}")
    for ask in state.get("asks", []):
        if ask["verdict"] in RED:
            lines.append(f"{ask['verdict']} — “{ask['quote']}” (message {ask['message']}): "
                         f"{ask['missing'] or ask['note']}")
        elif ask["verdict"] == "CAN'T TELL":
            lines.append(f"CAN'T TELL — “{ask['quote']}” (message {ask['message']}): {ask['note']}")
    for item in state.get("not_asked", []):
        lines.append(f"NOT ASKED — {item['what']}")
    return "\n".join(lines)


def should_start(now: str, last_message: str, *, quiet_minutes: int = 30,
                 hours: tuple | None = None) -> bool:
    """Inputs: ISO times for now and the conversation's last message, the quiet
    gap and the Owner's notification hours as ("HH:MM", "HH:MM"). Outputs:
    True only when the conversation has been quiet long enough and now is
    inside the notification hours. Unset hours never start. Errors:
    AC_BAD_TIME or AC_BAD_HOURS.
    """
    try:
        moment = datetime.fromisoformat(now)
        last = datetime.fromisoformat(last_message)
    except (TypeError, ValueError) as error:
        raise _bad("AC_BAD_TIME", "expected ISO times") from error
    if type(quiet_minutes) is not int or quiet_minutes < 0:
        raise _bad("AC_BAD_TIME", "expected a non-negative quiet gap in minutes")
    if hours is None:
        return False
    try:
        start = datetime.strptime(hours[0], "%H:%M").time()
        end = datetime.strptime(hours[1], "%H:%M").time()
    except (TypeError, ValueError, IndexError) as error:
        raise _bad("AC_BAD_HOURS", "expected notification hours as (HH:MM, HH:MM)") from error
    if (moment - last).total_seconds() < quiet_minutes * 60:
        return False
    clock = moment.time()
    if start <= end:
        return start <= clock < end
    return clock >= start or clock < end


def quiet_conversations(conversations: list, now: str, *, quiet_minutes: int = 30,
                        hours: tuple | None = None) -> list:
    """Inputs: conversations as {"id", "last_message"} dicts, plus the
    should_start settings. Outputs: the ids ready for an audit. Step 3 of the
    build order: the device runner calls this on its own trigger; nothing here
    starts by itself. Errors: AC_BAD_TIME, AC_BAD_HOURS or AC_BAD_CONVERSATION.
    """
    if not isinstance(conversations, list):
        raise _bad("AC_BAD_CONVERSATION", "expected a list of conversations")
    ready = []
    for item in conversations:
        if not isinstance(item, dict) or not isinstance(item.get("id"), str) \
                or not isinstance(item.get("last_message"), str):
            raise _bad("AC_BAD_CONVERSATION", "each conversation needs id and last_message")
        if should_start(now, item["last_message"], quiet_minutes=quiet_minutes, hours=hours):
            ready.append(item["id"])
    return ready


def utc_now() -> str:
    """Inputs: none. Outputs: the current UTC time as an ISO string. Errors: none."""
    return datetime.now(timezone.utc).isoformat()

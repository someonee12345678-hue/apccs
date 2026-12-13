"""Tool permissions per bot lane: allow, ask or block (apccs #422).

Inputs: factory/tool_rules.json, and each lane's live config read through
the GitHub contents API (Opencode- opencode.json, Workflows codex-ci.yml,
the phone runner's bot-access.json when it is readable).
Outputs: validated rules, each lane's config rendered in its own format,
drift rows where a live setting is looser than the rules, and the
unattended-ask outcome (one Owner card, carry on, unanswered = block).
Errors: invalid rules raise ToolRulesError with TR_ codes and change
nothing; an unreadable live config is a NOT CHECKED row, never a guess.

Standard library only. This module only adds the rules, render and drift
check; applying a rendered block to a lane is separate work (apccs #425
for opencode.json, #429 for the Codex CI flags). Nothing here touches a
file under .github/ or tools/.
"""

from __future__ import annotations

import base64
import json
import re
import urllib.error
import urllib.request
from pathlib import Path

TIERS = ("allow", "ask", "block")
TIER_RANK = {"block": 0, "ask": 1, "allow": 2}
LANES = ("codex", "opencode-nvidia", "opencode-groq", "opencode-gemini",
         "opencode-zen", "phone", "gemini-harness", "muse")
OPENCODE_LANES = tuple(lane for lane in LANES if lane.startswith("opencode-"))
TOOLS = ("read", "edit", "write", "bash", "webfetch", "websearch", "task",
         "mcp:*", "skill:*", "git_push", "gh_write", "secrets")
# AGENTS.md rule 1 and the hard limits: these stay block for every bot.
GUARD_TOOLS = ("edit_github", "edit_tools", "push_main",
               "external_directory", "doom_loop")
MUST_BLOCK = GUARD_TOOLS + ("secrets",)
# Fallback order when an unanswered ask blocks a lane for one run.
LANE_ORDER = ("codex", "muse", "gemini-harness", "phone",
              "opencode-nvidia", "opencode-groq", "opencode-gemini",
              "opencode-zen")
DEFAULT_PATH = Path(__file__).resolve().parents[1] / "factory" / "tool_rules.json"
OWNER = "someonee12345678-hue"
LIVE_SOURCES = {
    "opencode": (f"{OWNER}/Opencode-", "opencode.json"),
    "codex": (f"{OWNER}/Workflows", ".github/workflows/codex-ci.yml"),
    "phone": (f"{OWNER}/Opencode-", "phone/bot-access.json"),
}
_OPENCODE_VALUE = {"allow": "allow", "ask": "ask", "block": "deny"}
_FROM_OPENCODE = {"allow": "allow", "ask": "ask", "deny": "block"}


class ToolRulesError(ValueError):
    """Invalid tool rules; .errors holds the TR_ lines, nothing changed."""

    def __init__(self, errors):
        self.errors = list(errors)
        super().__init__("; ".join(self.errors))


def _known_tool(tool):
    if tool in TOOLS or tool in GUARD_TOOLS:
        return True
    return bool(re.fullmatch(r"(mcp|skill):[A-Za-z0-9_.*-]+", str(tool)))


def validate(rules: dict) -> object:
    """Inputs: a rules mapping. Outputs: TR_ error lines (empty = valid).
    Errors: none; bad shapes are reported, never raised."""
    errors = []
    if not isinstance(rules, dict) or not isinstance(rules.get("lanes"), dict):
        return ["TR_BAD_SHAPE: rules must be an object with a lanes object"]
    lanes = rules["lanes"]
    for lane in lanes:
        if lane not in LANES:
            errors.append(f"TR_UNKNOWN_LANE: {lane}")
    for lane in LANES:
        tools = lanes.get(lane)
        if not isinstance(tools, dict):
            errors.append(f"TR_MISSING_LANE: {lane}")
            continue
        for tool in TOOLS + GUARD_TOOLS:
            if tool not in tools:
                errors.append(f"TR_MISSING_TOOL: {lane} {tool}")
        for tool, entry in tools.items():
            if not _known_tool(tool):
                errors.append(f"TR_UNKNOWN_TOOL: {lane} {tool}")
                continue
            if not isinstance(entry, dict):
                errors.append(f"TR_BAD_SHAPE: {lane} {tool} must be an object")
                continue
            tier = entry.get("tier")
            if tier not in TIERS:
                errors.append(f"TR_BAD_TIER: {lane} {tool} tier {tier!r}")
            elif tool in MUST_BLOCK and tier != "block":
                errors.append(
                    f"TR_FORBIDDEN_ALLOW: {lane} {tool} is {tier}; "
                    "AGENTS.md keeps it block for every bot")
            reason = entry.get("reason")
            if not isinstance(reason, str) or not reason.strip() \
                    or "\n" in reason.strip():
                errors.append(f"TR_MISSING_REASON: {lane} {tool}")
    return errors


def load(path: str=None, text: str=None) -> object:
    """Inputs: a path or JSON text (default factory/tool_rules.json).
    Outputs: the validated rules mapping.
    Errors: ToolRulesError on invalid rules; OSError/ValueError on an
    unreadable or unparseable file. Nothing is changed either way."""
    if text is None:
        text = Path(path or DEFAULT_PATH).read_text(encoding="utf-8")
    rules = json.loads(text)
    errors = validate(rules)
    if errors:
        raise ToolRulesError(errors)
    return rules


def tier_of(rules: dict, lane: str, tool: str) -> object:
    """Inputs: rules, lane, tool (mcp:<name> and skill:<name> fall back
    to their mcp:* / skill:* entry). Outputs: allow, ask or block.
    Errors: ToolRulesError for an unknown lane or tool."""
    if lane not in LANES:
        raise ToolRulesError([f"TR_UNKNOWN_LANE: {lane}"])
    tools = rules["lanes"][lane]
    if tool in tools:
        return tools[tool]["tier"]
    for prefix in ("mcp:", "skill:"):
        if str(tool).startswith(prefix) and prefix + "*" in tools:
            return tools[prefix + "*"]["tier"]
    raise ToolRulesError([f"TR_UNKNOWN_TOOL: {lane} {tool}"])


def _render_opencode(rules, lane):
    permission = {}
    for tool in ("read", "edit", "bash", "webfetch", "websearch", "task"):
        permission[tool] = _OPENCODE_VALUE[tier_of(rules, lane, tool)]
    permission["external_directory"] = {
        "*": _OPENCODE_VALUE[tier_of(rules, lane, "external_directory")],
        "/tmp/*": "allow"}
    permission["doom_loop"] = _OPENCODE_VALUE[tier_of(rules, lane, "doom_loop")]
    skills = {"*": _OPENCODE_VALUE[tier_of(rules, lane, "skill:*")]}
    for tool in sorted(rules["lanes"][lane]):
        if tool.startswith("skill:") and tool != "skill:*":
            skills[tool.split(":", 1)[1]] = _OPENCODE_VALUE[
                tier_of(rules, lane, tool)]
    permission["skill"] = skills
    return {"lane": lane, "format": "opencode.json permission block",
            "permission": permission}


def _render_codex(rules, lane):
    edit, bash = tier_of(rules, lane, "edit"), tier_of(rules, lane, "bash")
    if edit == "block" and bash == "block":
        sandbox = "read-only"
    elif edit == "allow" and bash == "allow":
        sandbox = "workspace-write"
    else:
        sandbox = "workspace-write"
    # Unattended CI never prompts: ask tools become one Owner card and
    # count as block for the run (see resolve_tool), so the CLI itself
    # keeps --ask-for-approval never exactly as codex-ci.yml runs today.
    approval = "never" if bash == "allow" else "on-request"
    return {"lane": lane, "format": "Codex CLI flags",
            "flags": ["--ask-for-approval", approval,
                      "--sandbox", sandbox],
            "sandbox": sandbox, "ask_for_approval": approval}


def _render_phone(rules, lane):
    lines = []
    for tool in TOOLS + GUARD_TOOLS:
        tier = tier_of(rules, lane, tool)
        if tier == "allow":
            lines.append(f"allow {tool}")
        elif tier == "ask":
            lines.append(f"ask {tool}  # Owner card; unanswered = block")
        else:
            lines.append(f"block {tool}")
    lines.append("# bash also needs bot-access.json shell_enabled true "
                 "on the phone")
    return {"lane": lane, "format": "phone runner allowlist lines",
            "lines": lines}


def render(lane: str, rules: dict=None) -> object:
    """Inputs: a lane and optional rules. Outputs: that lane's config in
    its own format (opencode.json permission block, Codex flags, phone
    allowlist lines; other lanes get the plain tier table).
    Errors: ToolRulesError for an unknown lane or invalid rules."""
    rules = rules if rules is not None else load()
    errors = validate(rules)
    if errors:
        raise ToolRulesError(errors)
    if lane not in LANES:
        raise ToolRulesError([f"TR_UNKNOWN_LANE: {lane}"])
    if lane in OPENCODE_LANES:
        return _render_opencode(rules, lane)
    if lane == "codex":
        return _render_codex(rules, lane)
    if lane == "phone":
        return _render_phone(rules, lane)
    return {"lane": lane, "format": "tier table",
            "tools": {tool: tier_of(rules, lane, tool)
                      for tool in TOOLS + GUARD_TOOLS}}


def render_text(lane: str, rules: dict=None) -> object:
    """Inputs: a lane and optional rules. Outputs: render() as text.
    Errors: as render()."""
    rendered = render(lane, rules)
    if "permission" in rendered:
        return json.dumps({"permission": rendered["permission"]}, indent=2)
    if "flags" in rendered:
        return " ".join(rendered["flags"])
    if "lines" in rendered:
        return "\n".join(rendered["lines"])
    return "\n".join(f"{tool}: {tier}"
                     for tool, tier in rendered["tools"].items())


def parse_opencode(text: str) -> object:
    """Inputs: opencode.json text. Outputs: tool -> live tier for the
    tools the permission block names (a missing key is OpenCode's
    default allow, recorded as such by drift()).
    Errors: ValueError on unparseable JSON."""
    permission = (json.loads(text) or {}).get("permission") or {}
    live = {}
    for tool, value in permission.items():
        if isinstance(value, str) and value in _FROM_OPENCODE:
            live[tool] = _FROM_OPENCODE[value]
        elif tool == "external_directory" and isinstance(value, dict):
            star = value.get("*")
            if star in _FROM_OPENCODE:
                live[tool] = _FROM_OPENCODE[star]
        elif tool == "skill" and isinstance(value, dict):
            for name, skill_value in value.items():
                if skill_value in _FROM_OPENCODE:
                    key = "skill:*" if name == "*" else f"skill:{name}"
                    live[key] = _FROM_OPENCODE[skill_value]
    return live


def parse_codex(text: str) -> object:
    """Inputs: codex-ci.yml text. Outputs: tool -> live tier from the
    Codex flags (--sandbox and --ask-for-approval).
    Errors: none; missing flags simply name no tools."""
    live = {}
    sandbox = re.search(r"--sandbox['\", ]+([a-z-]+)", text or "")
    if sandbox:
        value = sandbox.group(1)
        if value == "read-only":
            live.update(read="allow", edit="block", write="block",
                        bash="block")
        elif value == "workspace-write":
            live.update(read="allow", edit="allow", write="allow",
                        bash="allow", webfetch="block", websearch="block")
        elif value == "danger-full-access":
            live.update(read="allow", edit="allow", write="allow",
                        bash="allow", webfetch="allow", websearch="allow",
                        external_directory="allow", secrets="allow")
    approval = re.search(r"--ask-for-approval['\", ]+([a-z-]+)", text or "")
    if approval and approval.group(1) == "never" and "bash" in live:
        live["bash"] = "allow"  # no prompt ever reaches a human
    elif approval and "bash" in live and live["bash"] == "allow":
        live["bash"] = "ask"
    return live


def parse_phone(text: str) -> object:
    """Inputs: bot-access.json text. Outputs: tool -> live tier from the
    phone shell switch and any allow list it carries.
    Errors: ValueError on unparseable JSON."""
    data = json.loads(text) or {}
    live = {}
    if isinstance(data, dict) and "shell_enabled" in data:
        live["bash"] = "allow" if data["shell_enabled"] is True else "block"
    allowed = data.get("allow") if isinstance(data, dict) else None
    if isinstance(allowed, list):
        for tool in allowed:
            if _known_tool(tool):
                live[str(tool)] = "allow"
    return live


def contents_fetch(token: object=None, opener: object=None) -> object:
    """Inputs: an optional read token (the Conductor's) and opener.
    Outputs: fetch(repo, path) -> file text or None, through the GitHub
    contents API. The token is only sent as the Authorization header
    and is never logged or returned.
    Errors: none; an unreadable file fetches as None (NOT CHECKED)."""
    def fetch(repo: str, path: str) -> object:
        """Inputs: repo and path. Outputs: file text or None.
        Errors: none; unreadable files fetch as None."""
        return _contents_text(token, opener, repo, path)

    return fetch


def _contents_text(token: object, opener: object, repo: str, path: str) -> object:
    """Inputs: optional token/opener, repo and path.
    Outputs: file text or None through the contents API.
    Errors: none; unreadable files fetch as None."""
    url = f"https://api.github.com/repos/{repo}/contents/{path}"
    headers = {"Accept": "application/vnd.github+json",
               "User-Agent": "apccs-tool-rules"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(url, headers=headers)
    try:
        if opener is not None:
            reply = opener(request, timeout=30)
        else:
            reply = urllib.request.urlopen(request, timeout=30)
        with reply:
            payload = json.loads(reply.read().decode("utf-8"))
        return base64.b64decode(payload["content"]).decode("utf-8")
    except (OSError, ValueError, KeyError, urllib.error.URLError):
        return None


def _compare(rules, lane, live, source, rows, default_allow=()):
    for tool in TOOLS + GUARD_TOOLS:
        if tool in live:
            live_tier = live[tool]
        elif tool in default_allow:
            live_tier = "allow"  # the lane's own default when unnamed
        else:
            continue
        rule_tier = tier_of(rules, lane, tool)
        if TIER_RANK[live_tier] > TIER_RANK[rule_tier]:
            rows.append({
                "kind": "drift", "lane": lane, "tool": tool,
                "live": live_tier, "rule": rule_tier, "source": source,
                "line": (f"tool-rules drift: {lane} {tool} live "
                         f"{live_tier} is looser than rule {rule_tier} "
                         f"({source})")})
    for tool, live_tier in sorted(live.items()):
        if tool in TOOLS + GUARD_TOOLS or not _known_tool(tool):
            continue
        rule_tier = tier_of(rules, lane, tool)
        if TIER_RANK[live_tier] > TIER_RANK[rule_tier]:
            rows.append({
                "kind": "drift", "lane": lane, "tool": tool,
                "live": live_tier, "rule": rule_tier, "source": source,
                "line": (f"tool-rules drift: {lane} {tool} live "
                         f"{live_tier} is looser than rule {rule_tier} "
                         f"({source})")})


def _fetch_text(fetch: object, token: object, repo: str, path: str) -> object:
    """Inputs: optional fetch callable, token, repo and path.
    Outputs: file text or None, via fetch or the contents API.
    Errors: unreadable files fetch as None."""
    if fetch is not None:
        return fetch(repo, path)
    return _contents_text(token, None, repo, path)


def drift(rules: dict=None, fetch: object=None, token: object=None) -> object:
    """Inputs: optional rules, a fetch(repo, path) callable (default:
    the contents API with the Conductor's read token) and that token.
    Outputs: rows naming every tool whose live setting is looser than
    the rules, plus NOT CHECKED rows for sources that could not be
    read. Tighter-than-rule live settings are not drift.
    Errors: ToolRulesError for invalid rules."""
    rules = rules if rules is not None else load()
    errors = validate(rules)
    if errors:
        raise ToolRulesError(errors)
    rows = []

    repo, path = LIVE_SOURCES["opencode"]
    text = _fetch_text(fetch, token, repo, path)
    if text is None:
        rows.append({"kind": "not_checked", "lane": "opencode-*",
                     "source": f"{repo} {path}",
                     "line": f"NOT CHECKED: {repo} {path} unreadable"})
    else:
        try:
            live = parse_opencode(text)
        except ValueError:
            live = None
            rows.append({"kind": "not_checked", "lane": "opencode-*",
                         "source": f"{repo} {path}",
                         "line": f"NOT CHECKED: {repo} {path} unparseable"})
        if live is not None:
            for lane in OPENCODE_LANES:
                _compare(rules, lane, live, f"{repo} {path}", rows,
                         default_allow=("read", "edit", "write", "bash",
                                        "webfetch", "websearch", "task"))

    repo, path = LIVE_SOURCES["codex"]
    text = _fetch_text(fetch, token, repo, path)
    if text is None:
        rows.append({"kind": "not_checked", "lane": "codex",
                     "source": f"{repo} {path}",
                     "line": f"NOT CHECKED: {repo} {path} unreadable"})
    else:
        _compare(rules, "codex", parse_codex(text), f"{repo} {path}", rows)

    repo, path = LIVE_SOURCES["phone"]
    text = _fetch_text(fetch, token, repo, path)
    if text is None:
        rows.append({"kind": "not_checked", "lane": "phone",
                     "source": f"{repo} {path}",
                     "line": (f"NOT CHECKED: {repo} {path} unreadable "
                              "(the switch lives on the phone)")})
    else:
        try:
            _compare(rules, "phone", parse_phone(text),
                     f"{repo} {path}", rows)
        except ValueError:
            rows.append({"kind": "not_checked", "lane": "phone",
                         "source": f"{repo} {path}",
                         "line": f"NOT CHECKED: {repo} {path} unparseable"})

    for lane in ("gemini-harness", "muse"):
        rows.append({"kind": "not_checked", "lane": lane, "source": "",
                     "line": f"NOT CHECKED: {lane} has no live config "
                             "file to compare yet"})
    return rows


def ask_card(lane: str, tool: str, job_link: object="") -> object:
    """Inputs: lane, tool, job link. Outputs: the one Owner card for the
    Approvals tab (apccs #320 shape: key/title/lane, waiting state).
    Errors: none."""
    return {"key": f"tool-ask:{lane}:{tool}:{job_link}",
            "title": f"Tool permission: {lane} wants {tool} (ask)",
            "lane": lane, "tool": tool, "job": job_link,
            "state": "waiting",
            "body": (f"{lane} reached the ask-tier tool {tool} on "
                     f"{job_link or 'an unattended job'}. Allow it for "
                     "this run, or it counts as block and the job moves "
                     "to the next allowed lane.")}


def resolve_tool(rules: dict, lane: str, tool: str, job_link: object="", cards: dict=None) -> object:
    """Inputs: rules, lane, tool, job link, and the run's card list.
    Outputs: the outcome now: allow/block as ruled; ask becomes one
    Owner card (deduplicated in cards) and the bot carries on with the
    rest of the job instead of waiting.
    Errors: ToolRulesError for an unknown lane or tool."""
    tier = tier_of(rules, lane, tool)
    if tier != "ask":
        return {"lane": lane, "tool": tool, "tier": tier,
                "effective": tier, "card": None, "carry_on": True}
    card = ask_card(lane, tool, job_link)
    if cards is not None and all(row.get("key") != card["key"]
                                 for row in cards):
        cards.append(card)
    return {"lane": lane, "tool": tool, "tier": "ask",
            "effective": "ask", "card": card, "carry_on": True}


def next_allowed_lane(rules: dict, tool: str, after: object=None, order: object=None) -> object:
    """Inputs: rules, tool, the lane to move on from, lane order.
    Outputs: the next lane allowed the tool, or None.
    Errors: ToolRulesError for an unknown tool."""
    lanes = list(order or LANE_ORDER)
    if after in lanes:
        lanes = lanes[lanes.index(after) + 1:]
    for lane in lanes:
        if tier_of(rules, lane, tool) == "allow":
            return lane
    return None


def settle_ask(rules: dict, lane: str, tool: str, answered: object=None, order: object=None) -> object:
    """Inputs: rules, lane, tool, and the Owner's answer by run end
    (True allow, False block, None unanswered).
    Outputs: the settled outcome; unanswered counts as block for that
    run and names the next allowed lane. Never waits, never loops.
    Errors: ToolRulesError for an unknown lane or tool."""
    tier = tier_of(rules, lane, tool)
    if tier != "ask":
        return {"lane": lane, "tool": tool, "tier": tier,
                "effective": tier, "next_lane": None}
    if answered is True:
        return {"lane": lane, "tool": tool, "tier": "ask",
                "effective": "allow", "next_lane": None}
    return {"lane": lane, "tool": tool, "tier": "ask",
            "effective": "block",
            "next_lane": next_allowed_lane(rules, tool, after=lane,
                                           order=order)}

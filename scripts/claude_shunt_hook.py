"""Claude Code PreToolUse entry point.

Inputs: stdin event. Outputs: optional denial JSON. Errors: malformed events pass through.
"""
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "code"))
from apccs2_shunt import decide


def main() -> None:
    """Inputs: stdin event. Outputs: optional denial JSON. Errors: malformed events pass through."""
    try:
        event = json.load(sys.stdin)
        allow, reason = decide(event["tool_name"], event["tool_input"], event.get("cwd", "."))
    except (ValueError, KeyError, TypeError):
        return
    if not allow:
        print(json.dumps({"hookSpecificOutput": {
            "hookEventName": "PreToolUse", "permissionDecision": "deny",
            "permissionDecisionReason": reason}}))


if __name__ == "__main__":
    main()

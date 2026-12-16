"""Read the versioned lane capability register.

Inputs: JSON lane definitions.
Outputs: Read the versioned lane capability register.
Errors: Invalid inputs or failed checks are reported to the caller.
"""
import json
from pathlib import Path

DEFAULT = Path(__file__).resolve().parents[1] / "plan/lane_register.json"
KINDS = set("code research workflow ui phone model legal review docs".split())


def validate(register: dict) -> list[str]:
    """Inputs: register
    Outputs: List of LR error codes.
    Errors: Validation problems are returned as codes."""
    if not isinstance(register, dict) or register.get("schema") != 1 or not isinstance(register.get("lanes"), dict):
        return ["LR_SCHEMA"]
    errors = []
    for name, lane in register["lanes"].items():
        if not isinstance(lane, dict):
            errors.append(f"LR_LANE:{name}")
            continue
        status = lane.get("status")
        if status not in ("active", "future", "off", "not_reporting"):
            errors.append(f"LR_STATUS:{name}")
        if status == "off" and not (lane.get("off_reason") or "").strip():
            errors.append(f"LR_OFF_REASON:{name}")
        for field in ("can", "best_for"):
            kinds = lane.get(field, [])
            if not isinstance(kinds, list) or any(k not in KINDS for k in kinds):
                errors.append(f"LR_KIND:{name}.{field}")
        for key, limit in lane.get("limits", {}).items():
            if not isinstance(limit, dict) or not all(limit.get(k) for k in ("evidence", "checked")):
                errors.append(f"LR_LIMIT:{name}.{key}")
    return errors


def load(path: str | Path | None=None) -> dict:
    """Inputs: path
    Outputs: Validated register.
    Errors: ValueError for invalid records."""
    register = json.loads(Path(path or DEFAULT).read_text(encoding="utf-8"))
    errors = validate(register)
    if errors:
        raise ValueError(", ".join(errors))
    return register

"""Inputs: Owner-managed kid allowlist and the local Opencode model inventory.
Outputs: Approved route and model pairs for kid routing and display.
Errors: Missing or invalid policy data yields an empty allowlist.
"""

import json
from pathlib import Path


DEFAULT_MODELS = (Path(__file__).resolve().parents[2] / "Opencode-"
                  / "phone" / "llm" / "qwen4" / "models.json")
DEFAULT_POLICY = Path(__file__).with_name("apccs2_kid_profile.json")


def kid_model_pairs(models_path: Path = DEFAULT_MODELS,
                    policy_path: Path = DEFAULT_POLICY) -> frozenset[tuple[str, str]]:
    """Inputs: Paths to trusted local model metadata and kid profile settings.
    Outputs: Explicitly approved route and model pairs with owner-only IDs removed.
    Errors: Invalid or unavailable settings leave the kid side without routes.
    """
    try:
        settings = json.loads(Path(policy_path).read_text(encoding="utf-8"))
        allowlist = settings["profiles"]["kid"]["model_allowlist"]
        inventory = json.loads(Path(models_path).read_text(encoding="utf-8"))
        models = inventory["models"]
        if not isinstance(allowlist, list):
            return frozenset()
        if isinstance(models, dict):
            entries = models.items()
        elif isinstance(models, list):
            entries = ((entry["id"], entry) for entry in models)
        else:
            return frozenset()
        denied = set()
        for name, entry in entries:
            if not isinstance(name, str) or not isinstance(entry, dict):
                return frozenset()
            if entry.get("access") == "owner-only":
                denied.add(name.casefold())
                for field in ("id", "model", "name"):
                    alias = entry.get(field)
                    if isinstance(alias, str):
                        denied.add(alias.casefold())
        approved = set()
        for entry in allowlist:
            route, model = entry["route"], entry["model"]
            if not all(isinstance(value, str) and value and value == value.strip() for value in (route, model)):
                return frozenset()
            if model.casefold() not in denied:
                approved.add((route, model))
        return frozenset(approved)
    except (OSError, ValueError, KeyError, TypeError):
        return frozenset()

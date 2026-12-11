"""Detect project stacks and fingerprint dependency declarations.

Inputs: Project folder and checked-in profile table.
Outputs: Detected stacks, command locations and manifest fingerprint.
Errors: Invalid folders or unreadable manifests raise.
"""

from fnmatch import fnmatchcase
from hashlib import sha256
import json
import os
from pathlib import Path

PROFILE_PATH = Path(__file__).with_name("apccs2_stack_profiles.json")
IGNORED = frozenset({
    ".git", ".github", ".gradle", ".venv", "venv", "node_modules", "__pycache__",
    "vendor", "build", "dist", "runner", "acceptance",
})
GENERATED = frozenset({"AGENTS.md", "HARNESS.md"})


def inspect_project(folder: Path) -> dict:
    """Return matching profiles, their evidence and a dependency fingerprint.

    Inputs: Project folder.
    Outputs: Stack profiles grouped by command location and manifest fingerprint.
    Errors: Invalid folders and unreadable manifests raise.
    """
    folder = Path(folder)
    if not folder.is_dir() or folder.is_symlink():
        raise ValueError("A local project directory is required.")
    profiles = json.loads(PROFILE_PATH.read_text(encoding="utf-8"))
    evidence = {stack: [] for stack in profiles}
    manifests = {}
    for directory, subdirs, files in os.walk(folder):
        parent = Path(directory)
        subdirs[:] = sorted(name for name in subdirs
                            if name not in IGNORED and not name.startswith(".harness-")
                            and not (parent / name).is_symlink())
        for name in sorted(files):
            path = parent / name
            if name in GENERATED or path.is_symlink() or not path.is_file():
                continue
            relative = path.relative_to(folder).as_posix()
            for stack, profile in profiles.items():
                if any(fnmatchcase(name, pattern) for pattern in profile["files"]):
                    evidence[stack].append(relative)
                if any(fnmatchcase(name, pattern) for pattern in profile["manifests"]):
                    manifests[relative] = sha256(path.read_bytes()).hexdigest()
    primary = any(evidence[key] for key, profile in profiles.items() if not profile.get("fallback"))
    stacks = {}
    for key, profile in profiles.items():
        if not evidence[key] or (primary and profile.get("fallback")):
            continue
        roots = {Path(filename).parent for filename in evidence[key]
                 if any(fnmatchcase(Path(filename).name, pattern) for pattern in profile.get("roots", ()))}
        roots = {root for root in roots if not any(parent in roots for parent in root.parents)}
        locations = {}
        for root in sorted(roots or {Path(".")}):
            names = [Path(filename).name for filename in evidence[key] if Path(filename).is_relative_to(root)]
            resolved = {field: value for field, value in profile.items()
                        if field not in {"files", "manifests", "roots", "fallback", "variants"}}
            for variant in profile.get("variants", ()):
                if any(fnmatchcase(name, pattern) for name in names for pattern in variant["files"]) and not any(
                    fnmatchcase(name, pattern) for name in names for pattern in variant.get("unless", ())
                ):
                    resolved.update(variant["overrides"])
                    break
            locations[root.as_posix()] = resolved
        stacks[key] = {"evidence": evidence[key], "locations": locations}
    fingerprint = sha256(json.dumps(manifests, sort_keys=True).encode()).hexdigest()
    return {"stacks": stacks, "dependency_fingerprint": fingerprint}

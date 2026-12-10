"""Inputs: Project chat and a staged project directory.
Outputs: Stack selection and Roblox acceptance harness.
Errors: Invalid chat or filesystem errors raise.
"""

import json
from pathlib import Path
import re

TOOLS = """## Roblox and Luau

- [Rojo](https://github.com/rojo-rbx/rojo) (MPL-2.0) maps the client, server and shared
  sources in default.project.json. Use `rojo build` to build a place file.
- [Selene](https://github.com/Kampfkarren/selene) (MPL-2.0) checks Luau.
  Place a runner-provided `roblox.yml` in the project root for offline linting.
- [StyLua](https://github.com/JohnnyMorganz/StyLua) (MPL-2.0) checks Luau formatting.

Run `python3 acceptance/check_luau.py` with the tools already on PATH.
Nothing here installs software. Phone setup requires the Termux switch.
"""

CHECK = """from pathlib import Path
import subprocess

root = Path(__file__).resolve().parents[1]
definitions = root / "roblox.yml"
if not definitions.is_file() or definitions.is_symlink():
    raise SystemExit("Supply the runner's cached roblox.yml for offline linting.")
subprocess.run(["selene", "src"], cwd=root, check=True, timeout=60)
subprocess.run(["stylua", "--check", "--syntax", "Luau", "src"],
               cwd=root, check=True, timeout=60)
"""


def detect_stack(text: str) -> str:
    """Inputs: A plain-language project goal.
    Outputs: Project stack name.
    Errors: Blank or non-text input raises ValueError.
    """
    if not isinstance(text, str) or not text.strip():
        raise ValueError("Enter a project idea.")
    for stack, pattern in (("roblox", r"roblox|luau"), ("web", r"html|website|web site|web app"),
                           ("terminal", r"python|terminal|cli"), ("game", r"game")):
        if re.search(rf"\b(?:{pattern})\b", text, re.I):
            return stack
    return "general"


def scaffold_roblox(project: Path, name: str) -> None:
    """Inputs: Staged project directory and project name.
    Outputs: Rojo layout, Selene config and acceptance checks.
    Errors: Filesystem errors propagate.
    """
    for folder in ("client", "server", "shared"):
        path = project / "src" / folder
        path.mkdir(parents=True)
        (path / ".gitkeep").touch()
    tree = {
        "$className": "DataModel",
        "ReplicatedStorage": {"Shared": {"$path": "src/shared"}},
        "ServerScriptService": {"Server": {"$path": "src/server"}},
        "StarterPlayer": {"StarterPlayerScripts": {"Client": {"$path": "src/client"}}},
    }
    (project / "default.project.json").write_text(json.dumps({"name": name, "tree": tree}, indent=2) + "\n",
                                                 encoding="utf-8")
    (project / "selene.toml").write_text('std = "roblox"\n', encoding="utf-8")
    (project / "acceptance" / "check_luau.py").write_text(CHECK, encoding="utf-8")
    with (project / "HARNESS.md").open("a", encoding="utf-8") as handle:
        handle.write("\n" + TOOLS)

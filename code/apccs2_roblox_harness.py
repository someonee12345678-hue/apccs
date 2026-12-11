"""Inputs: Project chat and a staged project directory.
Outputs: Stack selection and Roblox acceptance harness.
Errors: Invalid chat or filesystem errors raise.
"""

import json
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

CHECK = """import subprocess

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


def roblox_scaffold(name: str) -> dict[str, str]:
    """Inputs: Project name.
    Outputs: Relative file names and UTF-8 text for the Roblox scaffold.
    Errors: A blank or non-text name raises ValueError.
    """
    if not isinstance(name, str) or not name.strip():
        raise ValueError("A project name is required.")
    tree = {
        "$className": "DataModel",
        "ReplicatedStorage": {"Shared": {"$path": "src/shared"}},
        "ServerScriptService": {"Server": {"$path": "src/server"}},
        "StarterPlayer": {"StarterPlayerScripts": {"Client": {"$path": "src/client"}}},
    }
    return {
        "src/client/.gitkeep": "",
        "src/server/.gitkeep": "",
        "src/shared/.gitkeep": "",
        "default.project.json": json.dumps({"name": name, "tree": tree}, indent=2) + "\n",
        "selene.toml": 'std = "roblox"\n',
        "acceptance/check_luau.py": CHECK,
    }

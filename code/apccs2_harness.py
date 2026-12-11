"""Refresh a project's harness on dependency events, gated by acceptance checks.

Inputs: Project root, stack profiles and a trusted acceptance command.
Outputs: Gated build documentation and staged CI configuration.
Errors: Invalid targets and filesystem failures raise.
"""

import argparse
import json
from pathlib import Path
import re
import shlex
from shutil import copytree
import subprocess
from tempfile import TemporaryDirectory
from threading import RLock

from apccs2_stack import inspect_project
from apccs_q1_part3 import _b31_write_atomic as atomic_replace

START = "<!-- apccs:build-test:start -->"
END = "<!-- apccs:build-test:end -->"
LOCK = RLock()
REPOSITORY = Path(__file__).resolve().parents[1]


def _with_section(previous: bytes, section: str) -> bytes:
    start, end = START.encode(), END.encode()
    replacement = f"{START}\n{section.rstrip()}\n{END}".encode()
    if start not in previous and end not in previous:
        return previous + (b"\n\n" if previous else b"") + replacement + b"\n"
    if previous.count(start) != 1 or previous.count(end) != 1 or previous.index(start) > previous.index(end):
        raise ValueError("The generated section markers are invalid.")
    return previous[:previous.index(start)] + replacement + previous[previous.index(end) + len(end):]


def _read(path: Path) -> bytes | None:
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise ValueError("Harness destinations must be regular local files.")
    return path.read_bytes() if path.exists() else None


def _outputs(project: Path, runner: Path, slug: str, inspection: dict, acceptance: tuple) -> dict:
    stacks = inspection["stacks"]
    if not stacks:
        raise ValueError("No supported stack was detected.")
    sections = ["## Build and test", f"Dependency fingerprint `{inspection['dependency_fingerprint']}`",
                f"Acceptance: `{shlex.join(acceptance)}`",
                "Provision the listed tools and project dependencies before running the staged CI job."]
    steps = [{"uses": "actions/checkout@v4"}]
    for name, stack in stacks.items():
        for location, profile in stack["locations"].items():
            commands = "\n".join(f"- {action.replace('_', ' ').title()}: `{profile[action]}`"
                                 for action in ("build", "test", "lint", "format", "format_check"))
            tools = ", ".join(f"{tool} ({licence})" for tool, licence in profile["tools"].items())
            sections.append(f"### {name} · {location}\n\n{commands}\n\n"
                            f"- Runs on: {', '.join(profile['runs_on'])}\n"
                            f"- Required tools: {tools}\n- Network: {profile['network']}")
            directory = (project / location).relative_to(runner.parent).as_posix()
            for action in ("build", "test", "lint", "format_check"):
                steps.append({"name": f"{name} {action} ({location})", "shell": "bash",
                              "working-directory": directory, "run": profile[action]})
    steps.append({"name": "Project acceptance", "shell": "bash", "run": shlex.join(acceptance),
                  "working-directory": project.relative_to(runner.parent).as_posix()})
    ci = {"name": f"{slug} checks", "on": ["push", "pull_request"], "permissions": {"contents": "read"},
          "jobs": {"acceptance": {"runs-on": "ubuntu-latest", "steps": steps}}}
    harness, agents = project / "HARNESS.md", project / "AGENTS.md"
    section = "\n\n".join(sections)
    return {
        harness: _with_section(_read(harness) or b"# Project harness\n", section),
        agents: _with_section(_read(agents) or b"# Builder rules\n", section),
        runner / f"{slug}-ci.yml": (json.dumps(ci, indent=2) + "\n").encode(),
    }


def refresh(project: Path, slug: str, acceptance: tuple, *, runner: Path | None = None,
            timeout: int = 600) -> str:
    """Return unchanged, rejected or applied. Acceptance runs on a staged candidate.

    Inputs: Project, slug, acceptance command and optional runner directory and timeout.
    Outputs: Unchanged, rejected or applied.
    Errors: Invalid destinations and filesystem failures raise.
    """
    project = Path(project)
    if project.is_symlink() or not project.is_dir() or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,80}", slug):
        raise ValueError("A local project directory and a valid project slug are required.")
    project = project.resolve()
    if project == REPOSITORY or any(project.is_relative_to(REPOSITORY / name)
                                    for name in (".github", "tools", ".git")):
        raise ValueError("The APCCS repository rules are protected.")
    runner = Path(runner) if runner is not None else project / "runner"
    if runner.is_symlink() or runner.name != "runner" or not runner.parent.is_dir():
        raise ValueError("The CI staging directory must be a local runner directory.")
    runner = runner.resolve()
    if runner.parent != project and runner.parent not in project.parents:
        raise ValueError("The runner directory must belong to the project or its workspace.")
    if runner.is_relative_to(REPOSITORY / ".github") or runner.is_relative_to(REPOSITORY / "tools"):
        raise ValueError("The destination is protected.")
    if isinstance(acceptance, (str, bytes)) or not acceptance or any(
        not isinstance(argument, str) or not argument or "\x00" in argument for argument in acceptance
    ):
        raise ValueError("Supply the trusted project acceptance command as an argument sequence.")
    with LOCK:
        inspection = inspect_project(project)
        outputs = _outputs(project, runner, slug, inspection, acceptance)
        previous = {path: _read(path) for path in outputs}
        updates = {path: content for path, content in outputs.items() if previous[path] != content}
        if not updates:
            return "unchanged"
        with TemporaryDirectory(prefix=".harness-", dir=runner.parent) as scratch:
            stage = Path(scratch) / "candidate"
            workspace = runner.parent
            staged_project = stage / project.relative_to(workspace)
            copytree(project, staged_project, ignore=_ignored)
            for path, content in outputs.items():
                candidate = stage / path.relative_to(workspace)
                candidate.parent.mkdir(parents=True, exist_ok=True)
                atomic_replace(candidate, content)
            try:
                result = subprocess.run(acceptance, cwd=staged_project, timeout=timeout, check=False)
            except (OSError, subprocess.TimeoutExpired):
                return "rejected"
            if result.returncode or inspect_project(project) != inspection:
                return "rejected"
            if any(_read(path) != content for path, content in previous.items()):
                return "rejected"
            replacements = Path(scratch) / "validated"
            replacements.mkdir()
            for path, content in updates.items():
                atomic_replace(replacements / path.name, content)
            runner.mkdir(exist_ok=True)
            published = []
            try:
                for path in updates:
                    (replacements / path.name).replace(path)
                    published.append(path)
            except OSError:
                for path in reversed(published):
                    backup = replacements / path.name
                    if previous[path] is None:
                        path.replace(backup)
                    else:
                        atomic_replace(backup, previous[path])
                        backup.replace(path)
                raise
    return "applied"


def _ignored(directory: str, names: list[str]) -> list[str]:
    return [name for name in names if name == ".git" or name.startswith(".harness-")
            or (Path(directory) / name).is_symlink()]


def main() -> int:
    """Inputs: CLI arguments.
    Outputs: Prints the refresh result and returns an exit status.
    Errors: Missing or invalid arguments fail.
    """
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runner", type=Path)
    parser.add_argument("project", type=Path)
    parser.add_argument("slug")
    parser.add_argument("acceptance", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    result = refresh(args.project, args.slug, args.acceptance, runner=args.runner)
    print(result)
    return int(result == "rejected")


if __name__ == "__main__":
    raise SystemExit(main())

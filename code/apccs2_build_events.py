"""Handle Intake dependency-change and task-completion events from a trusted runner.

Invoke on dependency changes or on completion. Completion also checks for dependency
drift so a missed dependency event can be recovered at the end of the task.

Inputs: Trusted Intake dependency and completion events.
Outputs: Refreshed harness and optional redacted completion trace.
Errors: Invalid project, receipt or filesystem failures raise.
"""

import argparse
from datetime import date
import json
from pathlib import Path
import shlex

from apccs2_harness import refresh
from apccs2_intake_projects import Projects
from apccs2_traces import record_completion


def dependency_changed(projects: Projects, slug: str, acceptance: tuple) -> str:
    """Rebuild and gate the harness for a registered project.

    Inputs: Registered project and trusted acceptance command.
    Outputs: Harness refresh status.
    Errors: Unknown project and filesystem errors raise.
    """
    projects.state(slug)
    return refresh(projects.path(slug), slug, acceptance, runner=projects.root / "runner")


def task_completed(projects: Projects, slug: str, day: date, task: dict, acceptance: tuple,
                   *, owner_allows_kid: bool = False, private_terms: tuple[str, ...] | list[str] = ()) -> dict:
    """Check for harness drift and append a redacted receipt for the completed task.

    Inputs: Registered project, date, completion receipt and trace policy.
    Outputs: Harness status and optional trace filename.
    Errors: Invalid completion data or filesystem errors raise.
    """
    profile = projects.state(slug)["profile"]
    state = "skipped"
    if task.get("outcome") == "OK":
        state = dependency_changed(projects, slug, acceptance)
        if state == "rejected":
            task = dict(task, outcome="FAILED",
                        test_results={"project": task["test_results"], "harness_acceptance": state})
    trace = record_completion(projects.root, day, task, project_profile=profile,
                              owner_allows_kid=owner_allows_kid, private_terms=private_terms)
    return {"harness": state, "trace": trace.name if trace else None}


def main() -> int:
    """Inputs: Trusted runner event arguments.
    Outputs: Prints an event receipt and returns an exit status.
    Errors: Invalid arguments fail.
    """
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument("--acceptance", required=True, help="Trusted acceptance command and arguments")
    commands = parser.add_subparsers(dest="event", required=True)
    commands.add_parser("dependency-changed").add_argument("slug")
    complete = commands.add_parser("task-completed")
    complete.add_argument("slug")
    complete.add_argument("day", type=date.fromisoformat)
    complete.add_argument("receipt", type=Path)
    complete.add_argument("--owner-allows-kid", action="store_true")
    complete.add_argument("--private-terms", type=Path, help="Local JSON array of additional terms to redact")
    args = parser.parse_args()
    projects = Projects(args.root)
    acceptance = tuple(shlex.split(args.acceptance))
    if args.event == "dependency-changed":
        result = {"harness": dependency_changed(projects, args.slug, acceptance)}
    else:
        task = json.loads(args.receipt.read_text(encoding="utf-8"))
        terms = json.loads(args.private_terms.read_text(encoding="utf-8")) if args.private_terms else ()
        result = task_completed(projects, args.slug, args.day, task, acceptance,
                                owner_allows_kid=args.owner_allows_kid, private_terms=terms)
    print(json.dumps(result))
    return int(result["harness"] == "rejected")


if __name__ == "__main__":
    raise SystemExit(main())

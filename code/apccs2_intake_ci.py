"""Inputs: Trusted model receipts, project workspaces and CI command options.
Outputs: Usage records, project preview and daily digest delivery.
Errors: Invalid arguments or operational failures raise.
"""

import argparse
from datetime import date
import json
from pathlib import Path
import sys

from apccs2_automerge_rules import GitHub
from apccs2_intake_projects import Projects
from apccs2_kid_budget import workspace_budget
from apccs2_project_updates import daily_summary, latest_picture, render_picture


def daily_cards(projects: Projects, day: date, used: int) -> list[dict]:
    """Inputs: Workspace, report date and month-to-date token total.
    Outputs: One digest entry per kid project updated on that date.
    Errors: Unreadable project records raise.
    """
    cards = []
    for project in projects.list_projects("owner"):
        if project["profile"] != "kid":
            continue
        updates = [card for card in project.get("updates", ()) if card["at"][:10] == day.isoformat()]
        if not updates:
            continue
        picture = latest_picture(projects.path(project["slug"]))
        problems = [card for card in updates if card["problem"]]
        cards.append(dict(updates[-1],
                          changes=" ".join(card["changes"] for card in updates),
                          problem=" ".join(card["problem"] for card in problems),
                          response=" ".join(card["response"] for card in problems),
                          monthly_tokens_used=used, picture=picture.name if picture else None))
    return cards


def main() -> None:
    """Inputs: CI command-line arguments and optional receipt on stdin.
    Outputs: A budget check, saved preview or daily delivery.
    Errors: Invalid arguments and failures produce a nonzero exit.
    """
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path.cwd())
    commands = parser.add_subparsers(dest="command", required=True)
    usage = commands.add_parser("usage")
    usage.add_argument("source", choices=["codex-ci", "omniroute", "local"])
    usage.add_argument("receipt")
    usage.add_argument("day", type=date.fromisoformat)
    usage.add_argument("--cost", type=int, default=0)

    check = commands.add_parser("check-budget")
    check.add_argument("day", type=date.fromisoformat)

    preview = commands.add_parser("preview")
    preview.add_argument("slug")
    preview.add_argument("--entry", type=Path)
    preview.add_argument("--terminal-output", type=Path)

    digest = commands.add_parser("digest")
    digest.add_argument("day", type=date.fromisoformat)
    digest.add_argument("repository")
    digest.add_argument("issue", type=int)
    digest.add_argument("--picture-ref", help="Git ref where the preview is already published")

    args = parser.parse_args()
    projects = Projects(args.root)
    if args.command == "usage":
        payload = sys.stdin.read(65536)
        workspace_budget(args.root).record(args.source, args.receipt, args.day,
                                           payload if args.source == "codex-ci" else json.loads(payload),
                                           cost=args.cost)
    elif args.command == "check-budget":
        try:
            workspace_budget(args.root).require_available(args.day)
        except PermissionError as error:
            parser.exit(1, f"{error}\n")
    elif args.command == "preview":
        project = projects.path(args.slug)
        state = projects.state(args.slug)
        entry = project / args.entry if args.entry else None
        output = args.terminal_output.read_text(encoding="utf-8") if args.terminal_output else None
        print(render_picture(project, state, html_entry=entry, terminal_output=output))
    else:
        from urllib.parse import quote

        budget = workspace_budget(args.root).status(args.day, "owner")
        cards = daily_cards(projects, args.day, budget["used"])

        def image_url(slug: str, name: str) -> str:
            """Inputs: Project slug and image filename.
            Outputs: Link to the image at the supplied Git ref.
            Errors: None for validated update paths.
            """
            repo = quote(args.repository, safe="/")
            ref = quote(args.picture_ref, safe="")
            return f"https://github.com/{repo}/blob/{ref}/projects/{slug}/updates/{name}?raw=true"

        daily_summary(GitHub(args.repository), args.day, cards, issue_number=args.issue,
                      picture_url=image_url if args.picture_ref else None)


if __name__ == "__main__":
    main()

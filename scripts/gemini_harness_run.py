"""Run the APCCS Gemini harness and keep research data outside the checkout.

Inputs: status, research or run arguments. Outputs: status, offline reports and exit codes. Errors: bad input, quota and stop conditions.
"""
from __future__ import annotations

import argparse
import json
import shutil
import sqlite3
import sys
from contextlib import closing
from dataclasses import asdict, replace
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "code"))

from apccs_q1_part3 import _b31_write_atomic as atomic_replace  # A7: reviewed atomic writer
from apccs2_gemini_harness import (
    DEFAULT_OUTPUT, BudgetExceeded, GeminiHarness, GenerateContentTransport, HarnessConfig, HarnessError, Job, Ledger,
    QuotaExhausted, StopAll, load_config, publish_report, research,
)


def outside_checkout(path: Path) -> Path:
    """Inputs: a candidate output path. Outputs: resolved path outside Git worktrees. Errors: ValueError for a path in a checkout."""
    path = path.expanduser().resolve()
    in_checkout = any((p / ".git").is_file() or (p / ".git" / "HEAD").is_file()
                      for p in (path, *path.parents))
    if path.is_relative_to(ROOT) or in_checkout:
        raise ValueError("select an output directory outside Git checkouts")
    return path


def output_config(args: argparse.Namespace) -> HarnessConfig:
    """Inputs: parsed CLI output option. Outputs: configuration with local storage paths. Errors: invalid path or configuration."""
    folder = outside_checkout(args.out)
    ledger = output_file(folder / "ledger.sqlite")
    reports = outside_checkout(folder / "results")
    return replace(load_config(), ledger_path=ledger, results_dir=reports)


def output_file(path: Path) -> Path:
    """Inputs: candidate output file. Outputs: resolved safe output path. Errors: ValueError for checkout paths or linked files."""
    resolved = outside_checkout(path)
    if path.is_symlink() or (path.exists() and path.stat().st_nlink > 1):
        raise ValueError("output file must not be linked to another location")
    return resolved


def report_path(cfg: HarnessConfig, report: dict) -> Path:
    """Inputs: harness settings and report data. Outputs: path of the JSON report. Errors: unsafe destination or filesystem failure."""
    folder = cfg.results_dir
    for suffix in (".json", ".md"):
        output_file(folder / (report["job_id"] + suffix))
    return publish_report(report, folder)


def run_folder(h: GeminiHarness, inbox: Path) -> int:
    """Inputs: harness instance and job inbox. Outputs: completion or review code. Errors: quota/stop conditions or invalid inbox."""
    if not inbox.is_dir():
        raise ValueError(f"jobs folder does not exist: {inbox}")
    result = 0
    for path in sorted(inbox.glob("*.json")):
        try:
            spec = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(spec, dict):
                raise ValueError("job must be a JSON object")
            if spec.get("type") == "research":
                report = research(h, spec["question"], source_text=spec.get("source_text"),
                                  use_search=spec.get("use_search", True),
                                  data_class=spec.get("data_class", "public"),
                                  support_check=spec.get("support_check", True),
                                  source_urls=spec.get("source_urls"))
                report_path(h.cfg, report)
                if report["status"] != "checked":
                    result = 2
            else:
                job = Job(**{k: v for k, v in spec.items() if k in Job.__dataclass_fields__})
                response = h.run(job)
                folder = h.cfg.results_dir
                dest = output_file(folder / (response.job_id + ".json"))
                folder.mkdir(parents=True, exist_ok=True)
                atomic_replace(dest, json.dumps(asdict(response), indent=2))
            archive = "done"
        except (QuotaExhausted, BudgetExceeded, StopAll):
            raise
        except (HarnessError, ValueError, TypeError, KeyError, OSError) as error:
            print(f"[failed] {path.name}: {error}", file=sys.stderr)
            result = 2
            archive = "failed"
        destination = inbox.parent / archive / path.name
        if destination == path or destination.exists() or destination.is_symlink():
            print(f"[review] archive destination already exists for {path.name}", file=sys.stderr)
            result = 2
            continue
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(path, destination)
    return result


def main(argv: list[str] | None = None) -> int:
    """Inputs: optional CLI arguments. Outputs: exit status. Errors: invalid commands, runtime errors, quota or stop conditions produce nonzero status."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUTPUT)
    cmds = parser.add_subparsers(dest="command", required=True)
    for command in ("status", "research", "run"):
        cmd = cmds.add_parser(command)
        cmd.add_argument("--out", type=Path, default=argparse.SUPPRESS)
        if command == "research":
            cmd.add_argument("question")
            cmd.add_argument("--source", action="append")
            cmd.add_argument("--no-search", action="store_true")
            cmd.add_argument("--no-support-check", action="store_true")
            cmd.add_argument("--data-class", choices=("public", "private"), default="public")
        elif command == "run":
            cmd.add_argument("folder", type=Path)
    args = parser.parse_args(argv)
    try:
        cfg = output_config(args)
        ledger = Ledger(cfg.ledger_path, cfg.quota_timezone)
        with closing(ledger.db):
            if args.command == "status":
                print(json.dumps(ledger.status_report(), indent=2))
                return 0
            h = GeminiHarness(cfg, GenerateContentTransport(), ledger=ledger)
            if args.command == "run":
                return run_folder(h, args.folder.resolve())
            report = research(h, args.question, source_urls=args.source, use_search=not args.no_search,
                              support_check=not args.no_support_check, data_class=args.data_class)
            path = report_path(cfg, report)
            print(json.dumps({"status": report["status"], "report": str(path), "summary": report["summary"]}, indent=2))
            return 0 if report["status"] == "checked" else 2
    except QuotaExhausted as error:
        print(f"[quota] {error}", file=sys.stderr)
        return 3
    except (BudgetExceeded, StopAll) as error:
        print(f"[stop] {error}", file=sys.stderr)
        return 4
    except (HarnessError, ValueError, OSError, sqlite3.Error, KeyError) as error:
        print(f"[review] {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())

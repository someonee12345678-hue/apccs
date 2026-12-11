"""Command line. Built for an unattended runner (GitHub Actions) as much as for a person.

  python -m harness run jobs/inbox            # run every *.json job file, move done ones to jobs/done
  python -m harness research "question"       # one research question, verified, report to runs/results
  python -m harness status                    # today's quota use, spend and job counts

Exit codes: 0 ok, 2 some jobs need review/failed, 3 quota used up, 4 budget/billing/auth stop.
"""
from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path

from .client import GeminiHarness, Job, StopAll
from .config import load_config
from .errors import BudgetExceeded, HarnessError, QuotaExhausted
from .research import research, write_report


def _harness(cfg_path: str) -> GeminiHarness:
    from .transport import GenerateContentTransport
    cfg = load_config(cfg_path)
    return GeminiHarness(cfg, GenerateContentTransport())


def cmd_status(args) -> int:
    cfg = load_config(args.config)
    from .ledger import Ledger
    print(json.dumps(Ledger(cfg.ledger_path, cfg.quota_timezone).status_report(), indent=2))
    return 0


def cmd_research(args) -> int:
    h = _harness(args.config)
    rep = research(h, args.question, use_search=not args.no_search, data_class=args.data_class,
                   support_check=not args.no_support_check, source_urls=args.source or None)
    p = write_report(rep, h.cfg.results_dir)
    print(json.dumps({"status": rep["status"], "report": str(p), "summary": rep["summary"]}, indent=2))
    return 0 if rep["status"] == "checked" else 2


def cmd_run(args) -> int:
    h = _harness(args.config)
    inbox = Path(args.folder)
    done_dir = inbox.parent / "done"
    failed_dir = inbox.parent / "failed"
    worst = 0
    for f in sorted(inbox.glob("*.json")):
        spec = json.loads(f.read_text(encoding="utf-8"))
        try:
            if spec.get("type") == "research":
                rep = research(h, spec["question"], source_text=spec.get("source_text"),
                               use_search=spec.get("use_search", True), data_class=spec.get("data_class", "public"),
                               support_check=spec.get("support_check", True),
                               source_urls=spec.get("source_urls"))
                write_report(rep, h.cfg.results_dir)
                worst = max(worst, 0 if rep["status"] == "checked" else 2)
            else:
                job = Job(**{k: v for k, v in spec.items() if k in Job.__dataclass_fields__})
                res = h.run(job)
                h.cfg.results_dir.mkdir(parents=True, exist_ok=True)
                (h.cfg.results_dir / f"{res.job_id}.json").write_text(json.dumps(res.__dict__, indent=2, default=str))
            dest = done_dir
        except QuotaExhausted as e:
            print(f"[quota] {f.name}: {e}; stopping, the rest wait for tomorrow", file=sys.stderr)
            return 3
        except (BudgetExceeded, StopAll) as e:
            print(f"[stop] {f.name}: {e}", file=sys.stderr)
            return 4
        except HarnessError as e:
            print(f"[failed] {f.name}: {e}", file=sys.stderr)
            worst = max(worst, 2)
            dest = failed_dir
        dest.mkdir(parents=True, exist_ok=True)
        shutil.move(str(f), dest / f.name)
    return worst


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="harness")
    ap.add_argument("--config", default="config.toml")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status").set_defaults(fn=cmd_status)
    r = sub.add_parser("research")
    r.add_argument("question")
    r.add_argument("--no-search", action="store_true")
    r.add_argument("--source", action="append", help="URL to fetch and answer from (repeatable); works on the free tier")
    r.add_argument("--no-support-check", action="store_true")
    r.add_argument("--data-class", default="public", choices=["public", "private"])
    r.set_defaults(fn=cmd_research)
    j = sub.add_parser("run")
    j.add_argument("folder", nargs="?", default="jobs/inbox")
    j.set_defaults(fn=cmd_run)
    args = ap.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())

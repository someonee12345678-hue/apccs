# Job fit before dispatch

File an issue with one `Repository: owner/name` line. Describe the result and how to test it.
Put paths and commands in backticks. For a local project, include a `Project folder:` line
with its repository-relative path. Give secret names only. Prefer **fit-check** so the
Conductor can check the job before Codex sees it. **codex-ci** still works, but a separate
poller can claim it first. The scan leaves **codex-taken** issues alone.

The Conductor compares the request with worker permissions, lane availability, network
access, context size, tools, project stack, harness, protected files and repository rules.
It reads repository secret names when permitted. It uses merged and failed drafts to
measure how often a worker succeeds on similar work. An unknown rate is fine. A measured
rate below 80% rules out that worker for that kind of job and stack.

- **READY** puts the job on **codex-ci** and removes waiting labels. The fit comment
  includes checks for tools the runner could not verify.
- **SETUP** keeps **fit-check** while the runner tries harness setup, a known tool
  installation or a task split. Harness refresh needs a trusted acceptance command.
- **OWNER** replaces the queue label with **fit-owner** when a required secret is
  missing. If GitHub denies access to the list, the check records **NOT CHECKED**
  and lets the job proceed.
- **GAP** replaces the queue label with **fit-gap**. The Conductor can try another
  worker for a milestone. It records the gap in **Failure log (auto)** and looks in
  the existing solutions sweep for a usable pick. It asks the Owner about a match
  or queues a research batch, up to three new batches per day.

Each scan checks waiting issues again and updates the same fit comment. **Job fit (auto)**
shows the dated Actions tool inventory and measured scores. Phone tools stay unknown
until fresh runner telemetry includes a `tools:` line. For an unknown tool the worker
checks it first and reports `Missing tool: name` if it cannot proceed.

## Deployment

The imported Conductor tick runs the scan. The current scheduled script exits before
the appended definitions load. Scheduled checks need the entry point moved below them
or a workflow invocation that imports the module and calls its main function.

The Conductor tick step is started by importing the module and calling its `main()` function, keeping `--scheduled`, so every block appended after the original `if __name__ == "__main__":` line loads before the tick runs. Running the file as a script exits at that line first, so the job fit wrapper of `tick` never loads. The workflow line itself is an Owner change: it is given in full in the pull request for issue #416 and is not live until the Owner applies it.

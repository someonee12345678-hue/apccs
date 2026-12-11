"""Inputs: GitHub Actions workflow text.
Outputs: Ordered shell steps and filtered job descriptions.
Errors: Unsupported workflow syntax raises ValueError.
"""

from dataclasses import dataclass, replace
from pathlib import Path
import re


@dataclass(frozen=True)
class Step:
    command: str
    shell: str | None
    directory: str | None
    conditional: bool


@dataclass(frozen=True)
class Job:
    name: str
    workflow: str
    steps: tuple[Step, ...]
    skip_reason: str | None = None


def scalar(value: str) -> str:
    """Inputs: Inline YAML scalar.
    Outputs: Decoded scalar.
    Errors: Unsupported quoted scalar raises ValueError.
    """
    if value.startswith(("'", '"')):
        quote = value[0]
        end = re.fullmatch(r"""(['"])(.*)\1(?:\s+#.*)?""", value)
        if not end:
            raise ValueError("Unsupported quoted workflow scalar")
        result = end[2]
        if quote == "'":
            return result.replace("''", "'")
        return re.sub(r'\\(["\\nt])', lambda match:
                      {"n": "\n", "t": "\t"}.get(match[1], match[1]), result)
    return re.split(r"\s+#", value, maxsplit=1)[0].rstrip()


# Stitch: core/ci-parser.ts. This reads the block-style Actions YAML used in APCCS.
def parse_workflow(path: Path) -> list[Job]:
    """Inputs: UTF-8 workflow path.
    Outputs: Ordered workflow jobs and commands.
    Errors: OS and parser errors propagate.
    """
    return parse_workflow_text(path.name, path.read_text(encoding="utf-8"))


def parse_workflow_text(filename: str, source: str) -> list[Job]:
    """Inputs: Workflow filename and YAML source.
    Outputs: Ordered jobs with run steps.
    Errors: Unsupported block syntax raises ValueError.
    """
    lines = source.splitlines()
    if len(lines) > 20_000:
        raise ValueError("Workflow exceeds parser limit")
    jobs = []
    in_jobs = False
    name = None
    job_indent = step_indent = None
    steps = []
    step = None
    workflow_defaults = {}
    job_defaults = {}
    default_indent = None

    def _flush_step():
        if step and step.get("run"):
            settings = workflow_defaults | job_defaults | step
            steps.append(Step(step["run"], settings.get("shell"),
                              settings.get("working-directory"), "if" in settings))

    def _flush_job():
        _flush_step()
        if name and steps:
            jobs.append(Job(name, filename, tuple(steps)))

    index = 0
    while index < len(lines):
        raw = lines[index]
        index += 1
        value = raw.lstrip(" ")
        indent = len(raw) - len(value)
        if not value or value.startswith("#"):
            continue
        if value.startswith("\t"):
            raise ValueError("Tab-indented workflow")
        if indent == 0:
            _flush_job()
            name, step, steps = None, None, []
            in_jobs = bool(re.fullmatch(r"jobs:\s*(?:#.*)?", value))
            if value.startswith("jobs:") and not in_jobs:
                raise ValueError("Expected a block-style jobs mapping")
            default_indent = indent if value == "defaults:" else None
            continue
        if in_jobs and job_indent is None:
            job_indent = indent
        if in_jobs and indent == job_indent:
            _flush_job()
            match = re.fullmatch(r"([\w-]+):\s*(?:#.*)?", value)
            if not match:
                raise ValueError("Unsupported workflow job declaration")
            name, step, steps = match[1], None, []
            step_indent, default_indent = None, None
            job_defaults = {}
            continue

        if default_indent is not None and indent <= default_indent:
            default_indent = None
        if default_indent is not None and value.startswith(("shell:", "working-directory:")):
            key, entry = value.split(":", 1)
            (job_defaults if in_jobs else workflow_defaults)[key] = scalar(entry.strip())
        if in_jobs and value == "defaults:" and step_indent is None:
            default_indent = indent
        if in_jobs and value in ("steps:", "steps: []"):
            step_indent = indent
            continue
        if step_indent is None or indent < step_indent:
            continue
        if value == "-" or value.startswith("- "):
            _flush_step()
            step = {}
            field_indent = indent + 2
            value = value[2:]
            indent = field_indent
        if step is None or indent != field_indent:
            continue
        key, separator, entry = value.partition(":")
        if not separator or key not in {"run", "shell", "working-directory", "if"}:
            continue
        entry = entry.strip()
        marker = re.fullmatch(r"([|>])([+-]?)(?:\s+#.*)?", entry)
        if key == "run" and marker:
            block = []
            while index < len(lines):
                item = lines[index]
                if item.strip() and len(item) - len(item.lstrip(" ")) <= indent:
                    break
                block.append(item)
                index += 1
            depth = min((len(item) - len(item.lstrip(" ")) for item in block if item.strip()),
                        default=indent + 1)
            content = [item[depth:] if item.strip() else "" for item in block]
            if marker[1] == ">":
                for offset in range(len(content) - 1):
                    if content[offset] and content[offset + 1] and not (
                            content[offset].startswith(" ") or content[offset + 1].startswith(" ")):
                        content[offset] += "\x00"
                entry = "\n".join(content).replace("\x00\n", " ")
            else:
                entry = "\n".join(content)
            if marker[2] != "+":
                entry = entry.rstrip("\n")
            if marker[2] != "-" and block:
                entry += "\n"
        else:
            if key == "run" and (not entry or entry.startswith(("[", "{", "*", "&", "!", ">", "|"))):
                if not entry.startswith("${{"):
                    raise ValueError("Unsupported workflow run scalar")
            entry = scalar(entry)
        step[key] = entry
    _flush_job()
    return jobs


# Stitch: core/filter.ts.
def filter_jobs(jobs: list[Job], *, only: tuple[str, ...] | None = None,
                exclude: tuple[str, ...] = (), classifications: dict | None = None) -> list[Job]:
    """Inputs: Jobs, name patterns and optional classifications.
    Outputs: Jobs annotated with skip reasons.
    Errors: None for valid inputs.
    """
    def _matches(name, entries):
        return any(name == entry or any(name.startswith(entry + sep) for sep in ":-_")
                   for entry in entries)

    result = []
    for job in jobs:
        reason = None
        if only is not None and not _matches(job.name, only):
            reason = "outside job allowlist"
        elif only is None and (classifications or {}).get(job.name) == "infra":
            reason = "infrastructure job"
        elif _matches(job.name, exclude):
            reason = "excluded job"
        result.append(replace(job, skip_reason=reason))
    return result

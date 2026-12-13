"""Software factory: build and test every job in a pinned container, then repair.

Inputs: a repository checkout with a ``factory.json`` spec, a Docker engine, and
    optionally repair lanes in order (for example Codex, then free OpenCode models)
    for code failures; a lane that is down hands over to the next one.
Outputs: one JSON result per run (green, red, blocked or escalate) with the
    failing step, the failure kind, a short error digest and a stable signature.
Errors: a missing or malformed spec, or a missing Docker engine, is reported as a
    "setup" failure in the JSON result; the command line never raises.

Owner, 11 Dec 2026: "It needs to be automatic the software factory. So we cannot
have failed runs failed PR's failed code or any failure running into the system it
needs to correct it on its own ... using the least amount of tokens as possible."

How it saves tokens: failures are sorted by fixed text rules (no model), network
and registry trouble is retried with backoff, a failing step is rerun once to catch
flaky tests, and only a code failure ever reaches the repair command. The repair
prompt carries a digest of at most DIGEST_LINES lines, never the whole log, and a
repair that leaves the same failure signature stops the loop instead of paying for
the same attempt again. Standard library only. See factory/README.md.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

SPEC_NAME = "factory.json"
DIGEST_LINES = 40
DIGEST_CHARS = 4000
INFRA_RETRIES = 2
DEFAULT_ROUNDS = 2
ESCALATE_AFTER = 3
DEFAULT_TIMEOUT = 1800
REGISTRY_MIRROR = "mirror.gcr.io"
REPAIR_RULES = (
    "Fix only this failure. Do not weaken, skip, delete or rename any test, and do "
    "not change factory.json or the factory image to make it pass. If the failure "
    "is outside the code you can change, write BLOCKED.md saying exactly why."
)

INFRA_PATTERNS = (
    r"toomanyrequests", r"429 Too Many Requests", r"\b50[234] (Bad Gateway|Service Unavailable|Gateway Time-?out)",
    r"Could not resolve host", r"Temporary failure in name resolution", r"TLS handshake timeout",
    r"Connection (reset|refused|timed out)", r"connection reset by peer", r"ECONNRESET",
    r"Read timed out", r"i/o timeout", r"unexpected EOF", r"Could not GET '",
    r"Could not HEAD '", r"Received status code 5\d\d", r"No space left on device",
    r"Cannot connect to the Docker daemon", r"failed to (fetch|resolve|do request)",
)
ENVIRONMENT_PATTERNS = (
    r"command not found", r"No such file or directory: '(java|javac|node|gradle|git|python3?)'",
    r"executable file not found", r"SDK location not found", r"ANDROID_HOME", r"JAVA_HOME is not set",
    r"Failed to find (Build Tools|target with hash string)", r"License for package .* not accepted",
    r"needs the host folder", r"Unsupported class file major version",
)
ERROR_LINE = re.compile(
    r"(error|Error|ERROR|FAIL|FAILED|Traceback|Exception|assert|Assertion|What went wrong|"
    r"BUILD FAILED|not found|cannot find symbol|SyntaxError|\bE\s{2,}|^\s*File \")"
)
SECRET = re.compile(
    r"(gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|sk-[A-Za-z0-9_-]{16,}|"
    r"(?i:bearer)\s+[A-Za-z0-9._~+/-]{16,}|(?i:(token|password|secret|api[_-]?key))\s*[=:]\s*\S{6,})"
)
ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
VOLATILE = re.compile(
    r"(\b\d{4}-\d{2}-\d{2}[T ][0-9:.]+Z?\b|\b0x[0-9a-f]+\b|\b[0-9a-f]{12,}\b|"
    r"/tmp/[^\s'\"]+|\b\d+(\.\d+)?\s*(s|ms|sec|seconds)\b|\bpid \d+\b|line \d+|:\d+:)"
)


@dataclass
class StepResult:
    """Inputs: step name, exit code and combined output. Outputs: record. Errors: none."""

    name: str
    code: int
    output: str
    seconds: float = 0.0


@dataclass
class Verdict:
    """Inputs: one factory check. Outputs: JSON-ready result. Errors: none."""

    result: str
    kind: str = ""
    step: str = ""
    digest: str = ""
    signature: str = ""
    attempts: int = 0
    flaky: list[str] = field(default_factory=list)
    image: str = ""

    def as_dict(self) -> dict:
        """Inputs: none. Outputs: plain dictionary. Errors: none."""
        return {"result": self.result, "kind": self.kind, "step": self.step, "digest": self.digest,
                "signature": self.signature, "attempts": self.attempts, "flaky": self.flaky,
                "image": self.image}


RUNNER = Callable[[list[str], Path, int], StepResult]


def run_process(command: list[str], cwd: Path, timeout: int) -> StepResult:
    """Run one command and capture its output.

    Inputs: argument list, working folder and a timeout in seconds.
    Outputs: StepResult; a timeout is exit code 124 and a launch failure 127.
    Errors: none raised; failures become exit codes with a diagnostic line.
    """
    started = time.monotonic()
    try:
        proc = subprocess.run(command, cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, encoding="utf-8", errors="replace",
                              timeout=timeout, check=False)
        return StepResult(command[0], proc.returncode, proc.stdout, time.monotonic() - started)
    except subprocess.TimeoutExpired as error:
        partial = error.output if isinstance(error.output, str) else ""
        return StepResult(command[0], 124, partial + f"\nfactory: timed out after {timeout} seconds",
                          time.monotonic() - started)
    except OSError as error:
        return StepResult(command[0], 127, f"factory: could not start {command[0]}: {error}", 0.0)


def load_spec(repo_dir: Path) -> dict:
    """Read and check factory.json.

    Inputs: repository folder.
    Outputs: spec dictionary with image, steps, env, mounts and success_text.
    Errors: ValueError naming the first problem in the spec.
    """
    path = repo_dir / SPEC_NAME
    if not path.is_file():
        raise ValueError(f"{SPEC_NAME} is missing; this repository has not joined the factory yet")
    try:
        spec = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as error:
        raise ValueError(f"{SPEC_NAME} is not valid JSON: {error}") from error
    if not isinstance(spec, dict):
        raise ValueError(f"{SPEC_NAME} must be a JSON object")
    image = spec.get("image")
    if not isinstance(image, dict) or not isinstance(image.get("dockerfile"), str):
        raise ValueError("factory.json needs image.dockerfile")
    steps = spec.get("steps")
    if not isinstance(steps, list) or not steps:
        raise ValueError("factory.json needs at least one step")
    for step in steps:
        if (not isinstance(step, dict) or not isinstance(step.get("name"), str)
                or not isinstance(step.get("run"), list) or not step["run"]
                or not all(isinstance(part, str) for part in step["run"])):
            raise ValueError("each factory step needs a name and a run list of strings")
    for mount in spec.get("mounts", []):
        if not (isinstance(mount, dict) and isinstance(mount.get("env"), str)
                and str(mount.get("target", "")).startswith("/")):
            raise ValueError("each mount needs env (host folder variable) and an absolute target")
    for name, value in spec.get("env", {}).items():
        if not isinstance(name, str) or not isinstance(value, str):
            raise ValueError("factory env values must be strings")
    for relative in (image["dockerfile"], image.get("context", ".")):
        resolved = (repo_dir / relative).resolve()
        if not resolved.is_relative_to(repo_dir.resolve()):
            raise ValueError("image paths must stay inside the repository")
    return spec


def image_tag(repo_dir: Path, spec: dict) -> str:
    """Name the image after the hash of its Dockerfile and build folder.

    Inputs: repository folder and spec.
    Outputs: tag "factory-<name>:<12 hex>"; equal inputs give equal tags, so an
        unchanged image is never rebuilt.
    Errors: OSError if the Dockerfile cannot be read.
    """
    digest = hashlib.sha256()
    dockerfile = repo_dir / spec["image"]["dockerfile"]
    digest.update(dockerfile.read_bytes())
    context = repo_dir / spec["image"].get("context", "factory")
    if context.is_dir():
        for path in build_inputs(context, dockerfile.read_text(encoding="utf-8"),
                                 context.resolve() == repo_dir.resolve()):
            digest.update(path.relative_to(context).as_posix().encode("utf-8"))
            digest.update(path.read_bytes())
    name = re.sub(r"[^a-z0-9]+", "-", repo_dir.resolve().name.lower()).strip("-") or "repo"
    return f"factory-{name}:{digest.hexdigest()[:12]}"


def build_inputs(context: Path, dockerfile_text: str, repo_root: bool) -> list[Path]:
    """List the files whose bytes decide the image.

    Inputs: build folder, Dockerfile text, and whether the folder is the repository root.
    Outputs: sorted files. A separate build folder counts whole; the repository root
        counts only what COPY and ADD lines take from it (not --from stages), so an
        ordinary code change does not rebuild the image but a copied file does.
    Errors: none; missing sources are skipped.
    """
    if not repo_root:
        return sorted(item for item in context.rglob("*") if item.is_file())
    found: set[Path] = set()
    for line in dockerfile_text.splitlines():
        words = line.split()
        if len(words) < 3 or words[0].upper() not in ("COPY", "ADD"):
            continue
        if any(word.startswith("--from") for word in words[1:]):
            continue
        sources = [word for word in words[1:-1] if not word.startswith("--")]
        for source in sources:
            for match in context.glob(source.lstrip("/")):
                if match.is_file():
                    found.add(match)
                elif match.is_dir():
                    found.update(item for item in match.rglob("*") if item.is_file())
    root = context.resolve()
    return sorted(path for path in found if path.resolve().is_relative_to(root))


def base_images(dockerfile_text: str) -> list[str]:
    """List pinned base images named in FROM lines.

    Inputs: Dockerfile text.
    Outputs: image references that carry an @sha256 digest, in order.
    Errors: none.
    """
    found = []
    for match in re.finditer(r"^\s*FROM\s+(?:--platform=\S+\s+)?(\S+@sha256:[0-9a-f]{64})", dockerfile_text,
                             re.MULTILINE | re.IGNORECASE):
        if match[1] not in found:
            found.append(match[1])
    return found


def mirror_reference(reference: str) -> str:
    """Map a Docker Hub reference to the public mirror with the same digest.

    Inputs: image reference such as python@sha256:... or user/name@sha256:...
    Outputs: mirror reference, or "" when the image is not on Docker Hub.
    Errors: none.
    """
    name = reference.split("@", 1)[0]
    first = name.split("/", 1)[0]
    if "/" in name and ("." in first or ":" in first) and first != "docker.io":
        return ""
    name = name.removeprefix("docker.io/")
    if "/" not in name:
        name = "library/" + name
    return f"{REGISTRY_MIRROR}/{name}@{reference.split('@', 1)[1]}"


def classify(result: StepResult, success_text: str = "") -> str:
    """Sort a step result into a failure kind with fixed text rules (no model).

    Inputs: step result and optional text that must appear on success.
    Outputs: "pass", "timeout", "infra", "environment" or "code".
    Errors: none.
    """
    if result.code == 0 and (not success_text or success_text in result.output):
        return "pass"
    if result.code == 124:
        return "timeout"
    tail = "\n".join(result.output.splitlines()[-200:])
    if any(re.search(pattern, tail) for pattern in INFRA_PATTERNS):
        return "infra"
    if result.code == 127 or any(re.search(pattern, tail) for pattern in ENVIRONMENT_PATTERNS):
        return "environment"
    return "code"


def redact(text: str) -> str:
    """Remove tokens, passwords and keys from log text.

    Inputs: text. Outputs: text with secrets replaced by [redacted]. Errors: none.
    """
    return SECRET.sub("[redacted]", ANSI.sub("", text))


def digest_output(output: str, max_lines: int = DIGEST_LINES) -> str:
    """Cut a log down to the lines that explain the failure.

    Inputs: full output and a line budget.
    Outputs: error lines with one line of context each, then the last lines, at most
        max_lines lines and DIGEST_CHARS characters, secrets removed.
    Errors: none.
    """
    lines = [line.rstrip() for line in redact(output).splitlines() if line.strip()]
    keep: list[int] = []
    for index, line in enumerate(lines):
        if ERROR_LINE.search(line):
            for near in (index - 1, index, index + 1):
                if 0 <= near < len(lines) and near not in keep:
                    keep.append(near)
    tail_budget = max(5, max_lines // 4)
    head = [lines[index] for index in sorted(keep)][: max_lines - tail_budget]
    tail = [line for line in lines[-tail_budget:] if line not in head]
    text = "\n".join(head + (["..."] if head and tail else []) + tail)
    return text[-DIGEST_CHARS:]


def failure_signature(kind: str, step: str, digest: str) -> str:
    """Make a stable id for "the same failure", ignoring times, paths and numbers.

    Inputs: failure kind, step name and digest.
    Outputs: 12 hex characters.
    Errors: none.
    """
    errors = [line for line in digest.splitlines() if ERROR_LINE.search(line)] or digest.splitlines()[-3:]
    normal = VOLATILE.sub("#", "\n".join(errors[:12]))
    return hashlib.sha256(f"{kind}|{step}|{normal}".encode("utf-8")).hexdigest()[:12]


class Factory:
    """Build the pinned image and run each step in it.

    Inputs: repository folder, spec, a cache folder and a process runner.
    Outputs: Verdict objects from check().
    Errors: none raised by check(); setup problems become a "setup" verdict.
    """

    def __init__(self, repo_dir: Path, spec: dict, cache_dir: Path, runner: RUNNER = run_process,
                 sleeper: Callable[[float], None] = time.sleep, environ: dict | None = None) -> None:
        """Inputs: folder, spec, cache, runner, sleeper, environment. Outputs: none. Errors: none."""
        self.repo_dir = repo_dir.resolve()
        self.spec = spec
        self.cache_dir = cache_dir
        self.runner = runner
        self.sleeper = sleeper
        self.environ = dict(os.environ if environ is None else environ)
        self.tag = image_tag(self.repo_dir, spec)

    def _retrying(self, command: list[str], timeout: int) -> tuple[StepResult, int]:
        """Inputs: command and timeout. Outputs: last result and tries. Errors: none."""
        tries = 0
        while True:
            tries += 1
            result = self.runner(command, self.repo_dir, timeout)
            if classify(result) != "infra" or tries > INFRA_RETRIES:
                return result, tries
            self.sleeper(15 * tries)

    def pull_bases(self) -> StepResult:
        """Pull each pinned base image, falling back to the mirror on registry limits.

        Inputs: none. Outputs: the last pull result (exit 0 when all are present).
        Errors: none raised.
        """
        text = (self.repo_dir / self.spec["image"]["dockerfile"]).read_text(encoding="utf-8")
        last = StepResult("pull", 0, "")
        for reference in base_images(text):
            present = self.runner(["docker", "image", "inspect", reference], self.repo_dir, 60)
            if present.code == 0:
                continue
            last, _ = self._retrying(["docker", "pull", "-q", reference], 900)
            mirror = mirror_reference(reference)
            if last.code != 0 and mirror and classify(last) == "infra":
                last, _ = self._retrying(["docker", "pull", "-q", mirror], 900)
                if last.code == 0:
                    last = self.runner(["docker", "tag", mirror, reference], self.repo_dir, 60)
            if last.code != 0:
                return last
        return last

    def build_image(self) -> StepResult:
        """Build the image unless one with the same content hash exists.

        Inputs: none. Outputs: StepResult of the build (exit 0 when ready).
        Errors: none raised.
        """
        if self.runner(["docker", "image", "inspect", self.tag], self.repo_dir, 60).code == 0:
            return StepResult("image", 0, f"factory: image {self.tag} already built")
        pulled = self.pull_bases()
        if pulled.code != 0:
            return StepResult("image", pulled.code, pulled.output)
        image = self.spec["image"]
        command = ["docker", "build", "--pull=false", "-t", self.tag,
                   "-f", str(self.repo_dir / image["dockerfile"]), str(self.repo_dir / image.get("context", "factory"))]
        result, _ = self._retrying(command, 3600)
        return StepResult("image", result.code, result.output, result.seconds)

    def run_command(self, step: dict) -> list[str] | str:
        """Make the docker run command for one step.

        Inputs: step dictionary.
        Outputs: argument list, or a message when a required host folder is missing.
        Errors: none.
        """
        cache = self.cache_dir / "cache"
        (cache / "home").mkdir(parents=True, exist_ok=True)
        command = ["docker", "run", "--rm", "--init",
                   "--network", "bridge" if step.get("network") else "none",
                   "-v", f"{self.repo_dir}:/work", "-w", "/work",
                   "-v", f"{cache}:/cache", "-e", "HOME=/cache/home", "-e", "FACTORY=1"]
        if hasattr(os, "getuid"):
            command += ["--user", f"{os.getuid()}:{os.getgid()}"]
        for mount in self.spec.get("mounts", []):
            source = self.environ.get(mount["env"], "")
            wanted = mount.get("steps")
            if wanted and step["name"] not in wanted:
                continue
            if not source or not Path(source).is_dir():
                return f"factory: step '{step['name']}' needs the host folder ${mount['env']}, which is not set here"
            command += ["-v", f"{source}:{mount['target']}:ro"]
        for name, value in {**self.spec.get("env", {}), **step.get("env", {})}.items():
            command += ["-e", f"{name}={value}"]
        return command + [self.tag, *step["run"]]

    def run_step(self, step: dict) -> StepResult:
        """Run a step, retrying network trouble and rerunning once to spot flaky tests.

        Inputs: step dictionary. Outputs: StepResult; name is the step name. Errors: none.
        """
        command = self.run_command(step)
        if isinstance(command, str):
            return StepResult(step["name"], 127, command)
        timeout = int(step.get("timeout", DEFAULT_TIMEOUT))
        result, _ = self._retrying(command, timeout)
        return StepResult(step["name"], result.code, result.output, result.seconds)

    def check(self) -> Verdict:
        """Build the image and run every step in order, stopping at the first failure.

        Inputs: none. Outputs: Verdict ("green" or "red"). Errors: none raised.
        """
        built = self.build_image()
        if built.code != 0:
            digest = digest_output(built.output)
            kind = classify(built)
            kind = "environment" if kind == "code" else kind
            return Verdict("red", kind, "image", digest, failure_signature(kind, "image", digest), 1, image=self.tag)
        flaky: list[str] = []
        attempts = 0
        success_text = self.spec.get("success_text", "")
        for step in self.spec["steps"]:
            attempts += 1
            result = self.run_step(step)
            kind = classify(result, step.get("success_text", success_text))
            if kind == "code":
                again = self.run_step(step)
                attempts += 1
                again_kind = classify(again, step.get("success_text", success_text))
                if again_kind == "pass":
                    flaky.append(step["name"])
                    continue
                result, kind = again, again_kind
            if kind != "pass":
                digest = digest_output(result.output)
                return Verdict("red", kind, step["name"], digest,
                               failure_signature(kind, step["name"], digest), attempts, flaky, self.tag)
        return Verdict("green", attempts=attempts, flaky=flaky, image=self.tag)


def resume_command(base: list[str], help_text: str) -> list[str]:
    """Build the "resume the last session" form of the repair command.

    Inputs: base command (for example codex ... exec --json --sandbox workspace-write)
        and the text of "<base up to exec> --help".
    Outputs: the resume prefix (exec options before the resume subcommand, as in
        tools/ci/codex_fix_loop.py), or [] when the tool offers no resume.
    Errors: none.
    """
    if "exec" not in base or not re.search(r"^\s*resume\b", help_text, re.MULTILINE):
        return []
    index = base.index("exec")
    return [*base[:index], "exec", *base[index + 1:], "resume", "--last"]


def repair_prompt(task: str, verdict: Verdict, resume: bool) -> str:
    """Write the shortest prompt that can fix the failure.

    Inputs: original task text, failing verdict, whether the session is resumed.
    Outputs: prompt text; a resumed session gets only the digest, not the task again.
    Errors: none.
    """
    body = (f"The factory check failed at step '{verdict.step}' ({verdict.kind}). "
            f"Error digest:\n{verdict.digest}\n\n{REPAIR_RULES}")
    return body if resume else f"{task.strip()}\n\n---\n{body}"


LANE_DOWN = re.compile(
    r"usage.?limit|rate.?limit|quota|limit.reached|too many requests|\b429\b|\b401\b|\b403\b"
    r"|unauthori[sz]ed|insufficient|out of credits|credit balance|exceeded|model.{0,20}not (found|available)"
    r"|service unavailable|overloaded",
    re.IGNORECASE,
)


def lane_down(result: StepResult) -> bool:
    """Tell whether a repair lane itself is unavailable (not whether its fix was good).

    Inputs: the result of calling a repair lane.
    Outputs: True for a missing tool (127), a timeout (124) or a failed call whose
        output names usage, quota, rate, sign-in or capacity trouble; the loop then
        moves to the next lane instead of stopping (Owner, 11 Dec 2026: "if one thing
        fails make sure there backup").
    Errors: none.
    """
    if result.code in (124, 127):
        return True
    return result.code != 0 and LANE_DOWN.search(result.output) is not None


def _lane_resume(factory: Factory, lane: list[str]) -> list[str]:
    """Inputs: factory and lane command. Outputs: resume prefix or []. Errors: none."""
    if "exec" not in lane:
        return []
    helped = factory.runner([*lane[:lane.index("exec") + 1], "--help"], factory.repo_dir, 60)
    return resume_command(lane, helped.output) if helped.code == 0 else []


def repair_loop(factory: Factory, lanes: list, task: str, max_rounds: int = DEFAULT_ROUNDS,
                seen: dict[str, int] | None = None) -> dict:
    """Check, then send code failures to repair lanes, in order, until green or out of lanes.

    Inputs: a Factory; the repair lanes in order of preference, each a command prefix
        (for example the codex exec call, then an opencode run call per free model;
        a single command list is one lane); the original task; the round limit per
        lane; and earlier signature counts.
    Outputs: {"result": green|red|blocked|escalate, "rounds": n, "verdict": {...},
        "history": [signatures], "lane": name that made it green, "lanes_down": [...],
        "lanes_tried": [...]}.
        A lane that is down (usage, quota, sign-in, missing tool, timeout) or that
        leaves the same failure twice hands over to the next lane; the loop only
        stops red when every lane has been tried.
    Errors: none raised.
    """
    if lanes and isinstance(lanes[0], str):
        lanes = [lanes]
    lanes = [list(lane) for lane in lanes if lane]
    seen = dict(seen or {})
    history: list[str] = []
    rounds = 0
    lane = 0
    lane_rounds = 0
    lane_start = 0
    tried: list[str] = []
    down: list[str] = []
    resume = _lane_resume(factory, lanes[0]) if lanes else []
    blocker = factory.repo_dir / "BLOCKED.md"

    def outcome(result: str, verdict: Verdict) -> dict:
        """Build the repair loop's answer for the caller.

        Inputs: result word and the last verdict.
        Outputs: dict with result, rounds, history, verdict and lane names.
        Errors: none.
        """
        name = lanes[lane][0] if result == "green" and lane < len(lanes) and rounds else ""
        return {"result": result, "rounds": rounds, "history": history, "verdict": verdict.as_dict(),
                "lane": name, "lanes_down": down, "lanes_tried": tried}

    while True:
        if blocker.is_file():
            note = digest_output(blocker.read_text(encoding="utf-8"))
            return outcome("blocked", Verdict("red", "blocked", "", note))
        verdict = factory.check()
        if verdict.result == "green":
            return outcome("green", verdict)
        if verdict.signature not in history:
            seen[verdict.signature] = seen.get(verdict.signature, 0) + 1
        history.append(verdict.signature)
        if seen[verdict.signature] >= ESCALATE_AFTER:
            return outcome("escalate", verdict)
        if verdict.kind != "code" or not lanes:
            return outcome("red", verdict)
        mine = history[lane_start:]
        if (len(mine) >= 2 and mine[-1] == mine[-2]) or lane_rounds >= max_rounds:
            lane, lane_rounds, lane_start = lane + 1, 0, len(history) - 1
            resume = _lane_resume(factory, lanes[lane]) if lane < len(lanes) else []
        if lane >= len(lanes):
            return outcome("red", verdict)
        name = " ".join(lanes[lane][:4])
        if name not in tried:
            tried.append(name)
        rounds += 1
        lane_rounds += 1
        command = lanes[lane]
        if resume:
            answer = factory.runner([*resume, repair_prompt(task, verdict, True)], factory.repo_dir, DEFAULT_TIMEOUT)
            if answer.code != 0 and not lane_down(answer):
                resume = []
                answer = factory.runner([*command, repair_prompt(task, verdict, False)], factory.repo_dir,
                                        DEFAULT_TIMEOUT)
        else:
            answer = factory.runner([*command, repair_prompt(task, verdict, False)], factory.repo_dir, DEFAULT_TIMEOUT)
        if lane_down(answer):
            down.append(name)
            rounds -= 1
            lane, lane_rounds, lane_start = lane + 1, 0, len(history)
            resume = _lane_resume(factory, lanes[lane]) if lane < len(lanes) else []


def read_history(path: Path | None) -> dict[str, int]:
    """Read earlier signature counts from a JSON-lines history file.

    Lines may be check verdicts (signature at the top) or repair outcomes
    (signature under "verdict").

    Inputs: optional path. Outputs: signature -> count. Errors: unreadable lines are skipped.
    """
    counts: dict[str, int] = {}
    if path is None or not path.is_file():
        return counts
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            entry = json.loads(line)
            signature = entry.get("signature") or (entry.get("verdict") or {}).get("signature", "")
        except (json.JSONDecodeError, AttributeError):
            continue
        if signature:
            counts[signature] = counts.get(signature, 0) + 1
    return counts


def main(argv: list[str] | None = None) -> int:
    """Command line: check or repair, printing one JSON line.

    Inputs: argv. Outputs: exit 0 for green, 1 otherwise; JSON on standard output.
    Errors: none raised; setup problems are reported in the JSON. The workflow appends
        each JSON line to the history file itself, so this module never writes files.
    """
    parser = argparse.ArgumentParser(description="Factory check and repair (see factory/README.md)")
    parser.add_argument("mode", choices=("check", "repair"))
    parser.add_argument("--repo-dir", type=Path, default=Path.cwd())
    parser.add_argument("--cache-dir", type=Path,
                        default=Path(os.environ.get("RUNNER_TEMP", Path.home() / ".cache")) / "factory")
    parser.add_argument("--history", type=Path, default=None)
    parser.add_argument("--repair-cmd", action="append", default=[],
                        help="repair lane command; repeat for backup lanes, tried in order")
    parser.add_argument("--task-file", type=Path, default=None)
    parser.add_argument("--max-rounds", type=int, default=DEFAULT_ROUNDS)
    args = parser.parse_args(argv)
    repo_dir = args.repo_dir.resolve()
    try:
        spec = load_spec(repo_dir)
        factory = Factory(repo_dir, spec, args.cache_dir)
    except (ValueError, OSError) as error:
        print(json.dumps({"result": "red", "kind": "setup", "step": "spec", "digest": str(error),
                          "signature": failure_signature("setup", "spec", str(error))}))
        return 1
    if factory.runner(["docker", "version", "--format", "{{.Server.Version}}"], repo_dir, 60).code != 0:
        print(json.dumps({"result": "red", "kind": "infra", "step": "docker",
                          "digest": "Docker engine not reachable", "signature": "docker-engine"}))
        return 1
    if args.mode == "check":
        verdict = factory.check().as_dict()
        print(json.dumps(verdict))
        return 0 if verdict["result"] == "green" else 1
    task = args.task_file.read_text(encoding="utf-8") if args.task_file else ""
    lanes = [shlex.split(command) for command in args.repair_cmd if command.strip()]
    outcome = repair_loop(factory, lanes, task, args.max_rounds, read_history(args.history))
    print(json.dumps(outcome))
    return 0 if outcome["result"] == "green" else 1


if __name__ == "__main__":
    sys.exit(main())


# --- Audit trail (apccs #423, appended block only) ---------------------------
# Factory repair lanes are told to stamp any commit they make with the bot
# trailer and any PR/comment with the HTML marker, so the audit classifier
# can tell factory repair work from the Owner's.

def factory_marker() -> dict:
    """Inputs: the Actions environment.
    Outputs: the factory-repair marker dict from apccs2_audit, or the
    plain trailer/comment pair when that module is unavailable. Errors: none; a fallback marker pair is returned."""
    try:
        import apccs2_audit
        return apccs2_audit.marker("factory-repair",
                                   apccs2_audit.run_url_from_env())
    except Exception:
        return {"lane": "factory-repair", "run_url": "",
                "trailer": "Bot: factory-repair",
                "comment": "<!-- bot: factory-repair -->"}


_before_audit_repair_prompt = repair_prompt


def repair_prompt(task: str, verdict: Verdict, resume: bool) -> str:
    """Inputs: original task text, failing verdict, whether the session
    is resumed. Outputs: the repair prompt plus the audit-marker rule.
    Errors: none."""
    prompt = _before_audit_repair_prompt(task, verdict, resume)
    if os.environ.get("GITHUB_ACTIONS") != "true" \
            and not os.environ.get("APCCS_AUDIT_FILE"):
        return prompt
    stamp = factory_marker()
    return (prompt
            + "\n\nAudit trail: end every commit message with the trailer "
            f"`{stamp['trailer']}` and put `{stamp['comment']}` in every "
              "pull-request body or comment you write.")

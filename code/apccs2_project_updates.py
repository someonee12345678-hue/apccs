"""Inputs: Project milestone data, screenshots and a trusted GitHub client.
Outputs: Progress cards, project PNGs and daily digests.
Errors: Invalid media or delivery failures raise.
"""

from collections.abc import Callable
from datetime import date
from html import escape
import os
from pathlib import Path
import re
import shutil
import subprocess
from tempfile import TemporaryDirectory

from apccs2_automerge_rules import GitHub

PNG = b"\x89PNG\r\n\x1a\n"
DIGEST_TITLE = "Kid projects (auto)"
PICTURE_TYPES = {".png": "image/png", ".gif": "image/gif"}


def updates_dir(project: Path) -> Path:
    """Inputs: Validated project directory.
    Outputs: Its local updates directory.
    Errors: Symbolic destinations and filesystem errors raise.
    """
    path = project / "updates"
    if path.is_symlink():
        raise ValueError("The updates folder must be local.")
    path.mkdir(exist_ok=True)
    return path


def picture_type(data: bytes) -> str:
    """Inputs: Image bytes.
    Outputs: PNG or GIF suffix.
    Errors: ValueError when the image format is unsupported.
    """
    if len(data) >= 45 and data.startswith(PNG) and data[12:16] == b"IHDR" and data.endswith(b"IEND\xaeB`\x82"):
        return ".png"
    if data.startswith((b"GIF87a", b"GIF89a")) and len(data) >= 14 and data[-1:] == b";":
        return ".gif"
    raise ValueError("Choose a PNG screenshot or GIF.")


def accept_shared_picture(project: Path, data: bytes) -> Path:
    """Inputs: Validated project directory and uploaded image bytes.
    Outputs: Location of the updated shared picture.
    Errors: Invalid data and filesystem errors raise.
    """
    if not 0 < len(data) <= 5_000_000:
        raise ValueError("Choose a picture under 5 MB.")
    extension = picture_type(data)
    folder = updates_dir(project)
    with TemporaryDirectory(dir=folder) as stage:
        draft = Path(stage) / "picture"
        draft.write_bytes(data)
        target = folder / f"shared{extension}"
        draft.replace(target)
    return target


def latest_picture(project: Path) -> Path | None:
    """Inputs: Validated project directory.
    Outputs: Latest shared picture or generated preview.
    Errors: Symbolic update directories and filesystem errors raise.
    """
    folder = project / "updates"
    if folder.is_symlink():
        raise ValueError("The updates folder must be local.")
    for stem in ("shared", "preview"):
        files = [folder / f"{stem}{suffix}" for suffix in PICTURE_TYPES]
        available = [p for p in files if not p.is_symlink() and p.is_file()]
        if available:
            return max(available, key=lambda p: p.stat().st_mtime_ns)
    return None


def capture_html(entry: Path, target: Path, browser: str | None = None) -> Path:
    """Inputs: Local HTML entry and output path in an offline runner.
    Outputs: PNG written by Chromium.
    Errors: Missing browser, failed capture and invalid entry raise.
    """
    executable = browser or shutil.which("chromium") or shutil.which("chromium-browser")
    if not executable:
        raise OSError("Install Chromium on the CI runner to capture project pictures.")
    if entry.is_symlink() or not entry.is_file() or entry.suffix.lower() not in {".html", ".htm"}:
        raise ValueError("Select a local HTML entry point.")
    with TemporaryDirectory(dir=target.parent) as temporary:
        folder = Path(temporary)
        screenshot = folder / "preview.png"
        # A dedicated CI container may need --no-sandbox when running as root.
        # The caller must then provide the container boundary.
        flags = ["--no-sandbox"] if os.environ.get("APCCS_ISOLATED_BROWSER") == "1" else []
        subprocess.run(
            [executable, *flags, "--headless", "--disable-gpu", "--no-first-run",
             "--disable-background-networking", "--host-resolver-rules=MAP * ~NOTFOUND",
             f"--user-data-dir={folder / 'browser'}", "--window-size=960,600",
             f"--screenshot={screenshot}", entry.resolve().as_uri()],
            check=True, timeout=30, capture_output=True,
        )
        if picture_type(screenshot.read_bytes()) != ".png":
            raise ValueError("Chromium did not produce a PNG.")
        screenshot.replace(target)
    return target


def picture_card_html(state: dict, terminal_output: str | None = None) -> str:
    """Inputs: Project state and optional terminal text.
    Outputs: Escaped HTML for a diagram or terminal card.
    Errors: Missing project fields raise KeyError.
    """
    if terminal_output is not None:
        content = f"<pre>{escape(terminal_output[:6000])}</pre>"
    else:
        features = list(state.get("features", ()))[:3]
        features += [state["goal"], state["milestones"][0], state["milestones"][-1]]
        unique = list(dict.fromkeys(features))
        labels = unique[:3] if len(unique) >= 3 else features[:3]
        content = "<ul>" + "".join(f"<li>{escape(text)}</li>" for text in labels) + "</ul>"
        content += ("<figure aria-label='Project workflow'><span>Start</span> → "
                    "<span>Try it</span> → <span>See what happens</span></figure>")
    return (
        "<!doctype html><meta charset='utf-8'><style>"
        "body{background:#142333;color:#f4f8ff;font:24px system-ui;margin:64px}"
        "h1{font-size:44px}li{margin:12px 0}figure{margin:40px 0}span{background:#26536c;"
        "padding:12px;border-radius:8px}pre{white-space:pre-wrap;font:20px monospace}"
        f"</style><h1>{escape(state['name'])}</h1>{content}"
    )


def render_picture(project: Path, state: dict, *, html_entry: Path | None = None,
                   terminal_output: str | None = None, browser: str | None = None) -> Path:
    """Inputs: Project stack, optional HTML entry or terminal text, and browser executable.
    Outputs: A shared image or rendered PNG under updates.
    Errors: Invalid project entries and browser errors raise.
    """
    stack = state.get("stack")
    if stack in {"game", "roblox"}:
        shared = latest_picture(project)
        if shared and shared.stem == "shared":
            return shared
    folder = updates_dir(project)
    target = folder / "preview.png"
    if stack == "web":
        if html_entry is None:
            html_entry = project / "index.html"
        if not html_entry.resolve().is_relative_to(project.resolve()):
            raise ValueError("The HTML entry must be inside the project.")
        return capture_html(html_entry, target, browser)
    with TemporaryDirectory() as stage:
        entry = Path(stage) / "card.html"
        output = terminal_output if stack == "terminal" else None
        entry.write_text(picture_card_html(state, output), encoding="utf-8")
        return capture_html(entry, target, browser)


def digest_card(state: dict, used: int, *, changes: str, problem: str = "",
                response: str = "", picture: str | None = None) -> dict:
    """Inputs: Project state, token total, change report and optional picture.
    Outputs: Plain-language milestone update.
    Errors: Invalid update contents raise ValueError.
    """
    if type(used) is not int or used < 0 or not isinstance(changes, str) or not changes.strip():
        raise ValueError("A progress update needs changes and a valid token total.")
    if bool(problem) != bool(response):
        raise ValueError("Describe both the problem and what happened next.")
    if picture is not None and not re.fullmatch(r"(?:preview|shared)\.(?:png|gif)", picture):
        raise ValueError("Use a picture from the project updates folder.")
    return {
        "project": state["name"], "slug": state["slug"], "changes": changes,
        "percent_done": state["completed"] * 100 // len(state["milestones"]),
        "monthly_tokens_used": used, "problem": problem, "response": response,
        "picture": picture,
    }


def daily_summary(github: GitHub, day: date, cards: list[dict], *, issue_number: int,
                  picture_url: Callable[[str, str], str | None] | None = None) -> bool:
    """Inputs: Trusted GitHub client, digest date, cards and destination issue.
    Outputs: True when a daily comment is posted.
    Errors: Invalid issue or GitHub request failures raise.
    """
    if not cards:
        return False
    if type(issue_number) is not int or issue_number <= 0:
        raise ValueError("Configure the Owner digest issue number.")
    issue = github.request("GET", f"issues/{issue_number}")
    if (issue.get("title") != DIGEST_TITLE or issue.get("state") != "open"
            or "pull_request" in issue):
        raise ValueError("The configured Owner digest issue is unavailable.")
    marker = f"<!-- apccs-kid-digest:{day.isoformat()} -->"
    path = f"issues/{issue_number}/comments"
    if any(item["body"].startswith(marker) and item["user"]["login"] == "github-actions[bot]"
           for item in github.pages(path + "?per_page=100")):
        return False

    def plain(value: str) -> str:
        """Inputs: User-visible text.
        Outputs: Single-line text with Markdown punctuation escaped.
        Errors: None for text input.
        """
        value = " ".join(value.split())
        return re.sub(r"([\\`*_{}\[\]<>#+.!|@~])", r"\\\1", value)

    rows = []
    for card in cards:
        row = (f"**{plain(card['project'])}** · {card['percent_done']}% done\n"
               f"{plain(card['changes'])}\n\nMonth to date: {card['monthly_tokens_used']:,} tokens.")
        if card["problem"]:
            row += f"\n\nProblem: {plain(card['problem'])}\n\nWhat we did: {plain(card['response'])}"
        if card["picture"] and picture_url:
            url = picture_url(card["slug"], card["picture"])
            if url:
                row += f"\n\n![Project update]({url})"
        rows.append(row)
    github.request("POST", path, {"body": f"{marker}\n### {day.isoformat()}\n\n" + "\n\n".join(rows)})
    return True

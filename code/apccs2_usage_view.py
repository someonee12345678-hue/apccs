"""Inputs: GitHub meters. Outputs: usage issue and router observations. Errors: unreadable meters show as unknown."""
from collections.abc import Iterable
import json
import os
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

OWNER = "someonee12345678-hue"
ROOT = f"/repos/{OWNER}/apccs"
TITLE = "Usage (auto)"
LOCAL = ZoneInfo("America/Vancouver")
SERVICES = json.loads((Path(__file__).resolve().parents[1] /
                       "plan/metered_services.json").read_text())


def instant(value: str) -> datetime:
    """Inputs: ISO timestamp. Outputs: UTC datetime. Errors: invalid or naive timestamp."""
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        raise ValueError("missing timezone")
    return dt.astimezone(UTC)


def local(value: str) -> str:
    """Inputs: optional UTC timestamp. Outputs: Vancouver display time. Errors: invalid timestamp."""
    return instant(value).astimezone(LOCAL).strftime("%b %d %H:%M Vancouver") if value else "unknown"


class GitHub:
    def request(self, path: str, method: str="GET", data: dict | None=None, cross: bool=False) -> dict | list | None:
        """Inputs: API path, method and credentials selector. Outputs: decoded response. Errors: missing credential or HTTP failure."""
        # A cross-repository read uses whichever reader credential is configured.
        # Before 18 Dec 2026 this demanded FIXIT_READ_TOKEN, a secret that has
        # never existed here, so every cross-repository read raised instead of
        # reading. Fall back to the run's own token, which can read a public
        # repository. CONDUCTOR_TOKEN is deliberately NOT used here: it is a
        # copy of BUILDER_TOKEN, which can write secrets, and this repository
        # is public.
        keys = ("FIXIT_READ_TOKEN", "GITHUB_TOKEN") if cross else ("GITHUB_TOKEN",)
        key = next((name for name in keys if os.getenv(name)), "")
        if not key:
            raise ValueError("missing " + " or ".join(keys))
        req = Request("https://api.github.com" + path, method=method,
                      data=json.dumps(data).encode() if data else None,
                      headers={"Authorization": "Bearer " + os.environ[key],
                               "Content-Type": "application/json"})
        with urlopen(req, timeout=25) as response:
            return json.load(response)

    def pages(self, path: str, field: str | None=None, cross: bool=False, **params: object) -> Iterable[dict]:
        """Inputs: list endpoint and filters. Outputs: all matching records. Errors: request or schema failure."""
        page = 1
        while True:
            query = urlencode(dict(params, page=page, per_page=100))
            result = self.request(path + "?" + query, cross=cross)
            items = result[field] if field else result
            yield from items
            if len(items) < 100:
                return
            page += 1


def issue(client: GitHub, title: str) -> dict | None:
    """Inputs: client and exact title. Outputs: matching issue or None. Errors: listing failure."""
    return next((i for i in client.pages(ROOT + "/issues", state="all")
                 if "pull_request" not in i and i["title"] == title), None)


def newest(items: Iterable[dict]) -> dict:
    """Inputs: dated comments. Outputs: latest comment. Errors: missing or invalid reading."""
    result = max(items, key=lambda c: instant(c["created_at"]), default=None)
    if not result:
        raise ValueError("no matching reading")
    return result


def percent(value: str) -> float:
    """Inputs: numeric text. Outputs: percentage in range. Errors: invalid number."""
    number = float(value)
    if not 0 <= number <= 100:
        raise ValueError("invalid percentage")
    return number


def codex(client: GitHub, now: datetime) -> dict:
    """Inputs: client and UTC clock. Outputs: live windows and limiting reset. Errors: missing or expired report."""
    comments = client.pages(f"/repos/{OWNER}/workflows/issues/102/comments", cross=True)
    report = newest(c for c in comments if "Factory usage" in c["body"])
    stamp = instant(report["created_at"])
    line = next((s for s in report["body"].splitlines() if "Codex:" in s), "")
    windows = {}
    for name, value, date in re.findall(
            r"(5-hour|week) ([\d.]+)% used \(resets (.*?) UTC\)", line):
        reset = datetime.strptime(f"{stamp.year} {date}", "%Y %b %d %H:%M").replace(tzinfo=UTC)
        if reset.month == 1 and stamp.month == 12:
            reset = reset.replace(year=stamp.year + 1)
        windows[name] = (percent(value), reset)
    if windows.keys() != {"5-hour", "week"}:
        raise ValueError("invalid Factory usage")
    since = now - timedelta(days=7)
    recent = client.pages(ROOT + "/issues/comments", since=since.isoformat())
    alerts = []
    for c in recent:
        if (c["user"]["login"] in ("github-actions[bot]", OWNER, "codex-ci[bot]")
                and instant(c["created_at"]) >= since
                and re.search(r"(?m)^USAGE: Codex OUT · resets ", c["body"])):
            alerts.append(c)
    if alerts:
        alert = newest(alerts)
        until = instant(re.search(r"USAGE: Codex OUT · resets (\S+)", alert["body"])[1])
        if until > now:
            stamp = max(stamp, instant(alert["created_at"]))
            name = next((k for k, (_, t) in windows.items()
                         if t.replace(second=0) == until.replace(second=0)), "CI")
            windows[name] = (100, until)
    active = {k: (v, t) for k, (v, t) in windows.items() if t > now}
    if not active:
        raise ValueError("Factory reading expired")
    state = "unknown" if len(active) < 2 else "ok"
    for threshold, level in [(80, "low"), (100, "out")]:
        if any(v >= threshold for v, _ in active.values()):
            state = level
    limiting = max(active, key=lambda k: (active[k][0], active[k][1]))
    return dict(used={k: v for k, (v, _) in active.items()}, window=limiting,
                resets_at=active[limiting][1].isoformat(), read_at=stamp.isoformat(),
                resets={k: t.isoformat() for k, (_, t) in active.items()}, state=state,
                reason="partial Factory reading" if state == "unknown" else "")


def actions(client: GitHub, now: datetime) -> dict:
    """Inputs: client and UTC clock. Outputs: monthly minutes and next reset. Errors: inaccessible repository or workflow."""
    total = 0
    repos = list(client.pages("/user/repos", cross=True, visibility="private",
                              affiliation="owner"))
    names = {r["full_name"] for r in repos if r["owner"]["login"] == OWNER}
    if not names:
        raise ValueError("no private repositories visible")
    for name in sorted(names):
        path = f"/repos/{name}/actions/workflows"
        for flow in client.pages(path, "workflows", cross=True):
            timing = client.request(f"{path}/{flow['id']}/timing", cross=True)
            total += sum(item["total_ms"] for item in timing["billable"].values())
    reset = (now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
             + timedelta(days=32)).replace(day=1)
    return dict(used=f"{total / 60000:.2f} min", window="month",
                resets_at=reset.isoformat(), state="ok")


def reading(client: GitHub, service: str, now: datetime) -> dict:
    """Inputs: client, service and UTC clock. Outputs: single meter reading. Errors: missing or malformed source."""
    if service == "codex":
        return codex(client, now)
    if service == "github_actions":
        return actions(client, now)
    desk = service == "claude"
    item = issue(client, "Claude desk (auto)" if desk else TITLE)
    if not item:
        raise ValueError("issue missing")
    if desk:
        match = re.search(r"Estimated Claude weekly usage:\s*([\d.]+)%", item["body"])
        if not match:
            raise ValueError("estimate missing")
        day = now.astimezone(LOCAL)
        reset = day.replace(hour=13, minute=0, second=0, microsecond=0)
        reset += timedelta(days=(1 - day.weekday()) % 7)
        if reset <= day:
            reset += timedelta(days=7)
        return dict(used=percent(match[1]), window="week", read_at=item["updated_at"],
                    resets_at=reset.astimezone(UTC).isoformat(), state="ok")
    pattern = re.compile(r"\bchatgpt\s+([\d.]+)%", re.I)
    comments = client.pages(f"{ROOT}/issues/{item['number']}/comments")
    comment = newest(c for c in comments if c["user"]["login"] == OWNER
                     and pattern.search(c["body"]))
    return dict(used=percent(pattern.search(comment["body"])[1]),
                read_at=comment["created_at"], state="ok")


def read_all(client: GitHub, now: datetime) -> dict:
    """Inputs: GitHub client and clock. Outputs: service rows keyed by id. Errors: source failures become unknown rows."""
    now = now.astimezone(UTC)
    rows = {}
    for name, spec in SERVICES.items():
        row = rows[name] = dict(lane=spec["lane"], used=None, window=None,
                                resets_at=None, source=spec["source"], read_at=None,
                                state="unknown", reason=spec["note"])
        if spec["reads"] == "none":
            continue
        try:
            result = reading(client, name, now)
            instant(result.setdefault("read_at", now.isoformat()))
            row.update({"reason": "", **result})
        except Exception as error:
            row["reason"] = str(error).splitlines()[0][:100] if str(error) else "unreadable"
    return rows


def usage_out(rows: dict) -> dict:
    """Inputs: service rows. Outputs: blocked lane ids mapped to UTC resets. Errors: missing row fields."""
    return {r["lane"]: r["resets_at"] for r in rows.values()
            if r["lane"] and r["state"] == "out"}


def render(rows: dict, now: datetime, keys: set[str]) -> str:
    """Inputs: rows, refresh time and notice keys. Outputs: issue Markdown. Errors: invalid row shape."""
    labels = ["Codex", "Claude", "ChatGPT", "GitHub Actions", "Copilot", "DeepSeek Kado"]
    lines = []
    order = ["out", "low", "ok", "unknown"]
    for name, label in sorted(zip(SERVICES, labels), key=lambda p: order.index(rows[p[0]]["state"])):
        row = rows[name]
        used = row["used"]
        if isinstance(used, dict):
            detail = " · ".join(f"{k} {v:g}% · resets {local(row['resets'][k])}"
                                for k, v in used.items())
        else:
            amount = f"{used:g}%" if isinstance(used, float) else used or row["reason"]
            detail = f"{amount} · resets {local(row['resets_at'])}"
        lines.append(f"**{label}:** {row['state']} {detail} · read {local(row['read_at'])}")
    lines.extend(["", "Last refresh " + local(now.isoformat()),
                  "<!-- notified: " + " ".join(sorted(keys)) + " -->"])
    return "  \n".join(lines)


def refresh(client: GitHub, now: datetime) -> dict:
    """Inputs: client and clock. Outputs: published usage rows. Errors: issue write failure."""
    item = issue(client, TITLE)
    if not item:
        item = client.request(ROOT + "/issues", "POST", {"title": TITLE, "labels": ["usage-view"]})
    path = f"{ROOT}/issues/{item['number']}"
    rows = read_all(client, now)
    marker = re.search(r"<!-- notified: (.*?) -->", item.get("body") or "")
    keys = set(marker[1].split()) if marker else set()
    row = rows["codex"]
    notices = []
    for name, reset in row.get("resets", {}).items():
        key = name + "/" + reset[:16]
        value = row["used"][name]
        if value >= 80 and key not in keys:
            keys.add(key)
            notices.append(f"{name} {'out' if value >= 100 else 'low'} · resets {local(reset)}")
    client.request(path, "PATCH", {"body": render(rows, now, keys), "state": "open"})
    if notices:
        client.request(path + "/comments", "POST", {"body": f"@{OWNER} Codex " + ", ".join(notices)})
    return rows


if __name__ == "__main__":
    refresh(GitHub(), datetime.now(UTC))

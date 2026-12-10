"use strict";

const DASHBOARD_URL = "/api/mission/dashboard";
const REFRESH_MS = 300000;
const SAVED_DASHBOARD = "mission-dashboard-v2";
const SIX_HOURS = 21600000;
const demo = document.body.dataset.demo === "true" ||
  new URLSearchParams(location.search).get("demo") === "1";
const statusLine = document.querySelector("#status");
const main = document.querySelector("#dashboard");
const nav = document.querySelector("#lane-nav");
const names = {
  waiting: "Waiting for you", builder: "Builder", research: "Research",
  phone: "Phone", folder: "Folder Agent", models: "Local models",
  owner: "Micah", architect: "Claude · architect", pulls: "GitHub PRs"
};
const captions = {
  builder: "ChatGPT / Codex CI", research: "OpenCode",
  folder: "Diagnostics from issue #116", owner: "Recent merges",
  architect: "Recent builder and research queue entries"
};
const sources = {
  waiting: ["apccs", "uclrcde", "Opencode-", "deepseek-phone-bridge", "workflows"],
  builder: ["apccs", "workflows"], research: ["Opencode-"], phone: ["workflows"],
  folder: ["deepseek-phone-bridge"], models: ["workflows", "Opencode-"],
  owner: ["apccs", "Opencode-"], architect: ["apccs", "Opencode-"],
  pulls: ["apccs", "uclrcde", "Opencode-", "deepseek-phone-bridge", "workflows"]
};
const zone = { timeZone: "America/Vancouver" };
const dateTime = new Intl.DateTimeFormat("en-CA", {
  ...zone, month: "short", day: "numeric", hour: "numeric", minute: "2-digit", timeZoneName: "short"
});
const shortTime = new Intl.DateTimeFormat("en-CA", {
  ...zone, month: "numeric", day: "numeric", hour: "numeric", minute: "2-digit"
});
const failure = /^(?:error|failed|failure|checks failed|timed_out|action_required|cancelled|startup_failure|stale)$/i;
const svgNamespace = "http://www.w3.org/2000/svg";

let saved;
let browserOffline = false;
let busy = false;

function element(parent, tag, text, className) {
  const node = document.createElement(tag);
  if (text) node.textContent = text;
  if (className) node.className = className;
  parent.append(node);
  return node;
}

function svg(parent, tag, attributes, text) {
  const node = document.createElementNS(svgNamespace, tag);
  for (const [key, value] of Object.entries(attributes)) node.setAttribute(key, value);
  if (text) node.textContent = text;
  parent.append(node);
  return node;
}

function validTime(value) {
  return typeof value === "string" && Number.isFinite(Date.parse(value));
}

function time(value, format = dateTime) {
  return validTime(value) ? format.format(Date.parse(value)) : "No activity";
}

function age(value, now) {
  if (!validTime(value)) return "Age unavailable";
  const minutes = Math.max(0, Math.floor((now - Date.parse(value)) / 60000));
  if (minutes < 1) return "Just now";
  if (minutes < 60) return minutes + " min ago";
  if (minutes < 1440) return Math.floor(minutes / 60) + " h ago";
  return Math.floor(minutes / 1440) + " d ago";
}

function health(entry, now) {
  if (entry && failure.test(entry.state)) return "error";
  if (entry && validTime(entry.at) && now - Date.parse(entry.at) < SIX_HOURS) return "active";
  return "idle";
}

function allowedPath(path) {
  return /^\/[a-z0-9-]+\/(?:apccs|uclrcde|Opencode-|deepseek-phone-bridge|workflows)\/(?:pull|issues|actions\/runs)\/[1-9]\d*$/i.test(path);
}

function showRow(list, entry, now) {
  const item = element(list, "li");
  const card = element(item, !demo && allowedPath(entry.path) ? "a" : "div", "", "item");
  if (card.tagName === "A") card.href = "https://github.com" + entry.path;
  element(card, "span", entry.repo + " · " + entry.state, "item-meta");
  element(card, "strong", entry.title);
  const stamp = element(card, "span", age(entry.created_at, now) + " · " + time(entry.at), "item-meta");
  if (validTime(entry.at)) stamp.title = entry.at;
  for (const detail of entry.details || []) {
    if (detail.trim()) element(card, "span", detail, "item-detail");
  }
}

function section(parent, id, heading, state) {
  const block = element(parent, "section", "", "lane");
  block.id = id;
  const title = element(block, "h2");
  if (state) {
    const dot = element(title, "span", "", "dot " + state);
    dot.setAttribute("aria-label", state);
    dot.setAttribute("role", "img");
  }
  title.append(document.createTextNode(heading));
  return block;
}

function drawLane(parent, data, id, now) {
  const block = section(parent, id, names[id], health(data.activity[id], now));
  if (captions[id]) element(block, "p", captions[id], "muted");
  const signIn = sources[id].filter(repo => data.sources[repo]?.status === "sign-in required");
  const unavailable = sources[id].filter(repo => data.sources[repo]?.status === "access unavailable");
  if (signIn.length) element(block, "p", "GitHub sign-in needed · " + signIn.join(", "), "notice");
  if (unavailable.length) element(block, "p", "GitHub access unavailable · " + unavailable.join(", "), "notice");
  const runProblem = data.sources.workflows?.run_problem;
  if (id === "builder" && runProblem) element(block, "p", "Codex CI runs · " + runProblem, "notice");
  const entries = data.lanes[id] || [];
  if (!entries.length) {
    element(block, "p", id === "waiting" ? "No items in the available data." : "No activity in the available data.", "muted");
    return;
  }
  const list = element(block, "ul", "", "items");
  for (const entry of entries) showRow(list, entry, now);
}

function drawFlow(data, now) {
  const block = section(main, "flow", "Flow");
  element(block, "p", "Green · active in the last 6 h   |   Red · latest item failed   |   Grey · idle", "muted");
  const chart = svg(block, "svg", { viewBox: "0 0 360 540", class: "flow-chart",
    "aria-label": "Agent flow, with links to each lane" });
  const defs = svg(chart, "defs", {});
  const arrow = svg(defs, "marker", { id: "arrow", viewBox: "0 0 10 10", refX: 9, refY: 5,
    markerWidth: 6, markerHeight: 6, orient: "auto-start-reverse" });
  svg(arrow, "path", { d: "M 0 0 L 10 5 L 0 10 z" });
  const nodes = {
    owner: [180, 8], architect: [180, 95], builder: [90, 182], research: [270, 182],
    pulls: [180, 269], phone: [180, 356], folder: [90, 443], models: [270, 443]
  };
  const edges = [["owner", "architect"], ["architect", "builder"], ["architect", "research"],
    ["builder", "pulls"], ["research", "pulls"], ["pulls", "phone"],
    ["phone", "folder"], ["phone", "models"]];
  for (const [from, to] of edges) {
    const [x1, y1] = nodes[from];
    const [x2, y2] = nodes[to];
    svg(chart, "line", { x1, y1: y1 + 68, x2, y2: y2 - 3, "marker-end": "url(#arrow)" });
  }
  for (const [id, [x, y]] of Object.entries(nodes)) {
    const entry = data.activity[id];
    const state = health(entry, now);
    const label = { builder: "ChatGPT builder", research: "OpenCode research", phone: "Phone runner" }[id] || names[id];
    const stamp = time(entry?.at, shortTime);
    const link = svg(chart, "a", { href: "#" + id, "aria-label": label + ", " + state + ", " + stamp });
    svg(link, "rect", { x: x - 84, y, width: 168, height: 68, rx: 12 });
    svg(link, "text", { x, y: y + 28, "text-anchor": "middle", class: "flow-title" }, label);
    svg(link, "circle", { cx: x - 66, cy: y + 49, r: 5, class: "dot " + state });
    svg(link, "text", { x: x + 6, y: y + 54, "text-anchor": "middle" }, stamp);
  }
}

function render(data) {
  main.replaceChildren();
  const now = demo ? Date.parse(data.as_of) : Date.now();
  const sourceList = Object.values(data.sources);
  const offline = browserOffline || sourceList.some(source => source.status === "offline" || source.run_problem === "offline");
  const freshness = validTime(data.as_of) && now - Date.parse(data.as_of) >= REFRESH_MS;
  const summary = [demo ? "DEMO DATA" : offline ? "Offline · showing saved data" : "GitHub activity"];
  if (data.access === "public") summary.push("Public repositories only");
  if (freshness) summary.push("Stale");
  summary.push(data.as_of ? "As of " + time(data.as_of) : "No saved data");
  statusLine.textContent = summary.join(" · ");
  drawLane(main, data, "waiting", now);
  const grid = element(main, "div", "", "lane-grid");
  for (const id of ["builder", "research", "phone", "folder", "models"]) drawLane(grid, data, id, now);
  drawFlow(data, now);
  const flowLanes = element(main, "div", "", "lane-grid");
  for (const id of ["owner", "architect", "pulls"]) drawLane(flowLanes, data, id, now);
}

function restoreDashboard() {
  try {
    const snapshot = JSON.parse(localStorage.getItem(SAVED_DASHBOARD));
    if (snapshot?.as_of && snapshot.lanes && snapshot.sources && snapshot.activity) return snapshot;
  } catch {
    // An unavailable browser store does not prevent a live refresh.
  }
}

async function refresh(force = false) {
  if (busy) return;
  busy = true;
  refreshButton.disabled = true;
  try {
    const response = await fetch(DASHBOARD_URL + (force ? "?refresh=1" : ""));
    if (!response.ok) throw new Error("Dashboard unavailable");
    const snapshot = await response.json();
    if (!snapshot.lanes || !snapshot.sources || !snapshot.activity) throw new Error("Dashboard unavailable");
    browserOffline = response.headers.get("X-Mission-Offline") === "1";
    saved = snapshot;
    try {
      if (snapshot.as_of) localStorage.setItem(SAVED_DASHBOARD, JSON.stringify(snapshot));
      else localStorage.removeItem(SAVED_DASHBOARD);
    } catch {
      // The server cache and service worker can still provide data.
    }
  } catch {
    browserOffline = true;
    if (!saved) saved = restoreDashboard();
  } finally {
    busy = false;
    refreshButton.disabled = false;
  }
  if (saved) render(saved);
  else statusLine.textContent = "Offline · no saved dashboard yet";
}

function fixture() {
  const as_of = "2026-12-10T21:45:00Z";
  const recent = "2026-12-10T20:45:00Z";
  const earlier = "2026-12-10T09:20:00Z";
  const row = (repo, title, state, at = recent, details = []) => ({
    repo, title, state, at, created_at: at, details
  });
  const review = row("apccs", "Improve the dashboard layout", "Checks passed");
  const research = row("Opencode-", "Compare laptop benchmark runs", "Open");
  const waiting = row("workflows", "Confirm the next phone benchmark", "Waiting for you", recent,
    ["Waiting on the Owner to confirm the test window."]);
  const lanes = {
    waiting: [review, waiting],
    builder: [row("workflows", "Codex CI run #54", "failure"),
      row("apccs", "Show the phone lanes", "PR opened", earlier),
      row("apccs", "Add benchmark examples", "Queued", earlier)],
    research: [research, row("Opencode-", "Record benchmark conditions", "Checks pending", earlier)],
    phone: [waiting, row("workflows", "Run Qwen4 on the phone", "Closed", earlier,
      ["Result · Qwen4 completed a 64-token sample."])],
    folder: [row("deepseek-phone-bridge", "Folder Agent diagnostics", "Reported", recent,
      ["app_version · 2.4.0-demo", "provider · Local", "model_pick · qwen4",
        "model_label · Qwen4 local", "Runner connected", "Model selected", "Sample completed"])],
    models: [row("Opencode-", "Laptop Qwen4 bench", "Closed", recent,
      ["Sample · 21 tokens/s"]), row("workflows", "Phone Qwen4 bench", "Closed", earlier,
      ["Sample · 9 tokens/s"])],
    owner: [row("apccs", "Merge status cards", "Merged", earlier)],
    architect: [row("apccs", "File dashboard work", "Filed", earlier)],
    pulls: [review]
  };
  const activity = Object.fromEntries(Object.entries(lanes).map(([key, entries]) => [key, entries[0]]));
  return { as_of, access: "demo", sources: {}, lanes, activity };
}

for (const id of ["waiting", "builder", "research", "phone", "models", "flow"]) {
  const link = element(nav, "a", id === "flow" ? "Flow" : names[id]);
  link.href = "#" + id;
}
let refreshButton;
if (demo) {
  document.body.dataset.demo = "true";
  render(fixture());
} else {
  refreshButton = element(nav, "button", "Refresh");
  refreshButton.type = "button";
  refreshButton.addEventListener("click", () => refresh(true));
  if ("serviceWorker" in navigator) navigator.serviceWorker.register("sw.js").catch(() => {});
  saved = restoreDashboard();
  if (saved) {
    browserOffline = true;
    render(saved);
  }
  refresh();
  setInterval(refresh, REFRESH_MS);
}

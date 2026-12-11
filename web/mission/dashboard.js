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

// The screens API keeps session credentials separate from dashboard data.
const screenProjects = ["apccs", "uclrcde", "Opencode-", "deepseek-phone-bridge", "workflows",
  "omniguide", "corolla-obd"];
const screenSnapshots = new Map();
const screenStatus = document.createElement("p");
screenStatus.setAttribute("role", "status");
const projectLabel = element(nav, "label", "Project", "screen-field");
const projectSelect = element(projectLabel, "select");
for (const repo of ["", ...screenProjects]) {
  element(projectSelect, "option", repo || "All projects").value = repo;
}
for (const [id, title] of [["approvals", "Approvals"], ["logs", "Log viewer"], ["projects", "Projects"]]) {
  element(nav, "a", title).href = "#" + id;
}
let screenRequest = 0;
let sessionToken;
let logMode = "Summary";
let logSearch = "";
let activeScreenData;
const confirmation = element(document.body, "dialog", "", "approval-sheet");
confirmation.setAttribute("aria-labelledby", "confirmation-title");
projectSelect.addEventListener("change", () => refresh());
if (demo) refresh();

async function refresh(force = false) {
  // The existing dashboard bootstrap runs before the screen controls are initialized.
  await Promise.resolve();
  const serial = ++screenRequest;
  const project = projectSelect.value;
  if (demo) {
    renderScreens(demoScreens(project));
    return;
  }
  const key = "mission-screens:" + project;
  if (activeScreenData?.project !== project) {
    main.replaceChildren();
    statusLine.textContent = "Loading " + (project || "all projects") + "…";
  }
  try {
    const query = new URLSearchParams({ project });
    if (force) query.set("refresh", "1");
    const response = await fetch("/api/mission/screens?" + query, { cache: "no-store" });
    if (!response.ok) throw new Error("Screens unavailable");
    const data = await response.json();
    screenSnapshots.set(project, data);
    try {
      localStorage.setItem(key, JSON.stringify(data));
    } catch {
      // Screen data is still available in memory.
    }
    if (serial === screenRequest) renderScreens(data);
  } catch {
    if (serial !== screenRequest) return;
    let data = screenSnapshots.get(project);
    try {
      data ||= JSON.parse(localStorage.getItem(key));
    } catch {
      // The browser can disable local storage.
    }
    if (data?.lanes) renderScreens(data, true);
    else statusLine.textContent = "Offline · no saved project data";
  }
}

function render(data) {
  // Old cached snapshots are handled by the screens bootstrap.
  if (data.projects) renderScreens(data);
}

function cardButton(parent, label, callback) {
  const button = element(parent, "button", label);
  button.type = "button";
  button.addEventListener("click", callback);
  return button;
}

function drawApprovals(data, now, offline) {
  const block = section(main, "approvals", "Approvals");
  block.id = "approvals";
  const waiting = element(block, "h3", "Waiting for you");
  waiting.id = "waiting";
  const list = element(block, "ul", "", "items");
  if (!data.lanes.waiting.length) element(block, "p", "No items in the available data.", "muted");
  for (const entry of data.lanes.waiting) {
    if (entry.pull_status) {
      showRow(list, { ...entry, state: entry.pull_status }, now);
      continue;
    }
    if (!entry.builder) {
      showRow(list, entry, now);
      continue;
    }
    const item = element(element(list, "li"), "article", "", "item");
    element(item, "span", entry.repo + " · #" + entry.number, "item-meta");
    element(item, "strong", entry.title);
    const changed = Number.isInteger(entry.changed_files) ? entry.changed_files + " files changed" : "File count unavailable";
    element(item, "span", [entry.builder, changed, entry.state, entry.held ? "Held" : ""].filter(Boolean).join(" · "), "item-meta");
    if (entry.review) element(item, "span", "you review this one", "review-badge");
    const actions = element(item, "div", "", "screen-actions");
    if (demo) {
      cardButton(actions, "Open", () => { screenStatus.textContent = "Demo pull request #" + entry.number; });
    } else if (allowedPath(entry.path)) {
      element(actions, "a", "Open").href = "https://github.com" + entry.path;
    }
    for (const [label, action] of [["Merge", "merge"], ["Hold", "hold"]]) {
      const button = cardButton(actions, label, () => confirmApproval(entry, action, label));
      button.disabled = offline || !entry.head || (action === "hold" && entry.held) ||
        (action === "merge" && ["Checks failed", "Checks unavailable"].includes(entry.state));
    }
  }
}

function confirmApproval(entry, action, label) {
  confirmation.replaceChildren();
  const heading = element(confirmation, "h2", label + " pull request?");
  heading.id = "confirmation-title";
  element(confirmation, "p", entry.repo + " · #" + entry.number);
  element(confirmation, "p", entry.title);
  element(confirmation, "p", entry.state);
  if (entry.review) element(confirmation, "p", "you review this one", "review-badge");
  const feedback = element(confirmation, "p");
  feedback.setAttribute("role", "status");
  const actions = element(confirmation, "div", "", "screen-actions");
  const cancel = cardButton(actions, "Cancel", () => confirmation.close());
  const submit = cardButton(actions, label, async () => {
    submit.disabled = true;
    cancel.disabled = true;
    feedback.textContent = demo ? "Simulating…" : "Sending to GitHub…";
    let outcome = action === "merge" ? "Merged" : "Held";
    try {
      if (demo) {
        actInDemo(entry, action);
      } else {
        if (!sessionToken) {
          const session = await fetch("/api/mission/session", { cache: "no-store" });
          if (!session.ok) throw new Error("Open Mission Control on the phone to continue.");
          sessionToken = (await session.json()).token;
        }
        const response = await fetch("/api/mission/approval", {
          method: "POST",
          headers: { "Content-Type": "application/json", "X-Mission-Session": sessionToken },
          body: JSON.stringify({ action, repo: entry.repo, pr: entry.number, head: entry.head })
        });
        const result = await response.json();
        if (response.status === 403) sessionToken = undefined;
        if (!response.ok) throw new Error(result.result || result.reason || "GitHub action failed");
        outcome = result.result;
      }
      confirmation.close();
      screenStatus.textContent = (demo ? "Demo · " : "") + outcome +
        " " + entry.repo + " #" + entry.number;
      refresh(!demo);
    } catch (error) {
      feedback.textContent = error.message;
      cancel.disabled = false;
      submit.disabled = false;
    }
  });
  confirmation.showModal();
  cancel.focus();
}

confirmation.addEventListener("cancel", event => {
  if (confirmation.querySelector("button:disabled")) event.preventDefault();
});

function drawProjects(data, now) {
  const block = section(main, "projects", "Projects");
  for (const repo of data.project ? [data.project] : screenProjects) {
    const project = data.projects[repo] || {};
    const group = element(block, "details", "", "project-detail");
    group.open = repo === data.project;
    element(group, "summary", repo + " · " + (project.open_count == null ? "PR count unavailable" : project.open_count + " open PRs"));
    const merged = project.merged || [];
    if (!merged.length) element(group, "p", project.merged ? "No merged PRs" : "Merge history unavailable", "muted");
    const list = element(group, "ul", "", "items");
    for (const entry of merged) showRow(list, entry, now);
  }
}

function drawLogs(data) {
  const block = section(main, "logs", "Log viewer");
  const controls = element(block, "div", "", "log-controls");
  const view = element(element(controls, "label", "View", "screen-field"), "select");
  for (const mode of ["Summary", "Full", "Milestones", "Chronological"]) element(view, "option", mode);
  view.value = logMode;
  const search = element(element(controls, "label", "Search logs", "screen-field"), "input");
  search.type = "search";
  search.value = logSearch;
  for (const [source, available] of Object.entries(data.log_sources || {})) {
    if (!available) element(block, "p", source + " log unavailable", "notice");
  }
  const results = element(block, "ul", "", "items");
  function update() {
    logMode = view.value;
    logSearch = search.value;
    const needle = logSearch.trim().toLowerCase();
    let rows = data.logs.filter(entry => (logMode !== "Milestones" || entry.milestone) &&
      [entry.repo, entry.title, entry.source, entry.state, time(entry.at), ...(entry.details || [])]
        .join(" ").toLowerCase().includes(needle));
    if (logMode === "Summary") rows = rows.slice(0, 20);
    if (logMode === "Chronological") rows.reverse();
    results.replaceChildren();
    if (!rows.length) element(results, "li", "No matching entries.", "muted");
    for (const entry of rows) {
      const item = element(element(results, "li"), "article", "", "item");
      element(item, "span", [time(entry.at), entry.repo, entry.source].join(" · "), "item-meta");
      const title = element(item, !demo && allowedPath(entry.path) ? "a" : "strong", entry.title);
      if (title.tagName === "A") title.href = "https://github.com" + entry.path;
      element(item, "span", entry.state, "item-meta");
      if (logMode !== "Summary") {
        for (const detail of entry.details || []) element(item, "span", detail, "item-detail log-detail");
      }
    }
  }
  view.addEventListener("change", update);
  search.addEventListener("input", update);
  update();
}

function allowedPath(path) {
  return /^\/[a-z0-9-]+\/(?:apccs|uclrcde|Opencode-|deepseek-phone-bridge|workflows|omniguide|corolla-obd)\/(?:pull|issues|actions\/runs)\/[1-9]\d*$/i.test(path);
}

function renderScreens(data, offline = false) {
  activeScreenData = data;
  main.replaceChildren(screenStatus);
  const now = demo ? Date.parse(data.as_of) : Date.now();
  const notices = Object.entries(data.sources).filter(([, source]) => source.status !== "live");
  statusLine.textContent = [demo ? "DEMO DATA" : offline ? "Offline · saved data" : "GitHub activity",
    data.project || "All projects", data.as_of ? "As of " + time(data.as_of) : "No saved data"].join(" · ");
  if (notices.length) {
    element(main, "p", notices.map(([repo, source]) => repo + " · " + source.status).join(" | "), "notice");
  }
  drawApprovals(data, now, offline);
  drawLogs(data);
  drawProjects(data, now);
  const grid = element(main, "div", "", "lane-grid");
  for (const id of ["builder", "research", "phone", "folder", "models"]) drawLane(grid, data, id, now);
  drawFlow(data, now);
  const flowLanes = element(main, "div", "", "lane-grid");
  for (const id of ["owner", "architect", "pulls"]) drawLane(flowLanes, data, id, now);
}

let demoData;

function demoScreens(project) {
  if (!demoData) {
    const data = fixture();
    const [review] = data.lanes.waiting;
    Object.assign(review, { number: 42, builder: "ChatGPT", changed_files: 3, review: true, head: "a".repeat(40) });
    const failed = { ...review, repo: "Opencode-", number: 17, builder: "OpenCode",
      title: "Update the benchmark runner", state: "Checks failed", review: false };
    data.lanes.waiting.push(failed);
    const merge = data.lanes.owner[0];
    data.lanes.waiting.push(
      { ...merge, number: 40, title: "Refresh the job status display", pull_status: "merged ✓ (pulled)" },
      { ...merge, number: 41, title: "Update the phone benchmark", pull_status: "merged, not pulled yet" }
    );
    data.projects = Object.fromEntries(screenProjects.map(repo => [repo, {
      open_count: data.lanes.waiting.filter(entry => entry.repo === repo && entry.builder).length,
      merged: repo === merge.repo ? [merge] : []
    }]));
    data.logs = [
      { ...review, title: "Hold #41", source: "Action", state: "Held" },
      { ...review, repo: "Opencode-", title: "Termux access #24", source: "Termux", state: "finished",
        details: ["exit_code · 0"] },
      { ...data.lanes.phone[1], source: "Phone job" },
      { ...merge, source: "Merge", milestone: true },
      { ...review, repo: "deepseek-phone-bridge", title: "Build Android APK", source: "Workflow run",
        state: "success", milestone: true },
      { ...merge, repo: "omniguide", title: "Demo release", source: "Release", state: "Published", milestone: true }
    ];
    demoData = data;
  }
  const matches = entry => !project || entry.repo === project;
  const lanes = Object.fromEntries(Object.entries(demoData.lanes).map(([key, rows]) => [key, rows.filter(matches)]));
  return { ...demoData, project, lanes, logs: demoData.logs.filter(matches).sort((a, b) => Date.parse(b.at) - Date.parse(a.at)),
    activity: Object.fromEntries(Object.entries(lanes).map(([key, rows]) => [key, rows[0]])) };
}

function actInDemo(entry, action) {
  const at = demoData.as_of;
  demoData.logs.unshift({ ...entry, at, title: (action === "merge" ? "Merge" : "Hold") + " #" + entry.number,
    state: action === "merge" ? "Merged" : "Held", source: "Action", milestone: action === "merge" });
  if (action === "hold") {
    entry.held = true;
    return;
  }
  demoData.lanes.waiting = demoData.lanes.waiting.map(item => item === entry
    ? { ...entry, at, state: "Merged", pull_status: "merged, not pulled yet" } : item);
  const project = demoData.projects[entry.repo];
  project.open_count -= 1;
  project.merged.unshift({ ...entry, at, state: "Merged" });
}

const botsTab = element(nav, "a", "Bots");
botsTab.href = "#bots";
const botsEndpoint = "/api/mission/bots";
const laneTitles = { codex: "Codex CI", opencode: "OpenCode", muse: "Muse" };
let botsSnapshot;
let botsOffline = false;
let botsMessage = "";
let botsInFlight = false;
let selectedKind = "code";
let routeReason = "";
let museDraft = "";
let museTaskKind = "research";

function demoBots() {
  const workers = [
    ["codex", "ChatGPT via Codex CI", "plan", "ready", "codex"],
    ["opencode", "OpenCode", "free", "ready", "opencode"],
    ["nvidia", "NVIDIA", "free", "ready"], ["groq", "Groq", "free", "busy"],
    ["qwen-phone", "Local Qwen4 on the phone", "free", "ready"],
    ["qwen-laptop", "Local Qwen4 on the laptop", "free", "ready"],
    ["muse", "Muse", "plan", "ready", "muse"],
    ["qwen-web", "Qwen web through Folder Agent", "free", "ready"],
    ["deepseek", "DeepSeek web", "free", "blocked"],
    ["claude", "Claude", "plan", "ready"]
  ].map(([id, name, cost, status, lane]) => ({
    id, name, cost, status, lane, kinds: ["research", "chat"],
    last_used: id === "codex" ? "2026-12-10T18:00:00Z" : null,
    blocked_until: id === "deepseek" ? "2026-12-16T21:13:00-08:00" : null
  }));
  return {
    workers, depths: { codex: 2, opencode: 1, muse: 1 }, problems: {},
    code_decisions: 9, decisions: 10,
    suggestions: [
      { worker: "codex", lane: "codex", task: { number: 42, title: "Check the panel layout" } },
      { worker: "opencode", lane: "opencode", task: { number: 17, title: "Group sample research notes" } },
      { worker: "muse", lane: "muse", task: { number: 1, title: "Review the example report" } }
    ],
    failures: [
      { title: "Sample workflow", repo: "workflows", cause: "tests",
        fix: "Open the failing test output, fix the first failure, and rerun the tests." },
      { title: "Sample phone job", repo: "Opencode-", cause: "termux_off",
        fix: "Turn on Bots can use Termux, then retry the phone job." }
    ]
  };
}

const failureNames = {
  usage: "Usage limit", sign_in: "Sign-in expired", tests: "Tests failed", timeout: "Timeout",
  termux_off: "Termux access is off", network: "Network", unknown: "Needs diagnosis"
};

function drawBotFailures(parent, data) {
  for (const failure of data.failures) {
    const card = element(parent, "article", "", "item");
    element(card, "strong", failure.title + " · " + failureNames[failure.cause]);
    element(card, "span", [failure.repo, failure.at && time(failure.at)].filter(Boolean).join(" · "), "item-meta");
    element(card, "p", failure.fix, "item-detail");
  }
}

async function postBotAction(path, body) {
  if (!sessionToken) {
    const session = await fetch("/api/mission/session", { cache: "no-store" });
    if (!session.ok) throw new Error("Open Mission Control on the phone to continue.");
    sessionToken = (await session.json()).token;
  }
  const response = await fetch(botsEndpoint + path, {
    method: "POST",
    headers: { "Content-Type": "application/json", "X-Mission-Session": sessionToken },
    body: JSON.stringify(body)
  });
  const data = await response.json();
  if (response.status === 403) sessionToken = undefined;
  if (!response.ok) throw new Error(data.result || data.reason || "Bots action failed");
  return data;
}

function drawBots(data) {
  main.replaceChildren();
  statusLine.textContent = demo ? "DEMO DATA" : botsOffline ? "Offline · saved Bots data" : "Bots";
  const page = section(main, "bots", "Bots");
  botsTab.setAttribute("aria-current", "page");
  const message = element(page, "p", botsMessage);
  message.setAttribute("role", "status");
  if (!data) {
    element(page, "p", botsOffline ? "Bots data unavailable." : "Loading Bots…");
    return;
  }

  element(page, "h3", "Route ladder");
  element(page, "p", "Local → Free cloud → Plan");
  const percent = data.decisions ? Math.round(100 * data.code_decisions / data.decisions) + "%" : "—";
  element(page, "p", percent + " routed by code (" + data.code_decisions + " of " + data.decisions + ") · 90% target");
  const routeLabel = element(page, "label", "Task kind ", "screen-field");
  const kind = element(routeLabel, "select");
  for (const option of ["code", "research", "test", "chat"]) {
    element(kind, "option", option).value = option;
  }
  kind.value = selectedKind;
  kind.addEventListener("change", () => { selectedKind = kind.value; });
  const choose = cardButton(page, "Choose route", async () => {
    choose.disabled = true;
    try {
      const result = demo ? { reason: "Local Qwen4 on the laptop is ready for " + selectedKind + " on the local route.",
        code_decisions: data.code_decisions + 1, decisions: data.decisions + 1 }
        : await postBotAction("/route", { kind: selectedKind });
      Object.assign(botsSnapshot, { code_decisions: result.code_decisions, decisions: result.decisions });
      routeReason = result.reason;
    } catch (error) {
      routeReason = error.message;
    }
    if (location.hash === "#bots") drawBots(botsSnapshot);
  });
  choose.disabled = botsOffline;
  const reason = element(page, "p", routeReason);
  reason.setAttribute("role", "status");

  element(page, "h3", "Queue capacity");
  for (const [lane, title] of Object.entries(laneTitles)) {
    const depth = data.depths[lane];
    element(page, "p", title + " · " + (depth == null ? "Unavailable" : depth + " queued"));
  }
  for (const problem of Object.values(data.problems)) element(page, "p", problem, "notice");
  for (const suggestion of data.suggestions) {
    const worker = data.workers.find(worker => worker.id === suggestion.worker);
    const task = suggestion.task;
    const card = element(page, "article", "", "item");
    element(card, "strong", worker.name);
    element(card, "p", task ? "#" + task.number + " · " + task.title : "No available task");
    if (task && suggestion.lane === "codex") {
      const start = cardButton(card, "Start", async () => {
        if (botsInFlight) return;
        botsInFlight = true;
        start.disabled = true;
        try {
          if (demo) {
            suggestion.task = null;
            data.depths.codex--;
            botsMessage = "Demo · Codex workflow dispatch simulated";
          } else {
            const result = await postBotAction("/start", { worker: "codex", number: task.number });
            suggestion.task = null;
            botsMessage = result.result;
          }
        } catch (error) {
          botsMessage = error.message;
        } finally {
          botsInFlight = false;
          if (location.hash === "#bots") drawBots(botsSnapshot);
        }
      });
      start.disabled = botsOffline || botsInFlight || Boolean(data.problems.runs);
    }
  }

  const museLabel = element(page, "label", "Paste a Muse card", "screen-field");
  const museCard = element(museLabel, "textarea");
  museCard.maxLength = 500;
  museCard.value = museDraft;
  museCard.addEventListener("input", () => { museDraft = museCard.value; });
  const museKind = element(element(page, "label", "Muse task kind ", "screen-field"), "select");
  for (const option of ["research", "test", "code", "chat"]) {
    element(museKind, "option", option).value = option;
  }
  museKind.value = museTaskKind;
  museKind.addEventListener("change", () => { museTaskKind = museKind.value; });
  const saveCard = cardButton(page, "Queue Muse card", async () => {
    const title = museCard.value.trim();
    if (!title) {
      message.textContent = "Enter a Muse card.";
      museCard.focus();
      return;
    }
    saveCard.disabled = true;
    try {
      if (demo) {
        const suggestion = data.suggestions.find(item => item.lane === "muse");
        suggestion.task ||= { number: data.depths.muse + 1, title };
        data.depths.muse++;
        botsMessage = "Demo · Muse card queued";
      } else {
        botsMessage = (await postBotAction("/muse", { title, kind: museKind.value })).result;
      }
      museDraft = "";
      refreshBots();
    } catch (error) {
      message.textContent = error.message;
      saveCard.disabled = false;
    }
  });
  saveCard.disabled = botsOffline;

  element(page, "h3", "Workers");
  const grid = element(page, "div", "", "lane-grid");
  for (const worker of data.workers) {
    const card = element(grid, "article", "", "item");
    element(card, "strong", worker.name);
    let availability = worker.status;
    if (worker.status === "out") {
      availability += worker.out_until ? " until " + time(worker.out_until)
        : worker.reset_hint ? " · resets " + worker.reset_hint : " · reset unknown";
    }
    if (worker.status === "blocked" && worker.blocked_until) availability += " until " + time(worker.blocked_until);
    element(card, "p", [worker.cost, availability, worker.kinds.join(", ")].join(" · "));
    element(card, "span", "Last used · " + (worker.last_used ? time(worker.last_used) : "Unknown"), "item-meta");
    const role = { deepseek: "Manual only", claude: "Architecture only", muse: "Manual cards",
      "qwen-web": "Real jobs only" }[worker.id];
    if (role) element(card, "span", role, "item-meta");
  }
  element(page, "h3", "Waiting for you");
  if (data.failures.length) drawBotFailures(page, data);
  else element(page, "p", "No recent failures to review.");
}

async function refreshBots(force = false) {
  if (demo) {
    botsSnapshot ||= demoBots();
  } else {
    try {
      const response = await fetch(botsEndpoint + (force ? "?refresh=1" : ""), { cache: "no-store" });
      if (!response.ok) throw new Error("Bots unavailable");
      botsSnapshot = await response.json();
      botsOffline = false;
    } catch {
      botsOffline = true;
    }
  }
  if (location.hash === "#bots") drawBots(botsSnapshot);
  else if (botsSnapshot?.failures.length) {
    const waiting = document.querySelector("#waiting")?.parentElement;
    if (waiting) {
      waiting.querySelector(".bot-failures")?.remove();
      const cards = element(waiting, "div", "", "bot-failures");
      drawBotFailures(cards, { failures: botsSnapshot.failures.filter(
        failure => !projectSelect.value || failure.repo === projectSelect.value) });
    }
  }
}

const renderBatchOneScreens = renderScreens;
renderScreens = function (data, offline = false) {
  if (location.hash === "#bots") {
    activeScreenData = data;
    drawBots(botsSnapshot);
  } else {
    botsTab.removeAttribute("aria-current");
    renderBatchOneScreens(data, offline);
  }
  refreshBots();
};

window.addEventListener("hashchange", () => {
  if (location.hash === "#bots") {
    drawBots(botsSnapshot);
    refreshBots();
  } else if (activeScreenData) {
    renderScreens(activeScreenData, browserOffline);
    document.getElementById(location.hash.slice(1))?.scrollIntoView();
  }
});
refreshButton?.addEventListener("click", () => {
  if (location.hash === "#bots") refreshBots(true);
});

if (location.hash === "#bots") {
  drawBots(botsSnapshot);
  refreshBots();
}

const fixitTab = element(nav, "a", "Fix-it");
fixitTab.href = "#fix-it";
let fixitData;
let fixitLoading;

function fixitDemo() {
  const at = new Date().toISOString();
  return {
    day: at.slice(0, 10),
    as_of: at,
    totals: { codex: { used: 5300, cap: 100000, unit: "tokens" },
      opencode: { used: 7, cap: 60, unit: "minutes" } },
    sources: { "deepseek-phone-bridge": "not checked" },
    failures: [
      { repo: "apccs", workflow: "Tests", job: "Python", class: "test-failure",
        action: "fix task", result: "Queued fix for test_example", next: "Review the queued fix",
        at, cost: null, lane: "codex", count: 1 },
      { repo: "Opencode-", workflow: "OpenCode", job: "Build", class: "transient",
        action: "rerun", result: "Failed-jobs rerun requested", next: "Check the rerun",
        at, cost: 7, lane: "opencode", count: 2 }
    ]
  };
}

function drawFixit() {
  main.replaceChildren();
  botsTab.removeAttribute("aria-current");
  fixitTab.setAttribute("aria-current", "page");
  statusLine.textContent = demo ? "DEMO DATA" : "Fix-it";
  const page = section(main, "fix-it", "Fix-it");
  if (!fixitData) {
    element(page, "p", "Loading Fix-it…");
    return;
  }
  if (fixitData.problem) element(page, "p", fixitData.problem, "notice");
  if (!fixitData.totals) return;
  element(page, "h3", "Lane totals · " + fixitData.day + " UTC");
  const totals = element(page, "ul");
  for (const [lane, amount] of Object.entries(fixitData.totals)) {
    const cap = amount.cap == null ? "" : " / " + amount.cap;
    element(totals, "li", lane + " · " + amount.used + cap + " " + amount.unit);
  }
  for (const [repo, state] of Object.entries(fixitData.sources)) {
    if (state !== "checked") element(page, "p", repo + " · " + state, "notice");
  }
  element(page, "h3", "Recent failures");
  if (!fixitData.failures.length) element(page, "p", "No recent failures.");
  for (const failure of fixitData.failures) {
    const card = element(page, "article", "", "item");
    element(card, "h4", [failure.repo, failure.workflow, failure.job].filter(Boolean).join(" · "));
    element(card, "p", [failure.class, failure.action, time(failure.at),
      failure.count ? failure.count + " seen" : ""].filter(Boolean).join(" · "), "item-meta");
    element(card, "p", failure.next);
    element(card, "p", failure.cost == null ? "Cost unavailable" :
      "Cost · " + failure.cost + " " + (fixitData.totals[failure.lane]?.unit || ""));
    for (const [value, label] of [[failure.url, "Open failed run"], [failure.result, "Open result"]]) {
      if (typeof value === "string" && /^https:\/\/github\.com\//i.test(value)) {
        element(card, "a", label).href = value;
      } else if (label === "Open result" && value) element(card, "p", value);
    }
    if (failure.logs) element(card, "pre", failure.logs);
  }
}

async function refreshFixit() {
  if (location.hash !== "#fix-it" || fixitLoading) return;
  fixitLoading = true;
  try {
    if (demo) fixitData = fixitDemo();
    else {
      const response = await fetch("/api/mission/fixit", { cache: "no-store" });
      if (!response.ok) throw new Error("Fix-it unavailable");
      fixitData = await response.json();
    }
  } catch {
    fixitData = { ...fixitData, problem: "Fix-it is temporarily unavailable." };
  } finally {
    fixitLoading = false;
    if (location.hash === "#fix-it") drawFixit();
  }
}

const renderBeforeFixit = renderScreens;
renderScreens = function (data, offline = false) {
  if (location.hash === "#fix-it") {
    activeScreenData = data;
    drawFixit();
    refreshFixit();
  } else {
    fixitTab.removeAttribute("aria-current");
    renderBeforeFixit(data, offline);
  }
};

window.addEventListener("hashchange", () => {
  if (location.hash === "#fix-it") {
    drawFixit();
    refreshFixit();
  } else fixitTab.removeAttribute("aria-current");
});
refreshButton?.addEventListener("click", refreshFixit);
if (location.hash === "#fix-it") {
  drawFixit();
  refreshFixit();
}

const conductorPath = "/api/mission/conductor";
const conductorTab = element(nav, "a", "Conductor");
conductorTab.href = "#conductor";
let conductorLoading = false;
let conductorData;
let conductorProblem;

function drawConductor() {
  if (location.hash !== "#conductor") return;
  main.replaceChildren();
  statusLine.textContent = demo ? "DEMO DATA" : "Conductor";
  conductorTab.setAttribute("aria-current", "page");
  const page = section(main, "conductor", "Conductor");
  if (conductorProblem) element(page, "p", conductorProblem, "notice");
  if (!conductorData) {
    if (!conductorProblem) element(page, "p", demo ? "Conductor uses live build data." : "Loading Conductor…");
    return;
  }
  const data = conductorData;
  if (data.milestone) element(page, "h3", data.milestone.goal);
  if (data.next_task) element(page, "p", "Next task · #" + data.next_task.number + " " + data.next_task.title);
  element(page, "p", data.paused ? "Paused by STOP" : data.message || "Waiting for the first tick.");
  if (data.wake) element(page, "p", "Waiting until " + time(data.wake));
  const lanes = element(page, "ul");
  const names = { codex: "Codex", opencode: "OpenCode", phone: "Phone", muse: "Muse" };
  for (const [name, state] of Object.entries(data.lanes || {})) {
    const row = element(lanes, "li", (names[name] || name) + " · " + state.state +
      (state.reset ? " until " + time(state.reset) : "") + (state.manual ? " (manual)" : ""));
    for (const [provider, status] of Object.entries(state.providers || {})) {
      element(row, "p", provider + " · " + status.telemetry + (status.reset ? " · " + time(status.reset) : ""));
    }
  }
  if (data.stop_file) element(page, "p", "A STOP file on main is active.");
  if (!data.can_control) return;
  const button = element(page, "button", data.paused ? "Resume" : "Pause");
  button.type = "button";
  button.disabled = conductorLoading || data.stop_file;
  button.addEventListener("click", () => refreshConductor(data.paused ? "resume" : "pause"));
}

async function refreshConductor(action) {
  if (location.hash !== "#conductor" || demo || conductorLoading) return;
  conductorLoading = true;
  conductorProblem = undefined;
  drawConductor();
  try {
    if (action) {
      const session = await fetch("/api/mission/session", { cache: "no-store" });
      if (!session.ok) throw new Error("Conductor session unavailable.");
      const result = await fetch(conductorPath, {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-Mission-Session": (await session.json()).token },
        body: JSON.stringify({ action })
      });
      if (!result.ok) throw new Error("Conductor action could not be confirmed.");
    }
    const response = await fetch(conductorPath, { cache: "no-store" });
    if (!response.ok) throw new Error("Conductor status is unavailable.");
    conductorData = await response.json();
  } catch (error) {
    conductorProblem = error.message;
  } finally {
    conductorLoading = false;
    drawConductor();
  }
}

const renderBeforeConductor = renderScreens;
renderScreens = function (data, offline = false) {
  if (location.hash === "#conductor") {
    activeScreenData = data;
    drawConductor();
    if (!conductorData) refreshConductor();
  } else {
    conductorTab.removeAttribute("aria-current");
    renderBeforeConductor(data, offline);
  }
};
window.addEventListener("hashchange", () => {
  if (location.hash === "#conductor") {
    drawConductor();
    refreshConductor();
  } else conductorTab.removeAttribute("aria-current");
});
refreshButton?.addEventListener("click", () => refreshConductor());
if (location.hash === "#conductor") {
  drawConductor();
  refreshConductor();
}
window.setInterval(() => {
  if (!document.hidden) refreshConductor();
}, REFRESH_MS);

import("./versions.js").catch(() => {});


const drawFixitFailures = drawFixit;
drawFixit = function () {
  drawFixitFailures();
  const attempts = fixitData?.attempts;
  if (!attempts?.length) return;
  const page = document.getElementById("fix-it");
  if (!page) return;

  element(page, "h3", "Repair attempts");
  for (const attempt of attempts) {
    const card = element(page, "article", "", "item");
    element(card, "h4", attempt.repo + " #" + attempt.pr);
    element(card, "p", [attempt.outcome, attempt.lane, time(attempt.at),
      "Cost · $" + attempt.cost_usd].join(" · "), "item-meta");
    element(card, "p", attempt.reason);
    if (attempt.probes != null) element(card, "p", attempt.probes + " CI rechecks");
    if (attempt.reported_usage != null) {
      element(card, "p", "Reported usage · " + attempt.reported_usage + " " + attempt.usage_unit);
    } else if (attempt.lane !== "plain") {
      element(card, "p", "Runner usage unavailable");
    }
    if (attempt.diagnosis) element(card, "p", attempt.diagnosis);
    for (const [url, label] of [[attempt.url, "Open repair task"],
      [attempt.suggestion, "Open GitHub suggestion"]]) {
      if (typeof url === "string" && /^https:\/\/github\.com\//i.test(url)) {
        element(card, "a", label).href = url;
      }
    }
  }
};


const healthTabs = {};
for (const [id, title] of [["health", "Health"], ["context", "Context"]]) {
  healthTabs[id] = element(nav, "a", title);
  healthTabs[id].href = "#" + id;
}

const demoHealth = {
  health: {
    "OmniRoute · Example": { pass_rate: 0.91, state: "ok" },
    "OpenCode · Example": {
      pass_rate: 0.46, state: "alarm", cooldown: "2026-12-11T20:00:00Z",
      last_failure: { kind: "recall", result: "fail", at: "2026-12-11T14:00:00Z" }
    },
    "Local Qwen": { pass_rate: 0.75, state: "watch" },
    "Codex": { pass_rate: 1, state: "ok" }
  },
  canary_cards: [{ message: "OpenCode · Example is getting worse: 5 of the last 6 canaries failed: recall, format, recall, code, retention" }],
  canary_tokens: 9460,
  context: {
    tasks: [{ task: "Demo task 1", lane: "Local Qwen", tokens: 680, full_history_tokens: 1000,
      savings_percent: 32, status: "complete" }],
    splits: [{ task: "Demo task 2", lane: "Codex", parts: 2 }]
  }
};

let workerHealth;
let workerHealthLoading = false;

async function refreshWorkerHealth() {
  const id = location.hash.slice(1);
  if (demo || workerHealthLoading || !Object.hasOwn(healthTabs, id)) return;
  workerHealthLoading = true;
  try {
    const response = await fetch("/api/mission/worker-health", { cache: "no-store" });
    workerHealth = response.ok ? await response.json() : null;
  } catch {
    workerHealth = null;
  } finally {
    workerHealthLoading = false;
    const current = location.hash.slice(1);
    if (Object.hasOwn(healthTabs, current)) drawWorkerHealth(current);
  }
}

function drawWorkerHealth(section) {
  main.replaceChildren();
  const page = element(main, "section");
  element(page, "h2", section === "health" ? "Health" : "Context");
  const data = demo ? demoHealth : workerHealth;
  if (!data?.[section]) {
    element(page, "p", workerHealthLoading ? "Loading metrics…" : "Live metrics are unavailable.");
    return;
  }
  if (demo) element(page, "p", "Demo data");
  if (section === "health") {
    element(page, "p", data.canary_tokens.toLocaleString() + " canary tokens today");
    for (const [lane, health] of Object.entries(data.health)) {
      const card = element(page, "article", "", "item");
      element(card, "h3", lane);
      element(card, "p", (health.pass_rate == null ? "No probes scored" : Math.round(health.pass_rate * 100) + "% passed") +
        " · CUSUM " + health.state);
      if (health.last_failure) {
        element(card, "p", "Last failure · " + health.last_failure.kind + " · " + time(health.last_failure.at));
      }
      if (health.cooldown) element(card, "p", "Cooldown until " + time(health.cooldown));
    }
    for (const card of data.canary_cards) element(page, "p", card.message);
  } else {
    for (const task of data.context.tasks) {
      const card = element(page, "article", "", "item");
      element(card, "h3", task.task);
      element(card, "p", task.lane + " · " + task.status);
      element(card, "p", task.tokens + " tokens · " + task.full_history_tokens +
        " with full history · " + (task.savings_percent == null ? "savings unavailable" : task.savings_percent + "% saved"));
    }
    for (const split of data.context.splits) {
      element(page, "p", split.task + " · " + split.lane + (split.parts ? " · split into " + split.parts + " parts" : " · needs smaller work units"));
    }
  }
}

const renderBeforeHealth = renderScreens;
renderScreens = function (data, offline = false) {
  const section = location.hash.slice(1);
  for (const [id, link] of Object.entries(healthTabs)) {
    if (id === section) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  }
  if (Object.hasOwn(healthTabs, section)) {
    activeScreenData = data;
    drawWorkerHealth(section);
    if (!demo && workerHealth === undefined) refreshWorkerHealth();
  } else {
    renderBeforeHealth(data, offline);
  }
};
if (Object.hasOwn(healthTabs, location.hash.slice(1))) renderScreens(activeScreenData);

window.setInterval(() => {
  if (!document.hidden) refreshWorkerHealth();
}, REFRESH_MS);
refreshButton?.addEventListener("click", refreshWorkerHealth);


const drawLaneWithActivity = drawLane;
drawLane = function (parent, data, id, now) {
  drawLaneWithActivity(parent, data, id, now);
  const check = id === "builder" && data.done_check;
  if (!check) return;
  const lane = parent.lastElementChild;
  element(lane, "p", "Done-check today · " + ["complete", "partial", "failed"]
    .map(verdict => check.counts[verdict] + " " + verdict).join(" · "));
  const missing = check.still_to_do ?? check.latest_partial;
  if (missing?.length) {
    element(lane, "p", check.still_to_do ? "Still to do" : "Latest partial");
    const list = element(lane, "ul", "", "items");
    for (const item of missing) element(list, "li", item);
  }
  for (const [builder, state] of Object.entries(check.canary)) {
    if (state.alarm) element(lane, "p", "Done-check canary alarm · " + builder, "notice");
  }
};

{
  const projectPanel = document.createElement("section");
  const projectHeading = document.createElement("h2");
  projectHeading.textContent = "Projects";
  projectPanel.append(projectHeading);
  const projectForm = document.createElement("form");
  const projectLabel = document.createElement("label");
  projectLabel.textContent = "What do you want to make?";
  const projectInput = document.createElement("input");
  projectInput.name = "project-idea";
  projectInput.required = true;
  projectInput.maxLength = 2000;
  projectLabel.append(" ", projectInput);
  const projectSend = document.createElement("button");
  projectSend.textContent = "Send";
  const projectDemoLabel = document.createElement("label");
  const projectDemo = document.createElement("input");
  projectDemo.type = "checkbox";
  projectDemo.checked = new URLSearchParams(location.search).get("demo") === "1" ||
    location.pathname.endsWith("/demo.html");
  projectDemoLabel.append(projectDemo, " Try a demo");
  projectForm.append(projectLabel, " ", projectSend);
  const projectReply = document.createElement("p");
  projectReply.role = "status";
  const projectChoices = document.createElement("div");
  const projectList = document.createElement("ul");
  projectPanel.append(projectDemoLabel, projectForm, projectReply, projectChoices, projectList);
  document.querySelector("header")?.after(projectPanel);
  let projectSession;

  function projectButton(text, action) {
    const button = document.createElement("button");
    button.type = "button";
    button.textContent = text;
    button.addEventListener("click", action);
    return button;
  }

  async function loadProjects() {
    projectList.replaceChildren();
    if (projectDemo.checked) return;
    try {
      const response = await fetch("/api/mission/projects", { cache: "no-store" });
      if (!response.ok) return;
      const data = await response.json();
      if (projectDemo.checked) return;
      for (const project of data.projects) {
        const row = document.createElement("li");
        const bar = document.createElement("progress");
        bar.max = project.milestones.length;
        bar.value = project.completed;
        bar.setAttribute("aria-label", project.name + " progress");
        row.append(project.name + " ", bar, " " + project.completed + "/" + bar.max + " · " + project.status);
        if (project.owner_card) {
          const card = document.createElement("p");
          card.textContent = project.owner_card.title + " · " + project.owner_card.status;
          row.append(card, projectButton("Approve", () => projectRequest({ action: "approve", slug: project.slug })),
            projectButton("Pause", () => projectRequest({ action: "pause", slug: project.slug })));
        }
        projectList.append(row);
      }
    } catch {
      projectReply.textContent = "Open Mission Control on your device to see saved projects.";
    }
  }

  async function projectRequest(body) {
    if (projectSend.disabled) return;
    projectSend.disabled = true;
    const demo = projectDemo.checked;
    try {
      if (!projectSession) {
        const session = await fetch("/api/mission/session", { cache: "no-store" });
        if (!session.ok) throw new Error("Open Mission Control on your device to try project intake.");
        projectSession = (await session.json()).token;
      }
      const response = await fetch("/api/mission/projects", {
        method: "POST", headers: { "Content-Type": "application/json", "X-Mission-Session": projectSession },
        body: JSON.stringify({ ...body, demo }),
      });
      const data = await response.json();
      if (!response.ok) throw new Error(data.error || "Project intake is unavailable.");
      if (demo !== projectDemo.checked) return;
      projectChoices.replaceChildren();
      projectReply.textContent = data.question || data.goal || "";
      if (data.kind === "confirm" || data.kind === "resume") {
        projectChoices.append(projectButton("Yes", () => projectRequest({ action: data.kind })),
          projectButton("No", () => projectRequest({ action: "cancel" })));
      } else if (data.kind === "interview") {
        const selects = data.questions.map(question => {
          const label = document.createElement("label");
          const select = document.createElement("select");
          question.choices.forEach(choice => select.add(new Option(choice, choice, choice === question.default)));
          label.append(question.question + " ", select);
          projectChoices.append(label);
          return [question.id, select];
        });
        projectChoices.append(projectButton(demo ? "Preview project" : "Start " + data.name, () => projectRequest({
          action: "finish", answers: Object.fromEntries(selects.map(([id, select]) => [id, select.value])),
        })), projectButton("Cancel", () => projectRequest({ action: "cancel" })));
      } else if (data.kind === "project") {
        projectReply.textContent = demo ? "Demo project: " + data.project.name + " · " + data.project.milestones.join(" → ") :
          data.project.name + " · " + data.project.status;
        await loadProjects();
      } else {
        projectReply.textContent = "We can keep chatting. Tell me what you want to make whenever you're ready.";
      }
    } catch (error) {
      projectReply.textContent = error.message;
    } finally {
      projectSend.disabled = false;
    }
  }

  projectForm.addEventListener("submit", event => {
    event.preventDefault();
    const message = projectInput.value;
    projectInput.value = "";
    projectRequest({ action: "message", message });
  });
  projectDemo.addEventListener("change", () => {
    projectReply.textContent = projectDemo.checked ? "Try “Make a game called Moon Garden.”" : "";
    projectChoices.replaceChildren();
    loadProjects();
  });
  loadProjects();
}

{
  const updates = document.createElement("section");
  const heading = document.createElement("h2");
  heading.textContent = "Kid project updates";
  const status = document.createElement("p");
  status.role = "status";
  const cards = document.createElement("div");
  updates.append(heading, status, cards);
  document.querySelector("header")?.after(updates);
  let refreshing = false;

  async function request(path, body) {
    const options = { cache: "no-store" };
    if (body !== undefined) {
      const response = await fetch("/api/mission/session", options);
      if (!response.ok) throw new Error("Mission Control session unavailable.");
      const session = await response.json();
      Object.assign(options, { method: "POST", body, headers: { "X-Mission-Session": session.token } });
    }
    const response = await fetch(path, options);
    const data = await response.json();
    if (!response.ok) throw new Error(data.error || "Project updates are unavailable.");
    return data;
  }

  function text(parent, tag, value) {
    const element = document.createElement(tag);
    element.textContent = value;
    parent.append(element);
    return element;
  }

  function uploader(row, path) {
    const label = text(row, "label", "Share a screenshot or GIF ");
    const input = document.createElement("input");
    input.type = "file";
    input.accept = "image/png,image/gif";
    label.append(input);
    input.addEventListener("change", () => {
      const file = input.files[0];
      if (!file) return;
      if (file.size > 5000000) {
        status.textContent = "Choose a picture under 5 MB.";
        return;
      }
      const reader = new FileReader();
      reader.addEventListener("error", () => { status.textContent = "The picture could not be read."; });
      reader.addEventListener("load", async () => {
        try {
          await request(path, reader.result.split(",")[1]);
          await refresh();
          status.textContent = "Picture saved.";
        } catch (error) {
          status.textContent = error.message;
        }
      });
      reader.readAsDataURL(file);
    });
  }

  async function refresh() {
    if (refreshing || document.hidden) return;
    refreshing = true;
    try {
      const [data, budget] = await Promise.all([
        request("/api/mission/projects"), request("/api/mission/kid-budget"),
      ]);
      updates.hidden = false;
      status.textContent = budget.message || "";
      cards.replaceChildren();
      if (data.profile === "kid" && data.models?.length) {
        text(cards, "h3", "Available models");
        const models = document.createElement("ul");
        for (const entry of data.models) text(models, "li", entry.model);
        cards.append(models);
      }
      text(cards, "p", `${budget.used.toLocaleString()} of ${budget.limit.toLocaleString()} monthly tokens used`);
      if (!budget.paused) {
        const daily = `${budget.today_used.toLocaleString()} of today’s ${budget.soft_daily_share.toLocaleString()} suggested tokens used`;
        text(cards, "p", budget.above_daily_share ? daily + ". There is still building power this month." : daily);
      }
      if (budget.owner_card) {
        text(cards, "p", budget.owner_card.title);
        if (budget.owner_card.add_more) {
          const add = text(cards, "button", `Add ${budget.owner_card.add_more.toLocaleString()} tokens`);
          add.addEventListener("click", async () => {
            add.disabled = true;
            try {
              await request("/api/mission/kid-budget", "");
              await refresh();
            } catch (error) {
              status.textContent = error.message;
              add.disabled = false;
            }
          });
        }
      }
      if (budget.daily_summary?.length) {
        const summary = document.createElement("article");
        text(summary, "h3", "Today’s summary");
        for (const card of budget.daily_summary) {
          text(summary, "p", `${card.project} · ${card.percent_done}% done · ${card.changes}`);
          if (card.problem) text(summary, "p", `${card.problem} → ${card.response}`);
        }
        cards.append(summary);
      }
      for (const project of data.projects.filter(item => item.profile === "kid")) {
        const row = document.createElement("article");
        text(row, "h3", project.name);
        const path = "/api/mission/project-picture/" + encodeURIComponent(project.slug);
        if (data.profile === "kid" && ["game", "roblox"].includes(project.stack)) uploader(row, path);
        if (data.profile === "owner") {
          for (const card of (project.updates || []).slice().reverse()) {
            text(row, "p", `${card.changes} · ${card.percent_done}% done · ${card.monthly_tokens_used.toLocaleString()} tokens this month`);
            if (card.problem) text(row, "p", `${card.problem} → ${card.response}`);
          }
          const image = document.createElement("img");
          image.alt = project.name + " progress picture";
          image.width = 480;
          image.loading = "lazy";
          image.addEventListener("error", () => { image.hidden = true; });
          image.src = path;
          row.append(image);
        }
        cards.append(row);
      }
    } catch {
      updates.hidden = true;
    } finally {
      refreshing = false;
    }
  }

  refresh();
  window.setInterval(refresh, REFRESH_MS);
}

if (demo) {
  const tiers = [
    ["Local Qwen · phone", "Free", "8,192 tokens", [["Fix · shell", "90%"], ["Build · Python", "70%"]],
      [["Large diffs time out", "Split the diff and run the focused tests after each part."]]],
    ["Local Qwen · laptop", "Free", "32,768 tokens", [["Fix · Python", "92%"]],
      [["Offline dependency resolution fails", "Provide the dependency cache before the task."]]],
    ["OpenCode · free model", "Free", "32,768 tokens", [["Build · Node", "84%"]],
      [["Long jobs hit rate limits", "Send one milestone with focused checks."]]],
    ["OmniRoute · free provider", "Free", "64,000 tokens", [["Fix · web", "88%"]],
      [["Provider changes can narrow context", "Confirm the provider limit before sending files."]]],
    ["Codex CI", "Subscription", "128,000 tokens", [["Build · Python", "95%"]],
      [["Network blocked in sandbox", "Supply cached dependencies before running acceptance."]]],
    ["Muse", "Free", "Unknown", [["Review · Markdown", "89%"]],
      [["Missing test logs prevent verification", "Attach the full acceptance summary."]]],
  ];
  const link = element(document.querySelector("header"), "a", "Tiers");
  link.href = "#tiers";
  const view = element(document.body, "section", "", "lane");
  view.id = "tiers";
  view.setAttribute("aria-labelledby", "tiers-title");
  element(view, "h2", "Tiers").id = "tiers-title";
  element(view, "p", "Demo data · illustrative rates, costs and limits", "notice");
  for (const [name, cost, limit, scores, failures] of tiers) {
    const card = element(view, "article", "", "lane");
    element(card, "h3", name);
    element(card, "p", `Cost ${cost} · Context ${limit}`);
    const results = element(card, "ul");
    for (const [task, rate] of scores) element(results, "li", `${task} · ${rate}`);
    const problems = element(card, "ul");
    for (const [problem, mitigation] of failures) element(problems, "li", `${problem} → ${mitigation}`);
  }
}


// Mission Control panel plug-ins.
if (!demo) {
  (() => {
    const renderers = new Map();
    const panelId = /^[a-z0-9]+(?:[-_][a-z0-9]+)*$/;
    window.MissionPanels = Object.freeze({
      register(id, render) {
        if (!panelId.test(id) || typeof render !== "function" || renderers.has(id)) {
          throw new Error("Invalid panel registration");
        }
        renderers.set(id, render);
      }
    });

    async function json(url) {
      const response = await fetch(url, { cache: "no-store" });
      if (!response.ok) throw new Error("Panel request failed");
      return response.json();
    }

    async function renderPanel(panel, card) {
      try {
        if (panel.error) {
          element(card, "p", panel.error, "notice");
          return;
        }
        const [data] = await Promise.all([
          json("/api/panels/" + panel.id),
          import("/panels/" + panel.id + ".js")
        ]);
        const render = renderers.get(panel.id);
        if (!render) throw new Error("Panel renderer missing");
        const content = document.createElement("div");
        await render(content, data);
        card.append(content);
      } catch {
        element(card, "p", "This panel is unavailable.", "notice");
      }
    }

    async function loadPanels() {
      const { panels } = await json("/api/panels");
      if (!panels.length) return;
      // Dashboard refreshes replace the children of main.
      const section = document.createElement("section");
      section.className = "lane";
      main.after(section);
      element(section, "h2", "Panels").id = "mission-panels-title";
      section.setAttribute("aria-labelledby", "mission-panels-title");
      const links = element(section, "nav");
      links.setAttribute("aria-label", "Panels");
      const list = element(links, "ul");
      for (const panel of panels.slice().sort((a, b) => a.order - b.order)) {
        if (!panelId.test(panel.id)) continue;
        const card = element(section, "article", "", "lane");
        card.id = "mission-panel-" + panel.id;
        element(element(list, "li"), "a", panel.title).href = "#" + card.id;
        element(card, "h3", panel.title);
        void renderPanel(panel, card);
      }
    }

    loadPanels().catch(() => {
      const notice = document.createElement("p");
      notice.className = "notice";
      notice.textContent = "Mission Control panels are unavailable.";
      main.after(notice);
    });
  })();
}

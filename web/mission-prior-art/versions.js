"use strict";

(() => {
  const header = document.querySelector("header");
  const status = document.createElement("div");
  status.setAttribute("role", "status");
  header.append(status);
  const labels = { mission: "Mission Control", runner: "Phone runner", bridge: "Bridge worker" };
  const lines = Object.fromEntries(Object.keys(labels).map(key => {
    const line = document.createElement("div");
    status.append(line);
    return [key, line];
  }));
  const endpoint = "/api/mission/versions";
  const storageKey = "mission-versions";
  const clock = new Intl.DateTimeFormat("en-CA", {
    timeZone: "America/Vancouver", month: "short", day: "numeric", hour: "numeric", minute: "2-digit"
  });
  const date = value => typeof value === "string" && Number.isFinite(Date.parse(value))
    ? clock.format(Date.parse(value)) : "";
  const short = value => typeof value === "string" && /^[a-f0-9]{7,64}$/.test(value) ? value.slice(0, 7) : "";
  let latest;
  let serial = 0;

  function draw(data, override) {
    for (const [key, label] of Object.entries(labels)) {
      const row = data?.[key];
      const state = override || row?.state;
      const description = {
        current: "up to date", behind: "update available: " + short(row?.main),
        offline: "can't check (offline)", unavailable: "running commit unavailable",
        checking: "checking…"
      }[state];
      const checked = date(row?.checked_at);
      const reported = key !== "mission" && date(row?.reported_at);
      const commit = short(row?.running);
      lines[key].textContent = [commit ? label + " " + commit : label, description,
        checked ? (state === "current" || state === "behind" ? "checked " : "last checked ") + checked : "",
        reported ? "reported " + reported : ""].filter(Boolean).join(" · ");
    }
  }

  async function refresh(force = false) {
    const request = ++serial;
    try {
      const response = await fetch(endpoint + (force ? "?refresh=1" : ""), { cache: "no-store" });
      if (!response.ok) throw new Error("Version check unavailable");
      const data = await response.json();
      if (request !== serial) return;
      latest = Object.fromEntries(Object.keys(labels).map(key => [key, {
        ...data[key], checked_at: data[key]?.checked_at || latest?.[key]?.checked_at
      }]));
      draw(latest);
      try { localStorage.setItem(storageKey, JSON.stringify(latest)); } catch { /* optional cache */ }
    } catch {
      if (request === serial) draw(latest, "offline");
    }
  }

  if (document.body.dataset.demo === "true" || location.hash === "#demo" ||
      new URLSearchParams(location.search).get("demo") === "1") {
    const checked_at = "2026-12-10T21:42:00Z";
    draw({
      mission: { state: "current", running: "a3a3a3a", checked_at },
      runner: { state: "behind", running: "b4b4b4b", main: "c5c5c5c", checked_at },
      bridge: { state: "offline", running: "d6d6d6d", checked_at }
    });
    return;
  }

  try { latest = JSON.parse(localStorage.getItem(storageKey)); } catch { /* optional cache */ }
  draw(latest, "checking");
  let button = document.querySelector("#lane-nav button");
  if (!button) {
    button = document.createElement("button");
    button.type = "button";
    button.textContent = "Refresh";
    header.append(button);
  }
  button.addEventListener("click", () => refresh(true));
  refresh();
  setInterval(refresh, 300000);
})();

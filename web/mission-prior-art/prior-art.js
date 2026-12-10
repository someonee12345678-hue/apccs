"use strict";

const demo = location.hash === "#demo";
const demoResults = [
  {title: "Example project planner", url: "https://example.com/planner",
    description: "A sample project that turns notes into a checklist."},
  {title: "Example idea catalog", url: "https://example.org/catalog",
    description: "A sample catalog with searchable project descriptions."},
];
const form = document.querySelector("#prior-art-form");
const idea = document.querySelector("#idea");
const status = document.querySelector("#prior-art-status");
const results = document.querySelector("#prior-art-results");
const search = form.querySelector("button");

function showResults(cards) {
  for (const card of cards) {
    const url = new URL(card.url);
    if (!["http:", "https:"].includes(url.protocol)) continue;
    const tile = document.createElement("article");
    const heading = document.createElement("h2");
    const link = document.createElement("a");
    link.href = url.href;
    link.textContent = card.title;
    heading.append(link);
    tile.append(heading);
    if (card.description) {
      const description = document.createElement("p");
      description.textContent = card.description;
      tile.append(description);
    }
    results.append(tile);
  }
}

if (demo) {
  document.querySelector("#mission-home").href = "demo.html";
  idea.value = "A searchable catalog of project ideas";
  status.textContent = "Demo data";
  showResults(demoResults);
}

form.addEventListener("submit", async (event) => {
  event.preventDefault();
  const text = idea.value.trim();
  if (!text || search.disabled) return;
  results.replaceChildren();
  if (demo) {
    showResults(demoResults);
    return;
  }
  search.disabled = true;
  status.textContent = "Searching…";
  try {
    const response = await fetch("/api/mission/prior-art", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({text}),
    });
    const payload = await response.json();
    if (!response.ok) {
      status.textContent = payload.reason || "Search failed.";
      return;
    }
    showResults(payload.results);
    const count = results.childElementCount;
    status.textContent = count ? `${count} results` : "No matches found.";
  } catch {
    status.textContent = "Could not reach the prior-art search.";
  } finally {
    search.disabled = false;
  }
});

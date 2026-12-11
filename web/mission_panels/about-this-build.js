window.MissionPanels.register("about-this-build", (card, data) => {
  const details = document.createElement("dl");
  for (const [label, value] of [
    ["Commit", data.commit || "Unavailable"],
    ["Checked at", data.time],
    ["Tests", data.tests]
  ]) {
    const term = document.createElement("dt");
    term.textContent = label;
    const description = document.createElement("dd");
    description.textContent = value;
    details.append(term, description);
  }
  card.append(details);
});

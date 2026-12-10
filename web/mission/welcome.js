"use strict";

/* Mission Control welcome walkthrough.
   Plain JavaScript, no libraries. Shown the first time this page opens;
   Skip or Finish remembers that in localStorage, guarded with try/catch
   because storage can be unavailable or blocked. */
(function (root) {
  var STORAGE_KEY = "mission-welcome-seen-v1";
  var CARDS = [
    {
      title: "Waiting for you",
      body: "Start here. This card holds the items that need your decision or " +
        "your tap. If it says there are no items in the available data, " +
        "nothing is waiting on you right now."
    },
    {
      title: "Builder, Research, Phone, Local models",
      body: "These lanes show who is doing what. Builder is ChatGPT / Codex CI " +
        "building code. Research is OpenCode checking things. Phone is the " +
        "phone runner. Local models shows model work and samples. Each item " +
        "names its repo, state and time."
    },
    {
      title: "Flow",
      body: "Flow is the map. Work moves from you to Claude the architect, " +
        "then to Builder and Research, into GitHub PRs, then to the Phone, " +
        "the Folder Agent and Local models. Tap a box in Flow to jump to " +
        "that lane."
    },
    {
      title: "The dots",
      body: "Green means working: active in the last 6 hours. Red means the " +
        "latest item failed. Grey means idle: nothing recent, or no activity " +
        "in the available data. The word beside the dot says the same thing, " +
        "so colour is never the only clue."
    }
  ];

  function hasSeen() {
    try {
      return root.localStorage.getItem(STORAGE_KEY) === "1";
    } catch (error) {
      return false;
    }
  }

  function markSeen() {
    try {
      root.localStorage.setItem(STORAGE_KEY, "1");
    } catch (error) {
      /* Storage unavailable: the walkthrough may show again next time. */
    }
  }

  function initWelcome() {
    var walkthrough = document.getElementById("welcome-walkthrough");
    var done = document.getElementById("welcome-done");
    var progress = document.getElementById("welcome-progress");
    var title = document.getElementById("welcome-title");
    var body = document.getElementById("welcome-body");
    var skip = document.getElementById("welcome-skip");
    var next = document.getElementById("welcome-next");
    var replay = document.getElementById("welcome-replay");
    if (!walkthrough || !done || !progress || !title || !body || !skip || !next) return;

    var index = 0;
    var replaying = /[?&]replay=1(?:&|$)/.test(root.location.search || "");

    function showCard() {
      progress.textContent = "Card " + (index + 1) + " of " + CARDS.length;
      title.textContent = CARDS[index].title;
      body.textContent = CARDS[index].body;
      next.textContent = index === CARDS.length - 1 ? "Finish" : "Next";
      walkthrough.hidden = false;
      done.hidden = true;
    }

    function finish() {
      markSeen();
      walkthrough.hidden = true;
      done.hidden = false;
    }

    skip.addEventListener("click", finish);
    next.addEventListener("click", function () {
      if (index < CARDS.length - 1) {
        index += 1;
        showCard();
      } else {
        finish();
      }
    });
    if (replay) {
      replay.addEventListener("click", function () {
        index = 0;
        showCard();
      });
    }

    if (hasSeen() && !replaying) {
      walkthrough.hidden = true;
      done.hidden = false;
    } else {
      showCard();
    }
  }

  root.MissionWelcome = {
    STORAGE_KEY: STORAGE_KEY,
    CARDS: CARDS,
    hasSeen: hasSeen,
    markSeen: markSeen,
    initWelcome: initWelcome
  };

  if (typeof document !== "undefined") {
    if (document.readyState === "loading") {
      document.addEventListener("DOMContentLoaded", initWelcome);
    } else {
      initWelcome();
    }
  }
})(typeof window !== "undefined" ? window : this);

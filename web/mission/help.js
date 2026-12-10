"use strict";

/* Mission Control help commands.
   Plain JavaScript, no libraries and no GitHub calls: a command only
   resolves to a page anchor and, in the browser, jumps to it. */
(function (root) {
  var COMMANDS = [
    { command: "/wait", does: "Jump to Waiting for you." },
    { command: "/bots", does: "Jump to the Builder lane; Research, Phone and Local models are the next cards." },
    { command: "/logs", does: "Jump to the recent queue and activity entries." },
    { command: "/flow", does: "Jump to the Flow chart." },
    { command: "/status", does: "Jump to the status line at the top of Mission Control." },
    { command: "/project <name>", does: "Jump to a lane or project, for example /project research or /project apccs." },
    { command: "/merge <repo> <number>", does: "Jump to GitHub PRs to find that pull request. It does not merge anything." },
    { command: "/help", does: "Show this command list." }
  ];

  var PROJECTS = {
    waiting: "waiting", wait: "waiting",
    builder: "builder", bots: "builder", chatgpt: "builder", codex: "builder",
    research: "research", opencode: "research", "opencode-": "research",
    phone: "phone", workflows: "phone",
    folder: "folder", "deepseek-phone-bridge": "folder",
    models: "models", local: "models", "local-models": "models",
    owner: "owner", micah: "owner",
    architect: "architect", claude: "architect", logs: "architect",
    pulls: "pulls", prs: "pulls", github: "pulls",
    apccs: "pulls", uclrcde: "pulls",
    flow: "flow", status: "status"
  };

  var REPOS = {
    apccs: "apccs",
    uclrcde: "uclrcde",
    "opencode-": "Opencode-",
    opencode: "Opencode-",
    "deepseek-phone-bridge": "deepseek-phone-bridge",
    workflows: "workflows"
  };

  function commandList() {
    return COMMANDS.map(function (item) {
      return item.command + " — " + item.does;
    }).join("\n");
  }

  function result(ok, command, target, message) {
    return {
      ok: ok,
      command: command || "",
      target: target || "",
      message: message || "",
      showHelp: !ok || command === "/help"
    };
  }

  function unknown(command) {
    return result(false, command, "",
      "Unknown command. Use one of these:\n" + commandList());
  }

  function resolveCommand(raw) {
    var text = String(raw == null ? "" : raw).trim();
    if (!text) return unknown("");
    var parts = text.split(/\s+/);
    var command = parts[0].toLowerCase();
    var args = parts.slice(1);

    if (command === "/wait" && args.length === 0) {
      return result(true, command, "index.html#waiting", "Jumping to Waiting for you.");
    }
    if (command === "/bots" && args.length === 0) {
      return result(true, command, "index.html#builder",
        "Jumping to Builder. Research, Phone and Local models are the next cards.");
    }
    if (command === "/logs" && args.length === 0) {
      return result(true, command, "index.html#architect",
        "Jumping to the recent queue and activity entries.");
    }
    if (command === "/flow" && args.length === 0) {
      return result(true, command, "index.html#flow", "Jumping to Flow.");
    }
    if (command === "/status" && args.length === 0) {
      return result(true, command, "index.html#status",
        "Jumping to the status line at the top of Mission Control.");
    }
    if (command === "/help" && args.length === 0) {
      return result(true, command, "#help", commandList());
    }
    if (command === "/project") {
      if (args.length !== 1) {
        return result(false, command, "",
          "Use /project <name>, for example /project research.\n" + commandList());
      }
      var lane = PROJECTS[args[0].toLowerCase()];
      if (!lane) {
        return result(false, command, "",
          "I do not know that project name. Try waiting, builder, research, phone, " +
          "folder, models, owner, architect, pulls, flow, apccs or uclrcde.\n" +
          commandList());
      }
      return result(true, command, "index.html#" + lane,
        "Jumping to " + args[0] + ".");
    }
    if (command === "/merge") {
      if (args.length !== 2 || !REPOS[args[0].toLowerCase()] ||
          !/^[1-9][0-9]*$/.test(args[1])) {
        return result(false, command, "",
          "Use /merge <repo> <number>, for example /merge apccs 319. " +
          "Repos: apccs, uclrcde, Opencode-, deepseek-phone-bridge, workflows.\n" +
          commandList());
      }
      return result(true, command, "index.html#pulls",
        "Jumping to GitHub PRs to find " + REPOS[args[0].toLowerCase()] +
        " #" + args[1] + ". This command does not merge anything.");
    }
    return unknown(command);
  }

  function runCommand(raw, options) {
    options = options || {};
    var answer = resolveCommand(raw);
    if (options.output) options.output.textContent = answer.message;
    if (answer.ok && answer.target && options.navigate !== false) {
      if (typeof options.navigate === "function") {
        options.navigate(answer.target);
      } else if (root.location) {
        root.location.href = answer.target;
      }
    }
    return answer;
  }

  function initHelp() {
    var form = document.getElementById("help-form");
    var input = document.getElementById("help-input");
    var output = document.getElementById("help-output");
    if (!form || !input || !output) return;
    form.addEventListener("submit", function (event) {
      event.preventDefault();
      runCommand(input.value, { output: output });
    });
  }

  root.MissionHelp = {
    COMMANDS: COMMANDS,
    commandList: commandList,
    resolveCommand: resolveCommand,
    runCommand: runCommand,
    initHelp: initHelp
  };

  if (typeof module !== "undefined" && module.exports) {
    module.exports = root.MissionHelp;
  }
  if (typeof document !== "undefined") {
    if (document.readyState === "loading") {
      document.addEventListener("DOMContentLoaded", initHelp);
    } else {
      initHelp();
    }
  }
})(typeof window !== "undefined" ? window : this);

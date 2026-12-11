# Control panel v1 milestones

The rows run in order. List APCCS build issue numbers as `#123, #124`, or use
`planned` until the issues are assigned. A planned row waits for issue numbers.
Status is `planned`, `active`, or `done`. The conductor checks pull request
merges even when a row is marked done. A stop-after row requires Owner Resume.

| Milestone id | Goal | Task list | stop_after | Status |
| --- | --- | --- | --- | --- |
| brain | Queue, route ladder, session guard and approval cards (Product Map §1) | planned | no | planned |
| helpers | Swappable builders and worker adapters (§2) | planned | no | planned |
| memory | Rulings, logs and shared memory (§3) | planned | no | planned |
| checks | Merge checks, independent audits and failure recovery (§4) | #335 | no | active |
| research | Research and prior-art checks (§5) | planned | no | planned |
| screens | Phone install, project switcher and Mission Control (§6) | #327, #338 | yes | active |
| recovery | Snapshots, backups and phone recovery (§7) | planned | no | planned |

Append an updated row with the same milestone ID when assigning issues or changing
status. The last row for an ID supplies its values and its first row sets the order.

The staged scheduler uses the repository's Actions token for APCCS and optional
`CONDUCTOR_TOKEN` for dispatches in `workflows` and `Opencode-`. OpenCode's
existing trigger accepts the Owner account's `/oc` comments. Phone shell jobs
need an authorized phone runner account, an enabled Termux switch, and a local
OpenCode model. The scheduler reads `CONDUCTOR_TERMUX_SWITCH` and
`CONDUCTOR_PHONE_RUNNER` as `on` or `off`. Fresh OmniRoute telemetry confirms
the runner is up when its explicit status is unset. Set
`CONDUCTOR_PHONE_MODEL` to the installed local OpenCode provider/model.

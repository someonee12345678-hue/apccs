# Codex: test and fix loop

Add this step immediately after the initial Codex step in the private workflow.
Use the same `CODEX_TASK` value that the initial step passed to Codex. Set
`CODEX_TARGET_DIR` to the target checkout, `CODEX_TARGET_REPOSITORY` to its
`owner/name`, and `APCCS_DIR` to the checkout containing this script. Keep the
APCCS tooling checkout separate when the target checkout does not contain the
script. Both Codex steps need the same runner and Codex session directory.

```yaml
- name: Test and fix Codex changes
  id: codex_fix_loop
  if: ${{ !cancelled() }}
  shell: bash
  run: |
    report=$(python3 -I "$APCCS_DIR/tools/ci/codex_fix_loop.py" \
      --repo-dir "$CODEX_TARGET_DIR" \
      --repo-name "$CODEX_TARGET_REPOSITORY" \
      --max-rounds 2 \
      --codex-cmd 'codex --ask-for-approval never exec --json --sandbox workspace-write')
    printf 'report=%s\n' "$report" >> "$GITHUB_OUTPUT"
```

Read the result with `fromJSON(steps.codex_fix_loop.outputs.report).result`
and the diagnostic with `fromJSON(steps.codex_fix_loop.outputs.report).tail`.
Pass the tail through an environment variable if the PR step uses a shell.

| Result | PR action |
| --- | --- |
| `green` | Open the PR as usual. |
| `red` | Open the PR with the `codex-red` label and include the tail in the description. |
| `blocked` | Include `BLOCKED.md` and apply the `codex-blocked` label. If the file is missing, create it using the tail as the diagnosis. |

`rounds` counts test-repair attempts. The one retry for a clean checkout is
separate. For repositories with no built-in test command, use a `Tests:` line
in `AGENTS.md` with an executable and space-separated arguments. Quotes can
preserve spaces or literal wildcard arguments. Repositories without a test
command report `green` with a skip message.

Run the loop's standalone tests from the APCCS root with
`python3 -I tools/ci/test_codex_fix_loop.py`.

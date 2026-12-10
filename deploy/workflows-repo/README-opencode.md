# OpenCode CI

OpenCode picks the oldest open APCCS issue tagged `opencode-ci` that has
no `opencode-taken` label. It reads the single `Repository:` line and the
work order above the first line containing exactly `---`. The target must
be `someonee12345678-hue/apccs` or `someonee12345678-hue/uclrcde`.

On a live run, it claims the issue, checks out the target on
`opencode-ci/<issue number>`, and lets OpenCode read, edit and test the
files. If files change, it pushes the branch, opens a draft pull request,
and links it from the issue. The draft records which provider and model
produced the changes for later comparison. If all providers fail, the
issue gets a short usage report and goes back into the queue.

Only queue work you trust. OpenCode can run commands in its isolated
checkout, and the issue and relevant repository text may be sent to the
selected provider. Keep private case files, keys and personal details
out of the work orders.

## Set up the workflow

Claude copies `github-workflows/opencode-ci.yml` into `.github/workflows/`
in the private workflows repository and places `opencode_ci.py` and
`opencode.Dockerfile` at its root. The runner also uses the existing
`BUILDER_TOKEN` secret for queue access and draft publication.

Save these three API keys as separate secrets in the workflows repository.
Use keys from the free plans. [Add an Actions secret](https://github.com/someonee12345678-hue/workflows/settings/secrets/actions/new).

- `NVIDIA_API_KEY`
- `SAMBANOVA_API_KEY`
- `GROQ_API_KEY`

## Free provider order and limits

Checked 2026-12-10. The runner tries each account in order and switches when
a provider hits a limit, runs out of quota or is unavailable. Each attempt
starts with the original checkout.

| Order | Provider and model | Published limits |
| --- | --- | --- |
| 1 | NVIDIA NIM · Qwen3 Coder 480B | NVIDIA shows the account ceiling on its Build dashboard. Model limits and demand can lower it, and NVIDIA does not publish exact per-model limits. Some accounts show up to 40 requests per minute. [NVIDIA rate-limit guidance](https://forums.developer.nvidia.com/t/request-more-4-000-credits-option-on-build-nvidia-com/344567) · [Model](https://build.nvidia.com/qwen/qwen3-coder-480b-a35b-instruct) |
| 2 | SambaNova Cloud · GPT-OSS 120B | 20 requests per minute, 20 requests per day, 200,000 tokens per day on the Free Tier. [SambaNova limits](https://docs.sambanova.ai/docs/en/models/rate-limits) |
| 3 | Groq · GPT-OSS 120B | 30 requests per minute, 1,000 requests per day, 8,000 tokens per minute and 200,000 tokens per day on the Free Plan. [Groq limits](https://console.groq.com/docs/rate-limits) |

NVIDIA goes first for its coding-focused Qwen model. SambaNova provides
the first independent fallback. Groq is the last fallback and OpenCode
supports it directly.

## Run it by hand

Open the [OpenCode CI workflow](https://github.com/someonee12345678-hue/workflows/actions/workflows/opencode-ci.yml)
and select **Run workflow**. Leave **dry_run** checked for a preview.
Uncheck it to let the runner claim and build the issue. Pull request runs
are always previews and require access to the builder secret to read the queue.
Scheduled runs are live at 30 minutes past every third hour, UTC.

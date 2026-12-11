# Software factory

Owner, 11 Dec 2026: "It needs to be automatic the software factory. So we cannot
have failed runs failed PR's failed code or any failure running into the system it
needs to correct it on its own. And make the necessary repairs. Hopefully using the
least amount of tokens as possible." It becomes part of the builder bot control
panel and, later, the kids interface.

## What it is

One module, `code/apccs2_factory.py`, that every repository and every bot uses:

1. **The same pinned environment everywhere.** Each repository keeps a
   `factory.json` and a Dockerfile whose bases are pinned by `@sha256` digest. Codex,
   pull requests, `main` and the phone build all test against the same bytes. The
   image tag is a hash of the Dockerfile and its folder, so an unchanged image is
   never rebuilt.
2. **Check.** `apccs2_factory.py check` builds the image and runs each step in a
   fresh container (no network unless the step says `"network": true`). It prints
   one JSON line: `green` or `red`, the failure kind, the step, a digest of at most
   40 lines and a stable signature.
3. **Repair.** `apccs2_factory.py repair --repair-cmd "<codex exec ...>"` runs check,
   and on a code failure hands the repair command only the digest, resumes the same
   Codex session on later rounds, and checks again. It stops when the failure does
   not change, when the repair writes `BLOCKED.md`, or after `--max-rounds`.
4. **Escalate.** The calling workflow appends each JSON line to a history file and
   passes it back with `--history`. The third time the same signature appears the
   result is `escalate`: no more paid attempts, a person looks at it.

## Failure ladder (cheapest first)

| Kind | Detected by | What happens | Model tokens |
|---|---|---|---|
| infra (registry limits, network, disk) | fixed text rules | retried with backoff; Docker Hub limits fall back to mirror.gcr.io by the same digest | none |
| timeout | exit code 124 | reported, not repaired | none |
| environment (tool missing, image broken) | fixed text rules | reported for the image to be fixed; never sent to Codex | none |
| flaky test | passes on one rerun | marked `flaky`, run stays green | none |
| code | anything else | repair loop with the digest only | digest, about 1k tokens |
| same failure 3 times | signature history | `escalate` | none |

## Joining the factory

1. Add `factory.json` and `factory/Dockerfile` (templates in `factory/templates`:
   `Dockerfile.python`, `Dockerfile.android`, `build-apk.sh`).
2. Add `factory/templates/factory.yml` as `.github/workflows/factory.yml` and pin
   `FACTORY_REF` to an apccs commit. It sets the commit status `Factory`.
3. Bots wait for `Factory` = success before they build, install or merge.

## factory.json

```json
{
  "image": {"dockerfile": "factory/Dockerfile", "context": "factory"},
  "mounts": [{"env": "ANDROID_HOME", "target": "/opt/android-sdk", "steps": ["APK build"]}],
  "env": {"GRADLE_USER_HOME": "/cache/gradle"},
  "steps": [
    {"name": "tests", "run": ["python3", "-I", "-B", "-m", "unittest", "discover"], "timeout": 900},
    {"name": "APK build", "run": ["bash", "factory/build-apk.sh"], "network": true, "success_text": "APK READY"}
  ]
}
```

`mounts` lends a host folder read-only (the runner's Android SDK, so the image
accepts no licence itself). `/cache` survives between runs for downloads.

## Links

- Failure log and escalate-after-3: issue #398. Before-job fit check: issue #399.
- Codex fix loop it builds on: `tools/ci/codex_fix_loop.py` (PR #389).

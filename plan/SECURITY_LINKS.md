# Security rotation links

Exact links for a leaked-key Owner card (apccs #421). The card is filled
from this table by `code/apccs2_security.py`, never typed by a model.
When a key leaks, its lane rests at once; the Owner makes a new key at
the provider link, saves it at the secret-page link, and the free
read-only check takes the lane off resting and closes the card.

| Secret | Provider key page | Repository secret page |
| --- | --- | --- |
| GROQ_API_KEY | https://console.groq.com/keys | https://github.com/someonee12345678-hue/Workflows/settings/secrets/actions/GROQ_API_KEY |
| NVIDIA_API_KEY | https://build.nvidia.com/settings/api-keys | https://github.com/someonee12345678-hue/Workflows/settings/secrets/actions/NVIDIA_API_KEY |
| GEMINI_API_KEY | https://aistudio.google.com/apikey | https://github.com/someonee12345678-hue/Workflows/settings/secrets/actions/GEMINI_API_KEY |
| BUILDER_TOKEN | https://github.com/settings/personal-access-tokens | https://github.com/someonee12345678-hue/Workflows/settings/secrets/actions/BUILDER_TOKEN |
| CODEX_AUTH_JSON | https://github.com/settings/personal-access-tokens | https://github.com/someonee12345678-hue/Workflows/settings/secrets/actions/CODEX_AUTH_JSON |
| OPENCODE_API_KEY | https://opencode.ai/auth | https://github.com/someonee12345678-hue/Workflows/settings/secrets/actions/OPENCODE_API_KEY |

CODEX_AUTH_JSON refreshes itself in Codex CI and GITHUB_TOKEN is per
run, so those two never need an Owner card.

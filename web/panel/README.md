# Start the control panel

In Termux, install Python and create `~/.apccs_panel.json` with the path to your
APCCS folder, for example:

```json
{"repo_root": "/path/to/apccs"}
```

You can also set `port` (default 8766) and `web_dir` (default
`<repo_root>/web/panel`). Start it in Termux:

```sh
python3 /path/to/apccs/code/apccs2_control_panel.py
```

Open the printed address in Chrome on the same phone. In Chrome's three-dot
menu, tap **Add to Home screen** or **Install app**.

Install-check history is held in memory and is not kept between restarts.

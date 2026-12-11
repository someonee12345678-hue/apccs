"""Inputs: Mission Control plug-ins. Outputs: panel data. Errors: isolated per panel.

Each panel exports PANEL (id, title, order) and data(ctx). Context contains
the server config and the current UTC time. Optional actions(ctx, name,
payload) handles authenticated POST requests to the panel's data URL.
"""

import json
import pkgutil
import re
from collections.abc import Callable
from dataclasses import dataclass
from types import ModuleType


PANEL_ID = re.compile(r"[a-z0-9]+(?:[-_][a-z0-9]+)*")


@dataclass(frozen=True)
class Panel:
    id: str
    title: str
    order: int
    data: Callable | None = None
    actions: Callable | None = None

    def metadata(self) -> dict:
        """Inputs: panel metadata. Outputs: public descriptor. Errors: none."""
        entry = {"id": self.id, "title": self.title, "order": self.order}
        if self.data is None:
            entry["error"] = "Panel could not be loaded."
        return entry


def load_panels(package: ModuleType) -> dict[str, Panel]:
    """Inputs: plug-in package. Outputs: panels in display order. Errors: recorded on each failed panel."""
    panels = {}
    failures = []
    for entry in sorted(pkgutil.iter_modules(package.__path__), key=lambda item: item.name):
        if entry.name.startswith("_") or entry.ispkg:
            continue
        try:
            module = pkgutil.resolve_name(f"{package.__name__}.{entry.name}")
            panel = Panel(**module.PANEL, data=module.data, actions=vars(module).get("actions"))
            if (not PANEL_ID.fullmatch(panel.id) or panel.id in panels
                    or not isinstance(panel.title, str) or not panel.title.strip()
                    or type(panel.order) is not int or not callable(panel.data)
                    or (panel.actions is not None and not callable(panel.actions))):
                raise ValueError("Invalid panel declaration")
            json.dumps(panel.metadata(), ensure_ascii=False).encode("utf-8")
        except (Exception, SystemExit):
            failures.append(entry.name)
        else:
            panels[panel.id] = panel
    for number, name in enumerate(failures):
        panel_id = name.lower().replace("_", "-")
        if not PANEL_ID.fullmatch(panel_id) or panel_id in panels:
            panel_id = f"panel-error-{number}"
            while panel_id in panels:
                panel_id += "-error"
        panels[panel_id] = Panel(panel_id, name.replace("_", " ").capitalize(), 1000)
    return dict(sorted(panels.items(), key=lambda item: (item[1].order, item[0])))


def call_panel(callback: Callable, *args: object) -> tuple[int, dict]:
    """Inputs: a callback and arguments. Outputs: status and JSON body. Errors: reported with status 500."""
    try:
        body = callback(*args)
        if not isinstance(body, dict):
            raise TypeError("Panel callbacks must return a dictionary")
        # Check serialization before sending the HTTP response.
        encoded = json.dumps(body, allow_nan=False, ensure_ascii=False).encode("utf-8")
        return 200, json.loads(encoded)
    except (Exception, SystemExit):
        return 500, {"error": "Panel could not complete the request."}

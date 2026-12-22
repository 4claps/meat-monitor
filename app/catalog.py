"""Model catalog from pytboss's grills.json, for the onboarding picker.

grills.json ships with pytboss and is generated upstream (never hand-edited).
We read it read-only and expose a small, stable projection for the UI: model
name, control board, probe count, lights, and temp range. Cached after first
load. If the catalog can't be read (odd install), we degrade to an empty list
and the wizard falls back to free-text model entry.
"""
import json
import logging
import os

log = logging.getLogger("catalog")

_CACHE: list[dict] | None = None


def _load() -> list[dict]:
    global _CACHE
    if _CACHE is not None:
        return _CACHE
    models: list[dict] = []
    try:
        import pytboss

        path = os.path.join(os.path.dirname(pytboss.__file__), "grills.json")
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        grills = data.get("grills", {})
        for name in sorted(grills):
            spec = grills[name] or {}
            models.append(
                {
                    "name": spec.get("name", name),
                    "control_board": spec.get("control_board"),
                    "meat_probes": spec.get("meat_probes"),
                    "lights": bool(spec.get("lights")),
                    "min_temp": spec.get("min_temp"),
                    "max_temp": spec.get("max_temp"),
                }
            )
    except Exception as e:  # noqa: BLE001
        log.warning("model catalog unavailable: %s", e)
    _CACHE = models
    return _CACHE


def models() -> list[dict]:
    """All supported models, sorted by name."""
    return _load()


def get(model_name: str) -> dict | None:
    for m in _load():
        if m["name"] == model_name:
            return m
    return None
from __future__ import annotations

from pathlib import Path


class ExportSkipped(Exception):
    """Raise when an exporter decides not to handle an item (not an error)."""


class Exporter:
    name = "base"
    label = "Base exporter"

    def __init__(self, options: dict, engine):
        self.options = options or {}
        self.engine = engine

    @property
    def enabled(self) -> bool:
        return bool(self.options.get("enabled"))

    def export(self, item: dict, files: list[Path]) -> dict:
        """Send one archived item. Return a small dict describing the result
        (e.g. {"url": "...", "remote_id": "..."}). Raise on failure."""
        raise NotImplementedError

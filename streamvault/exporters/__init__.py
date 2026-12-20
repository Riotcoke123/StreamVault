"""Exporters send each archived item somewhere.

To add a new destination:
  1. Create a file in this folder with a class that subclasses Exporter.
  2. Give it a unique `name` and implement `export(item, files)`.
  3. Add it to EXPORTERS below and give it a section under `export:` in config.yaml
     (at minimum `enabled: true`).
"""
from __future__ import annotations

from .base import Exporter, ExportSkipped
from .catbox import CatboxExporter
from .pomf import LainPomfExporter, QuaxExporter
from .local_archive import LocalArchiveExporter

EXPORTERS: dict[str, type[Exporter]] = {
    LocalArchiveExporter.name: LocalArchiveExporter,
    QuaxExporter.name: QuaxExporter,
    LainPomfExporter.name: LainPomfExporter,
    CatboxExporter.name: CatboxExporter,
}

__all__ = ["EXPORTERS", "Exporter", "ExportSkipped"]

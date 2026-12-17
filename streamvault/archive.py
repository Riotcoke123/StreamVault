"""The archive: one record per captured item (live recording, VOD, or clip from any site)."""
from __future__ import annotations

import json
import re
import os
import threading
import time
import uuid
from pathlib import Path

_TEMP_RE = re.compile(r"(?i)(-frag\d+|\.part(-frag\d+)?|\.ytdl|\.frag|\.temp|\.tmp)$")


class ArchiveStore:
    def __init__(self, path: Path):
        self.path = path
        self._lock = threading.RLock()
        self.items: list[dict] = []
        if path.exists():
            try:
                self.items = json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                backup = path.with_suffix(f".broken-{int(time.time())}.json")
                path.rename(backup)
                self.items = []
        # drop records from exporters that no longer exist (PCMEMES.net; catbox.moe failures -
        # catbox links that did upload are kept, since they may be the only copy left)
        cleaned = False
        for it in self.items:
            ex = it.get("exports")
            if isinstance(ex, dict) and "pcmemes" in ex:
                ex.pop("pcmemes")
                cleaned = True
            if isinstance(ex, dict) and isinstance(ex.get("catbox"), dict) and not ex["catbox"].get("ok"):
                ex.pop("catbox")
                cleaned = True
            fl = it.get("files") or []
            bad = [f for f in fl if _TEMP_RE.search(Path(str(f)).name)]
            if bad:
                it["files"] = [f for f in fl if f not in bad]
                it["repair_from"] = sorted(set(it.get("repair_from") or []) | set(bad))
                for k in list((ex or {}).keys()) if isinstance(ex, dict) else []:
                    if isinstance(ex[k], dict) and not ex[k].get("ok"):
                        ex.pop(k)               # failed because of the fragment: allow a clean retry
                cleaned = True
        if cleaned:
            self._save()

    def add(self, item: dict) -> dict:
        with self._lock:
            item.setdefault("archive_id", uuid.uuid4().hex[:12])
            item.setdefault("archived_at", time.time())
            item.setdefault("exports", {})
            self.items.insert(0, item)
            self._save()
            return item

    def update(self, archive_id: str, **changes) -> None:
        with self._lock:
            for it in self.items:
                if it["archive_id"] == archive_id:
                    it.update(changes)
                    break
            self._save()

    def set_export(self, archive_id: str, exporter: str, result: dict) -> None:
        with self._lock:
            for it in self.items:
                if it["archive_id"] == archive_id:
                    it.setdefault("exports", {})[exporter] = result
                    break
            self._save()

    def set_owner_where(self, owner: str, pred) -> int:
        """Set `owner` on every item matching pred(item); returns how many changed."""
        n = 0
        with self._lock:
            for it in self.items:
                if pred(it) and it.get("owner") != owner:
                    it["owner"] = owner
                    n += 1
            if n:
                self._save()
        return n

    def get(self, archive_id: str) -> dict | None:
        with self._lock:
            return next((i for i in self.items if i["archive_id"] == archive_id), None)

    def remove(self, archive_id: str) -> None:
        with self._lock:
            self.items = [i for i in self.items if i["archive_id"] != archive_id]
            self._save()

    def snapshot(self, limit: int | None = None) -> list[dict]:
        with self._lock:
            items = self.items if limit is None else self.items[:limit]
            return json.loads(json.dumps(items))

    def _save(self) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.items, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, self.path)

from __future__ import annotations

import json
from pathlib import Path


class StateStore:
    def __init__(self, path: Path) -> None:
        self._path = path
        self._state = self._load()

    def get_last_seen(self, short_name: str) -> str | None:
        value = self._state.get(short_name)
        return value if isinstance(value, str) else None

    def set_last_seen(self, short_name: str, chapter_url: str) -> None:
        self._state[short_name] = chapter_url
        self._save()

    def _load(self) -> dict[str, str]:
        if not self._path.exists():
            return {}

        with self._path.open("r", encoding="utf-8") as handle:
            payload = json.load(handle)

        if not isinstance(payload, dict):
            raise ValueError(f"State file must contain a JSON object: {self._path}")

        return {str(key): str(value) for key, value in payload.items()}

    def _save(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        temp_path = self._path.with_suffix(f"{self._path.suffix}.tmp")
        with temp_path.open("w", encoding="utf-8") as handle:
            json.dump(self._state, handle, indent=2, sort_keys=True)
            handle.write("\n")
        temp_path.replace(self._path)

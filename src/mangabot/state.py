from __future__ import annotations

import json
from pathlib import Path


class StateStore:
    def __init__(self, path: Path, *, legacy_scope: str | None = None) -> None:
        self._path = path
        self._legacy_scope = legacy_scope
        self._state = self._load()

    def get_last_seen(self, scope_key: str, short_name: str) -> str | None:
        scope_state = self._state.get(scope_key, {})
        value = scope_state.get(short_name)
        return value if isinstance(value, str) else None

    def set_last_seen(self, scope_key: str, short_name: str, chapter_url: str) -> None:
        scope_state = self._state.setdefault(scope_key, {})
        scope_state[short_name] = chapter_url
        self._save()

    def _load(self) -> dict[str, dict[str, str]]:
        if not self._path.exists():
            return {}

        with self._path.open("r", encoding="utf-8") as handle:
            payload = json.load(handle)

        if not isinstance(payload, dict):
            raise ValueError(f"State file must contain a JSON object: {self._path}")

        if all(isinstance(value, str) for value in payload.values()):
            scope_key = self._legacy_scope or "__legacy__"
            return {
                scope_key: {
                    str(key): str(value)
                    for key, value in payload.items()
                }
            }

        state: dict[str, dict[str, str]] = {}
        for scope_key, scope_payload in payload.items():
            if not isinstance(scope_payload, dict):
                raise ValueError(f"State scope '{scope_key}' must contain a JSON object.")
            state[str(scope_key)] = {
                str(key): str(value)
                for key, value in scope_payload.items()
            }

        return state

    def _save(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        temp_path = self._path.with_suffix(f"{self._path.suffix}.tmp")
        with temp_path.open("w", encoding="utf-8") as handle:
            json.dump(self._state, handle, indent=2, sort_keys=True)
            handle.write("\n")
        temp_path.replace(self._path)

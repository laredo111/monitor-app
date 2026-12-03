from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional, Tuple

DEFAULT_PRESETS: Tuple[str, ...] = (
    "הפסקת חשמל",
    "תקלה כללית",
    "נפתחה קריאה לבזק",
    "טכנאי בדרך",
)


@dataclass(frozen=True)
class NotesConfig:
    enabled: bool = False
    shared_dir: Path = Path("shared")
    presets: Tuple[str, ...] = DEFAULT_PRESETS


@dataclass(frozen=True)
class AppConfig:
    mode: str = "monitor"  # "monitor" (runs pings) / "client" (support station, display only)
    notes: NotesConfig = field(default_factory=NotesConfig)

    @property
    def is_client(self) -> bool:
        return self.mode == "client"


def load_config(base_dir: Path) -> Tuple[AppConfig, Optional[str]]:
    """
    Reads config.json next to the app. A missing file means the defaults:
    monitor mode with notes off - exactly the behaviour before notes existed.
    Returns (config, error message or None).
    """
    path = base_dir / "config.json"
    if not path.exists():
        return AppConfig(notes=NotesConfig(shared_dir=base_dir / "shared")), None

    try:
        with path.open("r", encoding="utf-8-sig") as f:
            raw = json.load(f)
        if not isinstance(raw, dict):
            raise ValueError("top level must be a JSON object")

        mode = str(raw.get("mode", "monitor")).strip().lower()
        if mode not in ("monitor", "client"):
            raise ValueError(f'mode must be "monitor" or "client", got "{mode}"')

        notes_raw = raw.get("notes") or {}
        if not isinstance(notes_raw, dict):
            raise ValueError('"notes" must be a JSON object')

        shared_dir = Path(str(notes_raw.get("shared_dir") or "shared"))
        if not shared_dir.is_absolute():
            shared_dir = base_dir / shared_dir

        presets = notes_raw.get("presets")
        if presets is None:
            presets = DEFAULT_PRESETS
        elif not isinstance(presets, list):
            raise ValueError('"notes.presets" must be a list of strings')

        notes = NotesConfig(
            enabled=bool(notes_raw.get("enabled", False)),
            shared_dir=shared_dir,
            presets=tuple(str(p).strip() for p in presets if str(p).strip()),
        )
        return AppConfig(mode=mode, notes=notes), None

    except (OSError, ValueError) as e:  # json.JSONDecodeError is a ValueError
        return AppConfig(notes=NotesConfig(shared_dir=base_dir / "shared")), f"{path}: {e}"

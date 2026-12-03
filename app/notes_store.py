"""
Shared-folder storage for support notes and for the alert status snapshot.

Layout of the shared folder:
    status.json               active alerts, written by the monitor station every ping cycle
    notes/note_<hash>.json    one file per alert (site + line role)

Support stations create and update note files. Only the monitor station
deletes them, so two computers never race on a delete.
"""
from __future__ import annotations

import csv
import hashlib
import json
import os
import time
import uuid
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Tuple

STATUS_FILE = "status.json"
NOTES_DIR = "notes"


def alert_key(site_name: str, role: str) -> str:
    # Not tied to down_since on purpose: a monitor restart in the middle of an
    # outage resets down_since, and the note must stay with the alert.
    return f"{site_name}|{role}"


@dataclass(frozen=True)
class Note:
    key: str
    site_name: str
    role: str
    text: str
    author: str
    updated_at: datetime


def _atomic_write_text(path: Path, text: str) -> None:
    """
    Write to a temp file and swap it in, so a reader never sees half a file.
    The swap can briefly fail while another computer has the file open, so retry.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".tmp_{uuid.uuid4().hex}_{path.name}")
    try:
        tmp.write_text(text, encoding="utf-8")
        for attempt in range(5):
            try:
                os.replace(tmp, path)
                return
            except PermissionError:
                if attempt == 4:
                    raise
                time.sleep(0.05)
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


# ---------------------------------------------------------------------------
# Notes
# ---------------------------------------------------------------------------

def _note_path(shared_dir: Path, key: str) -> Path:
    # Hashed file name: site names may hold characters Windows does not allow in file names
    digest = hashlib.sha1(key.encode("utf-8")).hexdigest()[:16]
    return shared_dir / NOTES_DIR / f"note_{digest}.json"


def write_note(shared_dir: Path, site_name: str, role: str, text: str, author: str) -> Note:
    """Empty text means 'cleared'; the monitor station removes the file."""
    note = Note(
        key=alert_key(site_name, role),
        site_name=site_name,
        role=role,
        text=text.strip(),
        author=author,
        updated_at=datetime.now().replace(microsecond=0),
    )
    payload = {
        "key": note.key,
        "site_name": note.site_name,
        "role": note.role,
        "text": note.text,
        "author": note.author,
        "updated_at": note.updated_at.isoformat(),
    }
    _atomic_write_text(_note_path(shared_dir, note.key), json.dumps(payload, ensure_ascii=False, indent=2))
    return note


def read_notes(shared_dir: Path) -> Dict[str, Note]:
    """
    Raises OSError when the shared folder cannot be reached.
    A single unreadable note file is skipped, not fatal.
    """
    notes_dir = shared_dir / NOTES_DIR
    if not shared_dir.is_dir():
        raise FileNotFoundError(f"shared folder not found: {shared_dir}")
    if not notes_dir.is_dir():
        return {}

    notes: Dict[str, Note] = {}
    for p in notes_dir.glob("note_*.json"):
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
            note = Note(
                key=d["key"],
                site_name=d["site_name"],
                role=d["role"],
                text=str(d.get("text", "")),
                author=str(d.get("author", "")),
                updated_at=datetime.fromisoformat(d["updated_at"]),
            )
        except (OSError, ValueError, KeyError, TypeError):
            continue
        notes[note.key] = note
    return notes


def delete_note(shared_dir: Path, key: str) -> None:
    _note_path(shared_dir, key).unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# Status snapshot (monitor -> support stations)
# ---------------------------------------------------------------------------

def write_status(shared_dir: Path, alerts: List[dict], updated_at: datetime) -> None:
    payload = {
        "updated_at": updated_at.replace(microsecond=0).isoformat(),
        "alerts": alerts,
    }
    _atomic_write_text(shared_dir / STATUS_FILE, json.dumps(payload, ensure_ascii=False, indent=2))


def read_status(shared_dir: Path) -> Tuple[datetime, List[dict]]:
    """Raises OSError / ValueError / KeyError when the file is missing or unreadable."""
    d = json.loads((shared_dir / STATUS_FILE).read_text(encoding="utf-8"))
    return datetime.fromisoformat(d["updated_at"]), list(d["alerts"])


# ---------------------------------------------------------------------------
# History (monitor station only)
# ---------------------------------------------------------------------------

_HISTORY_HEADER = ["נסגר ב", "אתר", "סוג קו", "קוד קו", "נפל ב", "הערה", "נכתב ע\"י", "עודכן ב", "סיבת סגירה"]


def append_history(
    path: Path,
    note: Note,
    closed_at: datetime,
    reason: str,
    line_code: str = "",
    down_since: Optional[datetime] = None,
) -> None:
    """Appends to a CSV that opens correctly (Hebrew included) in Excel."""
    path.parent.mkdir(parents=True, exist_ok=True)
    is_new = not path.exists() or path.stat().st_size == 0
    fmt = "%d/%m/%Y %H:%M:%S"
    with path.open("a", encoding="utf-8-sig" if is_new else "utf-8", newline="") as f:
        w = csv.writer(f)
        if is_new:
            w.writerow(_HISTORY_HEADER)
        w.writerow([
            closed_at.strftime(fmt),
            note.site_name,
            "ראשי" if note.role == "MAIN" else "גיבוי",
            line_code,
            down_since.strftime(fmt) if down_since else "",
            note.text,
            note.author,
            note.updated_at.strftime(fmt),
            reason,
        ])

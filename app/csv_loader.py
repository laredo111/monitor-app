from __future__ import annotations

import csv
import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import List, Tuple


@dataclass(frozen=True)
class LineTarget:
    site_name: str
    role: str            # "MAIN" / "BACKUP"
    line_code: str
    ip: str
    enabled: bool = True
    # Daily ranges, in minutes since midnight, during which the line is not checked.
    # start > end means the range crosses midnight.
    skip_hours: Tuple[Tuple[int, int], ...] = ()

    @property
    def target_id(self) -> str:
        return f"{self.site_name}|{self.role}|{self.line_code}|{self.ip}"

    def is_paused(self, now: datetime) -> bool:
        """True while 'now' is inside one of the skip ranges (start included, end not)."""
        m = now.hour * 60 + now.minute
        for start, end in self.skip_hours:
            if start < end:
                if start <= m < end:
                    return True
            elif m >= start or m < end:
                return True
        return False

    def is_monitored(self, now: datetime) -> bool:
        return self.enabled and not self.is_paused(now)


def _to_bool(v: str) -> bool:
    v = (v or "").strip()
    if v == "":
        return True
    return v not in ("0", "false", "no", "off")


_RANGE_RE = re.compile(r"(\d{1,2}):(\d{2})\s*[-\u2013]\s*(\d{1,2}):(\d{2})", re.ASCII)
_BIDI_MARKS_RE = re.compile("[\u200e\u200f\u202a-\u202e\u2066-\u2069]")


def _to_minutes(hh: str, mm: str) -> int:
    h, m = int(hh), int(mm)
    if m > 59 or h * 60 + m > 24 * 60:
        raise ValueError(f"invalid time {hh}:{mm}")
    return h * 60 + m


def parse_skip_hours(text: str) -> Tuple[Tuple[int, int], ...]:
    """
    '07:00-17:00', '17:00-07:00' (crosses midnight), or several ranges
    separated by ';'. Raises ValueError on anything else.
    """
    ranges: List[Tuple[int, int]] = []
    # Hebrew editors may insert invisible direction marks around the hours
    for part in _BIDI_MARKS_RE.sub("", text).split(";"):
        part = part.strip()
        if not part:
            continue
        match = _RANGE_RE.fullmatch(part)
        if not match:
            raise ValueError(f"expected HH:MM-HH:MM, got '{part}'")
        start = _to_minutes(match[1], match[2])
        end = _to_minutes(match[3], match[4])
        if start == end:
            raise ValueError(f"start equals end in '{part}'")
        ranges.append((start, end))
    return tuple(ranges)


def load_targets(csv_path: Path) -> Tuple[List[LineTarget], List[str]]:
    """
    Supports 'site-per-row' format:
    SiteName, MainLineCode, MainIP, BackupLineCode, BackupIP, enabled
    plus an optional SkipHours column (daily hours in which the site is not checked)
    """
    warnings: List[str] = []
    targets: List[LineTarget] = []

    if not csv_path.exists():
        raise FileNotFoundError(f"CSV not found: {csv_path}")

    with csv_path.open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        if not reader.fieldnames:
            raise ValueError("CSV has no header row")

        # Normalize header names (strip spaces)
        fieldnames = [h.strip() for h in reader.fieldnames if h]
        reader.fieldnames = fieldnames

        required = {"SiteName", "MainLineCode", "MainIP", "BackupLineCode", "BackupIP", "enabled"}
        missing = [c for c in required if c not in fieldnames]
        if missing:
            raise ValueError(f"CSV missing required columns: {missing}")

        for i, row in enumerate(reader, start=2):  # header = line 1
            try:
                site = (row.get("SiteName") or "").strip()
                enabled = _to_bool(row.get("enabled") or "")

                main_code = (row.get("MainLineCode") or "").strip()
                main_ip = (row.get("MainIP") or "").strip()

                backup_code = (row.get("BackupLineCode") or "").strip()
                backup_ip = (row.get("BackupIP") or "").strip()

                if not site:
                    warnings.append(f"Line {i}: SiteName is empty (skipped)")
                    continue

                try:
                    skip = parse_skip_hours(row.get("SkipHours") or "")
                except ValueError as e:
                    # A bad value must not silence the site - keep checking it
                    skip = ()
                    warnings.append(f"Line {i} ({site}): SkipHours ignored, site is always checked ({e})")

                # MAIN
                if main_ip and main_code:
                    targets.append(LineTarget(site, "MAIN", main_code, main_ip, enabled, skip))
                else:
                    warnings.append(f"Line {i} ({site}): missing MainIP/MainLineCode (MAIN skipped)")

                # BACKUP (optional)
                if backup_ip and backup_code:
                    targets.append(LineTarget(site, "BACKUP", backup_code, backup_ip, enabled, skip))
                else:
                    # no warning when backup is empty - it's valid
                    pass

            except Exception as e:
                warnings.append(f"Line {i}: parse error: {e}")

    return targets, warnings

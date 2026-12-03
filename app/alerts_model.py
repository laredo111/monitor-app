from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Dict, List

from PySide6.QtCore import QAbstractTableModel, QModelIndex, Qt
from PySide6.QtGui import QColor

from .notes_store import Note, alert_key

NOTES_COLUMN = 6


@dataclass(frozen=True)
class AlertRow:
    site_name: str
    role: str
    line_code: str
    ip: str
    down_since: datetime
    fail_streak: int
    severity: str  # "CRITICAL" / "DEGRADED"

    @property
    def key(self) -> str:
        return alert_key(self.site_name, self.role)

    @property
    def role_label(self) -> str:
        return "ראשי" if self.role == "MAIN" else "גיבוי"

    def to_dict(self) -> dict:
        return {
            "site_name": self.site_name,
            "role": self.role,
            "line_code": self.line_code,
            "ip": self.ip,
            "down_since": self.down_since.isoformat(),
            "fail_streak": self.fail_streak,
            "severity": self.severity,
        }

    @staticmethod
    def from_dict(d: dict) -> "AlertRow":
        return AlertRow(
            site_name=d["site_name"],
            role=d["role"],
            line_code=d["line_code"],
            ip=d["ip"],
            down_since=datetime.fromisoformat(d["down_since"]),
            fail_streak=int(d.get("fail_streak", 0)),
            severity=d.get("severity", "DEGRADED"),
        )


class AlertsTableModel(QAbstractTableModel):
    headers = ["אתר", "סוג קו", "קוד קו", "IP", "נפל ב-", "משך נפילה", "טיפול"]

    def __init__(self) -> None:
        super().__init__()
        self._rows: List[AlertRow] = []
        self._notes: Dict[str, Note] = {}

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:
        return len(self._rows)

    def columnCount(self, parent: QModelIndex = QModelIndex()) -> int:
        return len(self.headers)

    def headerData(self, section: int, orientation: Qt.Orientation, role: int = Qt.DisplayRole):
        if role != Qt.DisplayRole:
            return None
        if orientation == Qt.Horizontal:
            return self.headers[section]
        return section + 1

    def set_alerts(self, alerts: List[AlertRow]) -> None:
        alerts = list(alerts)
        if alerts == self._rows:
            return  # nothing changed - keep the selection
        self.beginResetModel()
        self._rows = alerts
        self.endResetModel()

    def set_notes(self, notes: Dict[str, Note]) -> None:
        self._notes = dict(notes)
        if self._rows:
            self.dataChanged.emit(
                self.index(0, NOTES_COLUMN),
                self.index(len(self._rows) - 1, NOTES_COLUMN),
                [Qt.DisplayRole, Qt.ToolTipRole],
            )

    def row_at(self, row: int) -> AlertRow:
        return self._rows[row]

    def _note_text(self, row: AlertRow) -> str:
        # רק הטקסט. מי כתב ומתי נרשם בלוג של עמדת הניטור
        note = self._notes.get(row.key)
        return note.text if note else ""

    def data(self, index: QModelIndex, role: int = Qt.DisplayRole):
        if not index.isValid():
            return None

        row = self._rows[index.row()]
        col = index.column()

        if role == Qt.DisplayRole:
            if col == 0:
                return row.site_name
            if col == 1:
                return row.role_label
            if col == 2:
                return row.line_code
            if col == 3:
                return row.ip
            if col == 4:
                return row.down_since.strftime("%d/%m/%Y %H:%M:%S")
            if col == 5:
                total = int((datetime.now() - row.down_since).total_seconds())
                hh = total // 3600
                mm = (total % 3600) // 60
                ss = total % 60
                return f"{hh:02d}:{mm:02d}:{ss:02d}"
            if col == NOTES_COLUMN:
                return self._note_text(row)

        if role == Qt.ToolTipRole and col == NOTES_COLUMN:
            return self._note_text(row) or "לחיצה כפולה להוספת הערת טיפול"

        if role == Qt.TextAlignmentRole:
            return Qt.AlignVCenter | Qt.AlignCenter

        # צבע שורה לפי חומרה
        if role == Qt.BackgroundRole:
            if row.severity == "CRITICAL":
                return QColor("#7a0000")   # אדום כהה
            return QColor("#8a5a00")       # כתום כהה

        return None

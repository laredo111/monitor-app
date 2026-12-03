from __future__ import annotations

from typing import Sequence

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
)


class NoteDialog(QDialog):
    """
    Edit the support note of one alert. The field is a combo box: pick a preset,
    type free text, or both (e.g. a preset followed by the ticket number).
    """

    def __init__(self, parent, site_name: str, role_label: str, current_text: str, presets: Sequence[str]) -> None:
        super().__init__(parent)
        self.setWindowTitle("טיפול בתקלה")
        self.setLayoutDirection(Qt.RightToLeft)
        self.setMinimumWidth(560)

        font = self.font()
        font.setPointSize(14)
        self.setFont(font)

        self.cleared = False

        title = QLabel(f"{site_name} – קו {role_label}")
        title_font = title.font()
        title_font.setBold(True)
        title_font.setPointSize(16)
        title.setFont(title_font)

        self.combo = QComboBox()
        self.combo.setEditable(True)
        self.combo.setInsertPolicy(QComboBox.NoInsert)
        self.combo.addItems(list(presets))
        self.combo.setCurrentText(current_text)
        self.combo.lineEdit().setPlaceholderText("בחר מהרשימה או כתוב חופשי (למשל מספר קריאה)")

        btn_save = QPushButton("שמור")
        btn_save.setDefault(True)
        btn_save.clicked.connect(self.accept)

        btn_clear = QPushButton("נקה הערה")
        btn_clear.clicked.connect(self._clear)
        btn_clear.setEnabled(bool(current_text))

        btn_cancel = QPushButton("ביטול")
        btn_cancel.clicked.connect(self.reject)

        buttons = QHBoxLayout()
        buttons.addWidget(btn_save)
        buttons.addWidget(btn_clear)
        buttons.addStretch(1)
        buttons.addWidget(btn_cancel)

        layout = QVBoxLayout(self)
        layout.addWidget(title)
        layout.addWidget(QLabel("מה נעשה:"))
        layout.addWidget(self.combo)
        layout.addSpacing(8)
        layout.addLayout(buttons)

        self.combo.setFocus()
        self.combo.lineEdit().selectAll()

    def _clear(self) -> None:
        self.cleared = True
        self.accept()

    def text(self) -> str:
        return "" if self.cleared else self.combo.currentText().strip()

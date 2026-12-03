from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
import getpass
from pathlib import Path
import threading
import time

from PySide6.QtCore import QModelIndex, QObject, QThread, QTimer, Qt, Signal
from PySide6.QtGui import QPalette, QColor
from PySide6.QtWidgets import (
    QMainWindow,
    QStatusBar,
    QTableView,
    QWidget,
    QVBoxLayout,
    QLabel,
    QHeaderView,
    QMessageBox,
)

from .alerts_model import AlertsTableModel, AlertRow, NOTES_COLUMN
from .app_config import load_config
from .csv_loader import load_targets, LineTarget
from .logger_setup import setup_logger
from .monitor_core import MonitorCore
from .note_dialog import NoteDialog
from .notes_store import (
    Note,
    append_history,
    delete_note,
    read_notes,
    read_status,
    write_note,
    write_status,
)
from .ping_engine import ping_once_windows
import winsound


# How often the notes folder is re-read (monitor and support stations)
NOTES_POLL_MS = 3_000
# A note with no active alert is archived and removed after this long. Long
# enough that after a monitor restart the alerts are back before notes go.
ORPHAN_NOTE_GRACE = timedelta(minutes=10)
# Support station: warn when status.json has not changed for this long
STATUS_STALE_AFTER = timedelta(seconds=60)
# Support station: tolerate short read failures (file being swapped) before warning
CONNECTION_GRACE = timedelta(seconds=15)


# ---------------------------------------------------------------------------
# Background worker – runs the ping cycle off the main thread
# ---------------------------------------------------------------------------

class _PingWorker(QThread):
    """
    Submits pings to the thread pool and collects results in a background
    thread, so the Qt main thread (and its event loop) is never blocked.
    """

    done = Signal(object)  # emits list[tuple[LineTarget, bool]]

    def __init__(
        self,
        targets: list[LineTarget],
        pool: ThreadPoolExecutor,
        logger,
    ) -> None:
        super().__init__()
        self._targets = targets
        self._pool = pool
        self._logger = logger

    # Total wall-clock budget for spreading out ICMP submissions, regardless
    # of how many targets there are. A fixed 50ms-per-target delay (the
    # original fix) takes 10s to just submit 200 targets - longer than the
    # whole ping cycle interval. Spreading over a fixed budget instead keeps
    # the burst-avoidance benefit without that blowing up at scale.
    _SUBMIT_SPREAD_BUDGET_SEC = 5.0

    def run(self) -> None:
        start = time.monotonic()

        n = len(self._targets)
        delay = min(0.05, self._SUBMIT_SPREAD_BUDGET_SEC / n) if n else 0.0

        futures = []
        for t in self._targets:
            futures.append((t, self._pool.submit(ping_once_windows, t.ip, 1000)))
            if delay:
                time.sleep(delay)
        submit_elapsed = time.monotonic() - start

        results: list[tuple[LineTarget, bool]] = []
        for t, fut in futures:
            try:
                res = fut.result(timeout=6)
                results.append((t, res.ok))
            except Exception:
                self._logger.exception(
                    'Ping exception site="%s" role=%s ip=%s',
                    t.site_name, t.role, t.ip,
                )
                results.append((t, False))

        total_elapsed = time.monotonic() - start
        self._logger.info(
            "CYCLE | targets=%d submit_sec=%.2f total_sec=%.2f",
            n, submit_elapsed, total_elapsed,
        )
        self.done.emit(results)


class _ClientReader(QObject):
    """
    Support station: reads status.json + notes off the main thread. When the
    monitor PC is off, a UNC read can hang for ~40 seconds; the window must
    stay responsive meanwhile. A daemon thread (not QThread) so a read that is
    still stuck never blocks closing the app.
    """

    done = Signal(object)  # emits (updated_at, rows, notes) or an Exception

    def __init__(self) -> None:
        super().__init__()
        self.busy = False

    def start(self, shared_dir: Path) -> None:
        self.busy = True
        threading.Thread(target=self._run, args=(shared_dir,), daemon=True).start()

    def _run(self, shared_dir: Path) -> None:
        try:
            updated_at, alert_dicts = read_status(shared_dir)
            rows = [AlertRow.from_dict(d) for d in alert_dicts]
            notes = read_notes(shared_dir)
            result = (updated_at, rows, notes)
        except Exception as e:  # OSError, bad JSON, missing keys
            result = e
        self.done.emit(result)  # queued to the main thread


class MainWindow(QMainWindow):
    def __init__(self) -> None:
        super().__init__()
        self._prev_active_alert_ids: set[str] = set()
        self._paused_sites: set[str] = set()  # אתרים שנמצאים כרגע בשעות ללא בדיקה
        self.setMinimumSize(1100, 650)
        # בסיס + לוגים
        self.base_dir = Path.cwd()
        self.logger = setup_logger(self.base_dir)

        # config.json: מצב העמדה (ניטור / תומך) והגדרות הערות הטיפול
        self.config, config_error = load_config(self.base_dir)
        if config_error:
            self.logger.warning("CONFIG | config.json ignored, using defaults: %s", config_error)
        self.is_client = self.config.is_client
        # בעמדת תומך ההערות הן כל הטעם, לכן תמיד פעילות
        self.notes_enabled = self.is_client or self.config.notes.enabled
        self.shared_dir = self.config.notes.shared_dir
        self.user_name = getpass.getuser()

        self.notes: dict[str, Note] = {}
        self._current_rows: dict[str, AlertRow] = {}       # key -> alert, to log the note when it closes
        self._orphan_since: dict[str, datetime] = {}        # note key -> first time seen without an alert
        self._shared_error: str | None = None               # last shared-folder error, logged once
        self._notes_loaded = False                          # first read only loads; later reads log changes
        self.history_path = self.base_dir / "logs" / "notes_history.csv"

        if self.is_client:
            self.setWindowTitle("עמדת תומך – תקלות פעילות")
            self._init_client_state()
        else:
            self.setWindowTitle("ניטור קווי תקשורת – תקלות פעילות")
            self._init_monitor_state()

        self._build_ui()

        if config_error:
            QMessageBox.warning(
                self,
                "שגיאה בקובץ config.json",
                "לא הצלחתי לקרוא את config.json, ממשיכים עם הגדרות ברירת מחדל"
                " (עמדת ניטור, בלי הערות טיפול).\n\n" + config_error,
            )

        if self.is_client:
            self._start_client_timers()
        else:
            self._start_monitor_timers()

        self._refresh_status_bar()

    # ------------------------------------------------------------------
    # Setup
    # ------------------------------------------------------------------

    def _init_monitor_state(self) -> None:
        self.logger.info("START | app booting | base_dir=%s", str(self.base_dir))
        self.logger.info(
            "CONFIG | ping_interval_sec=%s down_after=%s up_after=%s workers=%s",
            10, 3, 2, 60
        )
        self.logger.info(
            "FILES | csv=%s log_file=%s",
            str(self.base_dir / "sites.csv"),
            str(self.base_dir / "logs" / "monitor.log"),
        )
        self.logger.info(
            "NOTES | enabled=%s shared_dir=%s", self.notes_enabled, str(self.shared_dir)
        )
        if self.notes_enabled:
            try:
                self.shared_dir.mkdir(parents=True, exist_ok=True)
            except OSError as e:
                self._report_shared_error("cannot create shared folder", e)

        # טוענים targets מה-CSV
        self.targets: list[LineTarget] = []
        self._load_csv()

        # Core state
        self.core = MonitorCore(down_after=3, up_after=2)
        self.core.ensure_targets(self.targets)
        self._apply_disabled_now()  # ✅ מוחק התראות לקווים disabled מיד

        # ThreadPool for pings – size matched to actual target count (never more
        # than needed, never fewer than 4).  Significantly reduces thread
        # overhead compared to the old hard-coded 60-worker pool.
        n_workers = min(max(len(self.targets), 4), 60)
        self.pool = ThreadPoolExecutor(max_workers=n_workers)

        # Background ping worker state
        self._ping_worker: _PingWorker | None = None
        self._ping_now: datetime = datetime.now()

        # CSV reload tracking
        self.csv_path = self.base_dir / "sites.csv"
        self.csv_mtime = self.csv_path.stat().st_mtime if self.csv_path.exists() else 0

    def _init_client_state(self) -> None:
        # עמדת תומך: לא קוראת sites.csv ולא מריצה פינגים - רק מציגה את מה שעמדת הניטור כותבת
        self.logger.info("START | support station | shared_dir=%s", str(self.shared_dir))
        self.targets = []
        self.pool = None
        self._client_last_ok: datetime | None = None
        self._client_started_at = datetime.now()
        self._client_status_stamp: datetime | None = None
        self._client_status_changed_at = datetime.now()
        self._client_reader = _ClientReader()
        self._client_reader.done.connect(self._on_client_read)

    def _build_ui(self) -> None:
        # Model + View
        self.model = AlertsTableModel()
        self.table = QTableView()
        self.table.setModel(self.model)

        # ✅ הסתרה מלאה של "עמודת מספרי השורות"
        vh = self.table.verticalHeader()
        vh.hide()
        vh.setFixedWidth(0)

        # hide row header completely + no frame
        self.table.setFrameShape(QTableView.NoFrame)

        # hide scrollbars (TV mode)
        self.table.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.table.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)

        # avoid layout margins that can look like a column
        self.table.setContentsMargins(0, 0, 0, 0)

        # RTL + TV
        self.table.setLayoutDirection(Qt.RightToLeft)

        font = self.table.font()
        font.setPointSize(20)
        font.setBold(True)
        self.table.setFont(font)

        # גובה שורות
        self.table.verticalHeader().setDefaultSectionSize(52)

        self.table.setTextElideMode(Qt.ElideNone)
        self.table.horizontalHeader().setTextElideMode(Qt.ElideNone)
        self.table.setWordWrap(False)

        # צבעים כלליים לטבלה
        pal = self.table.palette()
        pal.setColor(QPalette.Base, QColor("#1e1e1e"))
        pal.setColor(QPalette.AlternateBase, QColor("#2a2a2a"))
        pal.setColor(QPalette.Text, QColor("#ffffff"))
        pal.setColor(QPalette.Highlight, QColor("#3d3d3d"))
        pal.setColor(QPalette.HighlightedText, QColor("#ffffff"))
        self.table.setPalette(pal)

        self.table.setAlternatingRowColors(True)

        header_font = self.table.horizontalHeader().font()
        header_font.setPointSize(18)
        header_font.setBold(True)
        self.table.horizontalHeader().setFont(header_font)
        self.table.horizontalHeader().setStyleSheet(
            "QHeaderView::section { color: white; background-color: #333333; }"
        )

        self.table.setSortingEnabled(True)
        self.table.setSelectionBehavior(QTableView.SelectRows)
        self.table.setSelectionMode(QTableView.SingleSelection)
        self.table.setEditTriggers(QTableView.NoEditTriggers)

        header = self.table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.Stretch)  # אתר
        header.setSectionResizeMode(1, QHeaderView.Fixed)
        self.table.setColumnWidth(1, 140)
        header.setSectionResizeMode(2, QHeaderView.Fixed)
        self.table.setColumnWidth(2, 140)
        header.setSectionResizeMode(3, QHeaderView.Fixed)
        self.table.setColumnWidth(3, 210)
        header.setSectionResizeMode(4, QHeaderView.Fixed)
        self.table.setColumnWidth(4, 340)
        header.setSectionResizeMode(5, QHeaderView.Fixed)
        self.table.setColumnWidth(5, 190)

        if self.notes_enabled:
            # המקום הפנוי מתחלק שווה בשווה בין שם האתר לעמודת "טיפול"
            header.setSectionResizeMode(NOTES_COLUMN, QHeaderView.Stretch)
            self.table.doubleClicked.connect(self._edit_note)
        else:
            self.table.setColumnHidden(NOTES_COLUMN, True)

        # פס אזהרה (עמדת תומך: אין חיבור / עמדת הניטור לא מעדכנת)
        self.banner = QLabel("")
        self.banner.setAlignment(Qt.AlignCenter)
        self.banner.setStyleSheet(
            "background-color: #b00020; color: white; font-size: 20px; font-weight: bold; padding: 8px;"
        )
        self.banner.hide()

        # Layout
        central = QWidget()
        layout = QVBoxLayout(central)
        layout.addWidget(self.banner)
        layout.addWidget(self.table)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        self.setCentralWidget(central)

        # Status bar
        self.status = QStatusBar()
        self.setStatusBar(self.status)

        self.lbl_last = QLabel("בדיקה אחרונה: --:--:--")
        self.lbl_last.setStyleSheet("color: white; font-size: 16px;")

        self.lbl_counts = QLabel("")
        self.lbl_counts.setStyleSheet("color: white; font-size: 16px;")

        self.status.addPermanentWidget(self.lbl_last)
        self.status.addPermanentWidget(self.lbl_counts)

    def _start_monitor_timers(self) -> None:
        # Timer לעדכון duration (כל שניה)
        self.ui_tick = QTimer(self)
        self.ui_tick.setInterval(1000)
        self.ui_tick.timeout.connect(self._tick_ui)
        self.ui_tick.start()

        # Timer לבדיקות ping (כל 10 שניות)
        self.ping_timer = QTimer(self)
        self.ping_timer.setInterval(10_000)
        self.ping_timer.timeout.connect(self._run_ping_cycle)
        self.ping_timer.start()

        # CSV auto reload every 30 seconds
        self.csv_timer = QTimer(self)
        self.csv_timer.setInterval(30_000)
        self.csv_timer.timeout.connect(self._check_csv_reload)
        self.csv_timer.start()

        # הערות טיפול מעמדות התומכים
        if self.notes_enabled:
            self.notes_timer = QTimer(self)
            self.notes_timer.setInterval(NOTES_POLL_MS)
            self.notes_timer.timeout.connect(self._refresh_notes_monitor)
            self.notes_timer.start()

        # ריצה ראשונה מיד
        QTimer.singleShot(200, self._run_ping_cycle)

    def _start_client_timers(self) -> None:
        self.ui_tick = QTimer(self)
        self.ui_tick.setInterval(1000)
        self.ui_tick.timeout.connect(self._tick_ui)
        self.ui_tick.start()

        self.client_timer = QTimer(self)
        self.client_timer.setInterval(NOTES_POLL_MS)
        self.client_timer.timeout.connect(self._poll_client)
        self.client_timer.start()

        QTimer.singleShot(200, self._poll_client)

    def closeEvent(self, event) -> None:
        if self.is_client:
            self.client_timer.stop()
        if self.pool is not None:
            try:
                self.pool.shutdown(wait=False, cancel_futures=True)
            except Exception:
                pass
        super().closeEvent(event)

    def _base_dir(self) -> Path:
        return self.base_dir

    # ------------------------------------------------------------------
    # Monitor station: CSV + pings
    # ------------------------------------------------------------------

    def _apply_disabled_now(self) -> None:
        """
        ✅ מוחק מצב DOWN לקווים שהוגדרו enabled=0
        כך שההתראות ייעלמו מיד.
        """
        try:
            disabled_ids = {t.target_id for t in self.targets if not getattr(t, "enabled", True)}
            if disabled_ids:
                self.core.disable_targets(disabled_ids)
        except Exception:
            # לא להפיל UI על זה
            self.logger.exception("Failed applying disabled targets")

    def _apply_paused_now(self, now: datetime) -> None:
        """
        מאפס מצב לקווים שנמצאים בשעות ללא בדיקה (SkipHours), כך שההתראות
        נעלמות, ובסוף ההפסקה הספירה מתחילה מחדש. רושם ללוג כניסה ויציאה.
        """
        paused = [t for t in self.targets if t.enabled and t.is_paused(now)]
        self.core.disable_targets({t.target_id for t in paused})

        paused_sites = {t.site_name for t in paused}
        for site in sorted(paused_sites - self._paused_sites):
            self.logger.info('PAUSE  | site="%s" entered SkipHours', site)
        for site in sorted(self._paused_sites - paused_sites):
            self.logger.info('RESUME | site="%s" no longer paused', site)
        self._paused_sites = paused_sites

    def _check_csv_reload(self) -> None:
        if not self.csv_path.exists():
            return

        try:
            mtime = self.csv_path.stat().st_mtime
        except OSError:
            return

        if mtime <= self.csv_mtime:
            return

        self.csv_mtime = mtime
        self.logger.info("CSV CHANGE DETECTED – reloading")

        try:
            targets, warnings_list = load_targets(self.csv_path)
        except Exception as e:
            self.logger.error("CSV reload failed: %s", e)
            return

        old_count = len(self.targets)
        self.targets = targets

        # חשוב: לא מאפס state, רק מוסיף state לחדשים
        self.core.ensure_targets(self.targets)

        # ✅ מוחק מיד התראות לקווים שהפכו ל-enabled=0
        self._apply_disabled_now()

        self.logger.info("CSV RELOADED | targets: %d -> %d", old_count, len(self.targets))

        if warnings_list:
            self.logger.warning("CSV reload warnings: %s", " | ".join(warnings_list))

        # אופציונלי: ריצה מיידית אחרי שינוי CSV
        self._run_ping_cycle()

    def _load_csv(self) -> None:
        csv_path = self._base_dir() / "sites.csv"
        try:
            self.targets, warnings_list = load_targets(csv_path)
        except Exception as e:
            QMessageBox.critical(self, "שגיאה בטעינת CSV", f"לא הצלחתי לקרוא את sites.csv\n\n{e}")
            self.targets = []
            return

        if warnings_list:
            self.logger.warning("CSV warnings: %s", " | ".join(warnings_list))
            QMessageBox.warning(
                self,
                "אזהרות בטעינת CSV",
                "הקובץ נטען, אבל יש אזהרות.\nנמשיך בכל זאת.\n\n"
                + "\n".join(warnings_list[:12])
                + ("\n..." if len(warnings_list) > 12 else "")
            )

        self.logger.info(
            "Loaded CSV: sites=%d lines=%d",
            len({t.site_name for t in self.targets}),
            len(self.targets),
        )
        main_count = sum(1 for t in self.targets if t.role == "MAIN")
        backup_count = sum(1 for t in self.targets if t.role == "BACKUP")
        enabled_count = sum(1 for t in self.targets if getattr(t, "enabled", True))
        self.logger.info(
            "Loaded CSV details: main=%d backup=%d enabled=%d disabled=%d",
            main_count, backup_count, enabled_count, len(self.targets) - enabled_count
        )

    def _run_ping_cycle(self) -> None:
        """
        Start a ping cycle in a background thread.
        If the previous cycle is still running, skip this tick to avoid
        piling up workers (can happen if targets are all timing out).
        """
        if not self.targets:
            return

        # Skip if a worker is still busy from the previous cycle
        if self._ping_worker is not None and self._ping_worker.isRunning():
            return

        # ✅ מנטרים רק enabled, ורק מחוץ לשעות SkipHours
        now = datetime.now()
        self._apply_paused_now(now)
        active_targets = [t for t in self.targets if t.is_monitored(now)]

        # אם אין קווים פעילים – מנקים תצוגה ומעדכנים סטטוס
        if not active_targets:
            self._prev_active_alert_ids = set()
            self._apply_rows([], now)
            return

        # Snapshot "now" so all results in this cycle share the same timestamp
        self._ping_now = now

        # Launch worker – result collection happens off the main thread
        self._ping_worker = _PingWorker(active_targets, self.pool, self.logger)
        self._ping_worker.done.connect(self._on_ping_results)
        self._ping_worker.start()

    def _on_ping_results(self, results: list) -> None:
        """
        Called on the main thread (via Qt signal) when the background
        ping worker has collected all results.
        """
        now = self._ping_now
        went_down_events: list[str] = []
        went_up_events: list[str] = []

        for t, res_ok in results:
            went_down, went_up = self.core.update_one(t, ok=res_ok, now=now)
            if went_down:
                went_down_events.append(f'{t.site_name} {t.role} {t.line_code} {t.ip}')
            if went_up:
                went_up_events.append(f'{t.site_name} {t.role} {t.line_code} {t.ip}')

        # לוג אירועים בלבד
        for msg in went_down_events:
            self.logger.error("DOWN | %s", msg)
        for msg in went_up_events:
            self.logger.info("UP   | %s", msg)

        # ✅ בונים רשימת התראות להצגה (רק קווים פעילים שלא בשעות SkipHours)
        active_targets = [t for t in self.targets if t.is_monitored(now)]
        active_alerts = self.core.get_active_alerts(active_targets)

        rows = [
            AlertRow(
                site_name=a.site_name,
                role=a.role,
                line_code=a.line_code,
                ip=a.ip,
                down_since=a.down_since,
                fail_streak=a.fail_streak,
                severity=getattr(a, "severity", "DEGRADED"),
            )
            for a in active_alerts
        ]

        # ---- Beep once per cycle if NEW alerts appeared ----
        current_ids = {
            f"{r.site_name}|{r.role}|{r.line_code}|{r.ip}"
            for r in rows
        }
        new_ids = current_ids - self._prev_active_alert_ids
        if new_ids:
            try:
                winsound.Beep(1000, 800)
            except Exception:
                pass
        self._prev_active_alert_ids = current_ids
        # -----------------------------------------------------

        self._apply_rows(rows, now)

    def _apply_rows(self, rows: list[AlertRow], now: datetime) -> None:
        """Show the cycle's alerts, close notes of alerts that ended, publish status."""
        new_rows = {r.key: r for r in rows}
        if self.notes_enabled:
            closed = [self._current_rows[k] for k in self._current_rows.keys() - new_rows.keys()]
            if closed:
                self._close_notes(closed, now)
            self._publish_status(rows, now)
        self._current_rows = new_rows

        self.model.set_alerts(rows)
        self.lbl_last.setText("בדיקה אחרונה: " + now.strftime("%H:%M:%S"))
        self._refresh_status_bar()

    # ------------------------------------------------------------------
    # Monitor station: notes + status in the shared folder
    # ------------------------------------------------------------------

    def _report_shared_error(self, what: str, err: Exception) -> None:
        # Logged once per outage, not every few seconds
        msg = f"{what}: {err}"
        if self._shared_error is None:
            self.logger.warning("NOTES | shared folder problem | %s", msg)
        self._shared_error = msg

    def _report_shared_ok(self) -> None:
        if self._shared_error is not None:
            self.logger.info("NOTES | shared folder reachable again")
        self._shared_error = None

    def _publish_status(self, rows: list[AlertRow], now: datetime) -> None:
        try:
            write_status(self.shared_dir, [r.to_dict() for r in rows], now)
            self._report_shared_ok()
        except OSError as e:
            # הניטור ממשיך לעבוד גם בלי התיקייה המשותפת
            self._report_shared_error("status.json write failed", e)

    def _archive_and_delete(self, note: Note, now: datetime, reason: str, row: AlertRow | None = None) -> None:
        if note.text:
            try:
                append_history(
                    self.history_path, note, now, reason,
                    line_code=row.line_code if row else "",
                    down_since=row.down_since if row else None,
                )
            except OSError as e:
                self.logger.warning("NOTES | history write failed: %s", e)
            self.logger.info(
                'NOTE CLOSED | site="%s" role=%s reason=%s author=%s text="%s"',
                note.site_name, note.role, reason, note.author, note.text,
            )
        delete_note(self.shared_dir, note.key)

    def _close_notes(self, closed_rows: list[AlertRow], now: datetime) -> None:
        """The alert ended (line back up, disabled or paused): archive its note."""
        try:
            notes = read_notes(self.shared_dir)
        except OSError as e:
            self._report_shared_error("notes read failed", e)
            return  # the orphan cleanup will catch them later

        for row in closed_rows:
            note = notes.pop(row.key, None)
            if note is None:
                continue
            try:
                self._archive_and_delete(note, now, "הקו חזר / ההתראה נסגרה", row)
            except OSError as e:
                self._report_shared_error("note delete failed", e)
            self._orphan_since.pop(row.key, None)

        self.notes = notes
        self.model.set_notes(notes)

    def _refresh_notes_monitor(self) -> None:
        try:
            notes = read_notes(self.shared_dir)
        except OSError as e:
            self._report_shared_error("notes read failed", e)
            return

        now = datetime.now()
        for key, note in list(notes.items()):
            # מי כתב ומתי לא מוצג בטבלה - נרשם כאן בלוג של עמדת הניטור
            prev = self.notes.get(key)
            if self._notes_loaded and (prev is None or prev.updated_at != note.updated_at or prev.text != note.text):
                self.logger.info(
                    'NOTE %s | site="%s" role=%s author=%s at=%s text="%s"',
                    "CLEARED" if not note.text else ("NEW" if prev is None else "CHANGED"),
                    note.site_name, note.role, note.author, note.updated_at.strftime("%H:%M:%S"), note.text,
                )
            try:
                if not note.text:
                    # התומך ניקה את ההערה
                    delete_note(self.shared_dir, key)
                    del notes[key]
                    continue

                if key in self._current_rows:
                    self._orphan_since.pop(key, None)
                    continue

                # הערה בלי התראה פעילה (נכתבה בדיוק כשהקו חזר, או שהתוכנה הופעלה מחדש)
                first_seen = self._orphan_since.setdefault(key, now)
                if now - first_seen >= ORPHAN_NOTE_GRACE:
                    self._archive_and_delete(note, now, "אין התראה פעילה")
                    del notes[key]
            except OSError as e:
                self._report_shared_error("note cleanup failed", e)

        self._orphan_since = {k: v for k, v in self._orphan_since.items() if k in notes}
        self.notes = notes
        self._notes_loaded = True
        self.model.set_notes(notes)

    # ------------------------------------------------------------------
    # Support station: read status + notes
    # ------------------------------------------------------------------

    def _show_banner(self, text: str | None) -> None:
        if text:
            self.banner.setText(text)
            self.banner.show()
        else:
            self.banner.hide()

    def _client_connection_lost(self, now: datetime) -> bool:
        last_ok = self._client_last_ok or self._client_started_at
        return now - last_ok >= CONNECTION_GRACE

    def _show_no_connection(self) -> None:
        self._show_banner(f"⚠ אין חיבור לעמדת הניטור ({self.shared_dir})")

    def _poll_client(self) -> None:
        if self._client_reader.busy:
            # הקריאה הקודמת עדיין תקועה (מחשב הניטור כבוי?) - לא מחכים לה כדי להזהיר
            if self._client_connection_lost(datetime.now()):
                self._shared_error = self._shared_error or "read in progress for too long"
                self._show_no_connection()
            return
        self._client_reader.start(self.shared_dir)

    def _on_client_read(self, result) -> None:
        self._client_reader.busy = False
        now = datetime.now()
        if isinstance(result, Exception):
            # קובץ שמתחלף ברגע הקריאה נכשל לפעמים - מזהירים רק אם זה נמשך
            if self._client_last_ok is None or self._client_connection_lost(now):
                if self._shared_error is None:
                    self.logger.warning("CLIENT | cannot read shared folder: %s", result)
                self._shared_error = str(result)
                self._show_no_connection()
            return

        updated_at, rows, notes = result
        if self._shared_error is not None:
            self.logger.info("CLIENT | shared folder reachable again")
            self._shared_error = None
        self._client_last_ok = now

        # עמדת הניטור כותבת status.json בכל סבב. אם הוא לא משתנה - היא תקועה או כבויה.
        # נמדד לפי השעון המקומי, כך שהפרש שעונים בין המחשבים לא משנה.
        if updated_at != self._client_status_stamp:
            self._client_status_stamp = updated_at
            self._client_status_changed_at = now
        if now - self._client_status_changed_at >= STATUS_STALE_AFTER:
            self._show_banner(f"⚠ עמדת הניטור לא מעדכנת מאז {updated_at:%H:%M:%S}")
        else:
            self._show_banner(None)

        self._current_rows = {r.key: r for r in rows}
        self.model.set_alerts(rows)
        self.notes = notes
        self.model.set_notes(notes)
        self.lbl_last.setText("עדכון אחרון מעמדת הניטור: " + updated_at.strftime("%H:%M:%S"))
        self._refresh_status_bar()

    # ------------------------------------------------------------------
    # Note editing (both stations)
    # ------------------------------------------------------------------

    def _edit_note(self, index: QModelIndex) -> None:
        if not index.isValid():
            return
        row = self.model.row_at(index.row())
        current = self.notes.get(row.key)

        if self.is_client and self._shared_error is not None:
            # כתיבה לתיקייה לא זמינה הייתה תוקעת את החלון לעשרות שניות
            QMessageBox.warning(self, "שמירת הערה", "אין חיבור לעמדת הניטור, לא ניתן לשמור הערה כרגע.")
            return

        dlg = NoteDialog(
            self, row.site_name, row.role_label,
            current.text if current else "",
            self.config.notes.presets,
        )
        if dlg.exec() != NoteDialog.Accepted:
            return

        text = dlg.text()
        if current is None and not text:
            return
        try:
            write_note(self.shared_dir, row.site_name, row.role, text, self.user_name)
        except OSError as e:
            self.logger.warning("NOTES | save failed: %s", e)
            QMessageBox.critical(self, "שמירת הערה", f"לא הצלחתי לשמור את ההערה.\n\n{e}")
            return

        if self.is_client:
            self.logger.info(
                'NOTE SAVED | site="%s" role=%s author=%s text="%s"',
                row.site_name, row.role, self.user_name, text,
            )
            self._poll_client()
        else:
            self._refresh_notes_monitor()  # logs the change in monitor.log

    # ------------------------------------------------------------------
    # UI refresh
    # ------------------------------------------------------------------

    def _tick_ui(self) -> None:
        # רענון "משך נפילה" (עמודה 5)
        if self.model.rowCount() > 0:
            top_left = self.model.index(0, 5)
            bottom_right = self.model.index(self.model.rowCount() - 1, 5)
            self.model.dataChanged.emit(top_left, bottom_right, [Qt.DisplayRole])

    def _refresh_status_bar(self) -> None:
        active_alerts = self.model.rowCount()
        if self.is_client:
            self.lbl_counts.setText(f"תקלות פעילות: {active_alerts} | עמדת תומך ({self.user_name})")
            return
        sites = len({t.site_name for t in self.targets})
        enabled_count = sum(1 for t in self.targets if getattr(t, "enabled", True))
        disabled_count = len(self.targets) - enabled_count
        self.lbl_counts.setText(
            f"תקלות פעילות: {active_alerts} | אתרים: {sites} | פעילים: {enabled_count} | מושבתים: {disabled_count}"
            f" | אתרים בהשהיה: {len(self._paused_sites)}"
        )

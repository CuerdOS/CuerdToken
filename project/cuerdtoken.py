#!/usr/bin/env python3
# -*- coding: utf-8 -*-
#
# cuerdtoken.py — CuerdToken main GUI  (PyQt6 / PySide6 compatible)

import os
import sys
import gc
import json
import subprocess
import signal
import time
import re
import fcntl
import threading
import stat
from datetime import datetime, UTC
from pathlib import Path

# ── Compatibility shim (Void Linux ships PySide6 instead of PyQt6) ─────────
try:
    from PyQt6 import QtCore, QtWidgets, QtGui
    from PyQt6.QtCore import QObject, pyqtSignal, pyqtSlot, QTimer, Qt
except ImportError:
    from PySide6 import QtCore, QtWidgets, QtGui                        # type: ignore
    from PySide6.QtCore import QObject, Signal, Slot, QTimer, Qt        # type: ignore
    sys.modules['PyQt6']              = sys.modules['PySide6']          # type: ignore
    sys.modules['PyQt6.QtWidgets']    = QtWidgets
    sys.modules['PyQt6.QtCore']       = QtCore
    sys.modules['PyQt6.QtGui']        = QtGui
    QtCore.pyqtSignal = Signal                                          # type: ignore
    QtCore.pyqtSlot   = Slot                                            # type: ignore
    QObject     = QObject
    pyqtSignal  = Signal                                                # type: ignore
    pyqtSlot    = Slot                                                  # type: ignore

from PyQt6.QtWidgets import (
    QApplication, QMainWindow, QPushButton, QVBoxLayout, QHBoxLayout,
    QWidget, QTabWidget, QProgressBar, QLabel, QTextEdit,
    QStatusBar, QToolBar, QMenu, QToolButton, QMessageBox,
    QTableWidget, QTableWidgetItem, QHeaderView, QAbstractItemView,
    QSizePolicy, QDialog, QFrame, QDialogButtonBox, QLineEdit,
)
from PyQt6.QtGui  import QAction, QIcon, QFont, QTextCursor, QPixmap
from PyQt6.QtCore import QSize

# ── Local imports (rc/ subfolder in the install layout) ────────────────────
sys.path.insert(0, str(Path(__file__).parent / 'rc'))

from translations import translator
from config       import load_config, save_config
from quick_update import is_applet_updating, show_applet_busy_dialog
import package_manager as pkg_mgr_module

# ── Icon resolution ─────────────────────────────────────────────────────────
ICON_PATHS = [
    Path('/usr/share/cuerdtoken/ctoken.svg'),
    Path('/usr/share/cuerdtoken/token.svg'),
    Path(__file__).parent / 'ctoken.svg',
    Path(__file__).parent / 'token.svg',
]


def _find_icon() -> Path | None:
    return next((p for p in ICON_PATHS if p.exists()), None)


# ── Cache helpers ───────────────────────────────────────────────────────────

_CACHE_DIR  = Path.home() / '.config' / 'cuerdtoken'
_CACHE_FILE = _CACHE_DIR / 'updates_cache.json'
_LOCK_FILE  = _CACHE_DIR / '.cache_lock'


def manage_cache(updates=None, clear: bool = False):
    _CACHE_DIR.mkdir(parents=True, exist_ok=True)
    lock_fd = None
    try:
        lock_fd = os.open(_LOCK_FILE, os.O_CREAT | os.O_RDWR)
        if clear:
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
            _CACHE_FILE.unlink(missing_ok=True)
            return True
        if updates is not None:
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
            data = {
                'updates':   updates,
                'timestamp': datetime.now(UTC).isoformat(),
                'count':     len(updates),
                'source':    'gui',
            }
            tmp = _CACHE_FILE.with_suffix('.tmp')
            tmp.write_text(json.dumps(data, indent=2))
            tmp.replace(_CACHE_FILE)
            return True
        if not _CACHE_FILE.exists():
            return []
        fcntl.flock(lock_fd, fcntl.LOCK_SH)
        return json.loads(_CACHE_FILE.read_text()).get('updates', [])
    except Exception as exc:
        print(f"[cache] {exc}")
        return [] if updates is None else False
    finally:
        if lock_fd is not None:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
                os.close(lock_fd)
            except Exception:
                pass


# ── Package update retrieval ────────────────────────────────────────────────

def get_package_updates(mgr: str) -> list[dict]:
    updates: list[dict] = []
    try:
        if mgr == 'apt':
            env = {
                **os.environ,
                'LC_ALL': 'C',
                'PATH': '/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin',
            }
            r = subprocess.run(
                ['apt', 'list', '--upgradeable'],
                capture_output=True, text=True, timeout=30, env=env,
            )
            if r.returncode == 0:
                need: list[str] = []
                for line in r.stdout.strip().splitlines():
                    if not line.strip() or 'Listing' in line or '/' not in line:
                        continue
                    name  = line.split('/')[0]
                    parts = line.split()
                    new_v = parts[1] if len(parts) > 1 else 'Unknown'
                    m     = re.search(r'upgradable from: ([^\]]+)\]', line)
                    cur   = m.group(1).strip() if m else None
                    updates.append({'name': name, 'current_version': cur,
                                    'new_version': new_v, 'type': 'apt'})
                    if cur is None:
                        need.append(name)
                if need:
                    try:
                        dq = subprocess.run(
                            ['dpkg-query', '-W', '-f=${Package}\t${Version}\n'] + need,
                            capture_output=True, text=True, timeout=15, env=env,
                        )
                        vm = {}
                        for dl in dq.stdout.strip().splitlines():
                            p = dl.split('\t', 1)
                            if len(p) == 2 and p[1].strip():
                                vm[p[0].strip()] = p[1].strip()
                        for u in updates:
                            if u['current_version'] is None:
                                u['current_version'] = vm.get(u['name'], 'Unknown')
                    except Exception:
                        for u in updates:
                            if u['current_version'] is None:
                                u['current_version'] = 'Unknown'

        elif mgr == 'xbps':
            updates = pkg_mgr_module.get_xbps_updates()

        elif mgr == 'flatpak':
            r = subprocess.run(
                ['flatpak', 'remote-ls', '--updates', '--columns=application,version'],
                capture_output=True, text=True, timeout=10,
            )
            if r.returncode == 0:
                for line in r.stdout.strip().splitlines():
                    if line.strip():
                        parts = line.split('\t')
                        updates.append({
                            'name': parts[0],
                            'current_version': 'Installed',
                            'new_version': parts[1] if len(parts) > 1 else 'Available',
                            'type': 'flatpak',
                        })
    except Exception as exc:
        print(f"[get_package_updates/{mgr}] {exc}")
    return updates


# ── Process management ──────────────────────────────────────────────────────

class ScriptManager:
    @staticmethod
    def cleanup_script(path: str | None) -> None:
        if path:
            Path(path).unlink(missing_ok=True)


class ProcessManager:
    def __init__(self):
        self.current_process: subprocess.Popen | None = None
        self.cancelled = False
        self.lock = threading.Lock()

    def cancel(self) -> None:
        with self.lock:
            self.cancelled = True
            if self.current_process and self.current_process.poll() is None:
                try:
                    pgid = os.getpgid(self.current_process.pid)
                    os.killpg(pgid, signal.SIGTERM)
                    time.sleep(0.4)
                    if self.current_process.poll() is None:
                        os.killpg(os.getpgid(self.current_process.pid), signal.SIGKILL)
                except Exception:
                    pass
        for prog in ('apt-get', 'apt', 'dpkg', 'flatpak', 'xbps-install'):
            try:
                subprocess.run(['pkill', '-KILL', '-f', prog],
                               timeout=2, capture_output=True)
            except Exception:
                pass


# ── Qt signals ──────────────────────────────────────────────────────────────

class AppSignals(QObject):
    append_output  = pyqtSignal(str)
    set_status     = pyqtSignal(str)
    operation_done = pyqtSignal(bool, str, str)
    start_pulse    = pyqtSignal()
    stop_pulse     = pyqtSignal()
    update_list    = pyqtSignal(list)


# ── Centered tab bar ─────────────────────────────────────────────────────────

class CenteredTabWidget(QTabWidget):
    """QTabWidget with tabs visually centered via expanding tab bar."""
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setDocumentMode(True)
        self.tabBar().setExpanding(True)


# ── Main window ─────────────────────────────────────────────────────────────

class CuerdTokenApp(QMainWindow):
    def __init__(self):
        super().__init__()

        cfg  = load_config()
        lang = cfg.get('language') or self._get_system_language()
        cfg['language'] = lang
        save_config(cfg)
        self.translator = translator
        self.translator.set_language(lang)

        self.sys_pkg_mgr = pkg_mgr_module.detect_package_manager()
        print(f"[INFO] Package manager: {self.sys_pkg_mgr}")

        self.setWindowTitle('CuerdToken')
        self.resize(940, 640)
        self._set_window_icon()

        self.available_updates: list[dict] = []
        self.applet_updates: dict          = {}
        self.process_manager               = ProcessManager()
        self._current_script: str | None   = None
        self._last_cache_ts: str | None    = None
        self._reload_lock                  = False

        self.signals = AppSignals()
        self.signals.append_output.connect(self._append_output_slot)
        self.signals.set_status.connect(lambda t: self._status_label.setText(t))
        self.signals.operation_done.connect(self._finish_operation_slot)
        self.signals.start_pulse.connect(self._start_pulse)
        self.signals.stop_pulse.connect(self._stop_pulse)
        self.signals.update_list.connect(self._update_list_slot)

        self._pulse_timer = QTimer(self)
        self._pulse_timer.setInterval(60)
        self._pulse_timer.timeout.connect(
            lambda: self._progress.setValue((self._progress.value() + 1) % 100)
        )

        self._build_ui()
        self.load_cached_updates()

        QTimer.singleShot(1000, self.reload_from_cache)
        QTimer.singleShot(
            0, lambda: show_applet_busy_dialog(self) if is_applet_updating() else None
        )

        for interval, slot in [
            (10000,  self.load_applet_status),
            (2000,   self.reload_from_cache),
            (300000, gc.collect),
        ]:
            t = QTimer(self)
            t.setInterval(interval)
            t.timeout.connect(slot)
            t.start()

        signal.signal(signal.SIGUSR1,
                      lambda *_: QTimer.singleShot(0, self.reload_from_cache))

    # ── Icon ───────────────────────────────────────────────────────────────

    def _set_window_icon(self) -> None:
        p = _find_icon()
        self.setWindowIcon(
            QIcon(str(p)) if p else QIcon.fromTheme('system-software-update')
        )

    # ── Dark-theme icon helper ─────────────────────────────────────────────

    def _make_icon(self, name: str, size: int = 48) -> QIcon:
            """
            Retorna un icono del tema del sistema, escalado correctamente para alta 
            densidad de píxeles (HiDPI) y recoloreado si se detecta un tema oscuro.
            """
            icon = QIcon.fromTheme(name)
            if icon.isNull():
                # Fallback manual si el tema no tiene el icono solicitado
                return icon

            # 1. Obtener el factor de escala de la pantalla (DPR)
            # Esto es vital en laptops como tu Dell Latitude para evitar que se vea borroso.
            dpr = self.devicePixelRatioF() if hasattr(self, 'devicePixelRatioF') else 1.0

            # 2. Solicitar el pixmap con la resolución real necesaria (size * dpr)
            # Usamos TransformationMode.SmoothTransformation para la mejor calidad.
            target_size = QSize(size, size)
            pixmap = icon.pixmap(
                target_size * int(dpr), 
                mode=QIcon.Mode.Normal, 
                state=QIcon.State.Off
            )
            
            # Le decimos al pixmap que represente el tamaño lógico, no el físico
            pixmap.setDevicePixelRatio(dpr)

            # 3. Detectar si el tema es oscuro para recolorear el icono
            palette = QApplication.instance().palette()
            is_dark = palette.color(QtGui.QPalette.ColorRole.Window).lightness() < 128

            if is_dark and not pixmap.isNull():
                # Color de texto del sistema para que el icono contraste (blanco o gris claro)
                fg_color = palette.color(QtGui.QPalette.ColorRole.WindowText)
                
                # Crear un nuevo mapa de bits para el resultado con el mismo DPR
                result = QtGui.QPixmap(pixmap.size())
                result.setDevicePixelRatio(dpr)
                result.fill(QtCore.Qt.GlobalColor.transparent)
                
                painter = QtGui.QPainter(result)
                # Dibujar el icono original
                painter.drawPixmap(0, 0, pixmap)
                # Aplicar el color encima manteniendo la transparencia (SourceIn)
                painter.setCompositionMode(
                    QtGui.QPainter.CompositionMode.CompositionMode_SourceIn
                )
                painter.fillRect(result.rect(), fg_color)
                painter.end()
                pixmap = result

            # 4. Retornar el QIcon reconstruido
            new_icon = QIcon()
            if not pixmap.isNull():
                new_icon.addPixmap(pixmap)
                return new_icon
            
            return icon

    # ── Build UI ───────────────────────────────────────────────────────────

    def _build_ui(self) -> None:
        central = QWidget()
        self.setCentralWidget(central)
        layout = QVBoxLayout(central)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        self._build_toolbar()

        self.tabs = CenteredTabWidget()
        layout.addWidget(self.tabs)
        self._build_updates_tab()
        self._build_process_tab()

        self.status_bar = QStatusBar()
        self.setStatusBar(self.status_bar)

        self._updates_label = QLabel()
        self.status_bar.addWidget(self._updates_label)

        self._progress = QProgressBar()
        self._progress.setRange(0, 100)
        self._progress.setMaximumWidth(180)
        self._progress.setMaximumHeight(14)
        self._progress.setTextVisible(False)
        self._progress.setVisible(False)
        self.status_bar.addPermanentWidget(self._progress)

    def _build_toolbar(self) -> None:
        tb = QToolBar()
        tb.setMovable(False)
        tb.setIconSize(QSize(20, 20))
        tb.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonIconOnly)
        # Force each QToolButton inside the toolbar to honour the 48x48 size.
        # Some styles/themes override the icon area; min/max size fixes that.
        tb.setStyleSheet(
            "QToolBar { spacing: 2px; }"
            "QToolBar QToolButton {"
            "  min-width:  40px;"
            "  min-height: 40px;"
            "  max-width:  40px;"
            "  max-height: 40px;"
            "  padding: 0px;"
            "}"
        )
        self.addToolBar(tb)

        T = self.translator.translate

        def _act(icon_name: str, tip: str, cb, checkable: bool = False):
            a = QAction(self._make_icon(icon_name, 48), '', self)
            a.setToolTip(tip)
            a.setCheckable(checkable)
            a.triggered.connect(cb)
            tb.addAction(a)
            return a

        _act('view-refresh-symbolic',      T('Refresh Updates'),      self.refresh_updates)
        _act('edit-clear-all-symbolic',    T('Clean Package Cache'),   self.clean_package_cache)
        tb.addSeparator()

        self._install_all_act = _act(
            'system-software-install-symbolic',
            T('Install All Updates'), self.install_all_updates,
        )
        self._install_all_act.setEnabled(False)

        self._install_sel_act = _act(
            'emblem-ok-symbolic',
            T('Install Selected Updates'), self.install_selected_updates,
        )
        self._install_sel_act.setEnabled(False)

        self._cancel_act = _act(
            'process-stop-symbolic',
            T('Cancel Operation'), self.cancel_current_process,
        )
        self._cancel_act.setEnabled(False)
        self._cancel_act.setVisible(False)

        tb.addSeparator()
        _act('dialog-information-symbolic', 'Eclair', self.launch_eclair)

        # Spacer pushes hamburger menu to the right
        spacer = QWidget()
        spacer.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        tb.addWidget(spacer)

        # Hamburger menu
        menu_btn = QToolButton()
        menu_btn.setIcon(self._make_icon('open-menu-symbolic', 48))
        menu_btn.setIconSize(QSize(48, 48))
        menu_btn.setFixedSize(QSize(48, 48))
        menu_btn.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        popup = QMenu(menu_btn)

        langs_menu = popup.addMenu(T('Language'))
        for display_name, code in self.translator.available_languages:
            a = QAction(display_name, langs_menu)
            a.triggered.connect(lambda _, c=code: self.change_language(c))
            langs_menu.addAction(a)

        popup.addSeparator()
        a = QAction(T('About'), popup)
        a.triggered.connect(self.show_about)
        popup.addAction(a)
        a = QAction(T('Quit'), popup)
        a.triggered.connect(self.on_quit)
        popup.addAction(a)

        menu_btn.setMenu(popup)
        tb.addWidget(menu_btn)

    def _build_updates_tab(self) -> None:
        T = self.translator.translate
        w = QWidget()
        layout = QVBoxLayout(w)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(6)

        # ── Search bar ────────────────────────────────────────────────────
        search_row = QHBoxLayout()
        search_row.setContentsMargins(0, 0, 0, 0)
        search_row.setSpacing(4)

        search_icon = QLabel()
        search_icon.setPixmap(
            self._make_icon('system-search-symbolic', 16).pixmap(QSize(16, 16))
        )
        search_row.addWidget(search_icon)

        self._search_box = QLineEdit()
        self._search_box.setPlaceholderText(T('Search packages…'))
        self._search_box.setClearButtonEnabled(True)
        self._search_box.textChanged.connect(self._filter_table)
        search_row.addWidget(self._search_box)

        layout.addLayout(search_row)

        # ── Updates table ─────────────────────────────────────────────────
        self._table = QTableWidget()
        self._table.setColumnCount(5)
        self._table.setHorizontalHeaderLabels(
            ['', T('Package'), T('Type'), T('Current'), T('New')]
        )
        hh = self._table.horizontalHeader()
        hh.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        hh.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        for col in (2, 3, 4):
            hh.setSectionResizeMode(col, QHeaderView.ResizeMode.ResizeToContents)
        self._table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self._table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self._table.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self._table.setAlternatingRowColors(True)
        self._table.setShowGrid(False)
        self._table.verticalHeader().setVisible(False)
        self._table.itemChanged.connect(
            lambda item: item.column() == 0 and self._update_buttons()
        )
        self._table.itemClicked.connect(self._on_table_item_clicked)
        layout.addWidget(self._table)
        self.tabs.addTab(w, T('Updates') + ' (0)')

    def _build_process_tab(self) -> None:
        T = self.translator.translate
        w = QWidget()
        layout = QVBoxLayout(w)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(6)

        self._status_label = QLabel(T('No process running'))
        layout.addWidget(self._status_label)

        self._output = QTextEdit()
        self._output.setReadOnly(True)
        font = QFont('monospace', 9)
        self._output.setFont(font)
        self._output.setLineWrapMode(QTextEdit.LineWrapMode.WidgetWidth)
        layout.addWidget(self._output)
        self.tabs.addTab(w, T('Process'))

    # ── Search / filter ────────────────────────────────────────────────────

    def _filter_table(self, text: str) -> None:
        """Show only rows whose package name contains *text* (case-insensitive)."""
        needle = text.strip().lower()
        for row in range(self._table.rowCount()):
            item = self._table.item(row, 1)  # Package name column
            if item is None:
                self._table.setRowHidden(row, False)
                continue
            self._table.setRowHidden(row, bool(needle) and needle not in item.text().lower())

    # ── Pulse ──────────────────────────────────────────────────────────────

    def _start_pulse(self) -> None:
        self._progress.setVisible(True)
        if not self._pulse_timer.isActive():
            self._pulse_timer.start()

    def _stop_pulse(self) -> None:
        self._pulse_timer.stop()
        self._progress.setVisible(False)
        self._progress.setValue(0)

    # ── Row click ──────────────────────────────────────────────────────────

    def _on_table_item_clicked(self, item: QTableWidgetItem) -> None:
        if item.column() == 0:
            return
        row = item.row()
        chk = self._table.item(row, 0)
        if chk is None:
            return
        self._table.blockSignals(True)
        chk.setCheckState(
            Qt.CheckState.Checked
            if chk.checkState() == Qt.CheckState.Unchecked
            else Qt.CheckState.Unchecked
        )
        self._table.blockSignals(False)
        self._update_buttons()

    # ── Slots ──────────────────────────────────────────────────────────────

    def _append_output_slot(self, text: str) -> None:
        try:
            for pat, fmt in [
                (
                    r'(\d+)%.*?(\d+(?:\.\d+)?)\s*([kMG]?B)',
                    lambda m: f"{self.translator.translate('Downloading')}... ({m.group(2)} {m.group(3)})",
                ),
                (
                    r'Get:\d+\s+.*?([^/\s]+)_[\d.\-+]+.*?\[(\d+(?:\.\d+)?)\s*([kMG]?B)\]',
                    lambda m: f"{self.translator.translate('Downloading')}: {m.group(1)} ({m.group(2)} {m.group(3)})",
                ),
            ]:
                match = re.search(pat, text)
                if match:
                    self._status_label.setText(fmt(match))
                    break
        except Exception:
            pass
        self._output.append(text)
        self._output.moveCursor(QTextCursor.MoveOperation.End)

    def _update_list_slot(self, updates: list) -> None:
        self.available_updates = updates
        self._display_updates(updates)
        self._update_buttons()

    # ── Table ──────────────────────────────────────────────────────────────

    def _display_updates(self, updates: list) -> None:
        self._table.setRowCount(0)
        self._table.blockSignals(True)
        for upd in updates:
            row = self._table.rowCount()
            self._table.insertRow(row)
            chk = QTableWidgetItem()
            chk.setFlags(Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsEnabled)
            chk.setCheckState(Qt.CheckState.Unchecked)
            self._table.setItem(row, 0, chk)
            self._table.setItem(row, 1, QTableWidgetItem(upd.get('name', 'Unknown')))
            self._table.setItem(row, 2, QTableWidgetItem(upd.get('type', 'unknown').upper()))
            self._table.setItem(row, 3, QTableWidgetItem(upd.get('current_version') or 'Unknown'))
            self._table.setItem(row, 4, QTableWidgetItem(
                upd.get('new_version', upd.get('version', 'Unknown'))
            ))
        self._table.blockSignals(False)
        # Re-apply search filter after data reload
        if hasattr(self, '_search_box'):
            self._filter_table(self._search_box.text())
        self._update_buttons()

    def _update_buttons(self) -> None:
        T = self.translator.translate
        count = self._table.rowCount()
        sel   = sum(
            1 for r in range(count)
            if self._table.item(r, 0) and
               self._table.item(r, 0).checkState() == Qt.CheckState.Checked
        )
        self._install_all_act.setEnabled(count > 0)
        self._install_sel_act.setEnabled(sel > 0)
        self.tabs.setTabText(0, T('Updates') + f' ({count})')
        self._updates_label.setText(
            f"  {count} {T('Updates')}" if count > 0 else f"  {T('System is up to date')}"
        )

    # ── Cache ──────────────────────────────────────────────────────────────

    def reload_from_cache(self) -> None:
        if self._reload_lock:
            return
        self._reload_lock = True
        lock_fd = None
        try:
            if not _CACHE_FILE.exists():
                return
            lock_fd = os.open(_LOCK_FILE, os.O_CREAT | os.O_RDWR)
            fcntl.flock(lock_fd, fcntl.LOCK_SH)
            data = json.loads(_CACHE_FILE.read_text())
            ts   = data.get('timestamp')
            if ts == self._last_cache_ts:
                return
            self._last_cache_ts = ts
            updates = self._normalize_updates(data.get('updates', []))
            self.available_updates = updates
            self._display_updates(updates)
            self._update_buttons()
        except Exception as exc:
            print(f"[reload_from_cache] {exc}")
        finally:
            if lock_fd is not None:
                try:
                    fcntl.flock(lock_fd, fcntl.LOCK_UN)
                    os.close(lock_fd)
                except Exception:
                    pass
            QTimer.singleShot(1000, lambda: setattr(self, '_reload_lock', False))

    def _normalize_updates(self, updates: list) -> list:
        out: list[dict] = []
        need: list[str] = []
        for u in updates:
            if not isinstance(u, dict) or 'name' not in u:
                continue
            t   = u.get('type', 'unknown')
            cur = u.get('current_version') or ''
            if not cur or cur in ('Installed', 'installed', '-'):
                cur = None if t == 'apt' else 'Installed'
            out.append({
                'name':            u.get('name', 'Unknown'),
                'current_version': cur,
                'new_version':     u.get('version', u.get('new_version', 'Available')),
                'type':            t,
            })
            if t == 'apt' and cur is None:
                need.append(u.get('name', ''))
        if need:
            try:
                env = {
                    **os.environ, 'LC_ALL': 'C',
                    'PATH': '/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin',
                }
                dq = subprocess.run(
                    ['dpkg-query', '-W', '-f=${Package}\t${Version}\n'] + need,
                    capture_output=True, text=True, timeout=15, env=env,
                )
                vm = {}
                for line in dq.stdout.strip().splitlines():
                    p = line.split('\t', 1)
                    if len(p) == 2 and p[1].strip():
                        vm[p[0].strip()] = p[1].strip()
                for u in out:
                    if u['type'] == 'apt' and u['current_version'] is None:
                        u['current_version'] = vm.get(u['name'], 'Unknown')
            except Exception:
                for u in out:
                    if u.get('current_version') is None:
                        u['current_version'] = 'Unknown'
        return out

    def load_cached_updates(self) -> None:
        try:
            cached = manage_cache()
            if cached:
                updates = self._normalize_updates(cached)
                self.available_updates = updates
                self._display_updates(updates)
        except Exception as exc:
            print(f"[load_cached_updates] {exc}")
        self._update_buttons()

    # ── Commands ───────────────────────────────────────────────────────────

    def _run_commands(self, commands: list, operation_name: str) -> None:
        root_cmds    = [c for c in commands if c[0] not in ('flatpak', '/usr/bin/flatpak')]
        flatpak_cmds = [c for c in commands if c[0] in ('flatpak', '/usr/bin/flatpak')]
        PATH_MAP = {
            'apt-get':      '/usr/bin/apt-get',
            'apt':          '/usr/bin/apt',
            'dpkg':         '/usr/bin/dpkg',
            'xbps-install': '/usr/bin/xbps-install',
            'xbps-remove':  '/usr/bin/xbps-remove',
            'xbps-query':   '/usr/bin/xbps-query',
        }
        all_cmds: list[list[str]] = []

        if root_cmds:
            strs = []
            for cmd in root_cmds:
                c = [x for x in cmd if x != 'pkexec']
                if c and c[0] in PATH_MAP:
                    c[0] = PATH_MAP[c[0]]
                strs.append(' '.join(c))
            env_parts = [
                f'export {v}={os.environ[v]}'
                for v in ('DISPLAY', 'WAYLAND_DISPLAY', 'XDG_RUNTIME_DIR')
                if v in os.environ
            ]
            prefix = ' && '.join(env_parts)
            full   = (prefix + ' && ' if prefix else '') + ' && '.join(strs)
            all_cmds.append(['pkexec', '/bin/bash', '-c', full])

        for cmd in flatpak_cmds:
            cmd[0] = '/usr/bin/flatpak'
            all_cmds.append(cmd)

        def _thread():
            try:
                for cmd in all_cmds:
                    if self.process_manager.cancelled:
                        break
                    self.signals.start_pulse.emit()
                    proc = subprocess.Popen(
                        cmd, stdout=subprocess.PIPE,
                        stderr=subprocess.STDOUT, text=True,
                        start_new_session=True,
                    )
                    with self.process_manager.lock:
                        self.process_manager.current_process = proc
                    for line in iter(proc.stdout.readline, ''):
                        if self.process_manager.cancelled:
                            try:
                                pgid = os.getpgid(proc.pid)
                                os.killpg(pgid, signal.SIGTERM)
                                time.sleep(0.3)
                                if proc.poll() is None:
                                    os.killpg(pgid, signal.SIGKILL)
                            except Exception:
                                pass
                            break
                        self.signals.append_output.emit(line.rstrip())
                    proc.wait()
                    self.signals.stop_pulse.emit()
                    if self.process_manager.cancelled:
                        break
                    if proc.returncode != 0:
                        raise RuntimeError(f"Exit code {proc.returncode}")
                self.signals.operation_done.emit(True, operation_name, '')
            except Exception as exc:
                self.signals.stop_pulse.emit()
                self.signals.operation_done.emit(False, operation_name, str(exc))
            finally:
                with self.process_manager.lock:
                    self.process_manager.current_process = None

        threading.Thread(target=_thread, daemon=True).start()

    def _clear_process_area(self) -> None:
        self._status_label.setText(self.translator.translate('No process running'))
        self._output.clear()
        self._cancel_act.setEnabled(False)
        self._cancel_act.setVisible(False)
        self._stop_pulse()

    def _prep_process(self, status_key: str) -> None:
        self.tabs.setCurrentIndex(1)
        self._clear_process_area()
        self._status_label.setText(self.translator.translate(status_key))
        self._cancel_act.setEnabled(True)
        self._cancel_act.setVisible(True)
        self.process_manager.cancelled = False

    # ── Toolbar actions ────────────────────────────────────────────────────

    def refresh_updates(self) -> None:
        self._prep_process('Checking for updates...')
        self._start_pulse()
        cmd = ['xbps-install', '-S'] if self.sys_pkg_mgr == 'xbps' else ['apt', 'update']

        def _thread():
            try:
                proc = subprocess.Popen(
                    ['pkexec'] + cmd,
                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                    text=True, start_new_session=True,
                )
                with self.process_manager.lock:
                    self.process_manager.current_process = proc
                for line in iter(proc.stdout.readline, ''):
                    if self.process_manager.cancelled:
                        break
                    self.signals.append_output.emit(line.rstrip())
                proc.wait()
                self.signals.stop_pulse.emit()
                if not self.process_manager.cancelled and proc.returncode == 0:
                    mgrs  = ['xbps', 'flatpak'] if self.sys_pkg_mgr == 'xbps' else ['apt', 'flatpak']
                    all_u = [u for m in mgrs for u in get_package_updates(m)]
                    manage_cache(all_u)
                    self.signals.update_list.emit(all_u)
                    n   = len(all_u)
                    msg = (
                        f"Found {n} updates."
                        if n
                        else self.translator.translate('System is up to date')
                    )
                    self.signals.set_status.emit(msg)
                    self.signals.operation_done.emit(True, 'Refresh', '')
                else:
                    self.signals.operation_done.emit(False, 'Refresh', 'Cancelled or failed')
            except Exception as exc:
                self.signals.stop_pulse.emit()
                self.signals.operation_done.emit(False, 'Refresh', str(exc))
            finally:
                with self.process_manager.lock:
                    self.process_manager.current_process = None

        threading.Thread(target=_thread, daemon=True).start()

    def install_all_updates(self) -> None:
        if not self.available_updates:
            QMessageBox.warning(self, 'CuerdToken',
                                self.translator.translate('No updates available'))
            return
        self._prep_process('Installing updates...')
        if self.sys_pkg_mgr == 'xbps':
            cmds = pkg_mgr_module.build_xbps_install_cmds(self.available_updates)
        else:
            upg  = ['apt-get', 'upgrade', '-y']
            cmds = (
                [['apt-get', 'update'], upg]
                if any(u['type'] == 'apt' for u in self.available_updates)
                else []
            )
            if any(u['type'] == 'flatpak' for u in self.available_updates):
                cmds.append(['flatpak', 'update', '-y'])
        self._run_commands(cmds, 'Install packages')

    def install_selected_updates(self) -> None:
        selected = [
            {'name': self._table.item(r, 1).text(),
             'type': self._table.item(r, 2).text().lower()}
            for r in range(self._table.rowCount())
            if self._table.item(r, 0) and
               self._table.item(r, 0).checkState() == Qt.CheckState.Checked
        ]
        if not selected:
            QMessageBox.warning(self, 'CuerdToken',
                                self.translator.translate('No packages selected'))
            return
        count = len(selected)
        if QMessageBox.question(
            self, 'CuerdToken',
            f"Install {count} selected package(s)?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        ) != QMessageBox.StandardButton.Yes:
            return

        self._prep_process('Installing selected updates...')
        apt_p  = [p['name'] for p in selected if p['type'] == 'apt']
        xbps_p = [p['name'] for p in selected if p['type'] == 'xbps']
        flat_p = [p['name'] for p in selected if p['type'] == 'flatpak']
        cmds: list[list[str]] = []
        if apt_p:
            cmds.extend([['apt-get', 'update'], ['apt-get', 'install', '-y'] + apt_p])
        if xbps_p:
            cmds.extend(pkg_mgr_module.build_xbps_install_cmds(
                [{'name': n, 'type': 'xbps'} for n in xbps_p]
            ))
        for p in flat_p:
            cmds.append(['flatpak', 'update', '-y', p])
        self._run_commands(cmds, 'Install selected packages')

    def clean_package_cache(self) -> None:
        T = self.translator.translate
        if QMessageBox.question(
            self, 'CuerdToken',
            f"{T('Clean Package Cache?')}\n\n{T('This will remove downloaded package files. Continue?')}",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        ) != QMessageBox.StandardButton.Yes:
            return
        self._prep_process('Cleaning package cache...')
        if self.sys_pkg_mgr == 'xbps':
            cmds = [
                ['xbps-remove', '--clean-cache', '-y'],
                ['flatpak', 'uninstall', '--unused', '-y'],
            ]
        else:
            cmds = [
                ['apt-get', 'clean'],
                ['apt-get', 'autoclean'],
                ['flatpak', 'uninstall', '--unused', '-y'],
            ]
        self._run_commands(cmds, 'Clean cache')

    def cancel_current_process(self) -> None:
        self.process_manager.cancel()
        self._status_label.setText(self.translator.translate('Process cancelled'))
        self._cancel_act.setEnabled(False)
        self._cancel_act.setVisible(False)
        self._stop_pulse()

    # ── Finish operation ───────────────────────────────────────────────────

    def _finish_operation_slot(self, success: bool, operation: str, error_msg: str) -> None:
        self._stop_pulse()
        self._cancel_act.setEnabled(False)
        self._cancel_act.setVisible(False)

        if self.process_manager.cancelled:
            self._status_label.setText(f"{operation} was cancelled")
            self.process_manager.cancelled = False
            self.tabs.setCurrentIndex(0)
            return

        if success:
            msg = f"{operation} completed successfully"
            if 'Install' in operation:
                self._signal_applet()
                if 'selected' in operation.lower():
                    self._remove_selected_from_list()
                    manage_cache(self.available_updates)
                else:
                    manage_cache(clear=True)
                    self.available_updates = []
                    self._display_updates([])
                    self._update_buttons()
            self._status_label.setText(msg)
            self._notify('CuerdToken', msg)
        else:
            msg = f"{operation} failed"
            if error_msg:
                msg = f'{msg}: {error_msg}'
            self._status_label.setText(msg)
            self._notify('CuerdToken', msg)
            QMessageBox.critical(self, 'CuerdToken', msg)

        self.tabs.setCurrentIndex(0)
        self.process_manager.cancelled = False

    def _remove_selected_from_list(self) -> None:
        sel = {
            (self._table.item(r, 1).text(), self._table.item(r, 2).text().lower())
            for r in range(self._table.rowCount())
            if self._table.item(r, 0) and
               self._table.item(r, 0).checkState() == Qt.CheckState.Checked
        }
        self.available_updates = [
            u for u in self.available_updates
            if (u['name'], u['type']) not in sel
        ]
        self._display_updates(self.available_updates)
        self._update_buttons()

    # ── Notifications / applet signal ──────────────────────────────────────

    def _notify(self, title: str, body: str, urgency: str = 'normal') -> None:
        try:
            subprocess.run(
                ['notify-send', '-a', 'CuerdToken', '-u', urgency, title, body],
                timeout=2, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
        except Exception:
            pass

    def _signal_applet(self) -> None:
        try:
            r = subprocess.run(
                ['pgrep', '-f', 'cuerdtoken.*applet'],
                capture_output=True, text=True, timeout=1,
            )
            if r.returncode == 0:
                for pid in r.stdout.strip().splitlines():
                    if pid and pid.isdigit():
                        try:
                            os.kill(int(pid), signal.SIGUSR2)
                        except Exception:
                            pass
        except Exception:
            pass

    def load_applet_status(self) -> None:
        try:
            count = len(manage_cache() or [])
            T     = self.translator.translate
            self._updates_label.setText(
                f"  {count} {T('Updates')}"
                if count > 0
                else f"  {T('System is up to date')}"
            )
        except Exception:
            pass

    # ── Language ───────────────────────────────────────────────────────────

    def change_language(self, code: str) -> None:
        self.translator.set_language(code)
        cfg = load_config()
        cfg['language'] = code
        save_config(cfg)
        T     = self.translator.translate
        count = self._table.rowCount()
        self.tabs.setTabText(0, T('Updates') + f' ({count})')
        self.tabs.setTabText(1, T('Process'))
        self._status_label.setText(T('No process running'))
        self._search_box.setPlaceholderText(T('Search packages…'))
        self._update_buttons()

    def _get_system_language(self) -> str:
        import locale
        supported = {code for _, code in self.translator.available_languages}
        try:
            locale.setlocale(locale.LC_ALL, '')
            lang = locale.getlocale()[0]
            if lang:
                b = lang.split('.')[0].split('_')[0].lower()
                if b in supported:
                    return b
        except Exception:
            pass
        for v in ('LC_ALL', 'LANG', 'LANGUAGE'):
            val = os.environ.get(v, '')
            if val:
                b = val.split(':')[0].split('.')[0].split('_')[0].lower()
                if b in supported:
                    return b
        return 'en'

    # ── Misc ───────────────────────────────────────────────────────────────

    def launch_eclair(self) -> None:
        try:
            subprocess.Popen(['eclair'],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except FileNotFoundError:
            QMessageBox.critical(self, 'CuerdToken', 'Error: Eclair not found')
        except Exception as exc:
            QMessageBox.critical(self, 'CuerdToken', f'Error: {exc}')

    def show_about(self) -> None:
        dlg = QDialog(self)
        dlg.setWindowTitle(self.translator.translate('About'))
        dlg.setWindowIcon(self.windowIcon())
        dlg.setFixedWidth(360)
        dlg.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Minimum)

        palette  = QApplication.instance().palette()
        is_dark  = palette.color(QtGui.QPalette.ColorRole.Window).lightness() < 128
        accent   = '#5294e2'
        muted    = '#999999' if is_dark else '#555555'

        outer = QVBoxLayout(dlg)
        outer.setContentsMargins(24, 24, 24, 20)
        outer.setSpacing(0)

        icon_lbl = QLabel()
        icon_px  = None
        p = _find_icon()
        if p:
            px = QPixmap(str(p))
            if not px.isNull():
                icon_px = px.scaled(80, 80,
                                    Qt.AspectRatioMode.KeepAspectRatio,
                                    Qt.TransformationMode.SmoothTransformation)
        icon_lbl.setPixmap(icon_px if icon_px else self.windowIcon().pixmap(80, 80))
        icon_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        outer.addWidget(icon_lbl)
        outer.addSpacing(10)

        name_lbl = QLabel('CuerdToken')
        name_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        f = name_lbl.font()
        f.setPointSize(f.pointSize() + 6)
        f.setBold(True)
        name_lbl.setFont(f)
        outer.addWidget(name_lbl)
        outer.addSpacing(2)

        ver_lbl = QLabel(f'<span style="font-size:11px;color:{muted};">v4.0')
        ver_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        ver_lbl.setTextFormat(Qt.TextFormat.RichText)
        outer.addWidget(ver_lbl)
        outer.addSpacing(12)

        def _divider():
            ln = QFrame()
            ln.setFrameShape(QFrame.Shape.HLine)
            return ln

        outer.addWidget(_divider())
        outer.addSpacing(10)

        desc = QLabel('Gestor de actualizaciones simplificado para CuerdOS.')
        desc.setWordWrap(True)
        desc.setAlignment(Qt.AlignmentFlag.AlignCenter)
        outer.addWidget(desc)
        outer.addSpacing(10)
        outer.addWidget(_divider())
        outer.addSpacing(8)

        lic_lbl = QLabel(
            f'<span style="color:{muted};font-size:11px;">'
            f'Licencia: <b>GNU GPL v3.0</b></span>'
        )
        lic_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lic_lbl.setTextFormat(Qt.TextFormat.RichText)
        outer.addWidget(lic_lbl)
        outer.addSpacing(4)

        link_lbl = QLabel(
            f'<a href="https://cuerdos.github.io" '
            f'style="color:{accent};text-decoration:none;">'
            f'cuerdos.github.io</a>'
        )
        link_lbl.setOpenExternalLinks(True)
        link_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        link_lbl.setTextFormat(Qt.TextFormat.RichText)
        outer.addWidget(link_lbl)
        outer.addSpacing(14)

        btn_box = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok)
        btn_box.setCenterButtons(True)
        btn_box.accepted.connect(dlg.accept)
        outer.addWidget(btn_box)

        dlg.adjustSize()
        dlg.exec()

    def on_quit(self) -> None:
        self.process_manager.cancel()
        if self._current_script:
            ScriptManager.cleanup_script(self._current_script)
        self.close()

    def closeEvent(self, event) -> None:
        self.on_quit()
        event.accept()


# ── Entry point ─────────────────────────────────────────────────────────────

def main() -> int:
    # Añade esto antes de crear la QApplication
    os.environ["QT_USE_HIGH_DPI_PIXMAPS"] = "1"
    app = QApplication(sys.argv)
    # ... resto del código
    app.setApplicationName('CuerdToken')
    app.setDesktopFileName('cuerdtoken')
    p = _find_icon()
    app.setWindowIcon(
        QIcon(str(p)) if p else QIcon.fromTheme('system-software-update')
    )
    w = CuerdTokenApp()
    w.show()
    return app.exec()


if __name__ == '__main__':
    sys.exit(main())
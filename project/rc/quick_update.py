#!/usr/bin/env python3
# -*- coding: utf-8 -*-
#
# quick_update.py — Shared Quick-Update dialog and helpers

import os
import re
import signal
import stat
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Callable, Optional

import logging
logger = logging.getLogger(__name__)

from PyQt6.QtWidgets import (
    QAbstractItemView, QDialog, QHBoxLayout, QHeaderView,
    QLabel, QMessageBox, QProgressBar, QPushButton,
    QTableWidget, QTableWidgetItem, QVBoxLayout,
)
from PyQt6.QtCore import Qt, QTimer, QObject, pyqtSignal

from translations import translator

CONFIG_DIR         = Path.home() / '.config' / 'cuerdtoken'
UPDATING_FLAG_FILE = CONFIG_DIR / 'applet_updating.flag'


# ── Sync flag ──────────────────────────────────────────────────────────────

def set_applet_updating(state: bool) -> None:
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    if state:
        UPDATING_FLAG_FILE.write_text('1')
    else:
        UPDATING_FLAG_FILE.unlink(missing_ok=True)


def is_applet_updating() -> bool:
    return UPDATING_FLAG_FILE.exists()


# ── Busy dialog ────────────────────────────────────────────────────────────

def show_applet_busy_dialog(parent=None) -> None:
    msg = QMessageBox(parent)
    msg.setIcon(QMessageBox.Icon.Information)
    msg.setWindowTitle(translator.translate('applet_updating_title'))
    msg.setText(translator.translate('applet_updating_title'))
    msg.setInformativeText(translator.translate('applet_updating_body'))
    msg.exec()


# ── Output parsing ─────────────────────────────────────────────────────────

_RE_APT_DOWNLOAD = re.compile(
    r'^Get:[0-9]+[ \t]+[^ \t]+[ \t]+[^ \t]+[ \t]+([^ \t]+)[ \t]+[^ \t]+[ \t]+[\[\(]([^\]\)]+)[\]\)]'
)
_RE_APT_UNPACK   = re.compile(r'^Unpacking ([^ \t\n]+)')
_RE_APT_SETUP    = re.compile(r'^Setting up ([^ \t\n]+)')
_RE_APT_PREPARE  = re.compile(r'^Preparing to unpack .*/([^_]+)')
_RE_APT_TRIGGER  = re.compile(r'^Processing triggers for ([^ \t\n]+)')
_RE_XBPS_ACTION  = re.compile(
    r'^\[(\*|-| )\]\s+(Updating|Configuring|Downloading|Unpacking)\s+`?([^\s\']+)'
)
_RE_FLATPAK      = re.compile(
    r'(Installing|Updating)[ \t]+([^ \t\n]+/[^ \t\n]+|[^ \t\n]+\.[a-zA-Z0-9_]+)'
)


def parse_output_line(line: str, pkg_type: str = 'apt') -> Optional[str]:
    """Convert a raw package-manager output line into a user-friendly message."""
    T = translator.translate

    m = _RE_APT_DOWNLOAD.search(line)
    if m:
        return f"↓ {T('Downloading')}: {m.group(1)} ({m.group(2)})"
    if re.match(r'^(Ign|Hit):[0-9]+', line):
        return None
    m = _RE_APT_UNPACK.match(line)
    if m:
        return f"☐ {T('Unpacking')}: {m.group(1)}"
    m = _RE_APT_SETUP.match(line)
    if m:
        return f"✔ {T('Installing')}: {m.group(1)}"
    m = _RE_APT_PREPARE.match(line)
    if m:
        return f"⧖ {T('Preparing')}: {m.group(1)}"
    m = _RE_APT_TRIGGER.match(line)
    if m:
        return f"↻ Triggers: {m.group(1)}"

    m = _RE_XBPS_ACTION.match(line)
    if m:
        action, pkg = m.group(2), m.group(3).rstrip("'")
        return {
            'Updating':    f"↑ {T('Installing')}: {pkg}",
            'Configuring': f"✔ Configuring: {pkg}",
            'Downloading': f"↓ {T('Downloading')}: {pkg}",
            'Unpacking':   f"☐ {T('Unpacking')}: {pkg}",
        }.get(action, f"• {action}: {pkg}")

    m = _RE_FLATPAK.search(line)
    if m:
        return f"➤ Flatpak: {m.group(2).split('/')[-1]}"

    return None


# ── Signals ────────────────────────────────────────────────────────────────

class _Signals(QObject):
    status_update  = pyqtSignal(str)
    finished       = pyqtSignal(bool, str)
    pulse_start    = pyqtSignal()
    pulse_stop     = pyqtSignal()
    progress_value = pyqtSignal(int)   # 0-100 real percentage


# ── Dialog ─────────────────────────────────────────────────────────────────

class QuickUpdateDialog(QDialog):
    """Minimal, clean dialog for applying system updates from the tray applet."""

    def __init__(
        self,
        parent,
        updates_list: list[dict],
        on_done_callback: Optional[Callable] = None,
        sys_pkg_mgr: Optional[str] = None,
    ):
        super().__init__(parent)
        self.setWindowTitle(translator.translate('quick_update_title'))
        self.setMinimumSize(560, 400)
        self.setMaximumWidth(860)
        self.setModal(True)

        self._updates_list    = updates_list
        self._on_done_callback = on_done_callback
        self._sys_pkg_mgr     = sys_pkg_mgr or self._detect_pkg_mgr()
        self._process: Optional[subprocess.Popen] = None
        self._cancelled  = False
        self._updating   = False
        self._script_path: Optional[str] = None

        # XBPS download progress tracking
        self._xbps_dl_total   = len([u for u in updates_list if u.get('type') == 'xbps'])
        self._xbps_dl_done    = 0
        self._xbps_current_pkg = ''

        self._sig = _Signals()
        self._sig.status_update.connect(lambda t: self._status.setText(t))
        self._sig.finished.connect(self._on_finished)
        self._sig.pulse_start.connect(self._start_pulse)
        self._sig.pulse_stop.connect(self._stop_pulse)
        self._sig.progress_value.connect(self._on_progress_value)

        self._pulse_timer = QTimer(self)
        self._pulse_timer.setInterval(55)
        self._pulse_timer.timeout.connect(
            lambda: self._progress.setValue((self._progress.value() + 1) % 100)
        )

        self._build_ui()

    # ── UI ─────────────────────────────────────────────────────────────────

    def _build_ui(self) -> None:
        T = translator.translate
        root = QVBoxLayout(self)
        root.setSpacing(10)
        root.setContentsMargins(16, 16, 16, 12)

        # Description label
        desc = QLabel(f"<b>{T('quick_update_desc')}</b>")
        root.addWidget(desc)

        # Updates table — clean, no alternating colours (respects system theme)
        self._table = QTableWidget()
        self._table.setColumnCount(3)
        self._table.setHorizontalHeaderLabels([T('Package'), T('Type'), T('New')])
        hh = self._table.horizontalHeader()
        hh.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        hh.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        hh.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        self._table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self._table.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self._table.setAlternatingRowColors(True)
        self._table.verticalHeader().setVisible(False)
        self._table.setMinimumHeight(200)
        self._table.setShowGrid(False)

        for upd in self._updates_list:
            row = self._table.rowCount()
            self._table.insertRow(row)
            self._table.setItem(row, 0, QTableWidgetItem(upd.get('name', '?')))
            self._table.setItem(row, 1, QTableWidgetItem(upd.get('type', '?').upper()))
            self._table.setItem(row, 2, QTableWidgetItem(
                upd.get('version', upd.get('new_version', '?'))
            ))
        root.addWidget(self._table)

        # Status label
        self._status = QLabel(T('quick_update_no_updates') if not self._updates_list else '')
        self._status.setWordWrap(True)
        root.addWidget(self._status)

        # Progress bar — hidden until needed
        self._progress = QProgressBar()
        self._progress.setRange(0, 100)
        self._progress.setTextVisible(False)
        self._progress.setVisible(False)
        self._progress.setMaximumHeight(6)
        root.addWidget(self._progress)

        # Buttons
        btn_row = QHBoxLayout()
        btn_row.addStretch()

        self._btn_cancel = QPushButton(T('Cancel'))
        self._btn_cancel.clicked.connect(self._request_cancel)
        btn_row.addWidget(self._btn_cancel)

        self._btn_update = QPushButton(T('btn_update_now'))
        self._btn_update.setDefault(True)
        self._btn_update.setEnabled(bool(self._updates_list))
        self._btn_update.clicked.connect(self._on_update)
        btn_row.addWidget(self._btn_update)

        root.addLayout(btn_row)

    def _on_progress_value(self, val: int) -> None:
        """Switch progress bar from pulse to real percentage mode."""
        self._pulse_timer.stop()
        self._progress.setVisible(True)
        self._progress.setRange(0, 100)
        self._progress.setTextVisible(True)
        self._progress.setValue(val)

    def _start_pulse(self) -> None:
        self._progress.setRange(0, 100)
        self._progress.setTextVisible(False)
        self._progress.setVisible(True)
        if not self._pulse_timer.isActive():
            self._pulse_timer.start()

    def _stop_pulse(self) -> None:
        self._pulse_timer.stop()
        self._progress.setTextVisible(False)
        self._progress.setVisible(False)
        self._progress.setValue(0)

    # ── Update ─────────────────────────────────────────────────────────────

    def _on_update(self) -> None:
        if self._updating:
            return
        self._updating = True
        self._btn_update.setEnabled(False)
        self._status.setText(translator.translate('quick_update_status'))
        set_applet_updating(True)
        self._sig.pulse_start.emit()
        threading.Thread(target=self._run_thread, daemon=True).start()

    def _run_thread(self) -> None:
        script_path: Optional[str] = None
        try:
            with tempfile.NamedTemporaryFile(mode='w', suffix='.sh', delete=False) as f:
                script_path = f.name
                f.write('#!/bin/bash\n')
                f.write('export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin\n')
                f.write('export DEBIAN_FRONTEND=noninteractive\n')
                f.write('export LC_ALL=C\n')
                f.write('set -e\n\n')
                if self._sys_pkg_mgr == 'xbps':
                    f.write('/usr/bin/xbps-install -Su\n')
                else:
                    f.write('/usr/bin/apt-get update -y\n')
                    f.write('/usr/bin/apt-get upgrade -y \\\n')
                    f.write('  -o Dpkg::Options::=--force-confdef \\\n')
                    f.write('  -o Dpkg::Options::=--force-confold\n')

            import os as _os
            import stat as _stat
            _os.chmod(script_path, _stat.S_IRWXU | _stat.S_IRGRP | _stat.S_IROTH)
            self._script_path = script_path

            phases = [
                {
                    'label':    translator.translate('quick_update_status'),
                    'cmd':      ['pkexec', '/bin/bash', script_path],
                    'optional': False,
                },
                {
                    'label':    'Flatpak…',
                    'cmd':      ['/usr/bin/flatpak', 'update', '-y'],
                    'optional': True,
                },
            ]

            overall_ok = True
            error_msg  = ''

            for phase in phases:
                if self._cancelled:
                    break
                self._sig.status_update.emit(phase['label'])
                try:
                    proc = subprocess.Popen(
                        phase['cmd'],
                        stdout=subprocess.PIPE,
                        stderr=subprocess.STDOUT,
                        text=True,
                        bufsize=0,          # unbuffered for live progress
                        start_new_session=True,
                    )
                    self._process = proc

                    # ── char-by-char reading — captures \r progress lines ──
                    buf = ''
                    while True:
                        ch = proc.stdout.read(1)
                        if not ch:
                            if buf.strip():
                                self._handle_output_line(buf.rstrip(), is_cr=False)
                            break
                        if self._cancelled:
                            self._kill_process(proc)
                            break
                        if ch == '\r':
                            if buf.strip():
                                self._handle_output_line(buf.rstrip(), is_cr=True)
                            buf = ''
                        elif ch == '\n':
                            self._handle_output_line(buf.rstrip(), is_cr=False)
                            buf = ''
                        else:
                            buf += ch

                    rc = proc.wait()
                    if rc != 0 and not phase['optional']:
                        overall_ok = False
                        error_msg  = f"Exit code {rc}"
                        break
                except Exception as exc:
                    if not phase.get('optional'):
                        overall_ok = False
                        error_msg  = str(exc)
                        break

            self._sig.finished.emit(overall_ok and not self._cancelled, error_msg)

        except Exception as exc:
            logger.error(f"Update thread error: {exc}")
            self._sig.finished.emit(False, str(exc))
        finally:
            if script_path and os.path.exists(script_path):
                try:
                    os.unlink(script_path)
                except Exception:
                    pass

    # ── Output line handler ────────────────────────────────────────────────

    _RE_XBPS_BAR = re.compile(
        r'(\d+)%\s+\[.*?\]\s*([\d.]+\s*\w+B)/([\d.]+\s*\w+B)'
        r'(?:\s+([\d.]+\s*\w+B/s))?(?:.*?ETA[:\s]+(\S+))?'
    )
    _RE_XBPS_DL  = re.compile(
        r'\[\*\]\s+Downloading\s+[`\"]([^\'"]+)[\'"]?(?:\s+\(([^)]+)\))?'
    )
    _RE_XBPS_ACT = re.compile(
        r'\[\*\]\s+(Verifying checksum|Unpacking|Configuring)\s+[`\"]([^\'"]+)'
    )

    def _handle_output_line(self, line: str, is_cr: bool) -> None:
        """Route one output line to status / progress updates."""
        if not line:
            return
        T = translator.translate

        # ── XBPS live progress bar: "65% [=====>  ] 33MB/50MB 2MB/s ETA:12s" ──
        m = self._RE_XBPS_BAR.search(line)
        if m:
            pct   = int(m.group(1))
            done  = m.group(2)
            total = m.group(3)
            speed = m.group(4) or ''
            eta   = m.group(5) or ''
            pkg   = self._xbps_current_pkg
            count_part = (
                f' — {self._xbps_dl_done}/{self._xbps_dl_total}'
                if self._xbps_dl_total > 0 else ''
            )
            spd_part = f'  {speed}' if speed else ''
            eta_part = f'  ETA {eta}' if eta else ''
            self._sig.status_update.emit(
                f'↓ {pkg}: {pct}%  ({done} / {total}){spd_part}{eta_part}{count_part}'
            )
            self._sig.progress_value.emit(pct)
            return  # never log raw progress lines

        # ── XBPS download start: "[*] Downloading `pkg.xbps' (SIZE)" ──────
        m = self._RE_XBPS_DL.match(line)
        if m:
            raw_pkg  = m.group(1)
            size     = m.group(2) or ''
            pkg_base = re.sub(r'-[\d].*', '', raw_pkg.replace('.xbps', ''))
            self._xbps_current_pkg = pkg_base
            self._xbps_dl_done    += 1
            count_part = (
                f' — {self._xbps_dl_done}/{self._xbps_dl_total}'
                if self._xbps_dl_total > 0 else ''
            )
            size_part = f' ({size})' if size else ''
            if self._xbps_dl_total > 0:
                overall_pct = int(
                    (self._xbps_dl_done - 1) / self._xbps_dl_total * 100
                )
                self._sig.progress_value.emit(overall_pct)
            self._sig.status_update.emit(
                f'↓ {T("Downloading")}: {pkg_base}{size_part}{count_part}'
            )
            return

        # ── XBPS checksum / unpacking / configuring ──────────────────────
        m = self._RE_XBPS_ACT.match(line)
        if m:
            action   = m.group(1)
            raw_pkg  = m.group(2)
            pkg_base = re.sub(r'-[\d].*', '', raw_pkg.replace('.xbps', ''))
            icons = {
                'Verifying checksum': '🔍 Verificando',
                'Unpacking':          '☐ Desempaquetando',
                'Configuring':        '✔ Configurando',
            }
            self._sig.status_update.emit(
                f"{icons.get(action, '• ' + action)}: {pkg_base}"
            )
            return

        # ── Skip raw CR lines we couldn't parse (e.g. partial bars) ──────
        if is_cr:
            return

        # ── Generic APT / flatpak line ────────────────────────────────────
        friendly = parse_output_line(line, self._sys_pkg_mgr)
        if friendly:
            self._sig.status_update.emit(friendly)

    def _kill_process(self, process: subprocess.Popen) -> None:
        try:
            pgid = os.getpgid(process.pid)
            os.killpg(pgid, signal.SIGTERM)
            time.sleep(0.3)
            if process.poll() is None:
                os.killpg(pgid, signal.SIGKILL)
        except Exception as exc:
            logger.error(f"kill_process: {exc}")

    # ── Cancel ─────────────────────────────────────────────────────────────

    def _request_cancel(self) -> None:
        if not self._updating:
            self.reject()
            return
        self._cancelled = True
        if self._process and self._process.poll() is None:
            self._kill_process(self._process)
        for prog in ('apt-get', 'apt', 'dpkg', 'flatpak', 'xbps-install'):
            try:
                subprocess.run(['pkill', '-KILL', '-f', prog],
                               timeout=2, capture_output=True)
            except Exception:
                pass
        if self._script_path and os.path.exists(self._script_path):
            try:
                os.unlink(self._script_path)
            except Exception:
                pass

    # ── Finish ─────────────────────────────────────────────────────────────

    def _on_finished(self, success: bool, error_msg: str) -> None:
        self._updating = False
        set_applet_updating(False)
        self._stop_pulse()
        T = translator.translate

        if self._cancelled:
            self._status.setText(f"⛔ {T('Process cancelled')}")
        elif success:
            self._status.setText(f"✅ {T('Completed')}")
        else:
            text = f"❌ {T('Failed')}"
            if error_msg:
                text += f"  —  {error_msg}"
            self._status.setText(text)

        self._btn_cancel.setText(T('Cancel'))
        self._btn_cancel.setEnabled(True)
        self._btn_update.setEnabled(False)

        self._signal_applet_done()
        if self._on_done_callback:
            QTimer.singleShot(0, lambda: self._on_done_callback(success))

    def _signal_applet_done(self) -> None:
        try:
            result = subprocess.run(
                ['pgrep', '-f', 'applet.py'],
                capture_output=True, text=True, timeout=1,
            )
            if result.returncode == 0:
                my_pid = os.getpid()
                for pid_str in result.stdout.strip().splitlines():
                    if pid_str.isdigit() and int(pid_str) != my_pid:
                        try:
                            os.kill(int(pid_str), signal.SIGUSR2)
                        except Exception:
                            pass
        except Exception as exc:
            logger.error(f"signal_applet_done: {exc}")

    @staticmethod
    def _detect_pkg_mgr() -> str:
        try:
            import package_manager as pm
            return pm.detect_package_manager()
        except Exception:
            return 'apt'

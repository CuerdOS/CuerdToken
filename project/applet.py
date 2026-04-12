#!/usr/bin/env python3
# -*- coding: utf-8 -*-
#
# applet.py — CuerdToken System-Tray Applet  (PyQt6 edition)

import os
import sys
import subprocess
import threading
import signal
import json
import fcntl
import time
import logging
from datetime import datetime, UTC
from functools import lru_cache
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from PyQt6.QtWidgets import (
    QApplication, QSystemTrayIcon, QMenu, QDialog,
    QVBoxLayout, QHBoxLayout, QLabel, QComboBox,
    QPushButton, QWidget,
)
from PyQt6.QtGui  import QAction, QIcon
from PyQt6.QtCore import QTimer, QObject, pyqtSignal, Qt

# ── Local module path ────────────────────────────────────────────────────────
sys.path.insert(0, str(Path(__file__).parent / 'rc'))

from translations import translator
from config       import load_config, save_config
from quick_update import QuickUpdateDialog, set_applet_updating, is_applet_updating
import package_manager as pkg_mgr_module

# ── Logging ──────────────────────────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format='[%(asctime)s] %(levelname)s: %(message)s',
    datefmt='%H:%M:%S',
)
logger = logging.getLogger(__name__)

# ── Paths ────────────────────────────────────────────────────────────────────
CONFIG_DIR       = Path.home() / '.config' / 'cuerdtoken'
APPLET_CONFIG    = CONFIG_DIR / 'applet_config.json'
UPDATES_CACHE    = CONFIG_DIR / 'updates_cache.json'
CACHE_LOCK       = CONFIG_DIR / '.cache_lock'
MAIN_APP_PATH    = '/usr/bin/cuerdtoken'
ICON_DIR         = Path('/usr/share/cuerdtoken')
ICON_OFF         = ICON_DIR / 'token_off.svg'
ICON_UPDATES     = ICON_DIR / 'token_updates.svg'

BACKGROUND_MODE_INTERVAL = 12 * 60 * 60  # 12 hours
BACKGROUND_MODE_FLAG     = '--background-only'
MAX_STARTUP_CHECKS       = 3


# ── Icon helper ──────────────────────────────────────────────────────────────

def get_icon(has_updates: bool) -> QIcon:
    path = ICON_UPDATES if has_updates else ICON_OFF
    if path.exists():
        return QIcon(str(path))
    return QIcon.fromTheme(
        'software-update-available' if has_updates else 'system-software-update'
    )


@lru_cache(maxsize=1)
def detect_env() -> Dict:
    session    = os.environ.get('XDG_SESSION_TYPE', '').lower()
    is_wayland = session == 'wayland' or bool(os.environ.get('WAYLAND_DISPLAY'))
    return {
        'is_wayland': is_wayland,
        'is_x11':     not is_wayland,
        'desktop':    os.environ.get('XDG_CURRENT_DESKTOP', '').lower(),
    }


# ── Cache manager ────────────────────────────────────────────────────────────

class CacheManager:
    def __init__(self, max_retries: int = 3, retry_delay: float = 0.1):
        self._max_retries  = max_retries
        self._retry_delay  = retry_delay

    def _acquire_lock(self, timeout: float = 1.0) -> Optional[int]:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        start = time.time()
        for attempt in range(self._max_retries):
            try:
                fd = os.open(str(CACHE_LOCK), os.O_CREAT | os.O_RDWR)
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return fd
            except (IOError, OSError) as exc:
                if attempt < self._max_retries - 1:
                    time.sleep(self._retry_delay)
                else:
                    elapsed = time.time() - start
                    logger.warning(f"Cannot acquire lock after {elapsed:.1f}s: {exc}")
        return None

    def _release_lock(self, fd: Optional[int]) -> None:
        if fd is not None:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
                os.close(fd)
            except Exception as exc:
                logger.error(f"release_lock: {exc}")

    def save_cache(self, updates: List[Dict]) -> bool:
        fd = self._acquire_lock()
        if fd is None:
            return False
        try:
            data    = {'updates': updates, 'timestamp': datetime.now(UTC).isoformat(),
                       'count': len(updates)}
            tmp     = UPDATES_CACHE.with_suffix('.tmp')
            tmp.write_text(json.dumps(data, indent=2))
            tmp.replace(UPDATES_CACHE)
            logger.info(f"Cache saved: {len(updates)} updates")
            return True
        except Exception as exc:
            logger.error(f"save_cache: {exc}")
            return False
        finally:
            self._release_lock(fd)

    def load_cache(self) -> Tuple[List[Dict], int]:
        fd = self._acquire_lock()
        if fd is None:
            return [], 0
        try:
            if not UPDATES_CACHE.exists():
                return [], 0
            data    = json.loads(UPDATES_CACHE.read_text())
            updates = data.get('updates', [])
            count   = data.get('count', len(updates))
            return updates, count
        except Exception as exc:
            logger.error(f"load_cache: {exc}")
            return [], 0
        finally:
            self._release_lock(fd)

    def clear_cache(self) -> bool:
        fd = self._acquire_lock()
        if fd is None:
            return False
        try:
            UPDATES_CACHE.unlink(missing_ok=True)
            logger.info("Cache cleared")
            return True
        except Exception as exc:
            logger.error(f"clear_cache: {exc}")
            return False
        finally:
            self._release_lock(fd)


cache_manager = CacheManager()


# ── Update detection ─────────────────────────────────────────────────────────

def get_updates(mgr: str) -> List[Dict]:
    updates: List[Dict] = []
    try:
        if mgr == 'apt':
            env = {
                **os.environ,
                'LC_ALL': 'C',
                'DEBIAN_FRONTEND': 'noninteractive',
                'PATH': '/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin',
            }
            result = subprocess.run(
                ['apt', 'list', '--upgradeable'],
                capture_output=True, text=True, timeout=10, env=env,
            )
            if result.returncode == 0:
                for line in result.stdout.strip().splitlines():
                    if not line or 'Listing...' in line:
                        continue
                    if '/' in line and ('upgradable' in line.lower() or
                                        'upgradeable' in line.lower()):
                        parts = line.split()
                        if len(parts) >= 2:
                            updates.append({
                                'name':    parts[0].split('/')[0],
                                'version': parts[1],
                                'type':    'apt',
                            })

        elif mgr == 'xbps':
            updates = pkg_mgr_module.get_xbps_updates()

        elif mgr == 'flatpak':
            try:
                subprocess.run(['which', 'flatpak'],
                               capture_output=True, timeout=1, check=True)
            except Exception:
                return []
            result = subprocess.run(
                ['flatpak', 'remote-ls', '--updates', '--columns=application,version'],
                capture_output=True, text=True, timeout=10,
                env={**os.environ, 'LC_ALL': 'C'},
            )
            if result.returncode == 0:
                for line in result.stdout.strip().splitlines():
                    if not line or 'Application ID' in line:
                        continue
                    parts = line.split('\t')
                    if parts and parts[0]:
                        updates.append({
                            'name':    parts[0].strip(),
                            'version': parts[1].strip() if len(parts) >= 2 else '',
                            'type':    'flatpak',
                        })

    except subprocess.TimeoutExpired:
        logger.error(f"{mgr}: timeout")
    except Exception as exc:
        logger.error(f"{mgr}: {exc}")

    return updates


# ── Qt signals ───────────────────────────────────────────────────────────────

class AppletSignals(QObject):
    update_icon       = pyqtSignal(int)
    show_notification = pyqtSignal(str, str)
    check_finished    = pyqtSignal(bool, int)


# ── Config dialog ────────────────────────────────────────────────────────────

class ConfigDialog(QDialog):
    INTERVALS = [
        (3600,  'interval_1h'),
        (7200,  'interval_2h'),
        (14400, 'interval_4h'),
        (21600, 'interval_6h'),
        (43200, 'interval_12h'),
        (86400, 'interval_24h'),
    ]

    def __init__(self, parent: Optional[QWidget], current_interval: int):
        super().__init__(parent)
        T = translator.translate
        self.setWindowTitle(T('config_dialog_title'))
        self.setMinimumWidth(360)
        self.setModal(True)

        layout = QVBoxLayout(self)
        layout.setSpacing(12)
        layout.setContentsMargins(18, 18, 18, 14)

        layout.addWidget(QLabel(T('config_dialog_description')))

        self.combo = QComboBox()
        for secs, key in self.INTERVALS:
            self.combo.addItem(T(key), secs)
        idx = next(
            (i for i, (s, _) in enumerate(self.INTERVALS) if s == current_interval), 2
        )
        self.combo.setCurrentIndex(idx)
        layout.addWidget(self.combo)

        btns = QHBoxLayout()
        btns.addStretch()
        cancel = QPushButton(T('config_dialog_cancel'))
        save   = QPushButton(T('config_dialog_save'))
        save.setDefault(True)
        cancel.clicked.connect(self.reject)
        save.clicked.connect(self.accept)
        btns.addWidget(cancel)
        btns.addWidget(save)
        layout.addLayout(btns)

    def get_selected_interval(self) -> int:
        return self.combo.currentData() or 14400


# ── Main applet class ────────────────────────────────────────────────────────

class CuerdTokenApplet:
    def __init__(self, app: QApplication, background_mode: bool = False):
        self.app             = app
        self.background_mode = background_mode
        self._timers: List[QTimer] = []

        # Load language from config
        try:
            cfg  = load_config()
            lang = cfg.get('language')
            if lang:
                translator.set_language(lang)
        except Exception as exc:
            logger.error(f"Language load: {exc}")

        self.sys_pkg_mgr = pkg_mgr_module.detect_package_manager()
        logger.info(f"Package manager: {self.sys_pkg_mgr}")

        self.updates_count          = 0
        self.updates_list:  List[Dict] = []
        self.previous_updates_count = 0
        self.last_notified_count    = 0
        self._startup_check_count   = 0
        self._check_running         = False
        self._check_thread: Optional[threading.Thread] = None
        self._is_cleaning_up        = False

        self.signals = AppletSignals()
        self.signals.update_icon.connect(self._update_icon_slot)
        self.signals.show_notification.connect(self._notify_slot)
        self.signals.check_finished.connect(self._on_check_finished)

        # Pre-load cached data
        cached, count = cache_manager.load_cache()
        if count > 0:
            self.updates_list           = cached
            self.updates_count          = count
            self.previous_updates_count = count
            logger.info(f"Loaded {count} updates from cache")

        cfg_data             = self._load_applet_config()
        self.update_interval = cfg_data.get('update_interval_seconds', 14400)
        if background_mode:
            self.update_interval = BACKGROUND_MODE_INTERVAL

        self.tray: Optional[QSystemTrayIcon] = None
        self.menu: Optional[QMenu]           = None
        if not background_mode:
            self._setup_tray()

        self.check_timer = QTimer()
        self.check_timer.setInterval(self.update_interval * 1000)
        self.check_timer.timeout.connect(self._check_updates_threaded)
        self.check_timer.start()
        self._timers.append(self.check_timer)

        self.cache_monitor: Optional[QTimer] = None
        if not background_mode:
            self.cache_monitor = QTimer()
            self.cache_monitor.setInterval(2000)
            self.cache_monitor.timeout.connect(self._monitor_cache_changes)
            self.cache_monitor.start()
            self._timers.append(self.cache_monitor)
            if count > 0 and self.tray:
                self._update_icon_slot(count)

        logger.info("Starting initial update check")
        self._check_updates_threaded()

    # ── Tray ─────────────────────────────────────────────────────────────────

    def _setup_tray(self) -> None:
        if not QSystemTrayIcon.isSystemTrayAvailable():
            logger.warning("System tray not available")
            return
        self.tray = QSystemTrayIcon(self.app)
        self.tray.setIcon(get_icon(False))
        self.tray.setToolTip(translator.translate('status_system_updated'))
        self.tray.activated.connect(self._on_tray_activated)
        self.menu = QMenu()
        self._build_menu()
        self.tray.setContextMenu(self.menu)
        self.tray.show()

    def _build_menu(self) -> None:
        if not self.menu:
            return
        T = translator.translate
        self.menu.clear()

        open_a = QAction(T('menu_open_app'), self.menu)
        open_a.triggered.connect(self._open_app)
        self.menu.addAction(open_a)

        check_a = QAction(T('menu_check_now'), self.menu)
        check_a.triggered.connect(lambda: self._check_updates_threaded(manual=True))
        self.menu.addAction(check_a)

        quick_a = QAction(T('menu_quick_update'), self.menu)
        quick_a.triggered.connect(self._quick_update)
        self.menu.addAction(quick_a)

        self.menu.addSeparator()

        cfg_a = QAction(T('menu_settings'), self.menu)
        cfg_a.triggered.connect(self._open_config)
        self.menu.addAction(cfg_a)

        quit_a = QAction(T('menu_quit'), self.menu)
        quit_a.triggered.connect(self._quit)
        self.menu.addAction(quit_a)

    def _on_tray_activated(self, reason) -> None:
        if reason == QSystemTrayIcon.ActivationReason.Trigger:
            self._open_app()

    def _update_icon_slot(self, count: int) -> None:
        if self.background_mode or self.tray is None:
            return
        T = translator.translate
        self.tray.setIcon(get_icon(count > 0))
        self.tray.setToolTip(
            T('updates_available').format(count)
            if count > 0
            else T('status_system_updated')
        )

    def _notify_slot(self, title: str, body: str) -> None:
        if self.background_mode:
            return
        try:
            has_upd = self.updates_count > 0
            icon    = str(ICON_UPDATES if has_upd and ICON_UPDATES.exists() else ICON_OFF)
            if not os.path.exists(icon):
                icon = 'software-update-available' if has_upd else 'system-software-update'
            subprocess.run(
                ['notify-send', '-i', icon, '-a', 'CuerdToken', title, body],
                timeout=2, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
        except Exception:
            if self.tray:
                self.tray.showMessage(title, body,
                                      QSystemTrayIcon.MessageIcon.Information, 5000)

    def _notify(self, title: str, body: str) -> None:
        self.signals.show_notification.emit(title, body)

    # ── Cache monitor ─────────────────────────────────────────────────────────

    def _monitor_cache_changes(self) -> None:
        if self._is_cleaning_up:
            return
        try:
            _, count = cache_manager.load_cache()
            if count != self.previous_updates_count:
                cached, _ = cache_manager.load_cache()
                self.updates_list           = cached
                self.updates_count          = count
                self.previous_updates_count = count
                self.signals.update_icon.emit(count)
        except Exception as exc:
            logger.error(f"cache_monitor: {exc}")

    # ── Check logic ───────────────────────────────────────────────────────────

    def _check_updates_threaded(self, manual: bool = False) -> None:
        if not manual and not self.background_mode:
            if self._startup_check_count >= MAX_STARTUP_CHECKS:
                return
        if self._check_running:
            return
        self._check_running = True
        if not manual:
            self._startup_check_count += 1
        logger.info(f"{'Manual' if manual else 'Auto'} check #{self._startup_check_count}")

        def task():
            try:
                managers = (
                    ['xbps', 'flatpak'] if self.sys_pkg_mgr == 'xbps'
                    else ['apt', 'flatpak']
                )
                results: Dict[str, List[Dict]] = {m: [] for m in managers}
                threads: List[threading.Thread] = []
                for mgr in managers:
                    def _run(m=mgr):
                        try:
                            results[m] = get_updates(m)
                        except Exception as exc:
                            logger.error(f"{m}: {exc}")
                    t = threading.Thread(target=_run, daemon=True)
                    t.start()
                    threads.append(t)
                for t in threads:
                    t.join(timeout=25)

                all_updates = [u for m in managers for u in results[m]]
                new_count   = len(all_updates)
                logger.info(f"Check done: {new_count} updates")
                cache_manager.save_cache(all_updates)
                self.updates_list = all_updates

                should_notify = manual or (
                    new_count > 0
                    and new_count != self.previous_updates_count
                    and new_count != self.last_notified_count
                )
                self.signals.check_finished.emit(should_notify, new_count)
            except Exception as exc:
                logger.error(f"check_updates_threaded: {exc}")
                if not self.background_mode:
                    self._notify(
                        translator.translate('error_applet_notif_title'),
                        translator.translate('error_applet_notif_body'),
                    )
                self.signals.check_finished.emit(False, 0)
            finally:
                self._check_running = False

        self._check_thread = threading.Thread(target=task, daemon=True)
        self._check_thread.start()

    def _on_check_finished(self, should_notify: bool, new_count: int) -> None:
        T = translator.translate
        if should_notify and new_count > 0:
            self._notify(T('updates_found_notif_title'),
                         T('updates_found_notif_body').format(new_count))
            self._signal_main()
            self.last_notified_count = new_count
        elif should_notify and new_count == 0:
            self._notify(T('no_updates_notif_title'), T('status_system_updated'))
            self._signal_main()
        elif new_count > 0 and new_count != self.previous_updates_count:
            self._signal_main()

        self.previous_updates_count = new_count
        self.updates_count          = new_count
        if not self.background_mode:
            self.signals.update_icon.emit(new_count)

    def _signal_main(self) -> None:
        try:
            result = subprocess.run(
                ['pgrep', '-f', 'cuerdtoken'],
                capture_output=True, text=True, timeout=1,
            )
            if result.returncode == 0:
                my_pid = os.getpid()
                for pid_str in result.stdout.strip().splitlines():
                    if pid_str.isdigit() and int(pid_str) != my_pid:
                        try:
                            chk = subprocess.run(
                                ['ps', '-p', pid_str, '-o', 'comm='],
                                capture_output=True, text=True, timeout=0.5,
                            )
                            comm = chk.stdout.strip()
                            if 'cuerdtoken' in comm and 'applet' not in comm:
                                os.kill(int(pid_str), signal.SIGUSR1)
                        except Exception:
                            pass
        except Exception as exc:
            logger.error(f"signal_main: {exc}")

    # ── Menu actions ──────────────────────────────────────────────────────────

    def _open_app(self) -> None:
        if self.background_mode:
            return
        if is_applet_updating():
            self._notify(
                translator.translate('applet_updating_title'),
                translator.translate('applet_updating_body'),
            )
            return
        try:
            subprocess.Popen([MAIN_APP_PATH],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except FileNotFoundError:
            self._notify(
                translator.translate('error_applet_notif_title'),
                translator.translate('main_app_not_found'),
            )

    def _open_config(self) -> None:
        if self.background_mode:
            return
        dlg = ConfigDialog(None, self.update_interval)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            new_iv = dlg.get_selected_interval()
            if new_iv > 0:
                cfg = self._load_applet_config()
                cfg['update_interval_seconds'] = new_iv
                self._save_applet_config(cfg)
                self.update_interval = new_iv
                self.check_timer.setInterval(new_iv * 1000)
                logger.info(f"Interval updated: {new_iv}s")
                self._notify(
                    translator.translate('config_dialog_saved_title'),
                    translator.translate('config_dialog_saved_body').format(new_iv),
                )

    def _quick_update(self) -> None:
        if self.background_mode:
            return
        updates = self.updates_list or cache_manager.load_cache()[0]
        if not updates:
            self._notify(
                translator.translate('no_updates_notif_title'),
                translator.translate('status_system_updated'),
            )
            return

        def on_done(success: bool):
            logger.info(f"Quick update done, success={success}")
            QTimer.singleShot(0, self.schedule_recheck)

        dlg = QuickUpdateDialog(
            parent=None,
            updates_list=updates,
            on_done_callback=on_done,
            sys_pkg_mgr=self.sys_pkg_mgr,
        )
        dlg.exec()

    def schedule_recheck(self) -> None:
        logger.info("Re-check scheduled in 5 s")
        self.updates_count          = 0
        self.updates_list           = []
        self.previous_updates_count = 0
        self.last_notified_count    = 0
        self._startup_check_count   = 0
        self._check_running         = False
        if not self.background_mode:
            self.signals.update_icon.emit(0)
        self.check_timer.stop()

        def do_recheck():
            self._check_updates_threaded(manual=False)
            self.check_timer.setInterval(self.update_interval * 1000)
            self.check_timer.start()
            self._signal_main()

        QTimer.singleShot(5000, do_recheck)

    def _quit(self) -> None:
        self.cleanup()
        self.app.quit()

    # ── Config persistence ────────────────────────────────────────────────────

    def _load_applet_config(self) -> Dict:
        try:
            if APPLET_CONFIG.exists():
                return json.loads(APPLET_CONFIG.read_text())
        except Exception as exc:
            logger.error(f"load_applet_config: {exc}")
        return {'update_interval_seconds': 14400}

    def _save_applet_config(self, config: Dict) -> None:
        try:
            CONFIG_DIR.mkdir(parents=True, exist_ok=True)
            APPLET_CONFIG.write_text(json.dumps(config, indent=2))
        except Exception as exc:
            logger.error(f"save_applet_config: {exc}")

    # ── Cleanup ───────────────────────────────────────────────────────────────

    def cleanup(self) -> None:
        if self._is_cleaning_up:
            return
        self._is_cleaning_up = True
        logger.info("Cleaning up…")
        for t in self._timers:
            if t and t.isActive():
                t.stop()
        self._timers.clear()
        self._check_running = False
        if self._check_thread and self._check_thread.is_alive():
            self._check_thread.join(timeout=1.0)
        if self.tray:
            self.tray.hide()


# ── Entry point ───────────────────────────────────────────────────────────────

def main() -> int:
    is_background = BACKGROUND_MODE_FLAG in sys.argv

    app = QApplication(sys.argv)
    app.setApplicationName('CuerdToken Applet')
    app.setQuitOnLastWindowClosed(False)

    try:
        applet = CuerdTokenApplet(app, background_mode=is_background)

        def handler(signum, frame):
            logger.info(f"Signal {signum}")
            applet.cleanup()
            app.quit()

        def updates_done(signum, frame):
            logger.info("SIGUSR2: updates done")
            QTimer.singleShot(0, applet.schedule_recheck)

        signal.signal(signal.SIGTERM, handler)
        signal.signal(signal.SIGINT,  handler)
        try:
            signal.signal(signal.SIGUSR2, updates_done)
        except AttributeError:
            logger.info("SIGUSR2 not available")

        logger.info("CuerdToken Applet started")
        return app.exec()

    except KeyboardInterrupt:
        return 0
    except Exception as exc:
        logger.error(f"Unexpected error: {exc}")
        import traceback
        traceback.print_exc()
        return 1


if __name__ == '__main__':
    sys.exit(main())

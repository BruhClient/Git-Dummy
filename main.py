import sys
import os
import subprocess
import datetime
import threading
import traceback

sys.path.insert(0, os.path.dirname(__file__))

from utils import resource_path
from version import __version__

# Qt converts QT_QPA_PLATFORM_PLUGIN_PATH through the Windows ANSI codepage,
# which can't encode emoji. Use GetShortPathNameW to get an ASCII-safe 8.3
# path before handing it to Qt.
def _qt_plugins_path() -> str:
    if getattr(sys, 'frozen', False):
        return ""
    try:
        import PyQt5 as _p
        path = os.path.join(os.path.dirname(_p.__file__), "Qt5", "plugins")
        if not os.path.isdir(path):
            path = os.path.join(os.path.dirname(_p.__file__), "Qt", "plugins")
        if sys.platform == "win32":
            import ctypes
            buf = ctypes.create_unicode_buffer(512)
            ctypes.windll.kernel32.GetShortPathNameW(path, buf, 512)
            if buf.value:
                return buf.value
        return path
    except Exception:
        return ""

_p = _qt_plugins_path()
if _p:
    os.environ["QT_QPA_PLATFORM_PLUGIN_PATH"] = _p

from PyQt5.QtCore import Qt, QTimer, QObject, pyqtSignal
from PyQt5.QtWidgets import QApplication, QStackedWidget, QMessageBox

from auth.github_auth import GitHubAuth
from ui.auth_page import AuthPage
from ui.main_window import MainWindow
from ui.repo_page import RepoPage
from ui.commit_view import CommitViewPage
from ui.welcome_splash import WelcomeSplash
from styles.theme import make_global_style


def _check_git_installed() -> bool:
    try:
        # A timeout because this runs before the window exists: without one a wedged
        # git (a stalled network drive, an antivirus hook) hangs the app on a blank
        # screen with nothing to click. Every other subprocess call here has one.
        subprocess.run(
            ["git", "--version"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=15,
            creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
        )
        return True
    except FileNotFoundError:
        return False
    except (subprocess.TimeoutExpired, OSError):
        # Something is there but wouldn't answer. Treat it as present rather than
        # blocking startup behind a "Git Not Found" box that isn't true.
        return True


# ── Crash reporting ───────────────────────────────────────────────────────────
# Without this, an exception escaping a Qt slot or a daemon thread goes to
# stderr — which the bundled .exe doesn't have. The button just silently does
# nothing and there is no trace afterwards to work from.

_LOG_DIR = os.path.join(os.path.expanduser("~"), ".evogit_logs")
_LOG_FILE = os.path.join(_LOG_DIR, "error.log")
_LOG_MAX_BYTES = 512 * 1024

_crash_lock = threading.Lock()
_seen_crashes: set = set()
_reporter = None            # _CrashReporter, created in main()
_open_crash_dialogs: list = []


def _write_crash_log(text: str) -> str:
    """Append to the rotating error log. Returns the path, or "" if it couldn't be written."""
    try:
        os.makedirs(_LOG_DIR, exist_ok=True)
        with _crash_lock:
            try:
                if os.path.getsize(_LOG_FILE) > _LOG_MAX_BYTES:
                    os.replace(_LOG_FILE, _LOG_FILE + ".1")
            except OSError:
                pass        # missing (first write) or locked — just append
            with open(_LOG_FILE, "a", encoding="utf-8") as f:
                f.write(text + "\n")
        return _LOG_FILE
    except Exception:
        # Reporting a crash must never itself crash.
        return ""


def _crash_signature(exc_type, exc_tb) -> str:
    """
    Identify a fault by where it was raised, not by its message.

    Messages often carry a changing SHA or path, so hashing the whole traceback
    would treat one broken poll tick as a brand-new crash every 30 seconds.
    """
    frame = "?"
    tb = exc_tb
    while tb is not None:
        frame = f"{os.path.basename(tb.tb_frame.f_code.co_filename)}:{tb.tb_lineno}"
        tb = tb.tb_next
    return f"{getattr(exc_type, '__name__', 'Error')}@{frame}"


class _CrashReporter(QObject):
    """
    Hands crash reports to the GUI thread.

    threading.excepthook runs on the thread that died, and Qt widgets may only be
    touched from the GUI thread, so the dialog can't be built where the traceback
    is caught. This object lives on the main thread, which makes every cross-thread
    emit a queued call automatically.
    """
    reported = pyqtSignal(str, str, str)   # summary, details, log_path

    def __init__(self):
        super().__init__()
        self.reported.connect(self._show)

    def _show(self, summary: str, details: str, log_path: str):
        try:
            from ui.dialogs.crash_dialog import CrashDialog
            app = QApplication.instance()
            parent = app.activeWindow() if app else None
            dlg = CrashDialog(parent, summary, details, log_path)
            dlg.setModal(False)
            # Held in a module list: a local would be garbage-collected the
            # moment this returns and the dialog would vanish.
            _open_crash_dialogs.append(dlg)
            dlg.finished.connect(
                lambda _code, d=dlg: d in _open_crash_dialogs and _open_crash_dialogs.remove(d))
            dlg.show()
        except Exception:
            pass


def _handle_exception(exc_type, exc_value, exc_tb, where: str = ""):
    if issubclass(exc_type, KeyboardInterrupt):
        sys.__excepthook__(exc_type, exc_value, exc_tb)
        return
    try:
        details = "".join(traceback.format_exception(exc_type, exc_value, exc_tb))
    except Exception:
        details = f"{getattr(exc_type, '__name__', 'Error')}: {exc_value}"

    stamp = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    origin = f" [{where}]" if where else ""
    log_path = _write_crash_log(f"--- {stamp}  v{__version__}{origin} ---\n{details}")

    try:
        sys.stderr.write(details)
    except Exception:
        pass                # no stderr in the frozen build

    sig = _crash_signature(exc_type, exc_tb)
    with _crash_lock:
        if sig in _seen_crashes:
            return          # already logged above; a dialog per timer tick would bury the app
        _seen_crashes.add(sig)

    if _reporter is not None:
        summary = f"{getattr(exc_type, '__name__', 'Error')}: {exc_value}".strip()
        _reporter.reported.emit(summary[:300], details, log_path)


def _install_crash_handlers():
    """
    Deliberately does not exit. A failed background refresh shouldn't tear down a
    session that may have uncommitted work in it — the user gets told and decides.
    """
    global _reporter
    _reporter = _CrashReporter()

    sys.excepthook = _handle_exception

    def _thread_hook(args):
        if args.exc_type is SystemExit:
            return
        name = getattr(args.thread, "name", "?")
        _handle_exception(args.exc_type, args.exc_value, args.exc_traceback,
                          where=f"thread {name}")

    # Most git work here runs on daemon threads, whose exceptions never reach
    # sys.excepthook at all.
    threading.excepthook = _thread_hook


class App(QStackedWidget):
    def __init__(self):
        super().__init__()
        self.setWindowTitle(f"Git Dummy v{__version__}")
        # Kept small enough to fit a 1920x1080 laptop at 150% scaling, whose
        # logical desktop is 1280x720 (~680px usable under the taskbar).
        self.setMinimumSize(1000, 620)

        self._auth = GitHubAuth(self)

        from PyQt5.QtGui import QFontDatabase
        _fonts_dir = resource_path("fonts")
        for _fname in (
            "TiltWarp-Regular.ttf",
            "Urbanist-Regular.ttf",
            "Urbanist-Medium.ttf",
            "Urbanist-SemiBold.ttf",
            "Urbanist-Bold.ttf",
        ):
            QFontDatabase.addApplicationFont(os.path.join(_fonts_dir, _fname))

        self.setStyleSheet(make_global_style())

        self._splash = WelcomeSplash()

        self._auth_page = AuthPage(self._auth)
        self._main_window = MainWindow(self._auth)

        self._repo_page = RepoPage()
        self._commit_page = CommitViewPage()

        self._main_window.add_page(MainWindow.PAGE_REPOS, self._repo_page)
        self._main_window.add_page(MainWindow.PAGE_COMMITS, self._commit_page)

        # The guided simulation lives in this stack rather than inside
        # MainWindow so it covers the whole window, TopNav included.
        from ui.simulation import SimulationPage
        self._sim_page = SimulationPage()
        self._sim_return = None

        self.addWidget(self._splash)
        self.addWidget(self._auth_page)
        self.addWidget(self._main_window)
        self.addWidget(self._sim_page)

        self._auth.auth_success.connect(self._on_auth_success)
        self._auth.auth_failed.connect(self._on_auth_failed)
        self._auth.token_expiring.connect(self._on_token_expiring)
        self._repo_page.repo_selected.connect(self._on_repo_selected)
        self._repo_page.simulation_requested.connect(self._open_simulation)
        self._commit_page.simulation_requested.connect(self._open_simulation)
        self._sim_page.exited.connect(self._close_simulation)
        self._commit_page.access_denied.connect(self._on_access_denied)
        self._commit_page.repo_forked.connect(self._repo_page._refresh_cards)
        self._main_window.logout_requested.connect(self._on_logout)
        self._main_window.add_account_requested.connect(self._on_add_account)
        self._main_window.switch_account_requested.connect(self._on_switch_account)
        self._main_window.change_token_requested.connect(self._on_change_token)
        self._auth_page.account_selected.connect(self._on_switch_account)

        self._auth_page.show_sign_in()

        self._splash_active = True
        self._pending_page = None
        self._pending_tour = False
        self._toast = None
        self._pending_warning = ""
        self._splash.finished.connect(self._on_splash_finished)
        self.setCurrentWidget(self._splash)
        QTimer.singleShot(0, self._splash.play)

        if self._auth.has_saved_token():
            # Restoring a saved session makes a network call (up to ~10s on a
            # slow connection). Show the sign-in screen first and defer the
            # check to the next event-loop tick, so the window appears right
            # away instead of staying blank while we verify the session. This
            # runs concurrently underneath the splash, not gated by it.
            self._auth_page.show_checking_session()
            QTimer.singleShot(0, self._auth.load_saved_token)

    def _on_splash_finished(self):
        self._splash_active = False
        self.setCurrentWidget(self._pending_page or self._auth_page)
        self._pending_page = None
        if self._pending_tour:
            self._pending_tour = False
            self._start_first_run_tour()
        if self._pending_warning:
            self._warn(self._pending_warning)
            self._pending_warning = ""

    def _warn(self, message: str):
        """Show a warning on whatever the user is actually looking at.

        Parented to this stack rather than to a page inside it: the pages take turns
        being current, so a toast owned by one of them is invisible whenever another
        is showing. Created lazily so nothing is built for a session that never
        needs one.
        """
        if self._splash_active:
            # Don't paint over the opening animation — hold it until it ends.
            self._pending_warning = message
            return
        if self._toast is None:
            from ui.components.toast import _Toast
            self._toast = _Toast(self)
        self._toast.show_message(message, kind="warning", duration_ms=9000)

    def _on_token_expiring(self, login: str, days: int, message: str):
        """
        Tell the user their token is about to expire while they can still do
        something about it, rather than letting them find out through a failed push.
        """
        # Not the commit page's toast: this fires right after sign-in, when
        # _on_auth_success has just switched to the repo list, so a toast owned by
        # CommitViewPage was drawn on a hidden page and dismissed itself before the
        # user ever opened a repo. The warning existed but nobody could see it.
        self._warn(message)

    def _on_auth_success(self, user: dict):
        self._main_window.set_user(user)
        self._repo_page.set_user(user)
        self._commit_page.set_user(user)
        self._main_window.show_page(MainWindow.PAGE_REPOS)
        first_run = self._is_first_run(user.get("login", ""))
        if self._splash_active:
            self._pending_page = self._main_window
            self._pending_tour = first_run
            return
        self.setCurrentWidget(self._main_window)
        if first_run:
            self._start_first_run_tour()

    def _on_auth_failed(self, message: str):
        if self._splash_active:
            self._pending_page = self._auth_page
            self._auth_page.show_error(message)
            return
        self.setCurrentWidget(self._auth_page)
        self._auth_page.show_error(message)

    # ── Guided simulation ─────────────────────────────────────────────────

    def _is_first_run(self, login: str) -> bool:
        """
        Should this account be shown the tour without being asked?

        Only for someone who has genuinely never used the app: a login we have
        not shown it to *and* who has no tracked projects. Without the second
        test, everyone already using the app would be handed the tour once on
        the update that introduced it.
        """
        if not login:
            return False
        try:
            from core.storage import repo_store, settings_store
            seen = settings_store.get("tour_seen", []) or []
            if not isinstance(seen, list) or login in seen:
                return False
            return not repo_store.load(login)
        except Exception:
            # A first-run nicety must never be able to block signing in.
            return False

    def _start_first_run_tour(self):
        """
        Open the tour a beat after the repo list lands, so the new user sees
        where they are before the screen changes under them.
        """
        login = self._repo_page._user.get("login", "") if self._repo_page._user else ""
        self._mark_tour_seen(login)
        QTimer.singleShot(500, lambda: self._open_simulation("getting_started"))

    @staticmethod
    def _mark_tour_seen(login: str):
        """
        Recorded when the tour opens, not when it finishes — someone who quits
        halfway has still seen it, and being handed it again every launch would
        be worse than missing the end.
        """
        if not login:
            return
        try:
            from core.storage import settings_store
            seen = list(settings_store.get("tour_seen", []) or [])
            if login not in seen:
                seen.append(login)
                settings_store.save({"tour_seen": seen})
        except Exception:
            pass

    def _open_simulation(self, chapter: str):
        if self.currentWidget() is self._sim_page:
            # Already in the tour. The first-run timer fires 500 ms after the
            # repo list lands, so pressing ? inside that window arrived here
            # twice — and the second call recorded the tour itself as the page
            # to return to, so leaving it went back into it.
            self._sim_page.start(chapter)
            return
        self._sim_return = self.currentWidget()
        self.setCurrentWidget(self._sim_page)
        self._sim_page.start(chapter)

    def _close_simulation(self):
        self.setCurrentWidget(self._sim_return or self._main_window)
        self._sim_return = None

    def _on_logout(self):
        self._commit_page.reset()
        self._main_window.show_page(MainWindow.PAGE_REPOS)
        self._auth_page.reset()
        self.setCurrentWidget(self._auth_page)

    def _on_add_account(self):
        from ui.dialogs.add_account_dialog import AddAccountDialog
        dlg = AddAccountDialog(self._auth, parent=self._main_window)
        dlg.account_selected.connect(self._on_switch_account)
        dlg.exec_()

    def _on_switch_account(self, login: str):
        self._auth.switch_account(login)

    def _on_change_token(self, login: str):
        from ui.dialogs.add_account_dialog import AddAccountDialog
        dlg = AddAccountDialog(self._auth, parent=self._main_window, change_token_login=login)
        dlg.exec_()

    def _on_repo_selected(self, repo_path: str):
        import os
        if not os.path.isdir(repo_path):
            self._repo_page._validate_paths()
            return
        repo_name = os.path.basename(repo_path)
        self._main_window.set_repo_name(repo_name)
        self._commit_page.load_repo(repo_path)
        self._main_window.show_page(MainWindow.PAGE_COMMITS, repo_name)

    def _on_access_denied(self, repo_path: str):
        self._commit_page._stop_all_threads()
        self._main_window.show_page(MainWindow.PAGE_REPOS)
        if repo_path:
            self._repo_page.remove_repo(repo_path)


def main():
    QApplication.setAttribute(Qt.AA_EnableHighDpiScaling, True)
    QApplication.setAttribute(Qt.AA_UseHighDpiPixmaps, True)

    app = QApplication(sys.argv)
    app.setApplicationName("Git Dummy")
    app.setOrganizationName("GitDummy")

    _install_crash_handlers()

    from PyQt5.QtGui import QIcon
    ico_path = resource_path(os.path.join("logo", "logo.ico"))
    if os.path.isfile(ico_path):
        app.setWindowIcon(QIcon(ico_path))
    else:
        app.setWindowIcon(QIcon(resource_path(os.path.join("logo", "logo.png"))))

    if not _check_git_installed():
        QMessageBox.critical(
            None, "Git Not Found",
            "Git Dummy requires Git to be installed on your computer.\n\n"
            "Please install Git from https://git-scm.com and try again.",
        )
        sys.exit(1)

    window = App()
    window.show()
    sys.exit(app.exec_())


if __name__ == "__main__":
    main()

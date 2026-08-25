"""
The "Track a Project" dialog — cancelling, disposal, and where browsing starts.

Cancelling has to actually cancel.

Neither `git init` nor `git clone` can be called back once it is running, so
cancelling cannot undo the work — but it must at least mean the result is not
acted on. It did not: the secondary button still read "Back" while the setup
ran, pressing it stepped back to the picker instead of closing, and when the
daemon thread finished it emitted `cloned` anyway, so RepoPage tracked *and*
opened the folder the user had just said no to.

The dialog is also parented to RepoPage and was never disposed, so every open
left another live child behind with `cloned` still wired up.

Offscreen, so this needs no display. `init_repo` is slowed down rather than
mocked out: the bug lives in the window between starting the work and the
result arriving, and a mock that returned instantly would close that window and
pass against the bug.
"""
from __future__ import annotations

import os
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402


def _pump(_qapp, seconds: float):
    """
    Run a real event loop for a moment.

    Not a processEvents() spin: deleteLater is retired by an event loop and by
    nothing else, and disposal is half of what this file tests. Forcing the
    issue with sendPostedEvents(DeferredDelete) does retire them, but it retires
    every pending one in the process — including Qt's own — and that took the
    interpreter down partway through the suite, intermittently and with no
    traceback.
    """
    from PyQt5.QtCore import QEventLoop, QTimer

    loop = QEventLoop()
    QTimer.singleShot(int(seconds * 1000), loop.quit)
    loop.exec_()


@pytest.fixture
def slow_init(monkeypatch):
    """Hold `git init` open long enough for a cancel to land mid-flight."""
    from core import ops as git_ops

    real = git_ops.init_repo

    def _slow(path, name, email):
        time.sleep(0.4)
        return real(path, name, email)

    monkeypatch.setattr(git_ops, "init_repo", _slow)
    return _slow


@pytest.fixture
def dialog(qapp):
    from ui.dialogs.clone_dialog import CloneDialog

    # No token: the GitHub fetch thread never starts, so the dialog under test
    # is only ever running the one operation each case is about.
    dlg = CloneDialog(None, user={}, existing_repos=[])
    dlg.show()
    qapp.processEvents()
    yield dlg
    dlg.close()
    dlg.dispose()
    qapp.processEvents()


def test_cancelling_setup_does_not_track_the_folder(dialog, qapp, slow_init, tmp_path):
    folder = tmp_path / "my-notes"
    folder.mkdir()

    tracked = []
    dialog.cloned.connect(tracked.append)

    dialog._handle_folder(str(folder))
    dialog._do_init()
    qapp.processEvents()
    assert dialog._busy, "the setup never started"

    dialog._on_secondary()          # the only button offered while it works
    _pump(qapp, 0.8)                # outlive the init thread

    assert dialog._cancelled
    assert tracked == [], f"the cancelled folder was tracked anyway: {tracked}"


def test_the_way_out_says_cancel_while_the_setup_runs(dialog, qapp, slow_init, tmp_path):
    folder = tmp_path / "my-notes"
    folder.mkdir()

    dialog._handle_folder(str(folder))
    assert dialog._secondary_btn.text() == "Back"   # the step-back page

    dialog._do_init()
    qapp.processEvents()
    assert dialog._secondary_btn.text() == "Cancel", (
        "the button that cancels the setup still reads 'Back'")

    _pump(qapp, 0.8)


def test_the_dialog_is_disposed_once_it_closes(qapp):
    import sip
    from ui.dialogs.clone_dialog import CloneDialog

    dlg = CloneDialog(None, user={}, existing_repos=[])
    dlg.show()
    qapp.processEvents()
    dlg.close()
    dlg.dispose()
    _pump(qapp, 0.2)

    assert sip.isdeleted(dlg), "the dialog is still alive after being closed"


def test_disposal_waits_for_work_that_is_still_running(qapp, slow_init, tmp_path):
    """Deleting the dialog out from under the pending result would take the
    app down with it, so disposal has to wait for the thread."""
    import sip
    from ui.dialogs.clone_dialog import CloneDialog

    folder = tmp_path / "my-notes"
    folder.mkdir()

    dlg = CloneDialog(None, user={}, existing_repos=[])
    dlg.show()
    qapp.processEvents()
    dlg._handle_folder(str(folder))
    dlg._do_init()
    qapp.processEvents()

    dlg.close()
    dlg.dispose()
    _pump(qapp, 0.05)               # well inside the 0.4 s the setup takes
    assert not sip.isdeleted(dlg), "deleted while the setup was still running"

    _pump(qapp, 0.9)
    assert sip.isdeleted(dlg), "never disposed once the setup finished"


def test_browsing_starts_where_downloads_are_saved(dialog, monkeypatch):
    """
    The dialog's two halves disagreed: downloads defaulted to the Desktop while
    browsing opened at the home folder, so a beginner looking for the project
    the other half had just saved had to navigate out of it to find it.
    """
    from ui.dialogs import clone_dialog as cd

    opened = []
    monkeypatch.setattr(
        cd.QFileDialog, "getExistingDirectory",
        lambda parent, title, start: opened.append(start) or "")

    dialog._browse_folder()

    assert opened == [cd._default_dest()]

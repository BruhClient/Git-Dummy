"""Background QThread workers for checking GitHub Releases and installing updates."""
from __future__ import annotations

import ctypes
import hashlib
import os
import re
import shutil
import tempfile
from urllib.parse import urlparse

# Module level, not inside each run(). Both workers used to `import requests`
# inside the same `try` whose handler names `requests.exceptions.RequestException`
# — so an ImportError there would raise NameError while being handled, the worker
# would never emit `finished`, and its QThread would hang. requests is a hard
# dependency (requirements.txt) and auth/github_auth.py already imports it this way.
import requests

from PyQt5.QtCore import QObject, pyqtSignal

_RELEASES_URL = "https://api.github.com/repos/BruhClient/Git-Dummy/releases/latest"
_WINDOWS_ASSET_NAME = "GitDummy-windows.exe"
_CHECKSUM_ASSET_NAME = "SHA256SUMS"

# The installer runs elevated, so we only ever fetch it from where our own
# releases live. browser_download_url comes out of a JSON document we don't
# control end-to-end; without this, anything that could influence that field
# would get to choose which binary gets run as admin.
_ALLOWED_HOSTS = {
    "github.com",
    "www.github.com",
    "objects.githubusercontent.com",
    "release-assets.githubusercontent.com",
    "api.github.com",
}


_VERSION_FIELDS = 4


def _parse_version(s: str) -> tuple[int, ...]:
    """
    Parse a version into a fixed-width comparable tuple.

    Every result has the same length, so "1.0" and "1.0.0" compare equal rather
    than by tuple length. The final element marks a finished release (1) versus a
    pre-release (0), so "1.0.9-beta" sorts *below* "1.0.9" — previously every
    non-numeric segment became 0, which made the two compare equal and let a beta
    masquerade as the real release.
    """
    text = (s or "").strip().lstrip("vV")
    parts: list[int] = []
    prerelease = False
    for segment in text.split("."):
        seg = segment.strip()
        m = re.match(r"^(\d+)", seg)
        if not m:
            prerelease = bool(seg)     # trailing junk, e.g. "1.0.9.rc1"
            break
        parts.append(int(m.group(1)))
        if m.group(1) != seg:
            prerelease = True          # e.g. "9-beta" — numeric run ended here
            break
        if len(parts) == _VERSION_FIELDS:
            break
    parts = (parts + [0] * _VERSION_FIELDS)[:_VERSION_FIELDS]
    return tuple(parts) + (0 if prerelease else 1,)


def _is_allowed_url(url: str) -> bool:
    try:
        p = urlparse(url or "")
    except Exception:
        return False
    return p.scheme == "https" and p.hostname in _ALLOWED_HOSTS


CANCELLED = "cancelled"      # install() error string when the user declined the UAC prompt

_ERROR_CANCELLED = 1223      # GetLastError after the user says No to the elevation prompt
_SW_SHOWNORMAL = 1
_SEE_MASK_NOASYNC = 0x100    # finish the launch before we return — we quit right after
_SEE_MASK_FLAG_NO_UI = 0x400  # our own message, not a Windows error box that blocks the UI


class _ShellExecuteInfoW(ctypes.Structure):
    """SHELLEXECUTEINFOW — ctypes lays out the padding for us; `cbSize` must match."""
    _fields_ = [
        ("cbSize",       ctypes.c_ulong),
        ("fMask",        ctypes.c_ulong),
        ("hwnd",         ctypes.c_void_p),
        ("lpVerb",       ctypes.c_wchar_p),
        ("lpFile",       ctypes.c_wchar_p),
        ("lpParameters", ctypes.c_wchar_p),
        ("lpDirectory",  ctypes.c_wchar_p),
        ("nShow",        ctypes.c_int),
        ("hInstApp",     ctypes.c_void_p),
        ("lpIDList",     ctypes.c_void_p),
        ("lpClass",      ctypes.c_wchar_p),
        ("hkeyClass",    ctypes.c_void_p),
        ("dwHotKey",     ctypes.c_ulong),
        ("hIcon",        ctypes.c_void_p),
        ("hProcess",     ctypes.c_void_p),
    ]


def _cant_start(installer_path: str) -> tuple[bool, str]:
    # Name the file: it sits in a randomly-named temp directory the user would
    # otherwise have no way to find.
    return False, (
        "Windows wouldn't start the installer. You can run it yourself:\n"
        f"{installer_path}"
    )


def install(installer_path: str) -> tuple[bool, str]:
    """
    Launch a downloaded installer.  Kept separate from the download so the caller
    can confirm with the user first — one badge click used to go straight from
    "check for updates" to an elevated silent install.

    Goes through the shell's "runas" verb rather than `subprocess.Popen`. The
    installer's manifest asks for admin (`RequestExecutionLevel admin`) and this app
    always runs un-elevated, and `CreateProcess` — which is what Popen calls — never
    elevates: it failed on the spot with WinError 740, so the update downloaded to
    100% and then silently did nothing.

    Returns `(False, CANCELLED)` when the user dismissed the elevation prompt, so the
    caller can tell "changed their mind" apart from "couldn't start it".
    """
    if not installer_path or not os.path.isfile(installer_path):
        return False, "The downloaded installer is missing."
    try:
        info = _ShellExecuteInfoW()
        info.cbSize = ctypes.sizeof(info)
        info.fMask = _SEE_MASK_NOASYNC | _SEE_MASK_FLAG_NO_UI
        info.lpVerb = "runas"
        info.lpFile = installer_path
        info.lpParameters = None       # show the installer; "/S" would hide it entirely
        info.nShow = _SW_SHOWNORMAL

        # ShellExecuteExW rather than ShellExecuteW: the plain version reports a
        # declined prompt as SE_ERR_ACCESSDENIED, indistinguishable from a real
        # permissions failure. Only the Ex form sets ERROR_CANCELLED.
        shell32 = ctypes.WinDLL("shell32", use_last_error=True)
        shell32.ShellExecuteExW.restype = ctypes.c_int          # BOOL
        shell32.ShellExecuteExW.argtypes = [ctypes.c_void_p]
        if shell32.ShellExecuteExW(ctypes.byref(info)):
            return True, ""
        code = ctypes.get_last_error()
    except Exception:
        return _cant_start(installer_path)

    if code == _ERROR_CANCELLED:
        return False, CANCELLED
    return _cant_start(installer_path)


class _CheckUpdateWorker(QObject):
    finished = pyqtSignal(bool, str, str, str)   # update_available, latest_version, html_url, download_url

    def __init__(self, current_version: str):
        super().__init__()
        self._current_version = current_version
        self.checksum_url = ""

    def run(self):
        try:
            resp = requests.get(
                _RELEASES_URL,
                headers={"Accept": "application/vnd.github+json"},
                timeout=8,
            )
            if resp.status_code != 200:
                self.finished.emit(False, "", "", "")
                return
            data = resp.json()
            tag = str(data.get("tag_name", "")).lstrip("v")
            url = data.get("html_url", "")
            if not tag:
                self.finished.emit(False, "", "", "")
                return
            download_url = ""
            for asset in data.get("assets", []):
                name = asset.get("name")
                if name == _WINDOWS_ASSET_NAME:
                    download_url = asset.get("browser_download_url", "")
                elif name == _CHECKSUM_ASSET_NAME:
                    self.checksum_url = asset.get("browser_download_url", "")

            if download_url and not _is_allowed_url(download_url):
                # Refuse the update rather than offer one we'd fetch from elsewhere.
                self.finished.emit(False, "", "", "")
                return

            update_available = _parse_version(tag) > _parse_version(self._current_version)
            self.finished.emit(update_available, tag, url, download_url)
        except requests.exceptions.RequestException:
            self.finished.emit(False, "", "", "")
        except Exception:
            self.finished.emit(False, "", "", "")


class _DownloadInstallWorker(QObject):
    progress = pyqtSignal(int)          # 0-100
    finished = pyqtSignal(bool, str)    # ok, installer_path_or_error

    def __init__(self, download_url: str, version: str, checksum_url: str = ""):
        super().__init__()
        self._url = download_url
        self._version = version
        self._checksum_url = checksum_url

    def _expected_sha(self) -> str:
        """
        Fetch the release's SHA256SUMS if it published one.

        Optional but binding: absent means we can't check, present and mismatched
        means we refuse.
        """
        if not (self._checksum_url and _is_allowed_url(self._checksum_url)):
            return ""
        try:
            r = requests.get(self._checksum_url, timeout=15)
            if r.status_code != 200:
                return ""
            for line in (r.text or "").splitlines():
                bits = line.split()
                if len(bits) >= 2 and bits[-1].lstrip("*") == _WINDOWS_ASSET_NAME:
                    if re.fullmatch(r"[0-9a-fA-F]{64}", bits[0]):
                        return bits[0].lower()
        except Exception:
            pass
        return ""

    def run(self):
        workdir = ""
        try:
            if not _is_allowed_url(self._url):
                self.finished.emit(False, "This update came from an unexpected location.")
                return

            resp = requests.get(self._url, stream=True, timeout=30)
            if resp.status_code != 200:
                self.finished.emit(False, f"Download failed (HTTP {resp.status_code}).")
                return

            total = int(resp.headers.get("Content-Length", 0) or 0)

            # A fresh private directory rather than the shared temp dir under a
            # predictable name: the installer runs elevated, so anything able to
            # write over it between download and launch inherits that.
            workdir = tempfile.mkdtemp(prefix="gitdummy-update-")
            dest = os.path.join(workdir, f"GitDummy-Setup-v{self._version}.exe")

            digest = hashlib.sha256()
            downloaded = 0
            last_pct = -1
            with open(dest, "wb") as f:
                for chunk in resp.iter_content(chunk_size=262144):
                    if not chunk:
                        continue
                    f.write(chunk)
                    digest.update(chunk)
                    downloaded += len(chunk)
                    if total:
                        pct = int(downloaded * 100 / total)
                        if pct != last_pct:
                            last_pct = pct
                            self.progress.emit(pct)

            # A truncated download is a corrupt executable, not a smaller one.
            if total and downloaded != total:
                shutil.rmtree(workdir, ignore_errors=True)
                self.finished.emit(False, "The download didn't finish — try again.")
                return

            expected = self._expected_sha()
            if expected and digest.hexdigest().lower() != expected:
                shutil.rmtree(workdir, ignore_errors=True)
                self.finished.emit(
                    False, "The downloaded file didn't match the official checksum.")
                return

            self.finished.emit(True, dest)
        except requests.exceptions.RequestException as e:
            if workdir:
                shutil.rmtree(workdir, ignore_errors=True)
            self.finished.emit(False, str(e))
        except Exception as e:
            if workdir:
                shutil.rmtree(workdir, ignore_errors=True)
            self.finished.emit(False, str(e))


# Public aliases
CheckUpdateWorker = _CheckUpdateWorker
DownloadInstallWorker = _DownloadInstallWorker

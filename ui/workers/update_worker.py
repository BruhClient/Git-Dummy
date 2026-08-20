"""Background QThread workers for checking GitHub Releases and installing updates."""
from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
import tempfile
from urllib.parse import urlparse

from PyQt5.QtCore import QObject, pyqtSignal

from core.ops.base_ops import _POPEN_FLAGS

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


def install(installer_path: str) -> tuple[bool, str]:
    """
    Launch a downloaded installer.  Kept separate from the download so the caller
    can confirm with the user first — one badge click used to go straight from
    "check for updates" to an elevated silent install.
    """
    if not installer_path or not os.path.isfile(installer_path):
        return False, "The downloaded installer is missing."
    try:
        subprocess.Popen([installer_path, "/S"], creationflags=_POPEN_FLAGS)
        return True, ""
    except Exception as e:
        return False, str(e)


class _CheckUpdateWorker(QObject):
    finished = pyqtSignal(bool, str, str, str)   # update_available, latest_version, html_url, download_url

    def __init__(self, current_version: str):
        super().__init__()
        self._current_version = current_version
        self.checksum_url = ""

    def run(self):
        try:
            import requests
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

    def _expected_sha(self, requests) -> str:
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
            import requests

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

            expected = self._expected_sha(requests)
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

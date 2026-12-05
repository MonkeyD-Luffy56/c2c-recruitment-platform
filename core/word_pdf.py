"""DOCX -> PDF export through Microsoft Word (Windows COM), serialized by a lock.

Word's COM server is not safe to drive from several threads or processes at
once, so every conversion holds both an in-process lock and a cross-process
file lock (the spec's ``lock_util.py``). A private Word instance is started
with ``DispatchEx`` and closed afterwards; Word windows the user already has
open are never touched (the original design's ``taskkill /f /im winword.exe``
would close them and lose unsaved work, so it is deliberately not used).
"""
from __future__ import annotations

import contextlib
import os
import sys
import threading
import time
from pathlib import Path
from typing import Iterator

from core.logging_setup import get_logger

log = get_logger("word_pdf")

_THREAD_LOCK = threading.Lock()
WD_FORMAT_PDF = 17


class PdfExportError(RuntimeError):
    """Word is unavailable or the conversion failed."""


def word_available() -> bool:
    """True if Microsoft Word is registered for COM automation on this machine."""
    if sys.platform != "win32":
        return False
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, r"Word.Application\CLSID"):
            pass
        import win32com.client  # noqa: F401  (pywin32 installed)
        return True
    except (OSError, ImportError):
        return False


@contextlib.contextmanager
def file_lock(lock_path: Path, timeout: float = 180.0, poll: float = 0.25) -> Iterator[None]:
    """Cross-process exclusive lock using msvcrt (Windows) or fcntl (POSIX)."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fh = open(lock_path, "a+b")
    deadline = time.monotonic() + timeout
    try:
        while True:
            try:
                if os.name == "nt":
                    import msvcrt

                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() > deadline:
                    raise PdfExportError(f"Timed out waiting for the Word lock {lock_path}")
                time.sleep(poll)
        yield
    finally:
        try:
            if os.name == "nt":
                import msvcrt

                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        fh.close()


def docx_to_pdf(docx_path: Path, pdf_path: Path, lock_path: Path) -> Path:
    """Convert a .docx to .pdf with Word. Raises PdfExportError on failure."""
    if not word_available():
        raise PdfExportError("Microsoft Word is not available for PDF export")
    import pythoncom
    import pywintypes
    import win32com.client

    docx_path, pdf_path = docx_path.resolve(), pdf_path.resolve()
    pdf_path.parent.mkdir(parents=True, exist_ok=True)
    with _THREAD_LOCK, file_lock(lock_path):
        pythoncom.CoInitialize()
        word = doc = None
        try:
            word = win32com.client.DispatchEx("Word.Application")
            word.Visible = False
            word.DisplayAlerts = 0
            doc = word.Documents.Open(str(docx_path), ReadOnly=True, AddToRecentFiles=False,
                                      ConfirmConversions=False, Visible=False)
            doc.ExportAsFixedFormat(str(pdf_path), WD_FORMAT_PDF)
        except pywintypes.com_error as exc:
            raise PdfExportError(f"Word could not export {docx_path.name}: {exc}") from exc
        finally:
            if doc is not None:
                with contextlib.suppress(Exception):
                    doc.Close(False)
                doc = None
            if word is not None:
                with contextlib.suppress(Exception):
                    word.Quit()
            # Release the proxy before CoUninitialize. Releasing it after Quit makes COM
            # attempt an RPC to the exited Word process; COM handles that internally, but
            # Python's faulthandler (enabled by pytest) still prints it as a "fatal exception".
            word = None
            pythoncom.CoUninitialize()
    if not pdf_path.is_file():
        raise PdfExportError(f"Word reported success but {pdf_path.name} was not created")
    log.info("Exported %s", pdf_path)
    return pdf_path

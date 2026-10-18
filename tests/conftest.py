"""Suite-wide configuration for a parallel run.

``QT_QPA_PLATFORM=offscreen`` is set here, before any test module imports Qt, because pytest-xdist
starts a fresh interpreter per worker and each of those imports this conftest first. Half a dozen
test modules already call ``os.environ.setdefault`` themselves; this makes it true for every worker
and for a serial ``pytest`` invocation too, so a headless CI runner (or a developer session with no
display) never tries to create a real window.

The second block is a portability fix, not a test preference. Python's ``tempfile`` falls back to
the *current directory* when it cannot create a file in ``%TEMP%`` - which is what happens in this
repository's sandboxed harness (PowerShell can write there, the venv's Python gets EACCES). pytest
and execnet then put their temporary directories inside the repository while another xdist worker is
walking that same tree, and collection dies with::

    Different tests were collected between gw11 and gw15
    FileNotFoundError: ...\\tmpinlnqh43

Redirecting ``TMPDIR``/``TEMP``/``TMP`` to a per-process directory **outside the rootdir** removes
the race: nothing transient lives under the path collection walks. A normal CI machine already has a
writable ``%TEMP%``, so this changes nothing there; on this harness it changes only where scratch
files go, not what the tests assert. The directory is removed in ``pytest_sessionfinish``.
"""

from __future__ import annotations

import os
import shutil
import tempfile
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

_ROOT = Path(__file__).resolve().parents[1]
_WORKER = os.environ.get("PYTEST_XDIST_WORKER", "serial")
_TEMP = _ROOT.parent / f".pytest-tmp-{os.getpid()}-{_WORKER}"


def _redirect_temp() -> Path | None:
    """Point the process's temp directory outside the collected tree, if it is usable."""
    try:
        _TEMP.mkdir(parents=True, exist_ok=True)
        probe = _TEMP / ".write-test"
        probe.write_text("", encoding="utf-8")
        probe.unlink()
    except OSError:
        return None
    for name in ("TMPDIR", "TEMP", "TMP"):
        os.environ[name] = str(_TEMP)
    # ``tempfile`` caches its answer in this module global; pytest and execnet may have asked for
    # it before this conftest ran, so assigning it directly is what makes the redirect stick.
    tempfile.tempdir = str(_TEMP)
    return _TEMP


_REDIRECTED = _redirect_temp()


def pytest_sessionfinish(session, exitstatus) -> None:  # noqa: ANN001 - pytest hook signature
    """Remove this process's scratch directory; a leftover is harmless, a leak is not."""
    del session, exitstatus
    if _REDIRECTED is not None:
        shutil.rmtree(_REDIRECTED, ignore_errors=True)

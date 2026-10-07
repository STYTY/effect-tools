"""Diagnostics that must be importable from anywhere in the package.

``debug_log`` started in ``service.py``, but the operation modules under ``knowledge_base.ops``
need it too, and importing the service from them would be circular (the service is what imports
them). It lives on its own here so the dependency only ever points one way.

The worker process has no console - it detaches its standard streams (see ``worker.py``) - so
when something stalls this log is the only way to see how far it got. Set ``KB_DEBUG_LOG`` to a
path to get stage-by-stage timings from the backend.
"""

from __future__ import annotations

import os
import time


def debug_log(message: str) -> None:
    """Append one diagnostic line when ``KB_DEBUG_LOG`` points at a file."""
    target = os.environ.get("KB_DEBUG_LOG")
    if not target:
        return
    try:
        with open(target, "a", encoding="utf-8") as handle:
            handle.write(f"{time.strftime('%H:%M:%S')} [pid {os.getpid()}] {message}\n")
    except OSError:
        pass

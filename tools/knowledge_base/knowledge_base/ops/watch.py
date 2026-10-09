"""The polling scanner as operations: read it, configure it, run one pass.

Three operations, and the cost class is the interesting part:

* ``watch_status`` and ``set_watch`` are **light**. They read or write two ``meta`` rows and answer
  from memory, so they belong on the worker's main loop - the settings dialog asks for the status
  while a long import is running.
* ``watch_scan`` is **heavy**. One pass walks every registered source folder and may import files,
  which is precisely the kind of work the worker runs on its own thread with the progress bar and the
  cancel button available.

The scanner itself lives in :mod:`knowledge_base.watch` and is Qt-free; this module only names it to
the front end. The reply of all three is the same ``status()`` dict, so a control that flips the
switch does not need a second request to learn what happened.
"""

from __future__ import annotations

import threading

from knowledge_base.ops.registry import Progress, op


class WatchOps:
    """Expose the periodic scanner (定时扫描) to the front end."""

    @op("watch_status")
    def _op_watch_status(self, args: dict, progress: Progress, cancel: threading.Event) -> dict:
        """The scanner's current state. Cheap: no scan is started, nothing is written."""
        return self.watcher.status()

    @op("set_watch")
    def _op_set_watch(self, args: dict, progress: Progress, cancel: threading.Event) -> dict:
        """``{enabled?, interval?}`` -> the new status.

        The interval is clamped to ``MIN_INTERVAL_SECONDS`` by
        :meth:`knowledge_base.watch.Watcher.configure`, so a front end cannot ask for a value that
        would turn the timer into a spin. Only the keys that were sent are changed.
        """
        return self.watcher.configure(
            enabled=args.get("enabled"),
            interval=args.get("interval"),
        )

    @op("set_watch_folder")
    def _op_set_watch_folder(self, args: dict, progress: Progress, cancel: threading.Event) -> dict:
        """``{ingest_folder?, ingest_extensions?, ingest_archive?}`` -> the new status.

        Separate from ``set_watch`` on purpose. That operation changes the *scanner* (its switch and
        its interval), where ``None`` means "leave it alone"; here a **blank folder means "stop
        watching"**, and an extension list arrives as the raw text the user typed. Folding the two
        together is how "clear the folder" silently turns into a no-op.

        ``ingest_extensions`` accepts a string ("'.md .txt'"), an iterable, or ``None``; the parsing
        lives in :func:`knowledge_base.watch.parse_ingest_extensions`.
        """
        return self.watcher.configure(
            ingest_folder=args.get("ingest_folder"),
            ingest_extensions=args.get("ingest_extensions"),
            ingest_archive=args.get("ingest_archive"),
        )

    @op("watch_scan", heavy=True)
    def _op_watch_scan(self, args: dict, progress: Progress, cancel: threading.Event) -> dict:
        """One pass: digest the watch folder, absorb what agents wrote, then re-index what changed.

        The pass reports its own errors instead of raising, so a broken queue entry shows up in the
        reply's ``last_error`` while the rest of the pass still runs.
        """
        return self.watcher.scan_once()

    @op("watch_ingest", heavy=True)
    def _op_watch_ingest(self, args: dict, progress: Progress, cancel: threading.Event) -> dict:
        """Digest the watch folder right now instead of waiting for the timer.

        This is the「立即消化」button. It runs the same code path the periodic pass does, then
        reports this run's counters rather than the last pass's.
        """
        counters = self.watcher.ingest_once(cancel=cancel)
        status = self.watcher.status()
        for key, value in counters.items():
            status[key] = value
        return status

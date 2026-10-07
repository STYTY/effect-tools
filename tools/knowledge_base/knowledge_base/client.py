"""UI-side client for the backend process.

The window talks to the backend exclusively through this object:

* :meth:`submit` returns a request id immediately — the UI thread never waits;
* replies arrive on a reader thread and are re-emitted as Qt signals, so slots always run on
  the GUI thread with no manual marshalling;
* :meth:`cancel` asks the worker to stop a heavy job cooperatively;
* a dead worker is detected and reported instead of letting the window hang forever.
"""

from __future__ import annotations

import itertools
import multiprocessing as mp
import os
import queue as queue_module
import threading
import time
from pathlib import Path
from typing import Any, Callable

from PySide6.QtCore import QObject, Signal


class BackendClient(QObject):
    """Owns the worker process and the two queues used to talk to it."""

    ready = Signal(dict)
    progress = Signal(int, int, int, str)  # rid, done, total, text
    finished = Signal(int, object)  # rid, data
    failed = Signal(int, str)  # rid, error
    log = Signal(str)  # human readable diagnostics
    crashed = Signal(str)  # the worker process died

    def __init__(self, options: dict, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._options = dict(options)
        self._rids = itertools.count(1)
        self._pending: dict[int, str] = {}
        self._context = mp.get_context("spawn")
        self._process: Any = None
        self._request_queue: Any = None
        self._response_queue: Any = None
        self._reader: threading.Thread | None = None
        self._stop = threading.Event()
        #: The last ``ready`` payload the worker sent, or ``None``. Remembered - not just emitted -
        #: because the signal is only useful to whoever was already connected: the worker's ready
        #: message can arrive before the window has wired its signals, and a caller that connects
        #: late would otherwise wait forever for a message that has already been and gone.
        self.ready_payload: dict | None = None
        self.start()

    # ---------------------------------------------------------------- lifecycle

    def start(self) -> None:
        self._stop.clear()
        self.ready_payload = None
        self._request_queue = self._context.Queue()
        self._response_queue = self._context.Queue()
        # The worker's parent watchdog waits on this pid, so it must be the pid of *this* process:
        # ``os.getppid()`` inside the spawn helper would name whatever launched the interpreter -
        # for a packaged build that is PyInstaller's bootloader, which can outlive the window - or,
        # after the parent is already gone, a recycled pid. An explicit value is the only shape
        # that survives all three cases (worker.py still falls back when the option is absent).
        options = dict(self._options)
        options["parent_pid"] = os.getpid()
        self._process = self._context.Process(
            target=_worker_entry,
            args=(self._request_queue, self._response_queue, options),
            daemon=True,
            name="knowledge-base-worker",
        )
        self._process.start()
        self.log.emit(f"后端进程已启动 pid={self._process.pid}")
        self._reader = threading.Thread(target=self._read_loop, name="backend-reader", daemon=True)
        self._reader.start()

    def restart(self) -> None:
        self.shutdown()
        self.start()

    def shutdown(self, timeout: float = 5.0) -> None:
        """Stop the worker and let go of it. Safe to call more than once.

        Idempotence is load-bearing, not tidiness: the window's ``closeEvent`` shuts the client
        down on a normal close, and :func:`knowledge_base.main._terminate` calls this again on the
        way out because that close is exactly what is *not* guaranteed - ``os._exit`` used to jump
        over this call and leave the worker alive. A second call must therefore find nothing to do
        instead of raising or waiting on a process that is already gone.
        """
        self._stop.set()
        process = self._process
        if process is None:
            return
        try:
            if process.is_alive():
                self._request_queue.put({"op": "shutdown", "rid": 0})
                process.join(timeout=timeout)
        except Exception:  # noqa: BLE001
            pass
        finally:
            try:
                if process.is_alive():
                    # The message can be missed (a heavy job is busy, the queue is full, the
                    # worker is wedged): the kill fallback is what makes this a guarantee.
                    process.terminate()
                    process.join(timeout=2.0)
            except Exception:  # noqa: BLE001
                pass
            self._process = None
        if self._reader is not None:
            self._reader.join(timeout=1.0)
            self._reader = None

    def is_alive(self) -> bool:
        return bool(self._process is not None and self._process.is_alive())

    @property
    def pid(self) -> int | None:
        return getattr(self._process, "pid", None)

    # ------------------------------------------------------------------- calls

    def submit(self, op: str, **args: Any) -> int:
        """Queue an operation and return its request id right away."""
        rid = next(self._rids)
        self._pending[rid] = op
        if not self.is_alive():
            self.failed.emit(rid, "后端进程未运行，请点击「重启后端」")
            return rid
        try:
            self._request_queue.put({"op": op, "rid": rid, "args": args})
        except Exception as exc:  # noqa: BLE001
            self.failed.emit(rid, f"无法向后端发送请求：{exc}")
        return rid

    def cancel(self, rid: int | None = None) -> None:
        if not self.is_alive():
            return
        try:
            self._request_queue.put({"op": "cancel", "rid": rid})
        except Exception:  # noqa: BLE001
            pass

    # ------------------------------------------------------------------ reader

    def _read_loop(self) -> None:
        misses = 0
        while not self._stop.is_set():
            try:
                message = self._response_queue.get(timeout=0.4)
            except queue_module.Empty:
                if self._process is not None and not self._process.is_alive():
                    misses += 1
                    if misses >= 3:
                        self.crashed.emit("后端进程已退出")
                        return
                else:
                    misses = 0
                continue
            except (OSError, EOFError) as exc:
                self.crashed.emit(f"后端通信中断：{exc}")
                return

            misses = 0
            kind = message.get("kind")
            rid = int(message.get("rid", 0))
            if kind == "progress":
                self.progress.emit(rid, int(message.get("done", 0)), int(message.get("total", 0)), str(message.get("text", "")))
            elif kind == "result":
                self._pending.pop(rid, None)
                self.finished.emit(rid, message.get("data"))
            elif kind == "error":
                self._pending.pop(rid, None)
                detail = message.get("traceback") or ""
                if detail:
                    self.log.emit(detail.strip().splitlines()[-1])
                self.failed.emit(rid, str(message.get("error", "未知错误")))
            elif kind == "ready":
                self.ready_payload = message.get("data") or {}
                self.ready.emit(self.ready_payload)
            elif kind == "fatal":
                self.crashed.emit(str(message.get("error", "后端启动失败")) + "\n" + str(message.get("traceback", "")))
                return
            elif kind == "cancelling":
                self.log.emit(f"已请求取消请求 #{rid}")
            elif kind == "bye":
                return

    def pending_operation(self, rid: int) -> str | None:
        return self._pending.get(rid)


def _worker_entry(request_queue: Any, response_queue: Any, options: dict) -> None:
    """Top-level target so the spawned process can import it by name."""
    from knowledge_base.worker import worker_main

    worker_main(request_queue, response_queue, options)


def default_options(db_path: Path, **extra: Any) -> dict:
    options = {"db_path": str(db_path)}
    options.update({key: value for key, value in extra.items() if value is not None})
    return options


def wait_for_backend(client: BackendClient, timeout: float = 30.0) -> bool:
    """Block until the worker reports ready. Only for tests and headless runs.

    Three things here are load-bearing, and the first two were measured as bugs:

    * **It must pump the Qt event loop.** The ``ready`` signal is queued from the client's reader
      thread onto the thread that owns the client (usually the GUI thread). A plain
      ``while ...: time.sleep(0.05)`` never lets that delivery happen, so the connection never runs
      and this returned *False for a worker that was demonstrably answering requests* - measured:
      ``wait_for_backend(client, 30)`` spent the whole 30 s and reported False while
      ``client.is_alive()`` stayed True. Pumping events is what makes the signal arrive.
    * **It must accept a ready message that arrived before the connection.** The worker can be
      ready before the caller asks, and a signal already emitted is not replayed to a late
      connection; ``BackendClient.ready_payload`` is the memory that closes that window.
    * It stays Qt-optional (this module is Qt-based, but the helper is also called from scripts):
      when no ``QCoreApplication`` exists there is nothing to pump, so it falls back to sleeping.
    """
    deadline = time.monotonic() + timeout
    pump = _event_pump()
    while True:
        if client.ready_payload is not None:
            return True
        if time.monotonic() >= deadline:
            return client.ready_payload is not None
        pump()
        time.sleep(0.01)


def _event_pump() -> Callable[[], None]:
    """Deliver queued Qt signals, or do nothing when there is no application to pump."""
    try:
        from PySide6.QtCore import QCoreApplication
    except Exception:  # noqa: BLE001 - Qt absent: nothing to pump
        return lambda: time.sleep(0.04)
    if QCoreApplication.instance() is None:
        return lambda: time.sleep(0.04)

    def pump() -> None:
        QCoreApplication.processEvents()

    return pump

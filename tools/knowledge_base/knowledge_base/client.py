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
import queue as queue_module
import threading
import time
from pathlib import Path
from typing import Any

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
        self.start()

    # ---------------------------------------------------------------- lifecycle

    def start(self) -> None:
        self._stop.clear()
        self._request_queue = self._context.Queue()
        self._response_queue = self._context.Queue()
        self._process = self._context.Process(
            target=_worker_entry,
            args=(self._request_queue, self._response_queue, self._options),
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
            if process.is_alive():
                process.terminate()
                process.join(timeout=2.0)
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
                self.ready.emit(message.get("data") or {})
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
    """Block until the worker reports ready. Only for tests and headless runs."""
    deadline = time.monotonic() + timeout
    state = {"ready": False}
    client.ready.connect(lambda _payload: state.update(ready=True))
    while time.monotonic() < deadline and not state["ready"]:
        time.sleep(0.05)
    return state["ready"]

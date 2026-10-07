"""Worker process entry point.

The heavy half of the application runs here, in its own process, so that:

* the UI thread can never block on a database query, a model download or an embedding run;
* a stuck job can be cancelled (heavy work polls a cancel event) or killed with the process
  without taking the window down with it;
* onnxruntime lives outside the UI process entirely.

Requests arrive on one queue and replies leave on another. Exactly one heavy operation may
run at a time; light operations are answered by the main loop so the worker stays responsive
while a long import is in flight.

Why this process can outlive its parent - and why the watchdog below must not be removed
=======================================================================================
The caller is not guaranteed to shut this process down. The verification scripts end with
``window.close()`` followed by ``os._exit(...)``: ``close()`` only reaches the shutdown path if
Qt actually delivers ``closeEvent``, and ``os._exit`` skips ``multiprocessing``'s ``atexit``
cleanup (which is what would otherwise drop the child). Windows does not kill children when the
parent dies - no job object is in play here - so the worker survives as an **orphan**.

Measured on this machine, before the watchdog existed:

* one run of ``_bootstrap/verify-browse-agile.py`` left **four** orphaned interpreters running
  (each one holding the database, the model cache and an inherited pipe);
* a packaged ``knowledge-base.exe`` once survived even ``taskkill /F`` from Task Manager, because
  the bootloader had already been killed while the worker it spawned kept running.

``_bootstrap/harness_cleanup.py`` reaps those orphans after the fact, but a cleanup that has to
run is not a fix: the process must die on its own when its parent does, whatever killed the
parent (``taskkill /F``, a crash, ``os._exit``, Task Manager). That is what
:func:`start_parent_watchdog` is for. Deleting it restores the orphan.
"""

from __future__ import annotations

import os
import sys
import threading
import time
import traceback
from typing import Any

from knowledge_base.service import HEAVY_OPS, BackendService, error_payload

#: Windows access right that lets a handle be waited on (``SYNCHRONIZE``).
SYNCHRONIZE = 0x00100000
#: ``WaitForSingleObject`` result: the object was signalled - here, the parent process ended.
WAIT_OBJECT_0 = 0x00000000
#: ``WaitForSingleObject`` result: nothing happened within the timeout. Poll again.
WAIT_TIMEOUT = 0x00000102
#: ``WaitForSingleObject`` result: the handle is unusable (it can still be signalled on exit).
WAIT_FAILED = 0xFFFFFFFF
#: How long one wait blocks. Multi-second on purpose: the thread sleeps in the kernel instead of
#: spinning, and the parent's death wakes the wait immediately, so this number is *not* the
#: orphan window - it only bounds how long a dead parent can go unnoticed if the handle is not
#: signalled (a recycled pid, a denied handle).
PARENT_POLL_SECONDS = 5.0
#: Losing the parent must be visible to a harness that only looks for three seconds.
ORPHAN_GRACE_SECONDS = 1.0
#: After this, assume the parent handle will never be signalled and stop watching.
WATCHDOG_MAX_SECONDS = 24 * 60 * 60


def spawn_parent_pid() -> int:
    """The process that will be watched for death.

    ``os.getppid()`` is only the fallback: Windows *recycles* pids, so by the time a long-lived
    worker reads it the number may already belong to something else, and the worker would then
    watch the wrong process and never exit. The caller therefore passes what it knows
    (``options["parent_pid"]``, recorded by :mod:`knowledge_base.client` at spawn), and this only
    fills in a usable value when that option is missing - an old pickled payload, a hand-written
    ``worker_main`` call, or a non-Windows host.
    """
    try:
        pid = int(os.getppid())
    except (AttributeError, TypeError, ValueError):  # pragma: no cover - non-Windows
        return 0
    return pid if pid > 0 else 0


def exit_now(code: int = 0) -> None:
    """Leave the process immediately, flushing nothing that could block.

    ``os._exit`` is deliberate rather than ``sys.exit``: called from the watchdog thread,
    ``sys.exit`` only raises ``SystemExit`` *in that thread* and the interpreter carries on
    running the main loop - the worker would stay alive, which is the whole bug.
    """
    try:
        for stream in (sys.stdout, sys.stderr):
            if stream is not None:
                stream.flush()
    except Exception:  # noqa: BLE001 - a closed stdout must not stop the exit
        pass
    os._exit(code)


def _windows_kernel32() -> Any:
    """``ctypes`` bindings for the two calls the watchdog needs, or ``None`` off Windows."""
    if os.name != "nt":
        return None
    try:
        import ctypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.restype = ctypes.c_void_p
        kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
        kernel32.WaitForSingleObject.restype = ctypes.c_uint32
        kernel32.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        kernel32.CloseHandle.restype = ctypes.c_int
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    except Exception:  # noqa: BLE001 - a host without these bindings keeps the old behaviour
        return None
    return kernel32


def _watch(parent_pid: int, kernel32: Any) -> None:
    """Block until the parent process is gone, then take this worker down with it."""
    handle = kernel32.OpenProcess(SYNCHRONIZE, False, int(parent_pid))
    if not handle:
        # ``OpenProcess`` fails with ERROR_INVALID_PARAMETER (87) when the pid no longer exists at
        # all: the parent is already gone, which is exactly the state this thread exists to catch.
        # Any other failure (access denied, a pid that was recycled and cannot be opened) is not
        # proof of death, but it does mean the handle will never be signalled - waiting forever
        # would strand the worker, so this returns and the caller polls again.
        exit_now(0)
    timeout_ms = int(PARENT_POLL_SECONDS * 1000)
    try:
        while True:
            result = kernel32.WaitForSingleObject(handle, timeout_ms)
            if result == WAIT_OBJECT_0:
                # The only exit that matters: the parent has ended, so this worker must not linger.
                exit_now(0)
            if result == WAIT_TIMEOUT:
                continue
            # WAIT_FAILED and anything unexpected (WAIT_ABANDONED is not a process result). Waiting
            # again would return the same answer instantly and spin this thread, so drop the handle
            # and let the caller open a fresh one - its sleep is what bounds the CPU used here.
            return
    finally:
        try:
            kernel32.CloseHandle(handle)
        except Exception:  # noqa: BLE001
            pass


def start_parent_watchdog(parent_pid: int | None = None) -> threading.Thread | None:
    """Start the daemon thread that kills this process when its parent dies.

    Returns the thread (or ``None`` when there is nothing to watch) so callers and tests can see
    that the guard is armed. It is silent on the happy path: it prints nothing, and it never
    interferes with a normal shutdown, because a clean exit drops the whole process - daemon
    thread included - before the wait can matter.
    """
    kernel32 = _windows_kernel32()
    if kernel32 is None:
        return None
    pid = int(parent_pid) if parent_pid else spawn_parent_pid()
    if pid <= 0 or pid == os.getpid():
        return None

    def run() -> None:
        deadline = time.monotonic() + WATCHDOG_MAX_SECONDS
        while time.monotonic() < deadline:
            _watch(pid, kernel32)
            time.sleep(ORPHAN_GRACE_SECONDS)

    thread = threading.Thread(target=run, name="parent-watchdog", daemon=True)
    thread.start()
    return thread


def detach_stdio() -> None:
    """Point the worker's standard streams at the null device.

    A spawned child inherits its parent's stdout/stderr handles. When the parent's output is
    a pipe (a test harness, ``Select-Object``, most CI runners), that inherited handle keeps
    the write end open, so the reader never sees EOF and the caller appears to hang long
    after the work is finished - measured here: a six second verification looked stuck for
    over ten minutes. Rebinding the descriptors to the null device releases the inherited
    pipe while keeping the descriptors valid, so a stray write cannot raise.
    """
    try:
        null = os.open(os.devnull, os.O_RDWR)
    except OSError:
        return
    for descriptor in (1, 2):
        try:
            os.dup2(null, descriptor)
        except OSError:
            pass
    try:
        os.close(null)
    except OSError:
        pass


def _reply(queue: Any, kind: str, rid: int, **fields: Any) -> None:
    message = {"kind": kind, "rid": rid}
    message.update(fields)
    queue.put(message)


def worker_main(request_queue: Any, response_queue: Any, options: dict) -> None:
    """Serve requests until told to stop. Runs in the child process."""
    detach_stdio()
    # Armed before anything heavy: the model load and the database open below can take long enough
    # that a parent killed during them would otherwise leave an orphan running for that whole time.
    start_parent_watchdog(options.get("parent_pid"))
    service: BackendService | None = None
    try:
        service = BackendService(
            options.get("db_path"),
            model_id=options.get("model_id"),
            model_cache=options.get("model_cache"),
            endpoint=options.get("endpoint"),
        )
    except Exception as exc:  # noqa: BLE001 - report instead of dying silently
        payload = error_payload(exc)
        _reply(response_queue, "fatal", 0, error=payload["error"], traceback=payload["traceback"])
        return

    _reply(response_queue, "ready", 0, data={"pid": service._op_ping({}, None, None)})

    heavy_lock = threading.Lock()
    heavy: dict[str, Any] = {"rid": None, "cancel": None, "thread": None}

    def make_progress(rid: int):
        def report(done: int, total: int, text: str) -> None:
            _reply(response_queue, "progress", rid, done=int(done), total=int(total), text=str(text))

        return report

    try:
        while True:
            try:
                message = request_queue.get()
            except (EOFError, OSError):
                break  # the parent went away
            if message is None:
                break

            op = str(message.get("op", ""))
            rid = int(message.get("rid", 0))
            args = message.get("args") or {}

            if op == "shutdown":
                break

            if op == "cancel":
                target = heavy.get("cancel")
                wanted = message.get("rid")
                if target is not None and (wanted in (None, heavy.get("rid"))):
                    target.set()
                    _reply(response_queue, "cancelling", rid if wanted is None else int(wanted))
                continue

            if op in HEAVY_OPS:
                with heavy_lock:
                    running = heavy.get("thread")
                    if running is not None and running.is_alive():
                        _reply(
                            response_queue,
                            "error",
                            rid,
                            error="已有重任务在进行中，请等待完成或取消后再试",
                        )
                        continue
                    cancel = threading.Event()
                    progress = make_progress(rid)

                    def run(op=op, args=args, rid=rid, cancel=cancel, progress=progress) -> None:
                        try:
                            data = service.dispatch(op, args, progress, cancel)
                            if cancel.is_set():
                                _reply(response_queue, "result", rid, data={"cancelled": True, **(data if isinstance(data, dict) else {"value": data})})
                            else:
                                _reply(response_queue, "result", rid, data=data)
                        except Exception as exc:  # noqa: BLE001
                            payload = error_payload(exc)
                            _reply(response_queue, "error", rid, error=payload["error"], traceback=payload["traceback"])

                    thread = threading.Thread(target=run, name=f"heavy-{op}", daemon=True)
                    heavy.update({"rid": rid, "cancel": cancel, "thread": thread})
                    thread.start()
                continue

            # Light operation: answered inline, so progress reporting is a no-op.
            progress = make_progress(rid)
            try:
                data = service.dispatch(op, args, progress, threading.Event())
                _reply(response_queue, "result", rid, data=data)
            except Exception as exc:  # noqa: BLE001
                payload = error_payload(exc)
                _reply(response_queue, "error", rid, error=payload["error"], traceback=payload["traceback"])
    except Exception:  # noqa: BLE001 - last resort, keep the reason visible
        _reply(response_queue, "fatal", 0, error=traceback.format_exc())
    finally:
        if service is not None:
            service.close()
        _reply(response_queue, "bye", 0)

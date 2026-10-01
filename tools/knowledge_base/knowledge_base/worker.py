"""Worker process entry point.

The heavy half of the application runs here, in its own process, so that:

* the UI thread can never block on a database query, a model download or an embedding run;
* a stuck job can be cancelled (heavy work polls a cancel event) or killed with the process
  without taking the window down with it;
* onnxruntime lives outside the UI process entirely.

Requests arrive on one queue and replies leave on another. Exactly one heavy operation may
run at a time; light operations are answered by the main loop so the worker stays responsive
while a long import is in flight.
"""

from __future__ import annotations

import os
import threading
import traceback
from typing import Any

from knowledge_base.service import HEAVY_OPS, BackendService, error_payload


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

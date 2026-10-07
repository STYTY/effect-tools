"""Operation registry for the backend service.

Why a registry
--------------
``BackendService`` used to dispatch on a string op name through
``getattr(self, f"_op_{op}")`` while ``HEAVY_OPS`` and ``LIGHT_OPS`` were two hand-maintained
sets. Adding an operation therefore meant editing three places, and nothing failed when one of
them was forgotten: a heavy job missing from ``HEAVY_OPS`` ran on the worker's main loop and
blocked every light request for minutes, and a set entry naming a method that no longer existed
only showed up as an "unknown operation" at the moment a user clicked the button. (Measured
before this change: ``LIGHT_OPS | HEAVY_OPS`` held 41 names for 42 operations - ``set_agent``
was in neither.)

Here the classification travels with the method::

    @op("browse_documents")
    def _op_browse_documents(self, args, progress, cancel): ...

    @op("load_model", heavy=True)
    def _op_load_model(self, args, progress, cancel): ...

``OPS`` is the single source of truth; ``LIGHT_OPS`` and ``HEAVY_OPS`` are derived from it, and
``tests/test_knowledge_base_ops_registry.py`` fails if any of the three ever disagree with the
methods that actually exist.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

#: Contract between the service and the worker: ``progress(done, total, text)``.
Progress = Callable[[int, int, str], None]


@dataclass(frozen=True)
class Operation:
    """One registered operation: the method implementing it plus its cost class."""

    name: str
    handler: Callable
    heavy: bool
    module: str


#: op name -> operation. Filled in by the ``@op`` decorator, which runs at import time of the
#: ``knowledge_base.ops`` package; nothing may read this before that import has completed.
OPS: dict[str, Operation] = {}

#: Operations that may take seconds to minutes: the worker runs them one at a time on a thread
#: and reports progress from there.
HEAVY_OPS: set[str] = set()

#: Operations that must answer quickly: the worker answers them on its main loop, so they stay
#: responsive while a heavy job is in flight.
LIGHT_OPS: set[str] = set()


def op(name: str, *, heavy: bool = False):
    """Register the decorated service method as the implementation of ``name``.

    Duplicates are refused at import time rather than at the first click: two methods claiming
    one name, or one name registered twice, would otherwise look like "the wrong thing happened"
    at runtime. The matching guard test also checks that every op name follows the
    ``_op_<name>`` convention, so the registry cannot drift away from the methods it names.
    """

    def decorate(handler: Callable) -> Callable:
        existing = OPS.get(name)
        if existing is not None:
            raise RuntimeError(
                f"operation {name!r} is already registered by {existing.handler.__qualname__}"
            )
        OPS[name] = Operation(
            name=name, handler=handler, heavy=heavy, module=handler.__module__
        )
        (HEAVY_OPS if heavy else LIGHT_OPS).add(name)
        return handler

    return decorate

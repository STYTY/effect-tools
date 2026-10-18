"""Guard tests for the operation registry.

Why these exist: the registry replaced a dispatch that guessed ``_op_<name>`` by string plus two
hand-maintained cost sets, and it is only worth having if the three views of an operation - the
method, the ``OPS`` entry and the light/heavy classification - can never drift apart. Each test
below covers one way that design can fail, and none of them needs a model, a corpus or Qt.

The historical bug they encode: before the registry, ``LIGHT_OPS | HEAVY_OPS`` held 41 names for
42 operations - ``set_agent`` was in neither set, so the classification silently said nothing
about it. It happens to be harmless there (an op in no set is treated as light), but the same
oversight with a heavy op moves a minutes-long download onto the worker's main loop, where every
light request waits behind it.
"""

from __future__ import annotations

import sys
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools" / "knowledge_base"))

from knowledge_base.ops import HEAVY_OPS, LIGHT_OPS, OPS  # noqa: E402
from knowledge_base.service import BackendService  # noqa: E402

#: The cost class every operation must have. This is the specification, deliberately written out
#: again: if the decorator loses a ``heavy=True``, a long job silently becomes a main-loop job.
#:
#: ``accept_proposals`` joined the heavy set with the review gate: accepting a proposal rewrites
#: chunk bodies, rebuilds the full-text index and re-locks the accepted chunks, so it is the same
#: kind of work as ``apply_suggestions`` - it must run on the worker's heavy thread, where the
#: progress bar and the cancel button already exist, and never on the main loop that answers
#: light requests.
#:
#: ``watch_scan`` is the other newcomer, and it is heavy for the same reason ``import`` is: one run
#: walks every registered source folder and can import files, so it is unbounded work - even though
#: the *common* pass finds nothing and costs 0.02-0.05 s over 60 documents. Its ``watch_status`` and
#: ``set_watch`` siblings only touch two ``meta`` rows, so they stay light and remain answerable
#: while a scan is in flight. ``watch_ingest`` is the watch folder's own pass (the「立即消化」button)
#: and is heavy for the same reason: it converts and imports whatever was dropped.
#: ``kb_export`` is heavy because it reads every document from disk and builds a string proportional
#: to the whole library. That is unbounded work - exactly what the worker's heavy thread, the
#: progress bar and the cancel button exist for - so it must never run on the light loop that keeps
#: the reading pane responsive.
EXPECTED_HEAVY = {
    "load_model",
    "import",
    "analyze",
    "apply_suggestions",
    "accept_proposals",
    # Accepting a staged agent item can apply a content proposal (which rewrites a chunk body and
    # rebuilds the full-text index), so the whole operation runs on the heavy thread. Listing and
    # rejecting staged items stay light.
    "accept_staged_changes",
    "rebuild_fts",
    "purge",
    "vacuum",
    "reindex_vectors",
    "export_model_pack",
    "watch_scan",
    "watch_ingest",
    "kb_export",
    # Turning the local HTTP API on/off at runtime starts or stops a listening socket and writes
    # its discovery file, so it runs on the heavy thread like the other lifecycle work.  Its
    # ``api_status``/``api_token_*`` siblings are indexed reads/writes and stay light.
    "api_set_enabled",
}


def _op_methods() -> dict[str, object]:
    """Every ``_op_*`` method the service exposes, including the inherited mixin domains."""
    found: dict[str, object] = {}
    for klass in BackendService.__mro__:
        for name, value in vars(klass).items():
            if name.startswith("_op_") and callable(value):
                found.setdefault(name, value)
    return found


def test_every_op_method_is_registered_exactly_once() -> None:
    methods = _op_methods()
    registered = {spec.handler.__name__ for spec in OPS.values()}

    assert set(methods) == registered, (
        f"methods no op registers: {sorted(set(methods) - registered)}; "
        f"registered handlers that are not methods: {sorted(registered - set(methods))}"
    )
    assert len(registered) == len(OPS), "one method must not be registered under two op names"


def test_op_names_match_the_methods_they_name() -> None:
    for name, spec in OPS.items():
        assert spec.handler.__name__ == f"_op_{name}", (
            f"op {name!r} is registered against {spec.handler.__qualname__}: the convention is "
            "_op_<name>, so the registry cannot quietly point at the wrong method"
        )


def test_every_registered_op_resolves_to_a_callable() -> None:
    methods = _op_methods()
    for name, spec in OPS.items():
        assert callable(spec.handler), name
        assert methods.get(spec.handler.__name__) is spec.handler, name
        # Resolving through the class is what dispatch does; a method that vanished would raise.
        assert callable(getattr(BackendService, spec.handler.__name__)), name


def test_ops_live_in_the_ops_package() -> None:
    for name, spec in OPS.items():
        assert spec.module.startswith("knowledge_base.ops."), (name, spec.module)


def test_the_light_heavy_split_covers_every_op() -> None:
    assert set(OPS) == LIGHT_OPS | HEAVY_OPS, (
        f"op in no cost set: {sorted(set(OPS) - (LIGHT_OPS | HEAVY_OPS))}"
    )
    assert not (LIGHT_OPS & HEAVY_OPS), sorted(LIGHT_OPS & HEAVY_OPS)
    assert {name for name, spec in OPS.items() if spec.heavy} == HEAVY_OPS
    assert HEAVY_OPS == EXPECTED_HEAVY, "the cost class of an operation changed"


def test_the_worker_schedules_by_the_same_classification() -> None:
    """The worker is what acts on the split, so it must not keep a second copy of it."""
    from knowledge_base.worker import HEAVY_OPS as worker_heavy

    assert worker_heavy is HEAVY_OPS


def test_an_unknown_op_is_a_clean_error(tmp_path: Path) -> None:
    """A typo in the front end must surface as an error reply, not as an AttributeError."""
    service = BackendService(str(tmp_path / "guard.db"))
    try:
        with pytest.raises(ValueError) as info:
            service.dispatch("definitely_not_an_op", {}, lambda *_: None, threading.Event())
        assert "unknown operation" in str(info.value)
        assert not isinstance(info.value, AttributeError)
    finally:
        service.close()


def test_a_registered_op_still_runs_through_dispatch(tmp_path: Path) -> None:
    """The lookup path is exercised for real, not only inspected statically."""
    service = BackendService(str(tmp_path / "guard.db"))
    try:
        stats = service.dispatch("stats", {}, lambda *_: None, threading.Event())
        assert stats["model_id"]
        assert service.dispatch("ping", {}).get("pid")
    finally:
        service.close()

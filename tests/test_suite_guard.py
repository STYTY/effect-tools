r"""Guards that keep the fast parallel test configuration honest.

The suite now runs under ``pytest-xdist`` with ``--dist loadfile``. That is a real speed-up, but it
also adds ways for coverage to disappear *without any test turning red*:

* a test module stops being imported (a typo in an import, a duplicate module name shadowing it)
  and its tests are simply no longer collected;
* a test gains ``@pytest.mark.skip`` without a reason and nobody notices it stopped running;
* someone drops ``--dist loadfile`` (or pins ``-n 2``) and the files that own scratch state start
  colliding from one machine to the next;
* a file's tests all vanish in a refactor while the remaining files keep the suite green.

Every check here is deliberately model-free, offline and fast: no model is loaded, no Qt window is
created, no xdist worker is spawned. The one subprocess is a ``--collect-only`` pass (about 6 s on
this checkout), shared by the floor and per-file checks.

The slow cross-configuration check (same suite serially and in parallel, diffing pass/fail sets)
lives at ``<workspace>/_bootstrap/check-suite-parallel.ps1`` (the harness directory, deliberately
outside the checkout) because it costs two full runs.
"""

from __future__ import annotations

import ast
import os
import re
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import NamedTuple

import pytest

ROOT = Path(__file__).resolve().parents[1]
TESTS = ROOT / "tests"
PYPROJECT = ROOT / "pyproject.toml"

# ----------------------------------------------------------------------------------- the floor
# Raise this when you add tests; never lower it without a reason in the diff. It is deliberately a
# *floor*, not an equality: at the time this guard was written the tree collected 561 tests (the
# concurrent zh-benchmark and ordering work was still landing), and another agent is re-pinning
# this after those land. 554 is the count that was green before those additions, so this cannot
# fire on the healthy tree today - the point is that losing a whole file, or a decorator swallowing
# a module's tests, drops the count and fails here even when every remaining test passes.
# A full-tree invariant: the floor describes the whole suite, so it is checked by a normal
# run and by CI. A `verify-own.ps1` snapshot (HEAD plus one agent's files) legitimately
# collects fewer tests; the guard failing there means the snapshot is partial, not that the
# suite shrank. Raise this deliberately when tests are added; never lower it in a diff.
COLLECTED_TEST_FLOOR = 554

# The documented skip expectation. Before this guard was written a plain run on a model-less
# runner skipped the six ``@needs_model`` tests in ``test_knowledge_base_retrieval_quality.py``.
# The concurrent zh-benchmark work added a seventh model-gated test
# (``test_zh_vector_and_hybrid_benchmark``), so the ceiling below is 7: the same *kind* of skip,
# raised by the same diff that added the test. It is a ceiling, not equality - on a machine with
# ``model-cache/`` present a plain run skips none of them.
MAX_MODEL_GATED_SKIPS = 7

# ``pytest.mark.serial`` is *not* a skip: those tests are deselected from the default parallel run
# by the configured ``-m "not serial"`` filter and run by the serial lane (``pytest -n0 -m=``).
# Keeping the two counts separate is the point: quarantine is visible as a marker expression,
# while a skip is a real test that stopped running. Currently the seven worker/IPC/Qt tests in
# ``test_knowledge_base_split.py`` carry that marker; raise this deliberately if another module is
# quarantined, and never let it become a back door for deleting coverage.
MAX_SERIAL_MARKED = 7


class Collection(NamedTuple):
    """What one ``--collect-only`` pass saw."""

    count: int
    per_file: dict[str, int]
    stdout: str


@pytest.fixture(scope="module")
def collected() -> Collection:
    """Collect the suite once, serially but with the configured ``addopts``.

    ``-n0`` is the documented serial escape hatch, and it wins over the configured ``-n auto``
    (see pyproject.toml), so this runs in one process and starts no workers. ``-m=`` clears the
    configured ``-m "not serial"`` *for the inventory only*: a file that is entirely serial-marked
    must still be inspected for having tests, and the floor must see the whole suite. The default
    run's count is derived by subtracting the statically audited serial-marked tests, so the
    quarantine cannot hide a vanished file. Keeping ``addopts`` otherwise intact means a future
    ``--ignore``/``-k`` added there is visible to this probe. ``-p no:cacheprovider`` only keeps
    the probe from writing the cache the suite writes.
    """
    argv = [
        sys.executable,
        "-m",
        "pytest",
        "tests",
        "--collect-only",
        "-q",
        "-n0",
        "-m=",
        "-p",
        "no:cacheprovider",
    ]
    env = os.environ.copy()
    env.pop("PYTEST_ADDOPTS", None)
    proc = subprocess.run(
        argv,
        cwd=str(ROOT),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=180,
    )
    stdout = proc.stdout
    assert proc.returncode == 0, (
        "collecting the suite failed; a test file no longer imports or its collection is broken:\n"
        f"{stdout[-4000:]}\n{proc.stderr[-2000:]}"
    )

    per_file: dict[str, int] = {}
    for line in stdout.splitlines():
        match = re.match(r"^(tests[/\\][^:]+\.py)::", line)
        if match:
            relative = match.group(1).replace("\\", "/")
            per_file[relative] = per_file.get(relative, 0) + 1

    # The node-id lines are the source of truth; the terminal summary is cross-checked so a change
    # in pytest's reporting format cannot silently turn the floor into ``0 >= floor``.
    summary = re.search(r"^(\d+) tests collected", stdout, re.MULTILINE)
    summary_count = int(summary.group(1)) if summary else None
    count = sum(per_file.values())
    assert count > 0, f"no test node ids in the collection output:\n{stdout[-4000:]}"
    if summary_count is not None:
        assert summary_count == count, (
            f"the collection summary says {summary_count} tests but the node ids add up to {count};"
            " the output format changed and this guard needs updating"
        )
    return Collection(count=count, per_file=per_file, stdout=stdout)


def test_collected_test_count_never_falls_below_the_pinned_floor(collected: Collection) -> None:
    """A file that stops being collected must fail the suite, not shrink it silently."""
    _, _, serial_marked = _audit_skips()
    configured = collected.count - serial_marked
    assert collected.count >= COLLECTED_TEST_FLOOR, (
        f"the whole suite collects {collected.count} tests, below the pinned floor of "
        f"{COLLECTED_TEST_FLOOR}.\n"
        "A test file or a decorator stopped contributing tests. Find it, and if the loss is"
        " deliberate: explain it in the diff and lower this floor - otherwise restore the tests."
    )
    assert configured >= COLLECTED_TEST_FLOOR, (
        f"the default (parallel) selection collects {configured} tests "
        f"({collected.count} total - {serial_marked} serial-marked), below the floor of "
        f"{COLLECTED_TEST_FLOOR}.\n"
        "Serial quarantine must not become a way to shrink the default suite."
    )


def test_every_test_file_contributes_at_least_one_collected_test(collected: Collection) -> None:
    """Walk ``tests/test_*.py`` and require each file to appear in the collection.

    The floor above catches a *large* loss; this catches a single file whose tests vanished while
    its neighbours kept the total above the floor (rename, duplicate module shadowing, a
    module-level ``pytestmark = pytest.mark.skip``, an early ``pytest.exit``).
    """
    files = sorted(path.relative_to(ROOT).as_posix() for path in TESTS.glob("test_*.py"))
    assert files, "no tests/test_*.py files found - is the guard running from the repository root?"
    missing = [relative for relative in files if collected.per_file.get(relative, 0) == 0]
    assert not missing, (
        "these test files contribute no collected test:\n  "
        + "\n  ".join(missing)
        + "\nEvery tests/test_*.py must contribute at least one test; an empty one is dead weight"
        " and hides the tests that used to live there."
    )


# ------------------------------------------------------------------------------- skip auditing
class SkipSite(NamedTuple):
    """A skip marker, where it is applied, and the reason it carries (or does not)."""

    file: str
    line: int
    kind: str  # "skip" or "skipif"
    scope: str  # "test", "class", "module" or "call"
    target: str
    reason: str | None


def _dotted_name(expr: ast.expr) -> str | None:
    """``pytest.mark.skipif(...)`` / ``mark.skip`` / ``needs_model`` -> dotted source name."""
    if isinstance(expr, ast.Call):
        expr = expr.func
    parts: list[str] = []
    while isinstance(expr, ast.Attribute):
        parts.append(expr.attr)
        expr = expr.value
    if isinstance(expr, ast.Name):
        parts.append(expr.id)
        return ".".join(reversed(parts))
    return None


def _mark_name(expr: ast.expr) -> str | None:
    """The mark name of ``pytest.mark.<name>`` (``skip``/``skipif``/``serial``), else ``None``."""
    name = _dotted_name(expr)
    if not name:
        return None
    parts = name.split(".")
    if len(parts) >= 2 and parts[-2] == "mark":
        return parts[-1]
    return None


def _mark_kind(expr: ast.expr) -> str | None:
    """Return ``"skip"``/``"skipif"`` when ``expr`` is a pytest skip marker, else ``None``."""
    name = _mark_name(expr)
    return name if name in {"skip", "skipif"} else None


def _reason_of(expr: ast.expr) -> str | None:
    """The explicit ``reason=`` of a marker call, if it is a non-empty string literal."""
    if not isinstance(expr, ast.Call):
        return None
    for keyword in expr.keywords:
        if keyword.arg != "reason":
            continue
        value = keyword.value
        if isinstance(value, ast.Constant) and isinstance(value.value, str) and value.value.strip():
            return value.value
    return None


def _module_aliases(tree: ast.Module) -> dict[str, tuple[str, str | None, int]]:
    """Resolve module-level aliases such as ``needs_model = pytest.mark.skipif(...)``.

    The suite applies its model gate through exactly such an alias, so scanning only decorator
    syntax would miss every real skip in the tree. Serial aliases are resolved too, but they are
    counted as quarantine, never as skips.
    """
    aliases: dict[str, tuple[str, str | None, int]] = {}
    for node in tree.body:
        if not isinstance(node, ast.Assign) or len(node.targets) != 1:
            continue
        target = node.targets[0]
        if not isinstance(target, ast.Name):
            continue
        name = _mark_name(node.value)
        if name in {"skip", "skipif", "serial"}:
            aliases[target.id] = (name, _reason_of(node.value), node.lineno)
    return aliases


def _module_marks(tree: ast.Module) -> list[tuple[str, str | None, int]]:
    """``pytestmark = ...`` / ``pytestmark = [...]`` marks that apply to a whole module."""
    marks: list[tuple[str, str | None, int]] = []
    for node in tree.body:
        if not isinstance(node, ast.Assign) or len(node.targets) != 1:
            continue
        target = node.targets[0]
        if not (isinstance(target, ast.Name) and target.id == "pytestmark"):
            continue
        items = node.value.elts if isinstance(node.value, (ast.List, ast.Tuple)) else [node.value]
        for item in items:
            name = _mark_name(item)
            if name in {"skip", "skipif", "serial"}:
                marks.append((name, _reason_of(item), item.lineno))
    return marks


def _resolve_decorator(
    decorator: ast.expr, aliases: dict[str, tuple[str, str | None, int]]
) -> tuple[str, str | None] | None:
    name = _mark_name(decorator)
    if name:
        return name, _reason_of(decorator)
    if isinstance(decorator, ast.Name) and decorator.id in aliases:
        alias_name, reason, _line = aliases[decorator.id]
        return alias_name, reason
    return None


def _top_level_test_functions(tree: ast.Module) -> int:
    return sum(
        1
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test")
    )


def _audit_skips() -> tuple[list[SkipSite], int, int]:
    """Return skip sites, the number of model-gated tests, and the serial-marked count.

    Only ``pytest.mark.skip``/``skipif`` (direct or through a module-level alias) and module-level
    ``pytestmark`` are budgeted as skips. ``pytest.mark.serial`` is *not* a skip: it is deselection,
    counted separately. ``pytest.importorskip`` is not budgeted either: its default message names
    the missing module, so it is not a *silent* skip.
    """
    sites: list[SkipSite] = []
    gated_tests = 0
    serial_tests: set[tuple[str, str]] = set()

    for path in sorted(TESTS.glob("test_*.py")):
        relative = path.relative_to(ROOT).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        aliases = _module_aliases(tree)
        module_marks = _module_marks(tree)

        # An alias definition is itself a skip marker: it must carry a reason even before use.
        for name, (kind, reason, line) in aliases.items():
            if kind == "serial":
                continue  # quarantine alias: counted below, not a skip
            sites.append(SkipSite(relative, line, kind, "call", name, reason))

        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                scope = "class" if isinstance(node, ast.ClassDef) else "test"
                for decorator in node.decorator_list:
                    resolved = _resolve_decorator(decorator, aliases)
                    if not resolved:
                        continue
                    mark, reason = resolved
                    if mark not in {"skip", "skipif", "serial"}:
                        continue  # parametrize/usefixtures/etc. are not skip markers
                    if mark == "serial":
                        if scope == "test" and node.name.startswith("test"):
                            serial_tests.add((relative, node.name))
                        elif scope == "class":
                            for item in node.body:
                                if (
                                    isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef))
                                    and item.name.startswith("test")
                                ):
                                    serial_tests.add((relative, item.name))
                        continue
                    sites.append(SkipSite(relative, decorator.lineno, mark, scope, node.name, reason))
                    if scope == "test" and node.name.startswith("test"):
                        gated_tests += 1
                    elif scope == "class":
                        members = sum(
                            1
                            for item in node.body
                            if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef))
                            and item.name.startswith("test")
                        )
                        gated_tests += members

        for mark, reason, line in module_marks:
            if mark == "serial":
                for item in tree.body:
                    if (
                        isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef))
                        and item.name.startswith("test")
                    ):
                        serial_tests.add((relative, item.name))
                continue
            sites.append(SkipSite(relative, line, mark, "module", "pytestmark", reason))
            gated_tests += _top_level_test_functions(tree)

        # ``pytest.skip(...)`` inside a fixture/test: requires a reason too, or the skip message is
        # an empty "Skipped: " in the report. ``pytest.importorskip`` is intentionally exempt.
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            if _dotted_name(node) != "pytest.skip":
                continue
            has_reason = any(keyword.arg == "reason" for keyword in node.keywords) or bool(node.args)
            reason = "(expression)" if has_reason else None
            if node.args:
                first = node.args[0]
                if isinstance(first, ast.Constant) and isinstance(first.value, str):
                    reason = first.value
            sites.append(SkipSite(relative, node.lineno, "skip", "call", "pytest.skip", reason))

    return sites, gated_tests, len(serial_tests)


def test_every_skip_marker_carries_a_reason() -> None:
    """A skip without a reason is a test that quietly stopped running.

    Also refuses an unconditional ``pytest.mark.skip``: the documented expectation is that every
    skip in this suite is model-dependent, so a permanent skip needs a deliberate guard change,
    not a quiet decorator.
    """
    sites, _gated, _serial = _audit_skips()
    missing = [site for site in sites if not site.reason]
    assert not missing, (
        "these skip sites have no explicit reason:\n  "
        + "\n  ".join(f"{site.file}:{site.line} {site.kind} ({site.target})" for site in missing)
    )

    unconditional = [site for site in sites if site.kind == "skip" and site.scope in {"test", "class", "module"}]
    assert not unconditional, (
        "unconditional skip markers are not allowed; the suite's documented skips are all"
        " model-conditional:\n  "
        + "\n  ".join(f"{site.file}:{site.line} ({site.target})" for site in unconditional)
    )


def test_skip_count_stays_within_the_model_dependent_budget() -> None:
    """Every skip must be model-dependent and the total must not grow unnoticed.

    This is the static upper bound on what a plain run *can* skip. On a machine with
    ``model-cache/`` present the runtime count is 0; on a model-less runner the gate below would
    skip these tests. Anything that can skip without being model-gated fails the reason check.
    """
    sites, gated, _serial = _audit_skips()
    conditional = [site for site in sites if site.kind == "skipif"]
    assert conditional, "no conditional skips found - did the model gate disappear?"

    non_model = [
        site
        for site in conditional
        if not re.search(r"model|cache|embedding", site.reason or "", re.IGNORECASE)
    ]
    assert not non_model, (
        "these conditional skips are not model-dependent; the documented expectation is that every"
        " skip is model-gated:\n  "
        + "\n  ".join(
            f"{site.file}:{site.line} ({site.target}) reason={site.reason!r}" for site in non_model
        )
    )

    assert gated <= MAX_MODEL_GATED_SKIPS, (
        f"{gated} tests can be skipped by a marker, above the documented budget of "
        f"{MAX_MODEL_GATED_SKIPS}.\n"
        "A newly added skip is a newly silent test. Either make it run, or raise"
        " MAX_MODEL_GATED_SKIPS with the reason in the same diff."
    )


def test_serial_marker_quarantine_is_separate_from_the_skip_budget() -> None:
    """``pytest.mark.serial`` is deselection, not a skip, and is counted separately.

    The parallel default deselects these tests with ``-m "not serial"``; the serial lane runs
    them. Counting them as skips would hide a real coverage change behind the same number as a
    model gate, and counting them as collected would let the default suite shrink without a
    trace. Both numbers are audited here: real skips stay within ``MAX_MODEL_GATED_SKIPS``, and
    quarantined tests stay within ``MAX_SERIAL_MARKED`` with a visible marker.
    """
    _, gated, serial_marked = _audit_skips()
    assert gated <= MAX_MODEL_GATED_SKIPS, (
        f"{gated} tests are gated by skipif, above {MAX_MODEL_GATED_SKIPS}: a skip is a test that"
        " stopped running"
    )
    assert serial_marked <= MAX_SERIAL_MARKED, (
        f"{serial_marked} tests are quarantined with pytest.mark.serial, above"
        f" {MAX_SERIAL_MARKED}. Quarantine removes them from the default parallel run; raise"
        " MAX_SERIAL_MARKED deliberately, in the same diff that adds the marker."
    )


# ---------------------------------------------------------------------------- parallel config
def _pytest_ini_options() -> dict:
    config = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))
    try:
        return config["tool"]["pytest"]["ini_options"]
    except KeyError as exc:
        raise AssertionError(
            "pyproject.toml has no [tool.pytest.ini_options]; this suite requires "
            'addopts = "-n auto --dist loadfile" (plus the documented -n0 escape hatch). '
            "If the parallel configuration is being landed in another diff, land it first - "
            "this guard must never pass by defaulting to serial."
        ) from exc


def test_pytest_config_requests_loadfile_distribution() -> None:
    """``--dist loadfile`` is the safety property: one file per worker, no shared state split.

    Dropping it (or switching to ``--dist load``/``loadscope``) lets two workers enter modules
    that own session-scoped state, which is exactly the collision the parallel switch had to
    avoid. A hard-coded ``-n <count>`` is refused as well: the developer machine and the 2-core
    runner need ``auto``.
    """
    addopts = str(_pytest_ini_options().get("addopts", ""))
    dist_values = re.findall(r"--dist(?:=|\s+)(\S+)", addopts)
    assert dist_values, f"pyproject's pytest addopts no longer sets --dist: {addopts!r}"
    assert set(dist_values) == {"loadfile"}, (
        f"pytest addopts must distribute by loadfile, found {dist_values!r}: {addopts!r}"
    )

    auto = re.search(r"(?:^|\s)-n\s*auto(?:\s|$)", addopts)
    assert auto, f"pytest addopts no longer requests parallel execution with '-n auto': {addopts!r}"

    hard_coded = re.search(r"(?:^|\s)-n\s*\d+", addopts)
    assert not hard_coded, (
        f"pytest addopts hard-codes a worker count ({hard_coded.group(0).strip()!r}): {addopts!r}."
        " Use '-n auto' so a developer machine and the 2-core runner both work."
    )

    # The serial quarantine is a marker expression, not a skip: the default run must keep
    # excluding it by name, so `pytest -n0 -m=` is the documented way to run everything.
    marker = re.search(r"(?:^|\s)-m\s+(?:\"([^\"]+)\"|'([^']+)'|(\S+))", addopts)
    assert marker, f"pytest addopts no longer carries the '-m \"not serial\"' filter: {addopts!r}"
    expression = next(group for group in marker.groups() if group)
    assert expression.strip() == "not serial", (
        f"pytest addopts must keep the serial quarantine as '-m \"not serial\"', found"
        f" {expression!r}: {addopts!r}"
    )
    markers = _pytest_ini_options().get("markers", [])
    assert any(str(item).startswith("serial:") for item in markers), (
        "the 'serial' marker is not registered in pyproject.toml; an unregistered marker is a"
        " warning, not a documented contract"
    )


def test_pytest_config_documents_the_serial_escape_hatch() -> None:
    """``-n0`` is how a hang or a shared-state failure is reproduced without uninstalling xdist.

    It lives in the comment next to ``addopts``, so the check is on the file text rather than on
    the parsed TOML (TOML comments are not values).
    """
    text = PYPROJECT.read_text(encoding="utf-8")
    assert re.search(r"-n\s*0\b", text), (
        "pyproject.toml no longer documents the serial escape hatch '-n0'; without it the only"
        " way to debug a shared-state failure is to guess at xdist options"
    )
    assert re.search(r"-n\s*0\b", str(_pytest_ini_options().get("addopts", ""))) is None, (
        "the serial escape hatch must stay a documented command-line override, not the default:"
        " addopts now runs serially"
    )

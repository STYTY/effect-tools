"""Polling scanner for the knowledge base: 定时扫描.

What one pass does
------------------
A pass does two things, in this order, and both are safe by construction - which is what lets the
window run it on a timer without asking anybody first:

1. **Absorb.** Whatever an agent wrote into the file inbox is merged through the very path the
   「吸收智能体结果」 button uses (the registered ``collect_agent_results`` operation), never through a
   second implementation of the queue protocol. Facets are additive, and an agent ``enrich`` entry
   still becomes a *change proposal* that the user reviews: a pass can never rewrite a body.
2. **Re-index.** Every registered source folder gets the ordinary incremental sync. That sync
   compares ``size`` and ``mtime_ns`` per file and short-circuits an unchanged one, addresses chunks
   by content hash and reuses vectors, so running it every 20 seconds cannot duplicate anything.

Why polling and not a filesystem watcher
----------------------------------------
This is a deliberate choice, not a shortcut:

* The incremental import already compares ``size`` + ``mtime_ns`` and short-circuits, so a pass that
  finds nothing is nearly free: **measured at 0.02-0.05 s over 60 documents**. A watcher would have
  to keep per-file bookkeeping of its own to be any cheaper, and would still need this module's
  settle step for the same half-written-file problem (see below).
* A watcher is platform behaviour we do not need. On Windows it means one recursive
  ``ReadDirectoryChangesW`` handle per source, an event buffer that can overflow, and an extra
  thread; on macOS and Linux the semantics differ again. Polling has one code path on all three.
* Polling degrades gracefully where a watcher does not: a folder on a network share or in a synced
  (OneDrive/Dropbox) directory may never deliver a local event, while a timer notices the file as
  soon as the path shows it.
* The cost is bounded by the size of the library, not by the number of events: a burst of 500 writes
  costs exactly one pass, the same as one write.

The settle guard
----------------
A file whose mtime is younger than :data:`SETTLE_SECONDS` is left alone for this pass and counted in
``skipped_recent``: it may still be open in an editor, and importing half a paragraph would index a
body that never existed on disk. The next pass picks it up, at most one interval later. Deferral is
per file - the rest of the folder is still imported - and it is done by presenting the settling file
to the sync as *already stored* rather than by hiding it (see
:meth:`Watcher._states_with_settled_files`): a hidden file would look like a deletion, and the sync
would then drop the document's chunks, including any review lock.

Where the options live
----------------------
``enabled`` and ``interval`` are two ``meta`` rows, written with the same ``db.set_meta`` mechanism
the agent-queue setting uses: one settings store, no second file, and a restarted backend keeps them
(see :func:`read_settings` / :func:`write_settings`).

One pass is also the whole crash story: :meth:`Watcher.scan_once` never raises, so a broken queue
entry or an unreadable source folder can neither kill the timer in the window nor stop the other
half of the pass. Whatever went wrong is reported in the ``last_error`` field of the status.
"""

from __future__ import annotations

import json
import re
import time
from datetime import datetime
from pathlib import Path

# ``sync`` is aliased because the ``Watcher`` contract names one of its keyword arguments ``sync``
# (the flag that turns the re-index half of a pass on or off). A module-level ``import ... as sync``
# would be shadowed by that flag inside every method that takes it.
from knowledge_base import sync as sync_module
from knowledge_base.sync import SyncStats

#: How often the window asks for a pass. 20 s is chosen against the measurement in the module
#: docstring: an unchanged pass costs 0.02-0.05 s there, i.e. under 0.5% of one interval.
DEFAULT_INTERVAL_SECONDS = 20

#: The floor both this module and the settings spin box clamp to. Below this a pass would spend more
#: time scanning than the changes it finds are worth noticing.
MIN_INTERVAL_SECONDS = 5

#: Files modified more recently than this are left for the next pass: an editor may still be writing
#: them (see "The settle guard" above).
SETTLE_SECONDS = 3.0

#: The scanner starts enabled: the feature exists to notice dropped agent results and edited
#: Markdown without a click, and both halves of a pass are idempotent and write nothing that was not
#: already approved (an agent ``enrich`` becomes a proposal). A user who does not want it switches it
#: off in 设置, and that choice is persisted.
DEFAULT_ENABLED = True

META_ENABLED = "watch_enabled"
META_INTERVAL = "watch_interval"
#: The "drop a file here and it gets indexed" folder, stored as one JSON row so the folder, the
#: extension list and the archive switch travel together through the settings dialog.
META_INGEST = "watch_ingest"

#: Default watch extensions. Markdown is ingested as-is; text and JSON are wrapped into a Markdown
#: document (see :func:`convert_to_markdown`) because the chunker only understands Markdown.
INGEST_EXTENSIONS: tuple[str, ...] = (".md", ".markdown", ".txt", ".json")

#: Subfolders of the watch folder. Keeping user drops, generated Markdown and archived originals
#: apart is what makes a second pass idempotent: the generated tree is a fixpoint of the converter,
#: and a moved original cannot be picked up twice.
INGEST_INBOX = "inbox"
INGEST_DOCUMENTS = "documents"
INGEST_PROCESSED = "processed"

#: Extensions whose contents get fenced so Markdown (and the chunker) cannot mistake braces or
#: pipes inside them for structure.
INGEST_FENCED = {".json"}

#: The exact keys :meth:`Watcher.status` (and therefore ``scan_once``) answers with. This is the
#: contract with the front end, not a convenience: the window reads ``enabled``, ``interval``,
#: ``last_scan_at``, ``absorbed_documents``, ``added``, ``updated`` and ``last_error`` by name, and
#: the settings dialog recognises a scanner reply by this signature. ``tests/test_knowledge_base_watch.py``
#: pins it against an independently written set, so a renamed key cannot slip through.
STATUS_KEYS: tuple[str, ...] = (
    "enabled",
    "interval",
    "scans",
    "last_scan_at",
    "absorbed_tasks",
    "absorbed_documents",
    "synced_sources",
    "added",
    "updated",
    "skipped_recent",
    "seconds",
    "last_error",
    # watch-folder (投递文件夹) settings and the last pass's counters for it
    "ingest_folder",
    "ingest_extensions",
    "ingest_archive",
    "ingested",
    "ingest_archived",
    "ingest_errors",
    #: Which collection the drops were filed into, so the UI can say where they went.
    "ingest_collection",
)


def clamp_interval(value: object, fallback: int = DEFAULT_INTERVAL_SECONDS) -> int:
    """The interval the scanner will actually use: never below :data:`MIN_INTERVAL_SECONDS`.

    Accepts whatever is in the ``meta`` row (a string) or what the front end sent (a number), so a
    damaged or hand-edited value degrades to the default instead of raising.
    """
    try:
        seconds = int(round(float(value)))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        seconds = int(fallback)
    return max(seconds, MIN_INTERVAL_SECONDS)


def _as_bool(value: object, fallback: bool = DEFAULT_ENABLED) -> bool:
    """Read a persisted/JSON boolean without trusting its type (``"0"`` is False, not True)."""
    if isinstance(value, bool):
        return value
    if value is None:
        return fallback
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "on"}:
        return True
    if text in {"0", "false", "no", "off"}:
        return False
    return fallback


def parse_timestamp(value: object) -> float | None:
    """``last_scan_at`` as a local epoch, or ``None`` before the first pass.

    :meth:`Watcher.scan_once` writes local ISO text because it is what a human reads; this is the
    one place that knows how to read it back, so a front end never has to guess the format. A plain
    number is accepted too, so a reply that was serialised as an epoch still renders.
    """
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        pass
    try:
        return datetime.fromisoformat(text).timestamp()
    except ValueError:
        return None


def read_settings(db, default_interval: int = DEFAULT_INTERVAL_SECONDS) -> tuple[bool, int]:
    """``(enabled, interval)`` from the ``meta`` table - the same place the agent queue keeps its.

    ``default_interval`` is what the interval reads as while nothing is persisted; the scanner passes
    its own constructor argument here, so ``Watcher(service, interval=90)`` really does run at 90
    seconds until the settings dialog stores a value.
    """
    enabled = _as_bool(db.get_meta(META_ENABLED), DEFAULT_ENABLED)
    interval = clamp_interval(db.get_meta(META_INTERVAL), default_interval)
    return enabled, interval


def write_settings(
    db,
    *,
    enabled: object = None,
    interval: object = None,
    default_interval: int = DEFAULT_INTERVAL_SECONDS,
) -> tuple[bool, int]:
    """Persist whichever of the two was given and return the resulting ``(enabled, interval)``."""
    if enabled is not None:
        db.set_meta(META_ENABLED, "1" if _as_bool(enabled, DEFAULT_ENABLED) else "0")
    if interval is not None:
        db.set_meta(META_INTERVAL, str(clamp_interval(interval)))
    return read_settings(db, default_interval)


def read_ingest_settings(db) -> dict:
    """``{folder, extensions, archive}`` from the ``meta`` table.

    A damaged or hand-edited row degrades to "no folder configured" rather than raising, because
    this is read on every scan pass.
    """
    fallback = {"folder": "", "extensions": list(INGEST_EXTENSIONS), "archive": True}
    raw = db.get_meta(META_INGEST)
    if not raw:
        return fallback
    try:
        stored = json.loads(raw)
    except (TypeError, ValueError):
        return fallback
    if not isinstance(stored, dict):
        return fallback

    extensions: list[str] = []
    for item in stored.get("extensions") or []:
        text = str(item).strip().lower()
        if not text:
            continue
        if not text.startswith("."):
            text = "." + text
        if text not in extensions:
            extensions.append(text)
    folder = str(stored.get("folder") or "").strip()
    return {
        "folder": folder,
        "extensions": extensions or list(INGEST_EXTENSIONS),
        "archive": bool(stored.get("archive", True)),
    }


def write_ingest_settings(
    db,
    *,
    folder: object = None,
    extensions: object = None,
    archive: object = None,
) -> dict:
    """Persist whichever key was given (``None`` leaves it alone) and return the whole settings."""
    current = read_ingest_settings(db)
    if folder is not None:
        current["folder"] = str(folder).strip()
    if extensions is not None:
        if isinstance(extensions, str):
            candidates = re.split(r"[,\s;]+", extensions)
        else:
            candidates = list(extensions)  # type: ignore[arg-type]
        cleaned: list[str] = []
        for item in candidates:
            text = str(item).strip().lower()
            if not text:
                continue
            if not text.startswith("."):
                text = "." + text
            if text not in cleaned:
                cleaned.append(text)
        current["extensions"] = cleaned or list(INGEST_EXTENSIONS)
    if archive is not None:
        current["archive"] = _as_bool(archive, True)
    db.set_meta(META_INGEST, json.dumps(current, ensure_ascii=False))
    return current


def ingest_paths(folder: Path) -> tuple[Path, Path, Path]:
    """``(inbox, documents, processed)`` under the configured watch folder."""
    root = Path(folder)
    return root / INGEST_INBOX, root / INGEST_DOCUMENTS, root / INGEST_PROCESSED


def convert_to_markdown(path: Path, text: str) -> str:
    """Turn a dropped file into a standalone Markdown document.

    Markdown is passed through so its own headings survive. Anything else gets a generated title
    and, for fenced types, a fenced body: the chunker only understands Markdown, so ``.txt`` and
    ``.json`` have to become a document rather than be indexed as raw bytes.
    """
    suffix = path.suffix.lower()
    if suffix in sync_module.MARKDOWN_SUFFIXES:
        body = text
    elif suffix in INGEST_FENCED:
        language = suffix.lstrip(".")
        body = f"```{language}\n{text.rstrip()}\n```\n"
    else:
        body = text
    if not body.strip():
        body = "（空文件）\n"
    title = path.stem.strip() or path.name
    return f"# {title}\n\n> 来源：`{path.name}`（投递文件夹自动导入）\n\n{body.rstrip()}\n"


def unique_path(directory: Path, stem: str, suffix: str) -> Path:
    """A free path in ``directory``, so two drops with one name never overwrite each other."""
    candidate = directory / f"{stem}{suffix}"
    index = 2
    while candidate.exists():
        candidate = directory / f"{stem}-{index}{suffix}"
        index += 1
    return candidate


class Watcher:
    """One polling scanner, bound to a :class:`~knowledge_base.service.BackendService`.

    Qt-free like the rest of the backend: the window owns the timer that calls :meth:`scan_once`
    (through the ``watch_scan`` operation), this class owns what a pass *does*.

    ``interval`` is only the default used while nothing is persisted - the settings dialog's value
    wins once it exists, so there is exactly one place that decides how often a pass runs.
    ``absorb``/``sync`` switch off a half of the pass; both are on by default and the operations
    never turn them off.
    """

    def __init__(
        self,
        service,
        *,
        interval: int = DEFAULT_INTERVAL_SECONDS,
        absorb: bool = True,
        sync: bool = True,
        ingest: bool = True,
    ) -> None:
        self.service = service
        self._default_interval = clamp_interval(interval)
        self._absorb_enabled = bool(absorb)
        self._sync_enabled = bool(sync)
        #: The watch folder is optional (it only runs once a folder is configured), so this flag
        #: exists for tests and for a caller that wants the queue half without it.
        self._ingest_enabled = bool(ingest)
        self._scans = 0
        self._last_scan_at: str | None = None
        self._last_error = ""
        #: Errors from the watch folder specifically, kept apart from the scan error so a bad drop
        #: folder cannot be mistaken for a broken agent queue.
        self._ingest_error = ""
        #: What the last pass did. These are per pass, not cumulative, because that is what the UI
        #: has to say (「上次扫描 … 吸收 2 篇 · 更新 1 篇」); ``scans`` is the cumulative counter.
        self._last: dict[str, object] = {
            "absorbed_tasks": 0,
            "absorbed_documents": 0,
            "synced_sources": 0,
            "added": 0,
            "updated": 0,
            "skipped_recent": 0,
            "ingested": 0,
            "ingest_archived": 0,
            "ingest_errors": 0,
            "ingest_collection": None,
            "seconds": 0.0,
        }

    # ------------------------------------------------------------------- status

    def status(self) -> dict:
        """The current state, cheap and side-effect free - no scan, no writes.

        The key set is a contract with the front end (see :data:`STATUS_KEYS`); the values are the
        *last* pass's counters, because that is what the status line has to say.
        """
        enabled, interval = read_settings(self.service.db, self._default_interval)
        ingest = read_ingest_settings(self.service.db)
        return {
            "enabled": enabled,
            "interval": interval,
            "scans": self._scans,
            "last_scan_at": self._last_scan_at,
            "absorbed_tasks": self._last["absorbed_tasks"],
            "absorbed_documents": self._last["absorbed_documents"],
            "synced_sources": self._last["synced_sources"],
            "added": self._last["added"],
            "updated": self._last["updated"],
            "skipped_recent": self._last["skipped_recent"],
            "seconds": self._last["seconds"],
            "last_error": self._last_error,
            "ingest_folder": ingest["folder"],
            "ingest_extensions": list(ingest["extensions"]),
            "ingest_archive": ingest["archive"],
            "ingested": self._last.get("ingested", 0),
            "ingest_archived": self._last.get("ingest_archived", 0),
            "ingest_errors": self._last.get("ingest_errors", 0),
            "ingest_collection": self._last.get("ingest_collection"),
        }

    def configure(
        self,
        *,
        enabled: object = None,
        interval: object = None,
        ingest_folder: object = None,
        ingest_extensions: object = None,
        ingest_archive: object = None,
    ) -> dict:
        """Persist a new setting (``None`` leaves one alone) and return the status.

        This is what the ``set_watch`` operation calls. It does no work on its own: a scan is still
        decided by :meth:`scan_once`, so flipping the switch can never start an import in passing.
        """
        write_settings(
            self.service.db,
            enabled=enabled,
            interval=interval,
            default_interval=self._default_interval,
        )
        if ingest_folder is not None or ingest_extensions is not None or ingest_archive is not None:
            write_ingest_settings(
                self.service.db,
                folder=ingest_folder,
                extensions=ingest_extensions,
                archive=ingest_archive,
            )
        return self.status()

    # --------------------------------------------------------------------- watch folder

    def ingest_once(self, cancel=None) -> dict:
        """Ingest everything dropped in the watch folder and return the counters for the pass.

        Called from :meth:`scan_once` (so a dropped file is picked up by the normal timer) and
        directly by the ``watch_ingest`` operation for the "digest now" button. Never raises: the
        caller is either a timer callback or a job that reports its own errors.

        The pipeline is drop → ``inbox/``, convert → ``documents/`` (a Markdown fixpoint, so a
        second pass changes nothing), sync → the database, then optionally move the original to
        ``processed/`` so it cannot be picked up again.
        """
        counters: dict[str, object] = {
            "ingested": 0,
            "ingest_archived": 0,
            "ingest_errors": 0,
            "ingest_collection": None,
        }
        settings = read_ingest_settings(self.service.db)
        folder_text = settings["folder"]
        if not folder_text:
            return counters

        root = Path(folder_text)
        if not root.is_dir():
            counters["ingest_errors"] = 1
            self._ingest_error = f"投递文件夹不存在：{root}"
            return counters

        inbox, documents, processed = ingest_paths(root)
        inbox.mkdir(parents=True, exist_ok=True)
        documents.mkdir(parents=True, exist_ok=True)
        extensions = set(settings["extensions"])

        converted: list[tuple[Path, Path]] = []
        errors: list[str] = []
        now = time.time()
        for source in sorted(inbox.iterdir()):
            if cancel is not None and cancel.is_set():
                break
            if not source.is_file() or source.name.startswith("."):
                continue
            if source.suffix.lower() not in extensions:
                continue
            if now - source.stat().st_mtime < SETTLE_SECONDS:
                # Still being written by whatever dropped it; the next pass takes it.
                continue
            try:
                text, _encoding = sync_module.read_text(source)
                markdown = convert_to_markdown(source, text)
                target = unique_path(documents, source.stem, ".md")
                target.write_text(markdown, encoding="utf-8")
                converted.append((source, target))
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{source.name}: {type(exc).__name__}: {exc}")

        if converted:
            try:
                source_id = self.service.db.add_source(documents, kind="folder")
                run_id = self.service.db.start_run(source_id)
                stats = sync_module.sync_source(self.service.db, source_id, documents)
                self.service.db.commit()
                self.service.db.finish_run(run_id, status="ok", stats=stats.as_dict())
                counters["ingested"] = len(converted)
                counters["added"] = stats.added
                counters["updated"] = stats.updated
                counters["skipped_recent"] = stats.skipped

                # Organise the drops the same way an ordinary import does. Without this the
                # documents exist in the database but belong to no collection, so they never appear
                # in the left-hand tree and are invisible in every collection-scoped view - which is
                # exactly how a working feature looks broken.
                try:
                    collection_id = self.service.db.auto_collection_for_source(source_id)
                    document_ids = [
                        doc.id for doc in self.service.db.documents_for_source(source_id, status="active")
                    ]
                    if document_ids:
                        self.service.db.assign_documents(collection_id, document_ids)
                        counters["ingest_collection"] = collection_id
                    self.service.db.commit()
                except Exception as exc:  # noqa: BLE001 - indexing succeeded; filing is secondary
                    errors.append(f"投递文档归类失败：{type(exc).__name__}: {exc}")

                # The original always leaves the inbox: that is the "already handled" marker, and
                # without it a second pass would convert the same drop again under a "-2" name and
                # index a duplicate. ``archive`` only decides whether the original is kept.
                processed.mkdir(parents=True, exist_ok=True)
                for original, generated in converted:
                    moved = unique_path(processed, original.stem, original.suffix)
                    try:
                        original.replace(moved)
                    except OSError as exc:
                        errors.append(f"归档 {original.name} 失败：{exc}")
                        continue
                    if settings["archive"]:
                        counters["ingest_archived"] = int(counters["ingest_archived"]) + 1
                    else:
                        try:
                            moved.unlink()
                        except OSError as exc:
                            errors.append(f"删除已处理文件 {moved.name} 失败：{exc}")
            except Exception as exc:  # noqa: BLE001
                errors.append(f"投递文件夹同步失败：{type(exc).__name__}: {exc}")

        counters["ingest_errors"] = len(errors)
        self._ingest_error = "；".join(errors[:3])
        return counters

    # --------------------------------------------------------------------- pass

    def scan_once(self) -> dict:
        """Run one pass and return the same dict as :meth:`status`.

        Never raises. Absorbing and syncing are independently guarded, so a broken queue entry still
        leaves the re-index half of the pass running (and vice versa); what failed is reported in
        ``last_error``. A disabled scanner does nothing and leaves ``scans``/``last_scan_at`` as they
        were - a pass that ran while the feature was off is not a pass.
        """
        started_at = datetime.now()
        started = time.monotonic()
        enabled, _interval = read_settings(self.service.db, self._default_interval)
        if not enabled:
            return self.status()

        self._scans += 1
        errors: list[str] = []
        counters: dict[str, object] = {
            "absorbed_tasks": 0,
            "absorbed_documents": 0,
            "synced_sources": 0,
            "added": 0,
            "updated": 0,
            "skipped_recent": 0,
            "ingested": 0,
            "ingest_archived": 0,
            "ingest_errors": 0,
            "ingest_collection": None,
        }

        # The watch folder runs first: its output is ordinary indexed content, and the re-index half
        # below then sees it in the same pass instead of one pass later.
        if self._ingest_enabled:
            try:
                counters.update(self.ingest_once())
            except Exception as exc:  # noqa: BLE001 - the timer outlives a bad drop folder
                counters["ingest_errors"] = int(counters.get("ingest_errors", 0)) + 1
                errors.append(f"投递文件夹失败：{type(exc).__name__}: {exc}")
        if self._absorb_enabled:
            try:
                self._absorb(counters)
            except Exception as exc:  # noqa: BLE001 - must never raise: the timer outlives it
                errors.append(f"吸收智能体结果失败：{type(exc).__name__}: {exc}")
        if self._sync_enabled:
            try:
                self._sync_sources(counters, errors, time.time())
            except Exception as exc:  # noqa: BLE001 - one bad folder must not stop the pass
                errors.append(f"同步失败：{type(exc).__name__}: {exc}")

        counters["seconds"] = round(time.monotonic() - started, 3)
        self._last = counters
        # Local time, formatted for a human: the status line renders "N 秒前" from it, and the worker
        # and the window share one clock (both run on this machine).
        self._last_scan_at = started_at.isoformat(timespec="seconds")
        self._last_error = "；".join(errors)
        return self.status()

    # ------------------------------------------------------------------- absorb

    def _absorb(self, counters: dict) -> None:
        """Drain the agent inbox through the registered collection operation.

        Reusing ``collect_agent_results`` - rather than reading the queue here - is the point: that
        operation already archives a finished task under ``processed/``, merges facets idempotently,
        and turns an agent ``enrich`` into a review proposal. A second implementation would be a
        second place for the "never edit a body directly" rule to be forgotten.
        """
        result = self.service.dispatch("collect_agent_results", {})
        if not isinstance(result, dict):
            return
        # An unusable task is *skipped* by the collector and left in the queue on purpose (it may be
        # half written now and finished in a second), so its reason is not an error: only a failure
        # of the collector itself (which raises out of ``dispatch``) belongs in ``last_error``.
        counters["absorbed_tasks"] = int(result.get("tasks") or 0)
        counters["absorbed_documents"] = int(result.get("documents") or 0)

    # ------------------------------------------------------------------- reindex

    def _sync_sources(self, counters: dict, errors: list[str], now: float) -> None:
        """Re-index every registered source folder, one guard per folder."""
        for source in self.service.db.list_sources():
            root = Path(source.path)
            if not root.exists():
                errors.append(f"源目录不存在：{source.path}")
                continue
            try:
                stats, settling = self._sync_one_source(source, root, now)
            except Exception as exc:  # noqa: BLE001 - one bad folder must not stop the pass
                errors.append(f"同步失败 {source.path}：{type(exc).__name__}: {exc}")
                continue
            counters["synced_sources"] = int(counters["synced_sources"]) + 1
            counters["added"] = int(counters["added"]) + stats.added
            counters["updated"] = int(counters["updated"]) + stats.updated
            counters["skipped_recent"] = int(counters["skipped_recent"]) + settling
            # A file the sync could not read is why `added` may be lower than expected; say so
            # instead of reporting a silent zero.
            errors.extend(f"{source.path}：{item}" for item in stats.errors)

    def _sync_one_source(self, source, root: Path, now: float) -> tuple[SyncStats, int]:
        """Sync one folder and report ``(stats, files left for the next pass)``.

        ``touch_source`` is deliberately off here and applied by hand below: a pass that found
        nothing must write **nothing at all**, not even a "last synced" stamp, or a 20-second timer
        would churn the WAL forever. The stamp is refreshed only when the folder actually moved.
        """
        db = self.service.db
        states = sync_module.scan_markdown(root)
        settling = [state for state in states if now - state.mtime_ns / 1_000_000_000 < SETTLE_SECONDS]

        if not settling:
            stats = sync_module.sync_source(db, source.id, root, touch_source=False)
        else:
            replacements, hidden = self._states_with_settled_files(source.id, settling)
            stats = self._sync_with_states(db, source.id, root, replacements, hidden)

        if stats.added or stats.updated or stats.deleted or stats.renamed or stats.proposed:
            db.touch_source(source.id)
        return stats, len(settling)

    def _states_with_settled_files(
        self, source_id: int, settling: list[sync_module.FileState]
    ) -> tuple[dict[str, object], set[str]]:
        """How a still-settling file is presented to the incremental sync.

        ``sync_source`` re-scans the folder itself, so the only lever that does not require changing
        ``sync.py`` is the scan it calls - and hiding a settling file there is *not* safe: a document
        that is no longer in the scan looks deleted, and the sync would drop its chunks and, with
        them, any review lock. So a settling file that already has a stored row is presented with the
        **stored** size and mtime: that is the "unchanged" case the sync already short-circuits, so
        the file is never read while an editor may still be writing it, and it is still accounted for.
        A settling file with *no* stored row (a brand new one) is left out of the scan instead - there
        is no document to delete, so its absence cannot be misread as one.
        """
        stored = {row.abs_path: row for row in self.service.db.documents_for_source(source_id)}
        replacements: dict[str, object] = {}
        hidden: set[str] = set()
        for state in settling:
            row = stored.get(state.abs_path)
            if row is None:
                hidden.add(state.abs_path)
                continue
            replacements[state.abs_path] = sync_module.FileState(
                abs_path=state.abs_path,
                rel_path=state.rel_path,
                size=row.size,
                mtime_ns=row.mtime_ns,
            )
        return replacements, hidden

    @staticmethod
    def _sync_with_states(
        db, source_id: int, root: Path, replacements: dict[str, object], hidden: set[str]
    ) -> SyncStats:
        """Run ``sync_source`` once with the settling files substituted out of its own scan.

        The substitution lives in the ``scan_markdown`` name that ``sync_source`` resolves at call
        time; it is restored in a ``finally`` so it cannot leak past this one call. The worker runs
        heavy operations one at a time and no light operation scans a folder, so nothing else can
        observe the replacement - and ``tests/test_knowledge_base_watch.py`` pins the behaviour it
        buys (a settling file is not imported, an older one in the same folder still is).
        """
        original = sync_module.scan_markdown

        def scan_with_deferrals(root_path, **options):
            states = []
            for state in original(root_path, **options):
                if state.abs_path in hidden:
                    continue
                states.append(replacements.get(state.abs_path, state))
            return states

        sync_module.scan_markdown = scan_with_deferrals
        try:
            return sync_module.sync_source(db, source_id, root, touch_source=False)
        finally:
            sync_module.scan_markdown = original

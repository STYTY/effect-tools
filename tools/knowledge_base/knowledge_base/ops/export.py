"""The Markdown export as an operation: pick a scope and a scheme, write one organised file.

Heavy rather than light, even though the reply is small: the work is reading every document from
disk and building a string proportional to the whole library, which is exactly the kind of job that
belongs on the worker thread with the progress bar and the cancel button. A light operation doing
this would freeze the reading pane for the duration.

The helpers are module-level functions taking the service rather than methods on a helper class:
they are pure reads over ``service.db``, and keeping them out of the mixin means the class below
holds only the operation itself.
"""

from __future__ import annotations

import re
import threading
from datetime import datetime
from pathlib import Path

from knowledge_base.export_md import (
    DEFAULT_SCHEME,
    SCHEMES,
    MarkdownExport,
    folder_for,
    strip_front_matter,
    summary_block,
)
from knowledge_base.ops.registry import Progress, op


def _noop(*_args) -> None:
    """Progress sink for the nested tree call: its progress belongs to the export's own bar."""
    return None


def _scope_label(service, scope) -> str:
    """A human name for the export's scope, used in the title and the header line."""
    if scope in (None, 0, "", "0"):
        return "整个知识库"
    try:
        collection_id = int(scope)
    except (TypeError, ValueError):
        return "整个知识库"
    for collection in service.db.list_collections():
        if int(collection.id) == collection_id:
            return str(collection.name)
    return f"分类 #{collection_id}"


def _tags_for(abs_path: str) -> list[str]:
    """Tags, which this library keeps in each document's front matter rather than in a table.

    Read from disk because ``documents`` stores only what the browser needs. A file that has gone
    missing contributes no tags; the exporter reports it as missing a moment later anyway.
    """
    try:
        text = Path(abs_path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    _body, fields = strip_front_matter(text)
    raw = fields.get("tags", "")
    return [part.strip() for part in re.split(r"[,\[\]]+", raw) if part.strip()]


def _aggregate(service, scope) -> dict[str, list[dict]]:
    """The cross-document facts, straight from the same query the topic tree uses."""
    collection_ids = service.db.collection_subtree_ids(int(scope)) if scope not in (
        None, 0, "", "0"
    ) else None
    rows = service.db.facets_across_documents(collection_ids=collection_ids, limit=4000)
    aggregate: dict[str, list[dict]] = {}
    for row in rows:
        aggregate.setdefault(str(row["dimension"] or "其他"), []).append({
            "value": str(row["value"]),
            "docs": int(row["docs"] or 0),
            "score": float(row["score"] or 0.0),
        })
    return aggregate


def _group(service, documents, scheme: str):
    """``[(section_path, [documents])]`` in the order the export writes them.

    Every document lands in exactly one group. ``category`` walks the collections and puts anything
    uncollected in an explicit last group rather than dropping it; ``source`` walks the registered
    source folders; ``flat`` returns one unnamed group.
    """
    by_id = {int(document.id): document for document in documents}
    if scheme == "flat":
        return [((), sorted(documents, key=lambda item: str(item.rel_path).lower()))]

    if scheme == "source":
        groups: dict[str, list] = {}
        sources = {int(source.id): source for source in service.db.list_sources()}
        for document in documents:
            source = sources.get(int(document.source_id or 0))
            # The registered folder name when there is one, the file's own directory otherwise, so
            # a document whose source row is gone still lands somewhere meaningful.
            label = str(getattr(source, "name", "") or folder_for(document.rel_path) or "未归属")
            groups.setdefault(label, []).append(document)
        return [
            ((label,), sorted(members, key=lambda item: str(item.rel_path).lower()))
            for label, members in sorted(groups.items())
        ]

    collections = service.db.list_collections()
    parents = {
        int(item.id): (int(item.parent_id) if item.parent_id else None) for item in collections
    }
    names = {int(item.id): str(item.name) for item in collections}

    def path_for(collection_id: int) -> tuple[str, ...]:
        """The ancestry, so a nested collection reads as "父 / 子" rather than as a bare name."""
        parts: list[str] = []
        seen: set[int] = set()
        current: int | None = collection_id
        while current is not None and current not in seen:
            seen.add(current)
            parts.append(names.get(current, f"分类 #{current}"))
            current = parents.get(current)
        return tuple(reversed(parts))

    groups: dict[tuple[str, ...], list] = {}
    placed: set[int] = set()
    for collection in sorted(collections, key=lambda item: str(item.name)):
        members = [
            by_id[document_id]
            for document_id in service.db.document_ids_in_collections(
                service.db.collection_subtree_ids(int(collection.id))
            )
            if document_id in by_id and document_id not in placed
        ]
        if not members:
            continue
        for document in members:
            placed.add(int(document.id))
        groups[path_for(int(collection.id))] = sorted(
            members, key=lambda item: str(item.rel_path).lower()
        )

    remainder = [item for item in documents if int(item.id) not in placed]
    if remainder:
        groups[("未归类",)] = sorted(remainder, key=lambda item: str(item.rel_path).lower())
    return sorted(groups.items(), key=lambda kv: kv[0])


class ExportOps:
    """Write the library out as one organised Markdown document."""

    @op("kb_export", heavy=True)
    def _op_kb_export(self, args: dict, progress: Progress, cancel: threading.Event) -> dict:
        """``{out?, scope?, scheme?, include_*?}`` -> the written file's path and counts.

        ``collection_id`` is the usual scope (``None``/``0`` means the whole library), ``scheme``
        picks the organisation, and the ``include_*`` flags default to on.

        With no ``out`` the file lands next to the database as ``知识库导出-<时间>.md``, so the
        operation stays usable - and testable - without a save dialog.
        """
        out = str(args.get("out") or "").strip()
        scope = args.get("collection_id")
        scheme = str(args.get("scheme") or DEFAULT_SCHEME)
        if scheme not in SCHEMES:
            raise ValueError(f"未知的导出组织方式：{scheme}")
        include_toc = bool(args.get("include_toc", True))
        include_summary = bool(args.get("include_summary", True))
        include_paths = bool(args.get("include_paths", True))
        include_tree = bool(args.get("include_tree", False))

        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        if not out:
            out = str(Path(self.db.path).parent / f"知识库导出-{stamp}.md")
        target = Path(out)
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise ValueError(f"无法创建输出目录：{exc}") from exc

        documents = self._scoped_documents(scope)
        scope_name = _scope_label(self, scope)

        writer = MarkdownExport(
            scheme=scheme,
            title=str(args.get("title") or f"知识库 · {scope_name}"),
            include_toc=include_toc,
            include_summary=include_summary,
            include_paths=include_paths,
            generated_at=stamp,
        )

        header = [
            f"> 由 effect-tools 知识库导出 · {stamp}",
            f"> 范围：{scope_name} · {len(documents)} 篇文档 · 组织方式：{SCHEMES[scheme]}",
            "",
        ]
        if include_summary:
            header.extend(summary_block(_aggregate(self, scope)))

        # Grouping first, writing second: the document counter has to run in reading order for the
        # numbers in the table of contents to match the body.
        grouped = _group(self, documents, scheme)
        total = len(documents)
        done = 0

        for section_path, members in grouped:
            if cancel.is_set():
                return {"cancelled": True, "path": "", "written": False}
            if section_path:
                writer.add_section_heading(1, " / ".join(section_path))
            for document in members:
                if cancel.is_set():
                    return {"cancelled": True, "path": "", "written": False}
                done += 1
                progress(done, total, f"导出 {Path(str(document.rel_path)).name}")
                writer.add_document(
                    document_id=int(document.id),
                    title=str(document.title or ""),
                    rel_path=str(document.rel_path),
                    abs_path=str(document.abs_path),
                    section_path=section_path,
                    tags=_tags_for(str(document.abs_path)),
                    missing_reason="索引里还有这篇文档，但源文件已不存在（被移动或删除）。",
                )

        if include_tree:
            tree = self.dispatch("knowledge_tree", {"mode": "topics", "limit": 2000}, _noop, cancel)
            from knowledge_base.ui.treeview import render_tree

            rendered = render_tree(tree if isinstance(tree, dict) else {})
            body = rendered.split("\n", 1)[-1] if "\n" in rendered else rendered
            writer.add_raw("## 知识树（按主题）\n\n" + body)

        markdown, result = writer.render(header)
        try:
            target.write_text(markdown, encoding="utf-8", newline="\n")
        except OSError as exc:
            raise ValueError(f"写入失败：{exc}") from exc

        result.path = str(target)
        counts = result.counts()
        counts["missing_documents"] = [item.rel_path for item in result.missing]
        counts["scope"] = scope_name
        counts["scheme_label"] = SCHEMES[scheme]
        return counts

"""The staged review queue: agent output becomes visible before it becomes data.

The rule this module implements, in one sentence: **nothing an agent produced is ever applied
automatically; absorption only stages, and the live tables change when the user accepts an item.**

Why it is a separate domain: ``AgentOps`` writes the task packages and stages results, while this
module owns the *review* half - listing a batch, accepting selected items (one facet row at a time),
rejecting items (remembered by fingerprint so they are not proposed again) and creating a new
category only when its staged item is accepted. Content proposals keep their own locks: accepting a
``content`` item delegates to :mod:`knowledge_base.proposals`, so the review gate for text is
unchanged and still authoritative.

Cost classes: listing is light (a few indexed reads, no model); accepting is **heavy** because a
batch can contain content items, and accepting one rewrites a chunk body and rebuilds the full-text
index - the same work the proposals dialog does on the worker's heavy thread.
"""

from __future__ import annotations

import json
import threading

from knowledge_base import proposals
from knowledge_base.ops.registry import Progress, op

#: How each staged kind reads in the review surface. The order is the summary order the header uses
#: (tags first because a batch usually has most of them).
KIND_LABELS: tuple[tuple[str, str], ...] = (
    ("tag", "标签"),
    ("topic", "主题"),
    ("entity", "实体"),
    ("label", "分类"),
    ("summary", "摘要"),
    ("new_label", "新分类"),
    ("content", "正文补充"),
    # v10: a suggestion about improving the knowledge base. It has no document (``doc_id = 0``);
    # accepting one writes the ``optimization_suggestions`` row the 优化建议 dialog lists.
    ("suggestion", "优化建议"),
)

#: Fields whose value is a facet: accepting writes a ``chunk_facets`` row.
FACET_KINDS = {"tag", "topic", "entity", "label", "summary"}

#: States a row can be in, and what the review surface shows for each.
STATE_LABELS = {
    "pending": "待确认",
    "accepted": "已接受",
    "rejected": "已拒绝",
    "already_present": "已存在",
    "stale": "已过期",
}


class StagingOps:
    """List, accept and reject the items an agent staged."""

    # ------------------------------------------------------------------ reads

    def _staged_payload(self, row: dict) -> dict:
        kind = str(row.get("kind") or "")
        state = str(row.get("state") or "pending")
        before = str(row.get("before") or "")
        # "+" means "this adds a value", "~" means "this would change/replace what is there". A
        # facet is additive, so only a content proposal that rewrites a body is a "~". ``before``
        # is NOT that signal by itself: for a ``new_label`` item it holds the agent's *reason*,
        # which becomes the category description - a brand-new category is still a "+".
        marker = "~" if (kind == "content" or (before and kind != "new_label")) else "+"
        raw_payload = str(row.get("payload") or "")
        payload: dict = {}
        if raw_payload:
            try:
                parsed = json.loads(raw_payload)
            except (TypeError, ValueError):
                parsed = {}
            if isinstance(parsed, dict):
                payload = parsed
        return {
            "id": int(row["id"]),
            "batch_id": int(row["batch_id"]),
            "task_id": str(row.get("task_id") or ""),
            "document_id": int(row["doc_id"]),
            # A suggestion has no document: it is about the knowledge base itself (``doc_id = 0``),
            # so the group header says 知识库 instead of an empty title.
            "document_title": row.get("document_title")
            or row.get("rel_path")
            or ("知识库" if kind == "suggestion" else ""),
            "rel_path": row.get("rel_path") or "",
            "chunk_id": int(row.get("chunk_id") or 0),
            "heading_path": str(row.get("heading_path") or ""),
            "kind": kind,
            "kind_label": dict(KIND_LABELS).get(kind, kind),
            "dimension": str(row.get("dimension") or ""),
            "value": str(row.get("value") or ""),
            "score": float(row.get("score") or 0.0),
            "before": str(row.get("before") or ""),
            # The agent's supporting sentence, when it gave one. Acceptance falls back to the
            # surrounding line of the chunk; an empty value here means "derive it, or record NULL".
            "quoted": str(row.get("quoted") or ""),
            # Kind-specific fields (a suggestion's detail/evidence/severity/expected_effect). The
            # request body is gone by acceptance, which is why this is stored at staging time.
            "payload": payload,
            "state": state,
            "state_label": STATE_LABELS.get(state, state),
            "marker": marker,
            # Only pending items are actionable. ``already_present`` is shown greyed, and a rejected
            # or accepted item is history.
            "selectable": state == "pending",
            "fingerprint": str(row.get("fingerprint") or ""),
            "created_at": str(row.get("created_at") or ""),
        }

    @op("staged_counts")
    def _op_staged_counts(self, args: dict, progress: Progress, cancel: threading.Event) -> dict:
        """Pending counts by kind, for the toolbar button and the dialog header."""
        counts = self.db.staged_state_counts()
        pending = {
            kind: counts.get(f"{kind}:pending", 0)
            for kind, _label in KIND_LABELS
            if counts.get(f"{kind}:pending", 0)
        }
        rejected = sum(
            total for key, total in counts.items() if key.endswith(":rejected")
        )
        return {
            "pending": pending,
            "total": sum(pending.values()),
            "rejected": rejected,
        }

    @op("staged_changes")
    def _op_staged_changes(self, args: dict, progress: Progress, cancel: threading.Event) -> dict:
        """The review list: pending items, plus the counts that explain the batch.

        Light: it reads the staging tables and joins document/chunk titles. No model, no writes.
        ``states`` narrows the list (the dialog asks for ``pending`` by default; ``history`` asks
        for everything so the user can see what was already decided).
        """
        states = [str(item) for item in (args.get("states") or ["pending"]) if str(item)]
        batch_id = args.get("batch_id")
        rows = self.db.staged_items(
            batch_id=int(batch_id) if batch_id is not None else None,
            states=None if "all" in states else states,
        )
        items = [self._staged_payload(dict(row)) for row in rows]
        return {
            "items": items,
            "summary": self._op_staged_counts({}, progress, cancel),
            # Grouped by document -> kind for the tree. Done server-side so the UI stays a renderer
            # and the grouping is testable without Qt.
            "groups": self._grouped(items),
        }

    @staticmethod
    def _grouped(items: list[dict]) -> list[dict]:
        """``[{document, fields: [{kind, items}]}]`` in reading order for the review tree."""
        documents: dict[int, dict] = {}
        for item in items:
            document = documents.setdefault(
                item["document_id"],
                {
                    "document_id": item["document_id"],
                    "title": item["document_title"],
                    "rel_path": item["rel_path"],
                    "fields": [],
                },
            )
            field = next(
                (entry for entry in document["fields"] if entry["kind"] == item["kind"]), None
            )
            if field is None:
                field = {"kind": item["kind"], "kind_label": item["kind_label"], "items": []}
                document["fields"].append(field)
            field["items"].append(item)
        return list(documents.values())

    # ------------------------------------------------------------------ writes

    def _apply_item(self, item: dict) -> tuple[str, str]:
        """Apply one accepted item to the live tables. Returns ``(outcome, detail)``.

        Outcomes: ``accepted``, ``already`` (nothing to do), ``stale`` (the target is gone),
        ``failed``. One item at a time on purpose: the requirement is atomic per item, so a failure
        on item 7 cannot roll back items 1-6 and the report can name exactly what happened.
        """
        kind = item["kind"]
        document_id = int(item["document_id"])
        chunk_id = int(item["chunk_id"])
        if kind in FACET_KINDS:
            if chunk_id:
                chunks = self.db.chunk_ids_for_document(document_id)
                if chunk_id not in chunks:
                    return "stale", "文本块已不存在（文档可能被重新导入）"
            else:
                chunks = self.db.chunks_for_document(document_id)
                if not chunks:
                    return "stale", "文档已没有文本块"
                chunk_id = int(chunks[0].id)
            written, facet_id = self.db.add_facet(
                chunk_id=chunk_id,
                doc_id=document_id,
                dimension=item["dimension"],
                value=item["value"],
                score=float(item["score"]),
                source="agent",
            )
            if written and facet_id is not None:
                # Accepted facts carry their evidence: the agent's own sentence when the payload
                # had one, otherwise the surrounding line from the chunk. If neither exists the
                # citation row is written with NULL - never a fabricated sentence.
                self.db.add_facet_citation(
                    facet_id=facet_id,
                    doc_id=document_id,
                    chunk_id=chunk_id,
                    value=item["value"],
                    quoted=item.get("quoted") or None,
                )
            return ("accepted", "") if written else ("already", "已存在")
        if kind == "new_label":
            name = str(item["value"]).strip()
            if not name:
                return "failed", "分类名为空"
            existing = {row.name: int(row.id) for row in self.db.list_collections()}
            collection_id = existing.get(name)
            created = False
            if collection_id is None:
                try:
                    collection_id = int(self.db.create_collection(name, None, "manual"))
                    created = True
                except Exception:  # noqa: BLE001 - a concurrent create is not a failure
                    collection_id = {row.name: int(row.id) for row in self.db.list_collections()}.get(name)
                    if collection_id is None:
                        return "failed", "无法创建分类"
            if item.get("before"):
                # The agent's reason becomes the category description: Feature D's prototype text,
                # so a category created from a review starts contributing to filing immediately.
                self.db.set_description(collection_id, item["before"])
            self.db.assign_documents(collection_id, [document_id])
            return ("accepted", "新建分类" if created else "归入已有分类")
        if kind == "suggestion":
            # v10: a suggestion about the knowledge base. Acceptance writes the live row the
            # 优化建议 dialog lists; nothing else in the library changes. ``payload`` was stored as
            # JSON at staging time because the request body is gone by now.
            data = item.get("payload") or {}
            if not isinstance(data, dict):
                data = {}
            severity = str(data.get("severity") or "medium").strip().lower()
            if severity not in ("low", "medium", "high"):
                severity = "medium"
            self.db.add_optimization_suggestion(
                area=item["dimension"],
                title=item["value"],
                detail=str(data.get("detail") or ""),
                evidence=str(data.get("evidence") or ""),
                severity=severity,
                source="agent",
            )
            return "accepted", ""
        if kind == "content":
            try:
                proposal_id = int(item["value"])
            except (TypeError, ValueError):
                return "failed", "提案编号无效"
            result = proposals.accept(self.db, proposal_id)
            if result.get("applied"):
                return "accepted", ""
            return "already", str(result.get("reason") or "提案已处理")
        return "failed", f"未知类型：{kind}"

    @op("accept_staged_changes", heavy=True)
    def _op_accept_staged_changes(self, args: dict, progress: Progress, cancel: threading.Event) -> dict:
        """Accept selected staged items - one live write per item, never a batch side effect.

        ``ids`` names the items (the dialog sends the checked rows). An empty list means "every
        pending item", which is what a deliberate 全选 + 接受所选 sends. Content items are applied
        through :mod:`knowledge_base.proposals`, so their lock semantics are unchanged.
        """
        ids = [int(item) for item in (args.get("ids") or [])]
        if ids:
            rows = [row for row in self.db.staged_items(states=None) if int(row["id"]) in set(ids)]
        else:
            rows = self.db.staged_items(states=["pending"])
        rows = [row for row in rows if str(row["state"]) == "pending"]
        accepted = already = stale = failed = 0
        details: list[str] = []
        for index, row in enumerate(rows, start=1):
            if cancel.is_set():
                break
            item = self._staged_payload(dict(row))
            progress(index, max(len(rows), 1), f"应用 {item['kind_label']}：{item['value'][:20]}")
            outcome, detail = self._apply_item(item)
            if outcome == "accepted":
                accepted += 1
                self.db.set_staged_state([item["id"]], "accepted")
            elif outcome == "already":
                already += 1
                self.db.set_staged_state([item["id"]], "already_present")
            elif outcome == "stale":
                stale += 1
                self.db.set_staged_state([item["id"]], "stale")
            else:
                failed += 1
                details.append(f"{item['kind_label']} {item['value']}：{detail}")
            self.db.close_batch_if_reviewed(item["batch_id"])
        return {
            "accepted": accepted,
            "already": already,
            "stale": stale,
            "failed": failed,
            "failures": details,
            "cancelled": cancel.is_set(),
            **self._op_staged_changes({}, progress, cancel),
        }

    @op("reject_staged_changes")
    def _op_reject_staged_changes(self, args: dict, progress: Progress, cancel: threading.Event) -> dict:
        """Refuse items: nothing is written, and the refusal is remembered by fingerprint.

        The memory is what stops the next absorption of the same task from re-proposing exactly
        this item. ``clear_staged_rejections`` is the 「重新考虑」 escape hatch.
        """
        ids = [int(item) for item in (args.get("ids") or [])]
        rows = [
            row
            for row in self.db.staged_items(states=None)
            if str(row["state"]) == "pending" and (not ids or int(row["id"]) in set(ids))
        ]
        rejected = 0
        for row in rows:
            item = self._staged_payload(dict(row))
            self.db.remember_rejection(item["fingerprint"], reason="review-rejected")
            self.db.set_staged_state([item["id"]], "rejected")
            if item["kind"] == "content":
                # The content proposal was created at staging time; rejecting the item must also
                # reject that proposal, or it would linger in the 变更提案 dialog.
                try:
                    proposals.reject(self.db, int(item["value"]))
                except Exception:  # noqa: BLE001 - a proposal that vanished is already gone
                    pass
            self.db.close_batch_if_reviewed(item["batch_id"])
            rejected += 1
        return {"rejected": rejected, **self._op_staged_changes({}, progress, cancel)}

    @op("clear_staged_rejections")
    def _op_clear_staged_rejections(
        self, args: dict, progress: Progress, cancel: threading.Event
    ) -> dict:
        """「重新考虑」: forget every remembered refusal (existing decisions are untouched)."""
        cleared = self.db.clear_staged_rejections()
        return {"cleared": cleared, **self._op_staged_changes({}, progress, cancel)}

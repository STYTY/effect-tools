"""The browsing column: the tree, the document list and search.

Browsing and searching share a module because they share state on purpose: the two views live in a
stack, a query is scoped by the tree selection, and clearing the search box returns to browsing.
Both request ids are remembered (``_browse_rid``, ``_search_rid``) so a slower, older reply cannot
overwrite a newer list.
"""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QListWidgetItem, QTreeWidgetItem

from knowledge_base.ui.constants import (
    ROLE_ID,
    ROLE_INDEX,
    ROLE_KIND,
    ROLE_TAG,
    SEARCH_MODES,
    _format_mtime,
)


class BrowseMixin:
    """Fills the tree, the browsing list and the search results."""

    # -------------------------------------------------------------- refresh & browse

    def _schedule_tree_render(self) -> None:
        """Rebuild the tree at most once per event-loop turn.

        One refresh submits several requests, and collections/tags/recent replies each used to
        rebuild the whole tree (with per-item stylesheet work) in a single turn, which showed up
        as a ~200 ms hiccup in the heartbeat measurement.
        """
        if self._tree_dirty:
            return
        self._tree_dirty = True
        QTimer.singleShot(0, self._flush_tree_render)

    def _flush_tree_render(self) -> None:
        self._tree_dirty = False
        self._render_tree()

    def _render_tree(self) -> None:
        previous = self._scope_id
        previous_kind = getattr(self, "_scope_kind", "all")
        self.tree.blockSignals(True)
        self.tree.clear()

        all_item = QTreeWidgetItem(["全部文档"])
        all_item.setData(0, ROLE_KIND, "all")
        all_item.setData(0, ROLE_ID, None)
        self.tree.addTopLevelItem(all_item)
        all_item.setExpanded(True)

        # Automatic views first: they are the fastest way into a library you have not read yet.
        recent = QTreeWidgetItem([f"🕘 最近查看  ({len(getattr(self, '_recent', []))})"])
        recent.setData(0, ROLE_KIND, "recent")
        recent.setData(0, ROLE_ID, None)
        self.tree.addTopLevelItem(recent)

        tags = getattr(self, "_tags", [])
        if tags:
            tag_root = QTreeWidgetItem([f"🏷 标签  ({len(tags)})"])
            tag_root.setData(0, ROLE_KIND, "tag_root")
            tag_root.setData(0, ROLE_ID, None)
            self.tree.addTopLevelItem(tag_root)
            for entry in tags:
                node = QTreeWidgetItem([f"#{entry['tag']}  ({entry['count']})"])
                node.setData(0, ROLE_KIND, "tag")
                node.setData(0, ROLE_TAG, entry["tag"])
                tag_root.addChild(node)

        by_parent: dict[int | None, list[dict]] = {}
        for row in self._collections:
            by_parent.setdefault(row.get("parent_id"), []).append(row)

        def add_children(parent_item: QTreeWidgetItem, parent_id: int | None) -> None:
            for row in sorted(by_parent.get(parent_id, []), key=lambda item: (item["sort_order"], item["name"])):
                seeds = self._seed_counts.get(int(row["id"]), 0)
                has_description = bool(self._description_counts.get(int(row["id"]), 0))
                label = f'{row["name"]}  ({row["doc_count"]})'
                if seeds:
                    label += f" · 种子{seeds}"
                if has_description:
                    # A description is not a seed but it is prototype text; the tree says it exists
                    # so "why did this category get suggestions with no seeds?" has an answer.
                    label += " · 说明"
                if row["kind"] == "source":
                    label = f"📂 {label}"
                node = QTreeWidgetItem([label])
                node.setData(0, ROLE_KIND, "collection")
                node.setData(0, ROLE_ID, row["id"])
                parent_item.addChild(node)
                add_children(node, row["id"])

        add_children(all_item, None)
        self.tree.expandAll()

        # Re-selecting must not disturb the user: a background refresh (import finished, a
        # document viewed) re-renders this tree, and an unconditional scope change here used
        # to wipe the search box and jump back to browsing mid-query.
        changed = self._select_scope(previous, previous_kind)
        if changed:
            self._apply_scope_from_tree()
        self.tree.blockSignals(False)

    def _select_scope(self, collection_id: int | None, kind: str = "all") -> bool:
        """Point the tree at a node. Signals stay blocked; returns True when it moved."""
        self.tree.blockSignals(True)
        moved = False
        candidates: list[QTreeWidgetItem] = []
        for index in range(self.tree.topLevelItemCount()):
            item = self.tree.topLevelItem(index)
            candidates.append(item)
            candidates.extend(item.child(i) for i in range(item.childCount()))
        for item in candidates:
            if item.data(0, ROLE_KIND) != kind:
                continue
            if kind == "collection" and item.data(0, ROLE_ID) != collection_id:
                continue
            if self.tree.currentItem() is not item:
                moved = True
            self.tree.setCurrentItem(item)
            return moved
        if self.tree.topLevelItemCount():
            first = self.tree.topLevelItem(0)
            moved = self.tree.currentItem() is not first
            self.tree.setCurrentItem(first)
        return moved

    def _on_scope_changed(self) -> None:
        """The user picked a node: switch scope, and go back to browsing."""
        self._apply_scope_from_tree(browse=True)

    def _apply_scope_from_tree(self, *, browse: bool = False) -> None:
        item = self.tree.currentItem()
        if item is None:
            return
        kind = str(item.data(0, ROLE_KIND) or "all")
        if kind == "tag_root":
            return  # a container node, not a scope of its own
        new_id = item.data(0, ROLE_ID) if kind == "collection" else None
        new_tag = item.data(0, ROLE_TAG) if kind == "tag" else None
        changed = (kind, new_id, new_tag) != (self._scope_kind, self._scope_id, self._scope_tag)
        self._scope_kind, self._scope_id, self._scope_tag = kind, new_id, new_tag
        self._scope_name = item.text(0).split("  (")[0]
        # One renderer for both displays (the tree's chip and the top bar's breadcrumb) so the two
        # cannot drift; the string format it writes is the harness contract.
        self._render_scope_chip()

        if not changed and not browse:
            return
        if changed:
            # A new scope means a new browsing session: drop any previous query.
            if self.search_input.text().strip():
                self.search_input.blockSignals(True)
                self.search_input.clear()
                self.search_input.blockSignals(False)
        self.browse()

    def _clear_scope(self) -> None:
        self._scope_kind = "all"
        self._scope_id = None
        self._scope_tag = None
        self._scope_name = "全部文档"
        self._render_scope_chip()
        self._select_scope(None, "all")
        self.browse()

    def browse(self) -> None:
        """Fill the browsing view for the current scope. No query involved.

        The request id is remembered so a slower, older reply cannot overwrite a newer list -
        switching scopes quickly used to show the previous scope's documents under the new
        scope's heading.
        """
        self.view_stack.setCurrentWidget(self.browse_view)
        self.result_hint.setText("浏览中…")
        if self._scope_kind == "recent":
            self._browse_rid = self._submit("recent", "recent_documents", limit=100)
            return
        self._browse_rid = self._submit(
            "browse",
            "browse_documents",
            collection_id=self._scope_id,
            tag=self._scope_tag,
            sort=self.sort_box.currentData(),
            limit=1000,
        )

    def _render_browse(self, payload: dict) -> None:
        self._documents = payload.get("documents") or []
        # How many documents the whole scope holds (not just this list): the empty-state panel is
        # decided from this while the stats reply is still on its way.
        self._browse_total = int(payload.get("total", len(self._documents)) or 0)
        self._browse_seen = True
        self.browse_view.clear()
        for index, document in enumerate(self._documents):
            item = QTreeWidgetItem(
                [
                    document.get("title") or Path(document["rel_path"]).stem,
                    str(document.get("chunk_count", 0)),
                    _format_mtime(document.get("mtime_ns", 0)),
                ]
            )
            item.setToolTip(0, document["rel_path"])
            if document.get("tags"):
                item.setToolTip(1, "标签：" + "、".join(document["tags"]))
            item.setData(0, ROLE_ID, document["id"])
            item.setData(0, ROLE_INDEX, index)
            self.browse_view.addTopLevelItem(item)
        total = payload.get("total", len(self._documents))
        self.result_hint.setText(
            f"{self._scope_name} · 显示 {len(self._documents)} / 共 {total} 篇 · 双击标题可打开，拖到左侧分类可归类"
        )
        # The tree column's chip states how many documents the scope actually holds - it is the
        # number the user is looking for when they wonder "did my filter do anything?".
        self._render_scope_chip()
        if self._documents:
            self.browse_view.setCurrentItem(self.browse_view.topLevelItem(0))
        # A fresh (or emptied) database answers with no rows at all: that, and not the search
        # results, is what the first-run panel is for. The guard keeps this one comparison per
        # browse reply instead of a show/hide on every refresh.
        if self._browse_total == 0:
            self._render_empty_state()

    def _show_browsed_document(self, current: QTreeWidgetItem | None, _previous=None) -> None:
        if current is None:
            return
        index = current.data(0, ROLE_INDEX)
        if not isinstance(index, int) or not (0 <= index < len(self._documents)):
            return
        self._current_document = self._documents[index]
        self._active_index = index
        self._active_source = "browse"
        self._submit("view", "mark_viewed", document_id=self._current_document["id"])
        self._submit("read_file", "read_file", path=self._current_document["abs_path"])
        self._submit("document_facets", "document_facets", document_id=self._current_document["id"])

    def _step_document(self, delta: int) -> None:
        """Move to the previous/next document in whichever list is in front."""
        if self.view_stack.currentWidget() is self.browse_view:
            count = self.browse_view.topLevelItemCount()
            if not count:
                return
            target = min(max(self._active_index + delta, 0), count - 1)
            self.browse_view.setCurrentItem(self.browse_view.topLevelItem(target))
        else:
            count = self.result_list.count()
            if not count:
                return
            target = min(max(self.result_list.currentRow() + delta, 0), count - 1)
            self.result_list.setCurrentRow(target)

    def _on_search_text_changed(self, text: str) -> None:
        """Clearing the box returns to browsing, which is the behaviour people expect."""
        if not text.strip() and self.view_stack.currentWidget() is self.result_list:
            self.browse()

    def _on_search_options_changed(self, _index: int) -> None:
        # Keep the segmented control in step when the mode is changed programmatically.
        current = self.mode_box.currentData()
        for button, (label, value) in zip(getattr(self, "mode_buttons", []), SEARCH_MODES):
            button.setChecked(value == current)
        if self.search_input.text().strip():
            self.run_search()

    def run_search(self) -> None:
        query = self.search_input.text().strip()
        if not query:
            self.browse()
            return
        self.view_stack.setCurrentWidget(self.result_list)
        self.result_hint.setText("检索中…")
        self._search_rid = self._submit(
            "search",
            "search",
            query=query,
            mode=self.mode_box.currentData(),
            limit=50,
            collection_id=self._scope_id,
        )

    def _focus_search(self) -> None:
        self.search_input.setFocus()
        self.search_input.selectAll()

    def _clear_search(self) -> None:
        # Esc leaves fullscreen before it does anything else: that is the convention every desktop
        # app follows, and a search box that also has to be the fullscreen escape would be surprising
        # in the other direction.
        if self.isFullScreen():
            self._toggle_fullscreen()
            return
        if self.search_input.text():
            self.search_input.clear()
        else:
            self.browse()

    def _render_hits(self, payload: dict) -> None:
        self._hits = payload.get("hits") or []
        self.result_list.clear()
        for hit in self._hits:
            title = hit.get("title") or Path(hit["rel_path"]).stem
            heading = hit.get("heading_path") or ""
            # Titles and heading paths usually repeat each other with different separators
            # ("文档 051 - 索引结构" vs "文档 051: 索引结构"), so compare them normalised.
            def _plain(value: str) -> str:
                return "".join(character for character in value if character.isalnum())

            heading_part = ""
            if heading and _plain(heading) != _plain(title) and _plain(heading) not in _plain(title):
                heading_part = f"  ·  {heading}"
            item = QListWidgetItem(
                f"{title}{heading_part}\n"
                f"{hit['rel_path']}:{hit['start_line']}\n{hit.get('snippet', '')}"
            )
            item.setData(ROLE_ID, hit["doc_id"])
            self.result_list.addItem(item)
        note = f"{len(self._hits)} 条命中 · {payload.get('elapsed_ms', 0)} ms"
        if payload.get("errors"):
            note += f"（{'；'.join(payload['errors'])}）"
        self.result_hint.setText(note)
        if self._hits:
            self.result_list.setCurrentRow(0)

"""The browsing column: the navigation tree, the document list and search.

Browsing and searching share a module because they share state on purpose: the two views live in a
stack, a query is scoped by the tree selection, and clearing the search box returns to browsing.
Both request ids are remembered (``_browse_rid``, ``_search_rid``) so a slower, older reply cannot
overwrite a newer list.

The tree is one navigable table of contents, not three parallel lists
---------------------------------------------------------------------
Selection is still *one* state (``_scope_kind`` / ``_scope_id`` / ``_scope_tag``) and the category /
tag / 最近查看 nodes still mean exactly what they meant, but they now live in one tree whose leaves
are documents:

* 全部文档 keeps the category hierarchy beneath it, and every category shows the documents filed
  directly into it;
* 标签 is the same tree on the second axis (front-matter tags), with the tagged documents as leaves;
* 最近查看 is the same tree on the third axis (documents the user actually opened).

A document filed into two categories appears under **each** of them, and the row carries a muted
``也属于 运维 / 故障恢复`` annotation in the second column - multi-membership is stated, not implied.

Where the leaves come from
--------------------------
There is no "documents of a category, direct only" operation, and adding one would mean touching the
store and the service. Instead the tree reuses the light ``browse_documents`` query the middle list
already uses:

* one query for the whole library (scope ``all``) supplies the 全部文档 count and groups the
  documents by their own front-matter tags, so the tag axis costs no extra request per tag;
* one query per category (scope ``collection:<id>``) returns that category's **subtree**;
* a document is shown directly under a category when it is in that subtree and in none of its
  children's subtrees - i.e. the deepest category that holds it. Its other categories come from the
  same pass, which is what produces the 也属于 annotation.

The approximation this makes is stated where it matters: a document filed into a category *and* one
of its descendants is rendered once (under the descendant) by the difference above. The case the
feature exists for - a document filed into two sibling categories - is exact.

All of this is asynchronous, so it follows the two rules the rest of this module already follows: a
reply is claimed by its request id (``_tree_document_rids`` plus the refresh generation), and the
tree is repainted through the coalescing ``_schedule_tree_render`` - a background refresh must never
steal a query, flip the results view away from an in-flight search, or rebuild the tree once per
reply.
"""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QTimer
from PySide6.QtGui import QBrush, QColor, QFont
from PySide6.QtWidgets import QListWidgetItem, QTreeWidgetItem

from knowledge_base.ui.constants import (
    ROLE_ID,
    ROLE_INDEX,
    ROLE_KIND,
    ROLE_TAG,
    SEARCH_MODES,
    _format_mtime,
)
from knowledge_base.ui.panels import fit_annotation_column

#: How many documents one tree query may return. The leaves are a navigation aid, not a replacement
#: for the middle list, so a very large category is capped rather than shipped whole.
TREE_DOCUMENT_LIMIT = 2000

#: How many categories get their documents in one refresh. Each is a light query, so this keeps a
#: library with hundreds of categories from turning one refresh into hundreds of requests.
TREE_DOCUMENT_COLLECTION_LIMIT = 40

#: The muted colour of the 也属于 annotation - the same tone theme.py uses for ``#subtitle``, so a
#: secondary fact reads as secondary instead of competing with the document title.
TREE_ANNOTATION_COLOR = "#6b7280"

#: Point size of the annotation. The 320 px column cannot hold a full category path at body size;
#: one step smaller keeps 「也属于 运维 / 故障恢复」 readable in it instead of eliding after 运维.
TREE_ANNOTATION_POINT = 8.0

#: How the annotation starts. The phrase is part of the UI contract the classification-tree test
#: asserts, so it lives here rather than being spelled inside the paint loop.
TREE_ANNOTATION_PREFIX = "也属于 "


class BrowseMixin:
    """Fills the navigation tree, the browsing list and the search results."""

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
        """Draw the one navigation tree: categories, tags, recent - with documents as leaves.

        Signals stay blocked while it is rebuilt. Re-selecting the same scope afterwards is not a
        user action: a background refresh re-renders this tree, and an unconditional scope change
        here used to wipe the search box and jump back to browsing mid-query.
        """
        current = self.tree.currentItem()
        previous_kind = str(current.data(0, ROLE_KIND) or "all") if current is not None else "all"
        if previous_kind == "tag":
            previous = current.data(0, ROLE_TAG)
        elif previous_kind in ("collection", "document"):
            previous = current.data(0, ROLE_ID)
        else:
            previous = None
        expanded = self._expanded_tree_keys()
        known = set(getattr(self, "_tree_known_keys", ()))

        self.tree.blockSignals(True)
        self.tree.clear()
        self._tree_document_index = {}
        self._tree_known_keys = set()

        rows = list(getattr(self, "_collections", []))
        by_parent: dict[int | None, list[dict]] = {}
        for row in rows:
            by_parent.setdefault(row.get("parent_id"), []).append(row)
        kinds = {int(row["id"]): str(row.get("kind") or "manual") for row in rows}
        names = {int(row["id"]): str(row.get("name") or "") for row in rows}
        direct_counts = {int(row["id"]): int(row.get("doc_count") or 0) for row in rows}

        def ordered(parent_id: int | None) -> list[dict]:
            return sorted(
                by_parent.get(parent_id, []),
                key=lambda item: (int(item.get("sort_order") or 0), str(item.get("name") or "")),
            )

        #: The category path every node sits on, so the annotation can say 运维 / 故障恢复 rather
        #: than a bare name that is ambiguous when two branches share a leaf name.
        paths: dict[int, list[str]] = {}

        def walk_paths(parent_id: int | None, ancestors: list[str]) -> None:
            for row in ordered(parent_id):
                collection_id = int(row["id"])
                paths[collection_id] = ancestors + [names.get(collection_id, "")]
                walk_paths(collection_id, paths[collection_id])

        walk_paths(None, [])

        #: Subtree totals, used only while a category's leaf list is still in flight. The SQL
        #: ``doc_count`` is *direct* membership, so the fallback sums it over the subtree.
        subtree_counts: dict[int, int] = {}

        def compute_subtree_counts(collection_id: int) -> int:
            total = direct_counts.get(collection_id, 0)
            for child in by_parent.get(collection_id, []):
                total += compute_subtree_counts(int(child["id"]))
            subtree_counts[collection_id] = total
            return total

        for row in by_parent.get(None, []):
            compute_subtree_counts(int(row["id"]))

        #: Documents filed directly under each category: subtree minus the children's subtrees.
        #: A category whose leaf list has not arrived yet is `None` (unknown), not empty, so a
        #: partially loaded tree never claims a category holds nothing.
        direct_documents: dict[int, list[dict] | None] = {}
        memberships: dict[int, list[tuple[list[str], int]]] = {}

        def collect_direct(parent_id: int | None) -> None:
            for row in ordered(parent_id):
                collection_id = int(row["id"])
                collect_direct(collection_id)
                cached = self._tree_documents.get(f"collection:{collection_id}")
                if cached is None:
                    direct_documents[collection_id] = None
                    continue
                descendants: set[int] = set()
                for child in by_parent.get(collection_id, []):
                    child_docs = self._tree_documents.get(f"collection:{int(child['id'])}")
                    if child_docs is None:
                        continue
                    descendants.update(int(document["id"]) for document in child_docs)
                chosen = [
                    document for document in cached if int(document["id"]) not in descendants
                ]
                direct_documents[collection_id] = chosen
                for document in chosen:
                    memberships.setdefault(int(document["id"]), []).append(
                        (paths.get(collection_id, [names.get(collection_id, "")]), collection_id)
                    )

        collect_direct(None)

        all_documents = self._tree_documents.get("all")
        # The statistics line and this label are the same number, so they come from the same
        # reply while it is available; the leaf list is only a fallback (and is capped).
        total_documents = int(getattr(self, "_stats", {}).get("documents") or 0) or len(
            all_documents or []
        )

        def subtree_count(collection_id: int) -> int:
            cached = self._tree_documents.get(f"collection:{collection_id}")
            if cached is not None:
                return len(cached)
            return subtree_counts.get(collection_id, direct_counts.get(collection_id, 0))

        def want_expanded(key: tuple, default: bool) -> bool:
            """Keep what the user had open; use the default only for a node that is new."""
            if key in expanded:
                return True
            if key in known:
                return False
            return default

        def membership_note(document_id: int, collection_id: int) -> str:
            """The other *filing* categories of a document, as the muted 也属于 annotation.

            Source collections are skipped: a file's source folder is how it got here, and every
            imported document belongs to one, so annotating it would put 也属于 on every row. The
            annotation names the filing decisions the user made (or accepted from the agent).
            """
            others: list[str] = []
            for path, other_id in memberships.get(document_id, []):
                if other_id == collection_id or kinds.get(other_id) == "source":
                    continue
                label = " / ".join(part for part in path if part)
                if label and label not in others:
                    others.append(label)
            if not others:
                return ""
            return TREE_ANNOTATION_PREFIX + "、".join(others)

        def document_tooltip(document: dict, collection_id: int | None) -> str:
            lines = [str(document.get("rel_path") or "")]
            tags = document.get("tags") or []
            if tags:
                lines.append("标签：" + "、".join(f"#{tag}" for tag in tags))
            places: list[str] = []
            for path, _other_id in memberships.get(int(document["id"]), []):
                label = " / ".join(part for part in path if part)
                if label and label not in places:
                    places.append(label)
            if places:
                lines.append("归类：" + " · ".join(places))
            if collection_id is not None and kinds.get(collection_id) == "source":
                lines.append("来源目录自动归档；拖到某个分类可同时归入该分类。")
            return "\n".join(line for line in lines if line)

        annotation_font = QFont(self.tree.font())
        annotation_font.setPointSizeF(TREE_ANNOTATION_POINT)

        def add_document(parent: QTreeWidgetItem, document: dict, collection_id: int | None) -> None:
            document_id = int(document["id"])
            item = QTreeWidgetItem([self._tree_document_label(document), ""])
            item.setData(0, ROLE_KIND, "document")
            item.setData(0, ROLE_ID, document_id)
            note = membership_note(document_id, collection_id) if collection_id is not None else ""
            if note:
                # The whole note stays in the item: the 112 px column only decides where Qt
                # elides it, and the tooltip repeats it for a hover. Clipping the text itself
                # would hide the second category from anything that reads the model (tests,
                # accessibility, copy).
                item.setText(1, note)
                item.setForeground(1, QBrush(QColor(TREE_ANNOTATION_COLOR)))
                item.setFont(1, annotation_font)
            item.setToolTip(0, document_tooltip(document, collection_id))
            item.setToolTip(1, note or item.text(1))
            parent.addChild(item)
            self._tree_document_index.setdefault(document_id, document)

        def add_document_leaves(parent: QTreeWidgetItem, documents: list[dict], collection_id: int) -> None:
            for document in sorted(documents, key=self._tree_document_label):
                add_document(parent, document, collection_id)

        def add_children(parent_item: QTreeWidgetItem, parent_id: int | None) -> None:
            for row in ordered(parent_id):
                collection_id = int(row["id"])
                seeds = self._seed_counts.get(collection_id, 0)
                has_description = bool(self._description_counts.get(collection_id, 0))
                label = f'{row["name"]}  ({subtree_count(collection_id)})'
                if seeds:
                    label += f" · 种子{seeds}"
                if has_description:
                    # A description is not a seed but it is prototype text; the tree says it exists
                    # so "why did this category get suggestions with no seeds?" has an answer.
                    label += " · 说明"
                if row.get("kind") == "source":
                    label = f"📂 {label}"
                node = QTreeWidgetItem([label, ""])
                node.setData(0, ROLE_KIND, "collection")
                node.setData(0, ROLE_ID, row["id"])
                node.setToolTip(0, " / ".join(paths.get(collection_id, [names.get(collection_id, "")])))
                parent_item.addChild(node)

                add_children(node, collection_id)
                filed = direct_documents.get(collection_id)
                if filed:
                    add_document_leaves(node, filed, collection_id)

                # A category that holds subcategories opens to show the hierarchy; one whose only
                # children are documents stays folded, so the tree reads as an outline with the
                # documents one click away rather than a wall of filenames.
                key = ("collection", collection_id)
                node.setExpanded(want_expanded(key, bool(by_parent.get(collection_id))))
                self._tree_known_keys.add(key)

        all_item = QTreeWidgetItem([f"全部文档  ({total_documents})", ""])
        all_item.setData(0, ROLE_KIND, "all")
        all_item.setData(0, ROLE_ID, None)
        all_item.setToolTip(0, "整库视图：下面的分类是文档的归档位置。选中它显示全部文档。")
        self.tree.addTopLevelItem(all_item)
        add_children(all_item, None)
        all_item.setExpanded(want_expanded(("all", None), True))
        self._tree_known_keys.add(("all", None))

        # Automatic views: the same tree on two more axes. Tags are derived from the documents the
        # library query already returned, so the second axis costs no extra request.
        tags = list(getattr(self, "_tags", []))
        if tags:
            tag_root = QTreeWidgetItem([f"🏷 标签  ({len(tags)})", ""])
            tag_root.setData(0, ROLE_KIND, "tag_root")
            tag_root.setData(0, ROLE_ID, None)
            tag_root.setToolTip(0, "第二根轴：按文档的标签浏览。点标签筛选中间列表，展开可看具体文档。")
            self.tree.addTopLevelItem(tag_root)
            tagged: dict[str, list[dict]] = {}
            for document in all_documents or []:
                for tag in document.get("tags") or []:
                    tagged.setdefault(str(tag), []).append(document)
            for entry in tags:
                tag = str(entry.get("tag") or "")
                node = QTreeWidgetItem([f"#{tag}  ({entry['count']})", ""])
                node.setData(0, ROLE_KIND, "tag")
                node.setData(0, ROLE_TAG, tag)
                node.setToolTip(0, f"标签 #{tag}：{entry['count']} 篇文档。")
                tag_root.addChild(node)
                for document in sorted(tagged.get(tag, []), key=self._tree_document_label):
                    add_document(node, document, None)
                key = ("tag", tag)
                # A tag's documents are its content, but a library with 30 tags would be all leaves
                # if every tag opened; the tag list stays readable and one click reveals the files.
                node.setExpanded(want_expanded(key, False))
                self._tree_known_keys.add(key)
            tag_root.setExpanded(want_expanded(("tag_root", None), True))
            self._tree_known_keys.add(("tag_root", None))

        recent_documents = list(getattr(self, "_recent", []))
        recent = QTreeWidgetItem([f"🕘 最近查看  ({len(recent_documents)})", ""])
        recent.setData(0, ROLE_KIND, "recent")
        recent.setData(0, ROLE_ID, None)
        recent.setToolTip(0, "按打开时间排序的文档；点文档直接阅读。")
        self.tree.addTopLevelItem(recent)
        for document in recent_documents:
            add_document(recent, document, None)
        recent.setExpanded(want_expanded(("recent", None), True))
        self._tree_known_keys.add(("recent", None))

        # The annotation column is sized from these rows: no note anywhere means the title gets
        # the whole panel (the screenshot's 150 px cap was reserved for an empty column).
        fit_annotation_column(self.tree)

        moved = self._select_scope(previous, previous_kind)
        landed = self.tree.currentItem()
        landed_kind = str(landed.data(0, ROLE_KIND) or "all") if landed is not None else "all"
        # A restored document selection is the reading pane's business, not a scope change: asking
        # for it again here would re-read the file on every background repaint.
        if moved and landed_kind != "document":
            self._apply_scope_from_tree()
        self.tree.blockSignals(False)

    # --------------------------------------------------------- navigation tree leaves

    @staticmethod
    def _tree_document_label(document: dict) -> str:
        title = str(document.get("title") or "").strip()
        if title:
            return title
        rel_path = str(document.get("rel_path") or "")
        return Path(rel_path).stem if rel_path else "(无标题)"

    def _expanded_tree_keys(self) -> set[tuple]:
        """Which nodes are open right now, so a background repaint does not fold the user's work."""
        keys: set[tuple] = set()

        def walk(item: QTreeWidgetItem) -> None:
            kind = str(item.data(0, ROLE_KIND) or "")
            if item.isExpanded():
                if kind == "collection":
                    keys.add(("collection", item.data(0, ROLE_ID)))
                elif kind == "tag":
                    keys.add(("tag", item.data(0, ROLE_TAG)))
                elif kind in ("all", "tag_root", "recent"):
                    keys.add((kind, None))
            for index in range(item.childCount()):
                walk(item.child(index))

        for index in range(self.tree.topLevelItemCount()):
            walk(self.tree.topLevelItem(index))
        return keys

    # ----------------------------------------------------- fetching the tree's leaves

    def _refresh_tree_documents(self) -> None:
        """Drop every cached leaf list and ask for them again.

        Called from ``refresh_all``, which is the one place every background change funnels
        through. ``_tree_generation`` is this family's rid guard: a reply whose request predates
        this call is dropped by :meth:`_finish_tree_documents` even though its rid is still in the
        table, so a slow answer cannot repaint yesterday's leaves under today's counts.
        """
        self._tree_generation = int(getattr(self, "_tree_generation", 0)) + 1
        self._tree_documents.clear()
        self._tree_documents_loaded.clear()
        self._tree_docs_pending.clear()
        self._tree_document_rids.clear()
        self._request_tree_document("all")

    def _request_tree_collection_documents(self) -> None:
        """Ask for the leaves of every category that can hold documents, once per refresh.

        Driven by the ``list_collections`` reply rather than by ``refresh_all``: categories are not
        known until that reply lands, and a document filed into a category added a second ago must
        appear without waiting for the next F5.
        """
        for scope in self._tree_collection_scopes():
            self._request_tree_document(scope)

    def _tree_collection_scopes(self) -> list[str]:
        rows = list(getattr(self, "_collections", []))
        if not rows:
            return []
        counts = {int(row["id"]): int(row.get("doc_count") or 0) for row in rows}
        children: dict[int | None, list[dict]] = {}
        for row in rows:
            children.setdefault(row.get("parent_id"), []).append(row)
        totals: dict[int, int] = {}

        def total(collection_id: int) -> int:
            value = counts.get(collection_id, 0)
            for child in children.get(collection_id, []):
                value += total(int(child["id"]))
            totals[collection_id] = value
            return value

        for row in children.get(None, []):
            total(int(row["id"]))
        scopes = [f"collection:{item}" for item, count in totals.items() if count > 0]
        return scopes[:TREE_DOCUMENT_COLLECTION_LIMIT]

    def _request_tree_document(self, scope: str) -> None:
        if scope in self._tree_documents_loaded or scope in self._tree_docs_pending:
            return
        self._tree_docs_pending.add(scope)
        if scope == "all":
            rid = self._submit("tree_documents", "browse_documents", limit=TREE_DOCUMENT_LIMIT)
        else:
            rid = self._submit(
                "tree_documents",
                "browse_documents",
                collection_id=int(scope.split(":", 1)[1]),
                limit=TREE_DOCUMENT_LIMIT,
            )
        self._tree_document_rids[rid] = (scope, int(getattr(self, "_tree_generation", 0)))

    def _finish_tree_documents(self, _purpose: str, rid: int, data: object) -> None:
        """One category's (or the library's) leaf list arrived: cache it, repaint once."""
        entry = self._tree_document_rids.pop(rid, None)
        if entry is None:
            return
        scope, generation = entry
        if generation != int(getattr(self, "_tree_generation", 0)):
            return
        self._tree_docs_pending.discard(scope)
        payload = data if isinstance(data, dict) else {}
        self._tree_documents[scope] = list(payload.get("documents") or [])
        self._tree_documents_loaded.add(scope)
        # The coalescing render, not a direct call: several of these land close together and one
        # rebuild per event-loop turn is exactly what it exists to provide.
        self._schedule_tree_render()

    def _forget_tree_document_request(self, rid: int) -> None:
        """A leaf request failed: stop waiting for it. The node keeps its count; the next refresh
        asks again, and a failed background query is not a user-facing error."""
        entry = self._tree_document_rids.pop(rid, None)
        if entry is not None:
            self._tree_docs_pending.discard(entry[0])

    # ------------------------------------------------------------------------ selection

    def _find_scope_item(self, ident: object, kind: str) -> QTreeWidgetItem | None:
        """The tree item for a scope, at any depth.

        Deep nesting is the normal shape now (运维 / 变更管理 / 网络变更), so this walks the whole
        tree instead of the two levels the flat tree needed. Tag nodes are matched by their tag and
        documents by their id: matching merely "the first node of this kind" would silently move a
        background refresh's selection to a different tag and, with it, clear the search box.
        """
        pending = [self.tree.topLevelItem(index) for index in range(self.tree.topLevelItemCount())]
        while pending:
            item = pending.pop(0)
            item_kind = str(item.data(0, ROLE_KIND) or "")
            if kind == "tag":
                if item_kind == "tag" and item.data(0, ROLE_TAG) == ident:
                    return item
            elif kind in ("collection", "document"):
                if item_kind == kind and item.data(0, ROLE_ID) == ident:
                    return item
            elif item_kind == kind:
                return item
            pending.extend(item.child(index) for index in range(item.childCount()))
        return None

    def _select_scope(self, collection_id: int | None, kind: str = "all") -> bool:
        """Point the tree at a node. Signals stay blocked; returns True when it moved."""
        self.tree.blockSignals(True)
        item = self._find_scope_item(collection_id, kind)
        moved = False
        if item is None and self.tree.topLevelItemCount():
            item = self.tree.topLevelItem(0)
        if item is not None:
            if self.tree.currentItem() is not item:
                moved = True
            self.tree.setCurrentItem(item)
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
        if kind == "document":
            # A document leaf is a reading action. The browse scope deliberately stays where it
            # was, so previewing from the tree never rewrites the filter the user set.
            self._preview_tree_document(item)
            return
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

    def _preview_tree_document(self, item: QTreeWidgetItem) -> None:
        """Open a document leaf in the reading pane, exactly like a row of the middle list."""
        document = self._tree_document_index.get(int(item.data(0, ROLE_ID) or 0))
        if not document:
            return
        self._current_document = document
        self._active_source = "tree"
        self._submit("view", "mark_viewed", document_id=document["id"])
        self._submit("read_file", "read_file", path=document["abs_path"])
        self._submit("document_facets", "document_facets", document_id=document["id"])

    def _clear_scope(self) -> None:
        self._scope_kind = "all"
        self._scope_id = None
        self._scope_tag = None
        self._scope_name = "全部文档"
        self._render_scope_chip()
        self._select_scope(None, "all")
        # ``_select_scope`` blocks signals so the programmatic move is not read as a click; here the
        # scope is already written, so unblock before the next real click needs the signal.
        self.tree.blockSignals(False)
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

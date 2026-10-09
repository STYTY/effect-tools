"""The 知识树 view: the library as knowledge topics, categories, or per-document outlines.

Why this is a rendered Markdown outline rather than a new QTreeWidget
--------------------------------------------------------------------
The left column is already a tree of collections; a second interactive tree there would compete
with it. The reading pane, on the other hand, already renders Markdown through the same pipeline the
documents use, so the tree shown there is searchable with Ctrl+F, copyable, and printable - and,
unlike a custom widget, it can be asserted against in a test without a live GUI.

The five shapes, in the order the menu offers them:

* **按知识主题（全库）** - dimension → value (most-shared first) → the documents carrying it. This
  is the only shape that treats a set of documents as one body of knowledge: a value found in
  twelve documents is one node, not twelve scattered under twelve files.
* **按归档分类** - collection → document → dimension → value, aligned with the left-hand tree.
* **按标题层级** - source → document → H1/H2/H3.
* **按目录结构** - source → the directories the files live in.
* **按梳理结果** - source → document → dimension → value (the per-document analysis view).

The first two are library-wide; the last three are per-document. That split is the part users found
missing, so the menu leads with it.
"""

from __future__ import annotations

from knowledge_base.render import markdown_to_html

#: How deep an outline is drawn before it is summarised. A 2000-page manual must not turn the
#: reading pane into a single page of nested bullets.
MAX_DEPTH = 6
#: How many siblings are drawn per level in the rendered outline.
MAX_CHILDREN_PER_LEVEL = 60
#: The most facets shown for one dimension before the rest are summarised.
MAX_FACET_VALUES = 40
#: How many documents are listed under one library-wide value before the rest are summarised.
MAX_VALUE_DOCUMENTS = 30

#: ``(mode, menu label)`` in menu order. Library-wide shapes first, because they are the ones that
#: make the feature different from a file outline.
MODE_LABELS: tuple[tuple[str, str], ...] = (
    ("topics", "按知识主题（全库）"),
    ("collections", "按归档分类"),
    ("headings", "按标题层级"),
    ("folders", "按目录结构"),
    ("analysis", "按梳理结果"),
)

#: Which shapes describe the whole library rather than one document. The menu uses this to group
#: itself, and the hint line uses it to explain what the reader is looking at.
LIBRARY_WIDE = ("topics", "collections")

MODE_HINTS = {
    "topics": "整库聚合：每个维度下按「命中篇数」排序，展开即可看到是哪几篇文档。"
              "同一主题横跨多篇时只会出现一次。",
    "collections": "按左栏的分类组织，用来回答「这个分类里积累了哪些知识」。",
    "headings": "每篇文档的 H1/H2/H3 大纲，点条目可在左侧文档列表里打开对应文件。",
    "folders": "文档在磁盘上的目录归属，用来确认「这条内容从哪来」。",
    "analysis": "每篇文档各自抽取出的维度与取值（含分数）。若这里是空的，说明还没跑过「智能梳理」。",
}


def render_tree(result: dict) -> str:
    """Render a ``knowledge_tree`` reply as Markdown.

    Empty is explained rather than silent: an analysis tree with no facets says which button
    produces them, because "nothing here" and "this is broken" look identical otherwise.
    """
    if not result:
        return "# 知识树\n\n后端没有返回内容。\n"
    if result.get("cancelled"):
        return "# 知识树\n\n已取消。\n"

    mode = str(result.get("mode") or "topics")
    label = str(result.get("mode_label") or dict(MODE_LABELS).get(mode, mode))
    root = result.get("root") or {}
    documents = int(result.get("documents") or 0)
    nodes = int(result.get("nodes") or 0)

    lines = [
        f"# 知识树 · {label}",
        "",
        f"> {MODE_HINTS.get(mode, '')}",
        "",
    ]
    values = result.get("values")
    if values is not None:
        lines.append(f"**{documents}** 篇文档 · **{values}** 个主题取值 · **{nodes}** 个节点")
    else:
        lines.append(f"**{documents}** 篇文档 · **{nodes}** 个节点")
    hidden = int(result.get("hidden_singletons") or 0)
    if hidden:
        lines.append("")
        lines.append(f"> 另有 **{hidden}** 个取值只命中 1 篇文档，已折叠（只命中一篇时不构成「主题」）。")
    lines.append("")

    children = root.get("children") or []
    if not children or documents == 0:
        lines += _empty_state(mode)
        return "\n".join(lines)

    for source in children:
        heading = source.get("label") or "未归属"
        count = source.get("count", 0)
        unit = "篇" if mode == "collections" else "项"
        lines.append(f"## {heading}  ·  {count} {unit}")
        lines.append("")
        for child in source.get("children") or []:
            # Dispatch on the node's own kind rather than on the mode: the two library-wide shapes
            # put different things at this level (a value vs. a document), and rendering a document
            # through the value branch printed "5 篇" for a document with 5 chunks.
            if child.get("kind") == "document":
                _render_document(lines, child, mode)
            else:
                _render_value(lines, child, mode)
        lines.append("")

    return "\n".join(lines)


def _empty_state(mode: str) -> list[str]:
    """What to say when there is nothing - naming the action that fills it."""
    if mode == "topics":
        return [
            "还没有可聚合的主题取值。",
            "",
            "- 如果库是空的：点工具栏 **添加文件夹** 导入一个含 Markdown 的目录。",
            "- 如果库里有文档但这里是空的：先在工具栏点 **智能梳理**，主题取值来自它的抽取结果。",
            "",
        ]
    if mode == "collections":
        return [
            "还没有归类到任何分类的文档。",
            "",
            "- 导入文档会自动创建以目录名命名的分类。",
            "- 也可以把文档拖到左栏的分类上手动归类。",
            "",
        ]
    return [
        "还没有可展示的内容。",
        "",
        "- 如果库是空的：点工具栏 **添加文件夹** 导入一个含 Markdown 的目录。",
        "- 如果是「按梳理结果」为空：先在工具栏点 **智能梳理**，它才会抽取维度与取值。",
        "",
    ]


def _render_value(lines: list[str], node: dict, mode: str) -> None:
    """One library-wide node: the value, how many documents carry it, then those documents."""
    label = str(node.get("label") or "").strip()
    if not label:
        return
    docs = int(node.get("count") or 0)
    score = node.get("score")
    score_text = f"  ·  最高分 {score}" if score is not None else ""
    lines.append(f"- **{label}** —— {docs} 篇{score_text}")
    leaves = node.get("children") or []
    for leaf in leaves[:MAX_VALUE_DOCUMENTS]:
        lines.append(f"  - {leaf.get('label')}")
    if len(leaves) > MAX_VALUE_DOCUMENTS:
        lines.append(f"  - …还有 {len(leaves) - MAX_VALUE_DOCUMENTS} 篇")


def _render_document(lines: list[str], document: dict, mode: str) -> None:
    title = document.get("label") or "(无标题)"
    count = document.get("count", 0)
    suffix = f"  ·  {count} 块" if mode != "analysis" else ""
    lines.append(f"### {title}{suffix}")
    lines.append("")
    _render_children(lines, document.get("children") or [], mode, depth=0)
    lines.append("")


def _render_children(lines: list[str], nodes: list[dict], mode: str, depth: int) -> None:
    if not nodes:
        # Only the document level (depth 0) has "nothing was extracted". A leaf further down is
        # simply a leaf - saying "this document has no results" under every facet value was the
        # bug this guard fixes.
        if mode == "analysis" and depth == 0:
            lines.append("- 这篇文档还没有抽取结果（点「智能梳理」）。")
            lines.append("")
        return
    if depth >= MAX_DEPTH:
        lines.append(f"- …（更深层级已折叠，共 {len(nodes)} 项）")
        return

    shown = nodes[:MAX_CHILDREN_PER_LEVEL]
    indent = "  " * depth
    for node in shown:
        label = str(node.get("label") or "").strip()
        if not label:
            continue
        kind = node.get("kind")
        if kind == "facet":
            score = node.get("score")
            score_text = f"（{score}）" if score is not None else ""
            lines.append(f"{indent}- {label}{score_text}")
        elif kind == "dimension":
            lines.append(f"{indent}- **{label}** —— {node.get('count', 0)} 项")
        else:
            lines.append(f"{indent}- {label}")
        _render_children(lines, node.get("children") or [], mode, depth + 1)
    if len(nodes) > len(shown):
        lines.append(f"{indent}- …（还有 {len(nodes) - len(shown)} 项未显示）")


class KnowledgeTreeMixin:
    """Submits the tree request and paints the reply into the reading pane.

    Mixed into :class:`~knowledge_base.ui.window.KnowledgeBaseWindow`; the window supplies
    ``_submit``, ``preview``, ``result_hint`` and status reporting.
    """

    _tree_mode: str = "topics"
    _tree_rid: int | None = None

    def show_knowledge_tree(self, mode: str | None = None) -> None:
        """Ask for the tree in ``mode`` (default: the last one used) and show it."""
        if mode:
            self._tree_mode = mode if mode in dict(MODE_LABELS) else "topics"
        self._tree_rid = self._submit("knowledge_tree", "knowledge_tree", mode=self._tree_mode)
        label = dict(MODE_LABELS).get(self._tree_mode, self._tree_mode)
        self.statusBar().showMessage(f"正在生成知识树（{label}）…", 4000)
        hint = getattr(self, "result_hint", None)
        if hint is not None:
            hint.setText(f"知识树 · {label} · {MODE_HINTS.get(self._tree_mode, '')}")
        self._sync_tree_button()

    def _tree_menu(self):
        """The mode menu, built once. A menu rather than a cycle button: with five shapes, cycling
        means reading the label after every click to find the one you wanted."""
        from PySide6.QtGui import QAction
        from PySide6.QtWidgets import QMenu

        menu = QMenu(self)
        for index, (mode, label) in enumerate(MODE_LABELS):
            action = QAction(label, menu)
            action.setCheckable(True)
            action.setChecked(mode == self._tree_mode)
            if index == len(LIBRARY_WIDE) - 1:
                # A separator after the library-wide group: the split is the whole point.
                menu.addSeparator()
            action.triggered.connect(lambda _checked=False, target=mode: self.show_knowledge_tree(target))
            menu.addAction(action)
        self._tree_menu_ref = menu
        return menu

    def _show_tree_menu(self) -> None:
        button = getattr(self, "tree_button", None)
        if button is None:
            return
        menu = self._tree_menu()
        menu.exec(button.mapToGlobal(button.rect().bottomLeft()))

    def _sync_tree_button(self) -> None:
        """Keep the button's label equal to the active mode, so it always says where you are."""
        button = getattr(self, "tree_button", None)
        if button is not None:
            label = dict(MODE_LABELS).get(self._tree_mode, self._tree_mode)
            button.setText(f"知识树：{label}")

    def _finish_knowledge_tree(self, purpose: str, rid: int, data: object) -> None:
        if rid != self._tree_rid:
            return
        self._tree_rid = None
        markdown = render_tree(data if isinstance(data, dict) else {})
        self.preview.setHtml(markdown_to_html(markdown))
        # The pane now describes the tree, not a document: clear the "current document" so a later
        # 大纲 or 复制代码 action cannot act on a stale selection.
        if hasattr(self, "_current_document"):
            self._current_document = None
        if hasattr(self, "_preview_source"):
            self._preview_source = markdown
        self.statusBar().showMessage("知识树已更新。", 4000)

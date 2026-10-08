"""The 知识树 view: the library as headings, as folders, or as what 智能梳理 extracted.

Why this is a rendered Markdown outline rather than a new QTreeWidget
--------------------------------------------------------------------
The left column is already a tree of collections; adding a second interactive tree there would
compete with it. The reading pane, on the other hand, already renders Markdown through the same
pipeline the documents use, so the tree shown there is searchable with Ctrl+F, copyable, and
printable - and, unlike a custom widget, it can be asserted against in a test without a live GUI.

The three modes answer three different questions:

* 按标题层级 - "what does this document actually say?" (the H1/H2/H3 outline of every file)
* 按目录结构 - "where does this content live on disk?"
* 按梳理结果 - "what did 智能梳理 get out of it?" This is the one that makes an analysis run
  visible: every extracted dimension and value, with the score it was given.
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

MODE_LABELS: tuple[tuple[str, str], ...] = (
    ("headings", "按标题层级"),
    ("folders", "按目录结构"),
    ("analysis", "按梳理结果"),
)

MODE_HINTS = {
    "headings": "每篇文档的 H1/H2/H3 大纲，点条目可在左侧文档列表里打开对应文件。",
    "folders": "文档在磁盘上的目录归属，用来确认「这条内容从哪来」。",
    "analysis": "智能梳理抽取出的维度与取值（含分数）。若这里是空的，说明还没跑过「智能梳理」。",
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

    mode = str(result.get("mode") or "headings")
    label = str(result.get("mode_label") or MODE_LABELS[0][1])
    root = result.get("root") or {}
    documents = int(result.get("documents") or 0)
    nodes = int(result.get("nodes") or 0)

    lines = [
        f"# 知识树 · {label}",
        "",
        f"> {MODE_HINTS.get(mode, '')}",
        "",
        f"**{documents}** 篇文档 · **{nodes}** 个节点",
        "",
    ]

    children = root.get("children") or []
    if not children or documents == 0:
        lines += [
            "还没有可展示的内容。",
            "",
            "- 如果库是空的：点工具栏 **添加文件夹** 导入一个含 Markdown 的目录。",
            "- 如果是「按梳理结果」为空：先在工具栏点 **智能梳理**，它才会抽取维度与取值。",
            "",
        ]
        return "\n".join(lines)

    for source in children:
        lines.append(f"## {source.get('label') or '未归属来源'}  ·  {source.get('count', 0)} 篇")
        lines.append("")
        for document in source.get("children") or []:
            _render_document(lines, document, mode)
        lines.append("")

    return "\n".join(lines)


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
        if mode == "analysis":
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
        if mode == "analysis" and node.get("kind") == "facet":
            score = node.get("score")
            score_text = f"（{score}）" if score is not None else ""
            lines.append(f"{indent}- {label}{score_text}")
        elif node.get("kind") == "dimension":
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

    _tree_mode: str = "headings"
    _tree_rid: int | None = None

    def show_knowledge_tree(self, mode: str | None = None) -> None:
        """Ask for the tree in ``mode`` (default: the last one used) and show it."""
        if mode:
            self._tree_mode = mode if mode in dict(MODE_LABELS) else "headings"
        self._tree_rid = self._submit("knowledge_tree", "knowledge_tree", mode=self._tree_mode)
        label = dict(MODE_LABELS).get(self._tree_mode, self._tree_mode)
        self.statusBar().showMessage(f"正在生成知识树（{label}）…", 4000)
        hint = getattr(self, "result_hint", None)
        if hint is not None:
            hint.setText(f"知识树 · {label} · {MODE_HINTS.get(self._tree_mode, '')}")

    def _cycle_knowledge_tree(self) -> None:
        """Walk 标题层级 → 目录结构 → 梳理结果 → 标题层级, and show the view that comes up.

        The button's own label is what tells the user which view they landed in, so it is updated
        here rather than by a separate refresh path.
        """
        order = [mode for mode, _label in MODE_LABELS]
        try:
            index = order.index(self._tree_mode)
        except ValueError:
            index = -1
        self.show_knowledge_tree(order[(index + 1) % len(order)])
        button = getattr(self, "tree_button", None)
        if button is not None:
            button.setText(f"知识树：{dict(MODE_LABELS)[self._tree_mode]}")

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

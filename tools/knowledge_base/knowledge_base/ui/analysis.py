"""Reporting what the analysis produced.

The work happens in the backend (``knowledge_base.ops.analysis``); this module turns its answers
into something on screen: the facet line under the preview, the agent-queue line in settings, and
the 「智能梳理」 command itself.

The completion report is worded around one failure mode in particular: an analysis that produces
**zero** filing suggestions is not necessarily a broken feature - it is the expected outcome when no
category has seed examples yet, or when only one category has them. The backend already names the
reason in ``method`` (``no-seeds`` / ``no-model`` / ``needs-2-collections``); the report quotes it
and says what to do about it, instead of leaving the user with a bare "0 条".
"""

from __future__ import annotations

#: What each analysis ``method`` means for the suggestion count, and what the user can do next.
#: Quoting the backend's own values (rather than re-deriving them here) is what keeps this text
#: from guessing: the op returns exactly these strings.
METHOD_NOTES = {
    "no-seeds": (
        "没有生成归档建议：还没有任何分类填写「种子文本」。\n"
        "归档建议 = 文档与种子示例的相似度，没有种子就没有参照物。\n"
        "在分类上点右键 →「添加种子文本…」，每类写 2–5 条，再点一次「智能梳理」。"
    ),
    "no-model": "没有生成归档建议：语义模型尚未加载，点右上角模型胶囊一键加载后重试。",
    "needs-2-collections": (
        "没有生成归档建议：只有 1 个分类有种子，至少要 2 个分类才能比较归属。\n"
        "给另一个分类也点右键 →「添加种子文本…」，再点一次「智能梳理」。"
    ),
    #: Not a failure: every document was scored but none beat the runner-up by enough. Recorded
    #: as its own method so the report can say so instead of leaving a bare zero.
    "no-confidence": (
        "置信度不足，未给出建议。\n"
        "每篇文档的最高分与第二名太接近（小于最小分差），此时猜一个分类只会是错的那个，"
        "所以宁可不说。\n"
        "可以给分类补充更具体、彼此区分度更高的种子文本，或换用与语料同语言的模型后重试。"
    ),
}

#: Wording required when the classifier abstains, so the UI and the tests agree on it.
ABSTAIN_MESSAGE = "置信度不足，未给出建议"


class AnalysisMixin:
    """Starts an analysis run and displays its extraction results."""

    # ------------------------------------------------------------- analysis

    def run_analyze(self) -> None:
        """Extract facets for new/changed chunks and refresh the filing suggestions."""
        self.run_heavy("analyze", collection_id=self._scope_id, use_agent=True)

    def analyze_report(self, data: dict) -> str:
        """The report text for one analysis reply, including the "why zero" explanation."""
        suggestions = int(data.get("suggestions") or 0)
        method = str(data.get("method") or "")
        lines = [
            f"扫描 {data.get('scanned_documents')} 篇 · 处理 {data.get('chunks')} 个文本块"
            f"（跳过 {data.get('skipped_chunks')} 个未变化）",
            f"抽取 {data.get('facets')} 条（关键词 {data.get('keywords')}）",
            f"归档建议 {suggestions} 条（方法 {method}）",
        ]
        # The classifier's own confidence, so a small number of suggestions is legible: how many
        # documents it judged, how many it refused, and at what gap it refuses.
        abstained = int(data.get("filing_abstained") or 0)
        scored = int(data.get("filing_scored") or 0)
        if scored:
            detail = f"  归档判定 {scored} 篇"
            if abstained:
                detail += f"，其中 {abstained} 篇{ABSTAIN_MESSAGE}"
            margin = data.get("min_margin")
            if margin is not None:
                detail += f"（最小分差 {float(margin):.4f}）"
            lines.append(detail)
        if not suggestions:
            if abstained:
                # An honest refusal is not the same as "nothing ran"; say which one happened.
                lines.append(METHOD_NOTES["no-confidence"])
            else:
                note = METHOD_NOTES.get(method)
                if note is None:
                    note = (
                        "没有生成归档建议：请确认至少两个分类都写过种子文本，或模型已加载，"
                        "再点一次「智能梳理」。"
                    )
                    if data.get("seeded"):
                        note += f"（本次参与比较的分类：{data.get('seeded')} 个）"
                lines.append(note)
        if data.get("agent"):
            lines.append(str(data["agent"]))
        lines.append(f"耗时 {data.get('seconds')}s")
        return "\n".join(lines)

    def _render_queue(self, payload: dict) -> None:
        """Show the agent task queue in the settings dialog.

        The label lives on the *dialog*, and the window happens to carry an attribute of the same
        name, so the guard has to look at the dialog explicitly: ``getattr(self, "queue_value")``
        passed on the window and this method then updated a label nobody could see, leaving the
        dialog showing its "查询中…"/"-" placeholder forever.
        """
        dialog = getattr(self, "settings_dialog", None)
        label = getattr(dialog, "queue_value", None)
        if label is None:
            return
        pending = int(payload.get("pending_count") or 0)
        ready = int(payload.get("ready_count") or 0)
        root = str(payload.get("root") or "")
        # Remember the effective path: 「打开文件夹」 has to open where the tasks actually are, and
        # the user should be able to see whether a stored path is overriding the environment.
        if getattr(dialog, "_queue_path", None) is not None:
            dialog._queue_path = root
        configured = payload.get("configured")
        origin = ""
        if configured is not None:
            origin = "（已自定义）" if str(configured).strip() else "（默认位置）"
        label.setText(
            f"{root}{origin}\n待处理 {pending} 个任务，其中 {ready} 个已写好结果"
            + ("" if ready else "（把结果写到任务的 out/result.json 后点「吸收智能体结果」）")
        )

    def _render_facets(self, payload: dict) -> None:
        """Show the selected document's extracted facets under the preview."""
        grouped: dict[str, list[str]] = {}
        for facet in (payload or {}).get("facets") or []:
            grouped.setdefault(facet["dimension"], []).append(facet["value"])
        if not grouped:
            self.facets_label.setText("")
            return
        parts = []
        for dimension in sorted(grouped, key=lambda name: (-len(grouped[name]), name))[:6]:
            values = "、".join(grouped[dimension][:4])
            parts.append(f"{dimension}: {values}")
        self.facets_label.setText("抽取维度 · " + "   |   ".join(parts))

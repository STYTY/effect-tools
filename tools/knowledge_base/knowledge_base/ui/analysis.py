"""Reporting what the analysis produced.

The work happens in the backend (``knowledge_base.ops.analysis``); this module turns its answers
into something on screen: the facet line under the preview, the agent-queue line in settings, and
the 「智能梳理」 command itself.
"""

from __future__ import annotations



class AnalysisMixin:
    """Starts an analysis run and displays its extraction results."""

    # ------------------------------------------------------------- analysis

    def run_analyze(self) -> None:
        """Extract facets for new/changed chunks and refresh the filing suggestions."""
        self.run_heavy("analyze", collection_id=self._scope_id, use_agent=True)

    def _render_queue(self, payload: dict) -> None:
        """Show the agent task queue in the settings dialog."""
        if getattr(self, "queue_value", None) is None:
            return
        pending = int(payload.get("pending_count") or 0)
        ready = int(payload.get("ready_count") or 0)
        self.queue_value.setText(
            f"{payload.get('root')}\n待处理 {pending} 个任务，其中 {ready} 个已写好结果"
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

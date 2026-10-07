"""Usability tests for the knowledge base window: the parts a new user meets first.

These are deliberately *not* end-to-end. The machine side is covered by the service tests and the
scripted verifications; what is checked here is the human side, and it is checked by reading the
same constants and data the widgets do:

* a fresh database shows a first-run panel instead of a blank window;
* a zero suggestion count is explained rather than shown bare;
* the review dialog pre-checks only the high-confidence rows, and a bulk accept asks first;
* the proposal dialog states the locking consequence in plain Chinese;
* every jargon control carries a tooltip;
* the help has a 名词解释 section that defines the terms, with an example like every other one.

The last point is enforced through ``help_module.SECTIONS`` so it cannot drift: the glossary is
help text, and help text is a deliverable in this project.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools" / "knowledge_base"))

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from knowledge_base import help as help_module  # noqa: E402
from knowledge_base.ui import panels  # noqa: E402
from knowledge_base.ui.constants import MODE_HELP, SEARCH_MODES  # noqa: E402
from knowledge_base.ui.suggestions import SuggestionsMixin  # noqa: E402
from PySide6.QtWidgets import QLabel, QPushButton, QWidget  # noqa: E402


def _qapp():
    from PySide6.QtWidgets import QApplication

    return QApplication.instance() or QApplication([])


class _DialogHost(QWidget, SuggestionsMixin):
    """The bare minimum of ``KnowledgeBaseWindow`` the suggestion dialog touches.

    ``SuggestionsMixin`` needs a parent widget, a status bar and ``run_heavy``; building a real
    window here would spawn a worker process for a dialog test, so the mixin is used directly on a
    plain widget - the same composition (mixin + widget) ``KnowledgeBaseWindow`` is built from.
    """

    def __init__(self, parent=None) -> None:
        # Explicit ``QWidget.__init__`` rather than ``super()``: this class is not a QObject
        # subclass defined in C++, so the bound-__init__ call is what Qt expects here.
        QWidget.__init__(self, parent)
        self._status = None
        self.heavy: list[tuple[str, dict]] = []
        self.suggestion_dialog = None
        self.suggestion_list = None
        self._suggestions: list[dict] = []
        # The two widgets ``_render_suggestions`` writes to besides the list: the toolbar button
        # (count + tooltip) and the inline "why zero" hint next to 智能梳理.
        self.suggestion_button = QPushButton("归档建议")
        self.suggestion_hint = QLabel("")

    # ---- the window surface the mixin uses -------------------------------------

    def statusBar(self):  # noqa: N802 - mirrors QMainWindow
        if self._status is None:
            from PySide6.QtWidgets import QStatusBar

            self._status = QStatusBar(self)
        return self._status

    def _submit(self, *_args, **_kwargs) -> int:
        return 0

    def run_heavy(self, op: str, **args) -> None:
        self.heavy.append((op, args))

    def run_light(self, *_args, **_kwargs) -> None:
        return None

    def _show_task_report(self, *_args, **_kwargs) -> None:
        return None


def _host_with_suggestions(rows: list[dict]) -> _DialogHost:
    """A host whose suggestion dialog is open and filled from a synthetic reply."""
    host = _DialogHost(None)
    host.open_suggestions()
    host._render_suggestions({"suggestions": rows})
    return host


def _row(index: int, score: float) -> dict:
    return {
        "id": index,
        "document_id": index,
        "collection_id": 1,
        "collection_name": "运维手册",
        "title": f"文档 {index:02d}",
        "rel_path": f"docs/doc-{index:02d}.md",
        "score": score,
        "method": "prototype",
    }


def _checked(host: _DialogHost) -> list[bool]:
    from PySide6.QtCore import Qt

    listing = host.suggestion_list
    return [
        listing.topLevelItem(i).checkState(0) == Qt.CheckState.Checked
        for i in range(listing.topLevelItemCount())
    ]


# ------------------------------------------------------------------ empty state


def test_fresh_database_shows_the_first_run_panel() -> None:
    """The empty state is a swappable page, and a zero-document stats reply selects it.

    Driving ``_render_empty_state`` (rather than the whole window) keeps this a fast test; the
    scripted verification runs the same path against a real backend and a real import.
    """
    pytest.importorskip("PySide6")
    _qapp()
    from knowledge_base.main import KnowledgeBaseWindow

    window = KnowledgeBaseWindow.__new__(KnowledgeBaseWindow)

    class _Panel:  # a stand-in for the results column's two pages
        def __init__(self) -> None:
            self.current = None

        def setCurrentWidget(self, widget) -> None:  # noqa: N802 - mirrors Qt
            self.current = widget

    window.results_stack = _Panel()
    window.empty_state = object()
    window.results_content = object()
    window._browse_seen = False
    window._browse_total = 0

    window._stats = {"documents": 0}
    window._render_empty_state()
    assert window.results_stack.current is window.empty_state, "no documents must show the panel"

    window._stats = {"documents": 12}
    window._render_empty_state()
    assert window.results_stack.current is window.results_content, "documents must hide the panel"

    # Back to empty (a purged or freshly switched database): the panel returns.
    window._stats = {"documents": 0}
    window._render_empty_state()
    assert window.results_stack.current is window.empty_state


def test_empty_state_falls_back_to_the_browse_reply() -> None:
    """Before the first stats reply, the browse reply decides - and only if one arrived."""
    pytest.importorskip("PySide6")
    _qapp()
    from knowledge_base.main import KnowledgeBaseWindow

    window = KnowledgeBaseWindow.__new__(KnowledgeBaseWindow)

    class _Panel:
        def __init__(self) -> None:
            self.current = "unchanged"

        def setCurrentWidget(self, widget) -> None:  # noqa: N802
            self.current = widget

    window.results_stack = _Panel()
    window.empty_state = object()
    window.results_content = object()
    window._stats = {}

    window._browse_seen = False
    window._browse_total = 0
    window._render_empty_state()
    assert window.results_stack.current == "unchanged", "no evidence yet: leave the page alone"

    window._browse_seen = True
    window._browse_total = 0
    window._render_empty_state()
    assert window.results_stack.current is window.empty_state

    window._browse_total = 3
    window._render_empty_state()
    assert window.results_stack.current is window.results_content


# ------------------------------------------------- zero suggestions are explained


def test_zero_suggestion_tooltip_names_both_causes_and_the_fix() -> None:
    text = panels.suggestion_tooltip(0)
    # Cause 1: no seeds, with the exact menu path that adds them.
    assert "种子" in text
    assert "右键分类" in text and "添加种子文本" in text
    # Cause 2: never analysed.
    assert "智能梳理" in text
    assert "0" not in text.replace("2–5", ""), "the tooltip should explain, not restate the count"


def test_nonzero_suggestion_tooltip_still_explains_itself() -> None:
    text = panels.suggestion_tooltip(7)
    assert "7" in text
    assert "建议" in text


def test_analysis_report_explains_the_no_seeds_method() -> None:
    """The completion report must say why there are no suggestions, not just show 0."""
    from knowledge_base.ui.analysis import METHOD_NOTES, AnalysisMixin

    report = AnalysisMixin.analyze_report(
        None,
        {
            "scanned_documents": 60,
            "chunks": 120,
            "skipped_chunks": 0,
            "facets": 972,
            "keywords": 960,
            "suggestions": 0,
            "method": "no-seeds",
            "seconds": 1.2,
        },
    )
    assert "归档建议 0 条（方法 no-seeds）" in report
    assert "种子" in report and "右键" in report
    assert "添加种子文本" in report

    # Every method the backend can return has an explanation, and each names a next step.
    for method in ("no-seeds", "no-model", "needs-2-collections"):
        assert method in METHOD_NOTES
        assert METHOD_NOTES[method]

    assert "2 个分类" in METHOD_NOTES["needs-2-collections"]


def test_analysis_report_keeps_the_original_lines_when_suggestions_exist() -> None:
    from knowledge_base.ui.analysis import AnalysisMixin

    report = AnalysisMixin.analyze_report(
        None,
        {
            "scanned_documents": 60,
            "chunks": 120,
            "skipped_chunks": 5,
            "facets": 972,
            "keywords": 960,
            "suggestions": 120,
            "method": "prototype",
            "seconds": 5.9,
        },
    )
    assert "归档建议 120 条（方法 prototype）" in report
    assert "耗时 5.9s" in report
    assert "种子" not in report, "a successful run needs no lecture"


# --------------------------------------------- suggestions do not default to all


def test_only_high_confidence_suggestions_start_checked() -> None:
    pytest.importorskip("PySide6")
    _qapp()

    rows = [_row(1, 0.97), _row(2, 0.90), _row(3, 0.89), _row(4, 0.55), _row(5, 0.31)]
    host = _host_with_suggestions(rows)
    try:
        assert host.suggestion_list.topLevelItemCount() == 5
        assert _checked(host) == [True, True, False, False, False], (
            "only score >= 0.9 may be pre-checked; the old default accepted all five"
        )
        # The hint states the rule, so the unchecked rows are visibly deliberate.
        hint = host.suggestion_hint.text()
        assert "0.9" in hint and "2" in hint
        assert "未" in hint and "勾选" in hint
    finally:
        host.close()


def test_select_all_and_select_none_cover_every_row() -> None:
    pytest.importorskip("PySide6")
    _qapp()

    rows = [_row(1, 0.97), _row(2, 0.2), _row(3, 0.5)]
    host = _host_with_suggestions(rows)
    try:
        host._set_suggestion_checks(True)
        assert _checked(host) == [True, True, True]
        host._set_suggestion_checks(False)
        assert _checked(host) == [False, False, False]
        # With nothing checked, 接受所选 must not submit anything.
        host._apply_suggestions(all_of=False)
        assert host.heavy == []
        assert "没有勾选" in host.statusBar().currentMessage()
    finally:
        host.close()


def test_low_confidence_rows_are_one_click_away_not_forced() -> None:
    """「全选」 then 接受所选 must send exactly the rows the user now sees checked."""
    pytest.importorskip("PySide6")
    _qapp()

    rows = [_row(1, 0.95), _row(2, 0.4), _row(3, 0.3)]
    host = _host_with_suggestions(rows)
    try:
        host._set_suggestion_checks(True)
        host._apply_suggestions(all_of=False)
        assert host.heavy and host.heavy[0][0] == "apply_suggestions"
        assert host.heavy[0][1]["ids"] == [1, 2, 3], "全选 then accept must take all three"
    finally:
        host.close()


def test_bulk_accept_threshold_is_configured_and_not_silently_raised() -> None:
    """The confirm-before-bulk rule: >20 asks, <=20 does not (accepting 120 was the risk)."""
    assert panels.SUGGESTION_CONFIRM_ABOVE == 20
    assert panels.SUGGESTION_AUTOCHECK == 0.9


# ------------------------------------------------- proposals state the consequence


def test_proposal_dialog_states_the_locking_consequence() -> None:
    text = (ROOT / "tools" / "knowledge_base" / "knowledge_base" / "ui" / "review.py").read_text(
        encoding="utf-8"
    )
    assert "接受后会采用新内容并重新锁定" in text
    assert "之后的增量同步不会再覆盖它" in text
    assert "拒绝则保持现状，同一提案不会再次出现" in text


# ------------------------------------------------------------------- terminology


def test_jargon_controls_carry_a_tooltip() -> None:
    """Every control whose label is jargon must explain itself in one plain sentence."""
    # The three search modes: the segment already had good tooltips, and they must stay non-empty.
    assert [label for label, _value in SEARCH_MODES] == ["融合检索", "全文检索", "语义检索"]
    for _label, value in SEARCH_MODES:
        assert MODE_HELP[value].strip(), f"{value} tooltip is empty"

    # The toolbar buttons are built in panels._build_toolbar; read the source of truth for the
    # labels and the tooltips that are set unconditionally (unlike 归档建议, whose tooltip depends
    # on the count and is covered above).
    panels_source = Path(panels.__file__).read_text(encoding="utf-8")
    for needle in (
        "self.buttons[1].setToolTip",
        "self.buttons[2].setToolTip",
        "self.buttons[3].setToolTip",
        "self.suggestion_button.setToolTip(suggestion_tooltip(0))",
        "self.proposal_button.setToolTip",
        "self.refresh_button.setToolTip",
    ):
        assert needle in panels_source, f"{needle} disappeared: a jargon control lost its tooltip"

    seeds_source = (
        ROOT / "tools" / "knowledge_base" / "knowledge_base" / "ui" / "seeds.py"
    ).read_text(encoding="utf-8")
    assert "setToolTipsVisible(True)" in seeds_source, (
        "Qt hides menu tooltips unless toolTipsVisible is set - the 种子 hover text would never show"
    )
    assert "添加种子文本" in seeds_source


def test_help_has_a_glossary_section_that_defines_the_terms() -> None:
    body = dict(help_module.SECTIONS)["名词解释"]
    for term in ("种子", "抽取维度", "归档建议", "变更提案", "锁定", "任务包", "融合检索"):
        assert term in body, f"the glossary does not define {term}"
    assert "已检阅" in body
    assert "吸收" in body
    assert "```" in body or body.count("`") >= 4, "every help section carries an example"


def test_glossary_is_one_section_more_and_reaches_the_dialog() -> None:
    """The dialog lists one more entry than before, ending at the glossary's position."""
    titles = help_module.section_titles()
    assert len(titles) == len(help_module.SECTIONS)
    assert titles.count("名词解释") == 1
    assert help_module.outline() == titles
    assert "名词解释" in help_module.to_html()


def test_tree_hints_cover_the_three_undiscoverable_actions() -> None:
    joined = "\n".join(panels.TREE_HINTS)
    assert "拖到分类上" in joined, "drop-to-file is not hinted"
    assert "右键分类" in joined and "添加种子文本" in joined, "seeds are not hinted"
    for key in ("Ctrl+F", "Esc", "F5", "Alt+←"):
        assert key in joined, f"{key} is not hinted"
    assert all(text.startswith("提示：") for text in panels.TREE_HINTS)
    assert all("\n" not in text for text in panels.TREE_HINTS), "the hint line must stay one line"

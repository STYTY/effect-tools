"""The model-load progress bar must advance while the download runs.

Regression test for a real display bug: ``_op_load_model`` drives the bar on a 4-step phase
scale, but the same callback was handed to ``model_store.download_model``, which reports bytes
for a transfer and file counts for a repository walk. Two scales on one bar meant the window
received ``12000000/90400000`` during the download (which renders as a stuck indeterminate bar)
and only reached 100% when the phase counter hit ``4/4`` at the end — the "progress only updates
once the download is finished" report.
"""
from __future__ import annotations

import pytest

from knowledge_base.ops.model import LOAD_PHASES, _phase_progress


def _record():
    seen: list[tuple[float, float, str]] = []

    def report(done: float, total: float, text: str) -> None:
        seen.append((done, total, text))

    return seen, report


def test_byte_progress_stays_inside_its_phase_band() -> None:
    """A 91 MB transfer must map onto the download phase, not onto its own scale."""
    seen, report = _record()
    nested = _phase_progress(report, start=2, span=1)

    total = 90_400_000
    for done in (0, total // 4, total // 2, 3 * total // 4, total):
        nested(done, total, "model_optimized.onnx")

    assert seen, "the download reported nothing"
    assert all(t == LOAD_PHASES for _, t, _ in seen), "the total must stay on the phase scale"
    values = [d for d, _, _ in seen]
    assert values[0] >= 2.0
    # The whole transfer lives strictly inside [2, 3): phase 3 owns its own mark.
    assert all(2.0 <= v < 3.0 for v in values), values
    # Progress advances monotonically, so the bar visibly moves during the download.
    assert values == sorted(values), values
    assert values[-1] > values[0], "the bar must move while the bytes arrive"


def test_byte_progress_is_reported_as_a_percentage() -> None:
    seen, report = _record()
    nested = _phase_progress(report, start=2, span=1)

    nested(45_200_000, 90_400_000, "model_optimized.onnx")

    _, _, text = seen[-1]
    assert "50%" in text, text
    assert "model_optimized.onnx" in text, text


def test_file_count_reports_are_step_markers_not_byte_totals() -> None:
    """``_download_over_http`` also reports "file N of M"; that is a step, not a scale."""
    seen, report = _record()
    nested = _phase_progress(report, start=2, span=1)

    nested(1, 4, "从 hf-mirror.com 下载模型（1/2） · config.json")
    nested(2, 4, "从 hf-mirror.com 下载模型（1/2） · tokenizer.json")

    totals = {t for _, t, _ in seen}
    assert totals == {LOAD_PHASES}, totals
    assert all(2.0 <= d < 3.0 for d, _, _ in seen), seen
    assert "个文件" in seen[0][2] or "config.json" in seen[0][2]


def test_unknown_total_does_not_fake_a_completed_phase() -> None:
    """An unverifiable total (server sent no size) must not look like a finished phase."""
    seen, report = _record()
    nested = _phase_progress(report, start=3, span=1)

    nested(0, 0, "model_optimized.onnx")

    done, total, _ = seen[-1]
    assert total == LOAD_PHASES
    assert done < 3.0 + 1.0, "an unknown total must not push the bar to the next phase"


def test_a_nested_report_can_never_reach_the_next_phase_mark() -> None:
    """Phase boundaries belong to the phase reporter, not to a nested download report."""
    seen, report = _record()
    nested = _phase_progress(report, start=2, span=1)

    # A report that claims completion, then one that overshoots the total.
    nested(90_400_000, 90_400_000, "done")
    nested(200_000_000, 90_400_000, "overshoot")

    assert all(d < 3.0 for d, _, _ in seen), seen


@pytest.mark.parametrize("start", [0, 1, 2, 3])
def test_every_phase_band_stays_inside_its_range(start: int) -> None:
    seen, report = _record()
    nested = _phase_progress(report, start=start, span=1)

    nested(0, 1000, "start")
    nested(500, 1000, "half")
    nested(1000, 1000, "end")

    values = [d for d, _, _ in seen]
    assert all(start <= v < start + 1 for v in values), values

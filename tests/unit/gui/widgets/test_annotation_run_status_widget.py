"""ステータスバー常設のアノテーション 1 行 (中止・内訳) のテスト (#1682)。"""

from dataclasses import replace

import pytest

from lorairo.gui.widgets.annotation_run_status_widget import AnnotationRunStatusWidget
from lorairo.services.annotation_progress import (
    AnnotationPhase,
    AnnotationProgress,
    ModelRunState,
    ModelRunStatus,
)


@pytest.fixture
def progress() -> AnnotationProgress:
    states = (
        ModelRunState("a", "wd-tagger", ModelRunStatus.COMPLETED),
        ModelRunState("b", "aesthetic", ModelRunStatus.RUNNING),
        ModelRunState("c", "gemini", ModelRunStatus.WAITING),
    )
    return AnnotationProgress(AnnotationPhase.RUNNING, 10, 3, 0.0, model_states=states)


@pytest.mark.gui
def test_details_button_reachable_before_any_run(qtbot) -> None:
    """#1682 Codex P1: 「内訳」(Batch API ジョブ一覧の入口) は実行前から押せる。

    Batch API 投入だけの場合や再起動直後でも既存ジョブを取り込めるようにする。
    進捗の 1 行と「中止」は最初の進捗まで出さない。
    """
    widget = AnnotationRunStatusWidget()
    qtbot.addWidget(widget)
    widget.show()

    assert widget.details_button.isVisible()
    assert widget.details_button.isEnabled()
    assert not widget.progress_widget.isVisible()
    assert not widget.cancel_button.isVisible()
    with qtbot.waitSignal(widget.details_requested):
        widget.details_button.click()


@pytest.mark.gui
def test_running_shows_one_determinate_model_bar_and_buttons(qtbot, progress) -> None:
    widget = AnnotationRunStatusWidget()
    qtbot.addWidget(widget)

    widget.show()
    widget.set_progress("annotation_1", progress)

    assert widget.progress_widget.isVisible()
    line = widget.progress_widget
    assert line.phase_label.text() == "アノテーション実行中: モデル 2 / 3 (aesthetic)"
    assert (line.progress_bar.minimum(), line.progress_bar.maximum()) == (0, 3)
    assert line.progress_bar.value() == 1
    assert not widget.cancel_button.isHidden()
    assert widget.cancel_button.isEnabled()
    assert not widget.details_button.isHidden()


@pytest.mark.gui
def test_cancel_and_details_emit_signals(qtbot, progress) -> None:
    widget = AnnotationRunStatusWidget()
    qtbot.addWidget(widget)
    widget.set_progress("annotation_1", progress)

    with qtbot.waitSignal(widget.cancel_requested) as emission:
        widget.cancel_button.click()
    assert emission.args == ["annotation_1"]
    # 二重要求を防ぐため押下後は無効化する
    assert not widget.cancel_button.isEnabled()
    with qtbot.waitSignal(widget.details_requested):
        widget.details_button.click()


@pytest.mark.gui
def test_completion_updates_line_without_hiding(qtbot, progress) -> None:
    widget = AnnotationRunStatusWidget()
    qtbot.addWidget(widget)
    widget.set_progress("annotation_1", progress)
    done = replace(
        progress,
        phase=AnnotationPhase.COMPLETED,
        model_states=(
            ModelRunState("a", "wd-tagger", ModelRunStatus.COMPLETED),
            ModelRunState("b", "aesthetic", ModelRunStatus.COMPLETED),
            ModelRunState("c", "gemini", ModelRunStatus.FAILED, 2),
        ),
    )

    with qtbot.waitSignal(widget.progress_changed) as emission:
        widget.set_progress("annotation_1", done)

    assert emission.args == ["annotation_1", done]
    # 終了後もモーダルを出さず、1 行は完了表示として残る
    assert not widget.progress_widget.isHidden()
    assert widget.progress_widget.phase_label.text() == "完了: 2 / 3 成功・1 失敗"
    assert widget.progress_widget.progress_bar.value() == 3
    assert widget.cancel_button.isHidden()
    assert not widget.details_button.isHidden()


@pytest.mark.gui
def test_canceling_disables_cancel_button(qtbot, progress) -> None:
    widget = AnnotationRunStatusWidget()
    qtbot.addWidget(widget)
    widget.set_progress("annotation_1", replace(progress, phase=AnnotationPhase.CANCELING))
    assert not widget.cancel_button.isEnabled()

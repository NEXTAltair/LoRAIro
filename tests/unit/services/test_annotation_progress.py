"""AnnotationProgress のモデル単位進捗とステータスバー 1 行文言のテスト (#1682)。"""

from dataclasses import replace

import pytest

from lorairo.services.annotation_progress import (
    AnnotationPhase,
    AnnotationProgress,
    ModelRunState,
    ModelRunStatus,
)


def _states(*statuses: ModelRunStatus) -> tuple[ModelRunState, ...]:
    return tuple(ModelRunState(f"id-{i}", f"model-{i}", status) for i, status in enumerate(statuses))


@pytest.fixture
def running() -> AnnotationProgress:
    return AnnotationProgress(
        AnnotationPhase.RUNNING,
        24,
        5,
        0.0,
        model_states=_states(
            ModelRunStatus.COMPLETED,
            ModelRunStatus.COMPLETED,
            ModelRunStatus.RUNNING,
            ModelRunStatus.WAITING,
            ModelRunStatus.WAITING,
        ),
    )


@pytest.mark.unit
def test_running_line_shows_current_model_number_and_name(running: AnnotationProgress) -> None:
    assert running.status_line() == "アノテーション実行中: モデル 3 / 5 (model-2)"
    assert running.finished_models == 2


@pytest.mark.unit
def test_completed_line_without_failures(running: AnnotationProgress) -> None:
    done = replace(
        running, phase=AnnotationPhase.COMPLETED, model_states=_states(*[ModelRunStatus.COMPLETED] * 5)
    )
    assert done.status_line() == "完了: 5 / 5 モデル"


@pytest.mark.unit
def test_completed_line_with_failures(running: AnnotationProgress) -> None:
    done = replace(
        running,
        phase=AnnotationPhase.COMPLETED,
        model_states=_states(*[ModelRunStatus.COMPLETED] * 4, ModelRunStatus.FAILED),
    )
    assert done.status_line() == "完了: 4 / 5 成功・1 失敗"
    assert (done.completed_models, done.failed_models, done.finished_models) == (4, 1, 5)


@pytest.mark.unit
def test_dry_run_completion_uses_result_summary(running: AnnotationProgress) -> None:
    dry = replace(
        running,
        phase=AnnotationPhase.COMPLETED,
        model_states=(),
        result_summary="ドライラン: 推論・結果保存は実行していません",
    )
    assert dry.status_line() == "完了: ドライラン: 推論・結果保存は実行していません"


@pytest.mark.unit
@pytest.mark.parametrize(
    ("phase", "prefix"),
    [
        (AnnotationPhase.CANCELED, "アノテーションを中止しました"),
        (AnnotationPhase.FAILED, "アノテーションが失敗しました"),
    ],
)
def test_terminal_failure_lines_report_completed_models(running: AnnotationProgress, phase, prefix) -> None:
    assert replace(running, phase=phase).status_line() == f"{prefix} (2 / 5 モデル完了)"


@pytest.mark.unit
def test_model_state_status_text_includes_failed_images() -> None:
    assert ModelRunState("a", "a", ModelRunStatus.FAILED, failed_images=2).status_text() == "失敗 (2 枚)"
    assert ModelRunState("a", "a", ModelRunStatus.FAILED).status_text() == "失敗"
    assert ModelRunState("a", "a").status_text() == "待機中"

"""「内訳」パネル (AnnotationRunDetailsDialog) と失敗画像の抽出規則のテスト (#1682)。

失敗画像の抽出規則は旧 AnnotationSummaryDialog の「失敗分を再ステージング」(#1551 / #1557 /
ADR 0109) のテストから移した。
"""

from unittest.mock import MagicMock

import pytest
from PySide6.QtWidgets import QWidget

from lorairo.gui.widgets.annotation_run_details_dialog import (
    AnnotationRunDetailsDialog,
    collect_failed_image_paths,
)
from lorairo.gui.workers.annotation_worker import AnnotationExecutionResult, ModelErrorDetail
from lorairo.services.annotation_progress import (
    AnnotationPhase,
    AnnotationProgress,
    ModelRunState,
    ModelRunStatus,
)

# -- collect_failed_image_paths (旧サマリーダイアログの再ステージング規則) --------------


@pytest.mark.unit
def test_failed_paths_use_model_error_image_path() -> None:
    result = AnnotationExecutionResult(
        results={"phash1": {}},
        total_images=2,
        models_used=["m1"],
        db_save_success=1,
        model_errors=[
            ModelErrorDetail(model_name="m1", error_message="failed", image_path="/path/to/fail.jpg")
        ],
    )
    assert collect_failed_image_paths(result) == ["/path/to/fail.jpg"]


@pytest.mark.unit
def test_failed_paths_prefer_raw_image_path_over_basename() -> None:
    """basename ではなく完全パス/ID を優先する (#1551, Codex P2 #4532613341)。"""
    result = AnnotationExecutionResult(
        results={},
        total_images=1,
        models_used=["m1"],
        model_errors=[
            ModelErrorDetail(
                model_name="m1",
                image_path="fail.jpg",
                error_message="err",
                raw_image_path="/custom/dir/fail.jpg",
            )
        ],
    )
    assert collect_failed_image_paths(result) == ["/custom/dir/fail.jpg"]


@pytest.mark.unit
def test_failed_paths_include_db_save_failures_without_model_errors() -> None:
    """推論成功後の DB 保存失敗のみでも failed_save_paths を対象に含める (#1557, Codex P2 #4533111309)。"""
    result = AnnotationExecutionResult(
        results={"phash1": {"m1": {"tags": ["tag1"]}}},
        total_images=1,
        models_used=["m1"],
        db_save_success=0,
        db_save_skip=0,
        model_errors=[],
        failed_save_paths=["/custom/dir/db_fail.jpg"],
    )
    assert collect_failed_image_paths(result) == ["/custom/dir/db_fail.jpg"]


@pytest.mark.unit
def test_failed_paths_include_memory_skip_images_without_duplicates() -> None:
    """ADR 0109: メモリ不足で見送った画像もやり直し対象。同じ画像は 1 回だけ数える。"""
    result = AnnotationExecutionResult(
        results={"phash1": {"wd-tagger": {"tags": ["cat"]}}},
        total_images=2,
        models_used=["wd-tagger", "deepdanbooru"],
        db_save_success=1,
        model_errors=[
            ModelErrorDetail(
                model_name="deepdanbooru",
                image_path="a.png",
                error_message="空きメモリが回復しなかったため実行を見送りました",
                error_type="INSUFFICIENT_MEMORY",
                raw_image_path="/data/a.png",
            ),
            ModelErrorDetail(
                model_name="wd-tagger",
                image_path="b.png",
                error_message="oom",
                raw_image_path="/data/b.png",
            ),
            ModelErrorDetail(
                model_name="gpt", image_path="b.png", error_message="x", raw_image_path="/data/b.png"
            ),
        ],
    )
    assert collect_failed_image_paths(result) == ["/data/a.png", "/data/b.png"]


@pytest.mark.unit
def test_successful_run_has_no_failed_paths() -> None:
    result = AnnotationExecutionResult(
        results={"phash1": {"m1": {"tags": ["cat"]}}}, total_images=1, models_used=["m1"], db_save_success=1
    )
    assert collect_failed_image_paths(result) == []


# -- AnnotationRunDetailsDialog ------------------------------------------------------


def _progress(phase: AnnotationPhase = AnnotationPhase.RUNNING) -> AnnotationProgress:
    return AnnotationProgress(
        phase,
        24,
        3,
        0.0,
        model_states=(
            ModelRunState("id-a", "wd-tagger", ModelRunStatus.COMPLETED),
            ModelRunState("id-b", "gemini", ModelRunStatus.FAILED, failed_images=2),
            ModelRunState("id-c", "claude", ModelRunStatus.RUNNING),
        ),
    )


@pytest.mark.gui
def test_dialog_is_modeless_and_starts_empty(qtbot) -> None:
    dialog = AnnotationRunDetailsDialog()
    qtbot.addWidget(dialog)
    assert not dialog.isModal()
    assert dialog.table_models.rowCount() == 0
    assert not dialog.button_retry_failed.isEnabled()


@pytest.mark.gui
def test_dialog_lists_model_states_for_this_run(qtbot) -> None:
    dialog = AnnotationRunDetailsDialog()
    qtbot.addWidget(dialog)

    dialog.set_progress("annotation_1", _progress())

    table = dialog.table_models
    rows = [(table.item(r, 0).text(), table.item(r, 1).text()) for r in range(table.rowCount())]
    assert rows == [
        ("1. wd-tagger", "完了"),
        ("2. gemini", "失敗 (2 枚)"),
        ("3. claude", "実行中"),
    ]
    assert "対象 24 枚・3 モデル" in dialog.label_run_title.text()
    assert dialog.label_run_status.text() == "アノテーション実行中: モデル 3 / 3 (claude)"


@pytest.mark.gui
def test_retry_button_emits_failed_paths_once_clicked(qtbot) -> None:
    dialog = AnnotationRunDetailsDialog()
    qtbot.addWidget(dialog)
    dialog.set_run_result(["/data/a.png", "/data/b.png"], ["wd-tagger: CPU で実行しました"])

    assert dialog.button_retry_failed.isEnabled()
    assert dialog.button_retry_failed.text() == "↻ 失敗分をやり直す (2 枚)"
    assert dialog.label_notes.text() == "wd-tagger: CPU で実行しました"
    with qtbot.waitSignal(dialog.retry_failed_requested) as emission:
        dialog.button_retry_failed.click()
    assert emission.args == [["/data/a.png", "/data/b.png"]]

    dialog.start_new_run()
    assert not dialog.button_retry_failed.isEnabled()
    assert dialog.failed_image_paths == []


@pytest.mark.gui
def test_open_errors_button_emits(qtbot) -> None:
    dialog = AnnotationRunDetailsDialog()
    qtbot.addWidget(dialog)
    with qtbot.waitSignal(dialog.open_errors_requested):
        dialog.button_open_errors.click()


@pytest.mark.gui
def test_dialog_hosts_batch_jobs_panel_and_refreshes_on_show(qtbot) -> None:
    panel = QWidget()
    panel.refresh = MagicMock()  # type: ignore[attr-defined]
    dialog = AnnotationRunDetailsDialog(batch_jobs_panel=panel)  # type: ignore[arg-type]
    qtbot.addWidget(dialog)

    assert dialog.batch_jobs_panel is panel
    assert dialog.isAncestorOf(panel)
    dialog.show()
    panel.refresh.assert_called_once()  # type: ignore[attr-defined]

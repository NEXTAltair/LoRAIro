"""AnnotationReviewDialog (旧結果タブのアノテーション点検) の GUI テスト (#870、#1682 でダイアログ化)。

旧 ResultsTabWidget の accept / 取消 (ResultsWidget) は #1682 で廃止したため、そのテストは
ResultsWidget とともに削除した。ここでは移設した点検 (Clef) の配線だけを検証する。
"""

from __future__ import annotations

from collections import OrderedDict
from unittest.mock import MagicMock

import pytest

from lorairo.gui.state.staging_state import StagingStateManager
from lorairo.gui.widgets.annotation_review_dialog import AnnotationReviewDialog
from lorairo.gui.workers.annotation_review_results_loader import AnnotationReviewResultsLoader


@pytest.fixture
def staging() -> StagingStateManager:
    return StagingStateManager()


@pytest.mark.gui
def test_dialog_is_modeless_and_hosts_review_widget(qtbot, staging: StagingStateManager) -> None:
    widget = AnnotationReviewDialog(db_manager=MagicMock(), staging_state_manager=staging)
    qtbot.addWidget(widget)

    assert not widget.isModal()
    assert widget.annotation_review_widget.parent() is widget
    assert not widget.annotation_review_widget.isHidden()


@pytest.mark.gui
def test_review_dialog_forwards_manual_review_for_saved_image(qtbot, staging: StagingStateManager) -> None:
    widget = AnnotationReviewDialog(db_manager=MagicMock(), staging_state_manager=staging)
    qtbot.addWidget(widget)

    with qtbot.waitSignal(widget.manual_review_requested) as emission:
        widget.annotation_review_widget.manual_review_requested.emit(42)

    assert emission.args == [42]


@pytest.mark.gui
def test_review_dialog_forwards_background_status_and_saved_result_notifications(qtbot, staging) -> None:
    widget = AnnotationReviewDialog(db_manager=MagicMock(), staging_state_manager=staging)
    qtbot.addWidget(widget)
    widget.hide()

    with qtbot.waitSignal(widget.running_status_changed) as emission:
        widget.annotation_review_widget.running_status_changed.emit("チェック中 1 / 2 枚")
    assert emission.args == ["チェック中 1 / 2 枚"]
    with qtbot.waitSignal(widget.review_result_saved) as emission:
        widget.annotation_review_widget.review_result_saved.emit(42)
    assert emission.args == [42]
    with qtbot.waitSignal(widget.running_status_changed) as emission:
        widget.annotation_review_widget.running_status_changed.emit("")
    assert emission.args == [""]


@pytest.mark.gui
def test_review_target_controls_forward_navigation_without_running_review(qtbot, staging) -> None:
    widget = AnnotationReviewDialog(db_manager=MagicMock(), staging_state_manager=staging)
    qtbot.addWidget(widget)
    review = widget.annotation_review_widget

    with qtbot.waitSignal(widget.review_target_selection_requested):
        review.select_targets_button.click()

    state = MagicMock()
    state.get_image_by_id.return_value = {"stored_image_path": "/images/portrait.jpg"}
    staging.set_dataset_state_manager(state)
    staging.add_image_ids([42])
    assert "portrait.jpg" in review.target_names_label.text()
    with qtbot.waitSignal(widget.review_target_list_requested):
        review.target_list_button.click()

    assert not review.start_button.isEnabled()
    assert review._inflight_id is None


@pytest.mark.gui
def test_review_dialog_updates_next_review_scope_when_staging_changes(qtbot, staging) -> None:
    widget = AnnotationReviewDialog(db_manager=MagicMock(), staging_state_manager=staging)
    qtbot.addWidget(widget)
    staging.staged_images_changed.emit([4, 9])

    assert widget.annotation_review_widget._image_ids == (4, 9)
    assert not widget.annotation_review_widget.start_button.isEnabled()


@pytest.mark.gui
@pytest.mark.parametrize("visible", [False, True])
def test_saved_reviews_load_when_dialog_is_opened(qtbot, staging, visible: bool) -> None:
    widget = AnnotationReviewDialog(db_manager=MagicMock(), staging_state_manager=staging)
    qtbot.addWidget(widget)
    service, store, manager = MagicMock(), MagicMock(), MagicMock()
    store.get_current_results.return_value = {}
    if visible:
        widget.show()

    widget.set_annotation_review_services(service, store, manager)

    if not visible:
        manager.start_worker.assert_not_called()
        store.get_current_results.assert_not_called()
        # #1682: ダイアログを開いた時点 (showEvent) で保存済み結果を読む
        widget.show()

    manager.start_worker.assert_called_once()
    loader = manager.start_worker.call_args.args[1]
    assert isinstance(loader, AnnotationReviewResultsLoader)
    loader.execute()
    store.get_current_results.assert_called_once_with(service, limit=500)
    service.review.assert_not_called()
    widget.shutdown()


def test_last_cohort_ids_retained_when_staging_cleared(qtbot):
    """ステージングがクリアされても直前実行 cohort の画像が 点検ダイアログに残る (#1557)。"""
    staging_mock = MagicMock()
    staging_mock.get_staged_items.return_value = OrderedDict([(10, ("img10.png", "/path10.png"))])
    db = MagicMock()
    db.get_images_metadata_batch.return_value = []
    db.get_image_annotations_batch.return_value = {}

    widget = AnnotationReviewDialog(db_manager=db, staging_state_manager=staging_mock)
    qtbot.addWidget(widget)

    # 最初スコープ設定
    widget._on_review_scope_changed([10])
    assert widget._last_cohort_ids == [10]

    # ステージングがクリアされた場合
    staging_mock.get_staged_items.return_value = {}
    widget._on_review_scope_changed([])
    assert widget._last_cohort_ids == [10]
    # set_image_ids に last cohort が渡されていること
    assert list(widget._annotation_review_widget._image_ids) == [10]

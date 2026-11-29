"""SearchTabWidget の GUI テスト (Epic #867 / #869)。

MainWindow から SearchTabWidget へ移送した責務 (データセット選択バー・DB 検索起動・
サムネ → プレビュー配線・選択 → 詳細反映・rating/score 編集・3 ペイン splitter の
orientation 維持 (#865)・パネルトグル・入口 Signal・MainWindow 連携スロット) を、実
``SearchTabWidget`` インスタンス相手に検証する。

移送元: 旧 ``WidgetSetupService`` / ``MainWindow`` の検索タブ配線
(``tests/unit/gui/services/test_widget_setup_service.py`` は #869 で削除)。
"""

from __future__ import annotations

import gc
import json
import sys
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import httpx
import pytest
from PIL import Image
from PySide6.QtCore import Qt
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import QSplitter, QWidget

from lorairo.gui.state.dataset_state import DatasetStateManager
from lorairo.gui.state.staging_state import StagingStateManager
from lorairo.gui.tab.search_tab import SearchTabWidget
from lorairo.gui.widgets.filter_search_panel import FilterSearchPanel
from lorairo.gui.widgets.image_preview import ImagePreviewWidget
from lorairo.gui.widgets.selected_image_details_widget import SelectedImageDetailsWidget
from lorairo.gui.widgets.thumbnail_item import ThumbnailItem
from lorairo.gui.widgets.thumbnail_selector_widget import ThumbnailSelectorWidget
from lorairo.services.service_container import SERVICE_WIRING_ERRORS


@pytest.fixture
def service_container() -> Mock:
    """SearchFilterService 生成 / merged reader / favorite filters を満たす最小 ServiceContainer。"""
    container = Mock()
    container.config_service.get_setting.side_effect = lambda section, key, default=None: default
    # ModelSelectionService.create(db_repository=...).load_models() が空で済むよう repo を固定
    container.db_manager.model_repo.get_model_objects.return_value = []
    # SelectedImageDetailsWidget へ注入する MergedTagReader (言語セレクタ初期化で iterate される)
    merged_reader = Mock()
    merged_reader.get_tag_languages.return_value = []
    container.db_manager.annotation_repo.peek_merged_reader.return_value = merged_reader
    return container


@pytest.fixture
def db_manager() -> Mock:
    """rating/score 書込・詳細取得・検索ファセット供給を満たす最小 db_manager。"""
    db = Mock()
    # filterSearchPanel 初期化時のファセット供給 (QListWidget.addItems が Sequence[str] を要求)
    db.get_recently_used_model_ids.return_value = []
    db.get_created_at_histogram.return_value = []
    return db


@pytest.fixture
def dataset_state_manager() -> DatasetStateManager:
    """選択 SSoT (実インスタンス)。"""
    return DatasetStateManager()


@pytest.fixture
def tab(
    qtbot,
    service_container: Mock,
    db_manager: Mock,
    dataset_state_manager: DatasetStateManager,
) -> SearchTabWidget:
    """実 SearchTabWidget を生成して返す。"""
    widget = SearchTabWidget(
        service_container=service_container,
        db_manager=db_manager,
        dataset_state_manager=dataset_state_manager,
        staging_state_manager=StagingStateManager(),
        worker_service=Mock(),
    )
    qtbot.addWidget(widget)
    return widget


@pytest.fixture
def review_refresh_tab(tab, dataset_state_manager):
    """Capture loader submissions, keeping all DB/file work explicit in tests."""
    tab._review_manager = Mock()
    tab._review_manager.start_worker.return_value = True
    tab._review_store = Mock()
    tab._review_store.get_current_results.return_value = {}
    dataset_state_manager.blockSignals(True)
    dataset_state_manager.set_dataset_images(
        [{"id": 1, "tags": [{"tag": "dog"}], "stored_image_path": "1.png"}]
    )
    dataset_state_manager.set_current_image(1)
    dataset_state_manager.blockSignals(False)
    return tab


@pytest.mark.gui
def test_review_save_reload_is_async_and_preserves_source_metadata(review_refresh_tab, monkeypatch):
    from lorairo.gui.workers.terminal import WorkerOutcome, WorkerTerminalEvent

    tab = review_refresh_tab
    detail_refresh = Mock()
    monkeypatch.setattr(
        tab.selected_image_details_widget.annotation_review_widget,
        "refresh_saved_result",
        detail_refresh,
        raising=False,
    )
    tab.refresh_annotation_review(1)
    tab._review_store.get_current_results.assert_not_called()
    tab._review_load_timer.stop()
    tab._start_review_load()
    worker_id, worker = tab._review_manager.start_worker.call_args.args
    loaded = worker.execute()
    tab._on_review_load_terminal(
        WorkerTerminalEvent(worker_id, "search_review_load", WorkerOutcome.SUCCEEDED, loaded)
    )
    image = tab._dataset_state_manager.get_image_by_id(1)
    assert image["tags"] == [{"tag": "dog"}]
    assert image["annotation_review_status"] == "unchecked"
    tab._review_store.get_current_results.assert_called_once_with(tab._review_service, (1,))
    detail_refresh.assert_called_once()


@pytest.mark.gui
@pytest.mark.parametrize("failure", ["database", "cancel", "launch"])
def test_review_load_failure_ends_checking_and_allows_later_refresh(review_refresh_tab, failure):
    from lorairo.gui.workers.terminal import WorkerOutcome, WorkerTerminalEvent

    tab = review_refresh_tab
    tab.refresh_annotation_review(1)
    tab._review_load_timer.stop()
    if failure == "launch":
        tab._review_manager.start_worker.return_value = False
    tab._start_review_load()
    if failure != "launch":
        worker_id, worker = tab._review_manager.start_worker.call_args.args
        if failure == "database":
            from sqlalchemy.exc import OperationalError

            tab._review_store.get_current_results.side_effect = OperationalError(
                "load reviews", {}, RuntimeError("database is locked")
            )
            with pytest.raises(OperationalError):
                worker.execute()
        outcome = WorkerOutcome.FAILED if failure == "database" else WorkerOutcome.CANCELED
        tab._on_review_load_terminal(WorkerTerminalEvent(worker_id, "search_review_load", outcome))
    image = tab._dataset_state_manager.get_image_by_id(1)
    assert image["annotation_review_status"] == "load_failed"
    assert image["annotation_review_warning_count"] == 0
    assert image["tags"] == [{"tag": "dog"}]
    assert tab._review_load_id is None
    assert not tab._review_pending_ids
    assert not tab._review_load_timer.isActive()

    tab._review_manager.start_worker.return_value = True
    tab.refresh_annotation_review(1)
    assert image["annotation_review_status"] == "checking"
    tab._review_load_timer.stop()
    tab._start_review_load()
    assert tab._review_load_id is not None


@pytest.mark.gui
@pytest.mark.parametrize("superseded_by", ["edit", "search"])
def test_failed_review_load_does_not_overwrite_newer_pending_load(review_refresh_tab, superseded_by):
    from lorairo.gui.workers.terminal import WorkerOutcome, WorkerTerminalEvent

    tab = review_refresh_tab
    tab.refresh_annotation_review(1)
    tab._review_load_timer.stop()
    tab._start_review_load()
    worker_id = tab._review_load_id
    if superseded_by == "edit":
        tab.refresh_annotation_review(1)
    else:
        tab._on_review_images_loaded([{"id": 1}])
    tab._on_review_load_terminal(WorkerTerminalEvent(worker_id, "search_review_load", WorkerOutcome.FAILED))
    assert tab._dataset_state_manager.get_image_by_id(1)["annotation_review_status"] == "checking"
    assert tab._review_load_timer.isActive()
    assert 1 in tab._review_pending_ids


@pytest.mark.gui
@pytest.mark.parametrize("superseded_by", ["edit", "search", "shutdown"])
def test_review_load_cannot_overwrite_newer_edit_search_or_shutdown(review_refresh_tab, superseded_by):
    from lorairo.gui.workers.search_review_loader import SearchReviewMetadataLoaded
    from lorairo.gui.workers.terminal import WorkerOutcome, WorkerTerminalEvent

    tab = review_refresh_tab
    tab.refresh_annotation_review(1)
    tab._review_load_timer.stop()
    tab._start_review_load()
    worker_id = tab._review_load_id
    old = SearchReviewMetadataLoaded(
        tab._review_generation,
        {1: tab._review_revisions[1]},
        {1: {"annotation_review_status": "completed", "annotation_review_warning_count": 3}},
    )
    if superseded_by == "edit":
        tab.refresh_annotation_review(1)
    elif superseded_by == "search":
        tab._on_review_images_loaded([{"id": 1}])
    else:
        tab.shutdown()
    tab._on_review_load_terminal(
        WorkerTerminalEvent(worker_id, "search_review_load", WorkerOutcome.SUCCEEDED, old)
    )
    image = tab._dataset_state_manager.get_image_by_id(1)
    assert image["annotation_review_status"] == "checking"
    assert image["annotation_review_warning_count"] == 0
    if superseded_by == "shutdown":
        tab._review_manager.cancel_all_workers.assert_called_once()
        assert not tab._review_load_timer.isActive()


@pytest.mark.gui
def test_saved_result_outside_warning_filtered_list_restarts_complete_search(review_refresh_tab):
    tab = review_refresh_tab
    tab.filter_search_panel._search_facets_sidebar.set_review_warnings_only(True)
    tab.refresh_annotation_review(201)
    assert tab._review_search_timer.isActive()
    assert 201 in tab._review_pending_ids


@pytest.fixture
def execution_review_tab(review_refresh_tab):
    """Exercise completion wiring with real thumbnail items and captured workers."""
    tab = review_refresh_tab
    state = tab._dataset_state_manager
    state.blockSignals(True)
    state.clear_current_image()
    state.set_dataset_images(
        [
            {
                "id": image_id,
                "tags": [{"tag": "old"}],
                "stored_image_path": f"{image_id}.png",
                "annotation_review_status": "completed",
                "annotation_review_warning_count": 3,
                "annotation_review_checked_at": "old-check",
            }
            for image_id in (1, 2, 3)
        ]
    )
    state.blockSignals(False)
    state.set_db_manager(SimpleNamespace(image_repo=Mock()))
    state._annotation_worker_manager = Mock()
    state._annotation_worker_manager.start_worker.return_value = True
    tab._review_service = Mock()
    for image_id in (1, 2, 3):
        item = ThumbnailItem(QPixmap(8, 8), Path(f"{image_id}.png"), image_id, tab.thumbnail_selector)
        tab.thumbnail_selector.scene.addItem(item)
        assert "要確認 3件" in item.toolTip()
    return tab


def deliver_execution_lookup(tab, mapping, *, outcome=None, before_terminal=None):
    """Deliver the same terminal payload as the ID-resolution worker."""
    from lorairo.gui.workers.terminal import WorkerOutcome, WorkerTerminalEvent

    state = tab._dataset_state_manager
    state.refresh_annotations_after_execution(set(mapping))
    request = state._annotation_lookup_request
    if before_terminal is not None:
        before_terminal()
    state._on_annotation_refresh_terminal(
        WorkerTerminalEvent(
            request.worker_id,
            "annotation_refresh_lookup",
            outcome or WorkerOutcome.SUCCEEDED,
            mapping,
        )
    )


@pytest.mark.gui
def test_execution_versions_refresh_badges_and_warning_search_without_gui_reads(
    qtbot, execution_review_tab, monkeypatch
):
    from lorairo.gui.workers.terminal import WorkerOutcome, WorkerTerminalEvent

    tab = execution_review_tab
    stale_review = SimpleNamespace(
        review=SimpleNamespace(status="stale", items=[], model_name="Clef"),
        checked_at=datetime.now(UTC),
        warning_threshold=0.5,
    )
    tab._review_store.get_current_results.return_value = {1: stale_review, 2: stale_review}
    tab.filter_search_panel._search_facets_sidebar.set_review_warnings_only(True)
    search = Mock()
    monkeypatch.setattr(tab.filter_search_panel, "_on_search_requested", search)
    deliver_execution_lookup(tab, {"same-phash": [1, 2, 999], "other-phash": [2]})

    assert tab._review_pending_ids == {1, 2}
    tab._review_store.get_current_results.assert_not_called()
    for item in tab.thumbnail_selector.scene.items():
        if item.image_id in (1, 2):
            assert "照合中" in item.toolTip()
            assert "要確認" not in item.toolTip()
            assert "old-check" not in item.toolTip()
        else:
            assert "要確認 3件" in item.toolTip()
    tab._review_load_timer.stop()
    tab._start_review_load()
    worker_id, worker = tab._review_manager.start_worker.call_args.args
    loaded = worker.execute()
    tab._on_review_load_terminal(
        WorkerTerminalEvent(worker_id, "search_review_load", WorkerOutcome.SUCCEEDED, loaded)
    )
    tab._review_store.get_current_results.assert_called_once_with(tab._review_service, (1, 2))
    for image_id in (1, 2):
        image = tab._dataset_state_manager.get_image_by_id(image_id)
        assert image["annotation_review_status"] == "stale"
        assert image["annotation_review_warning_count"] == 0
        assert image["stored_image_path"] == f"{image_id}.png"
    qtbot.waitUntil(lambda: search.called)
    search.assert_called_once_with()


@pytest.mark.gui
def test_execution_outside_cache_reruns_warning_search_without_loading_reviews(
    qtbot, execution_review_tab, monkeypatch
):
    tab = execution_review_tab
    tab.filter_search_panel._search_facets_sidebar.set_review_warnings_only(True)
    search = Mock()
    monkeypatch.setattr(tab.filter_search_panel, "_on_search_requested", search)
    deliver_execution_lookup(tab, {"outside": [999]})
    assert not tab._review_pending_ids
    assert not tab._review_load_timer.isActive()
    tab._review_manager.start_worker.assert_not_called()
    tab._review_store.get_current_results.assert_not_called()
    qtbot.waitUntil(lambda: search.called)
    search.assert_called_once_with()


@pytest.mark.gui
def test_execution_invalidation_rejects_earlier_review_result(execution_review_tab):
    from lorairo.gui.workers.search_review_loader import SearchReviewMetadataLoaded
    from lorairo.gui.workers.terminal import WorkerOutcome, WorkerTerminalEvent

    tab = execution_review_tab
    tab.refresh_annotation_review(1)
    tab._review_load_timer.stop()
    tab._start_review_load()
    worker_id = tab._review_load_id
    earlier = SearchReviewMetadataLoaded(
        tab._review_generation,
        {1: tab._review_revisions[1]},
        {1: {"annotation_review_status": "completed", "annotation_review_warning_count": 3}},
    )
    deliver_execution_lookup(tab, {"same-phash": [1, 2]})
    tab._on_review_load_terminal(
        WorkerTerminalEvent(worker_id, "search_review_load", WorkerOutcome.SUCCEEDED, earlier)
    )
    image = tab._dataset_state_manager.get_image_by_id(1)
    assert image["annotation_review_status"] == "checking"
    assert image["annotation_review_warning_count"] == 0


@pytest.mark.gui
@pytest.mark.parametrize("guard", ["lookup_failure", "state_shutdown", "tab_shutdown"])
def test_execution_review_notification_respects_failure_and_close_guards(execution_review_tab, guard):
    from lorairo.gui.workers.terminal import WorkerOutcome

    tab = execution_review_tab
    tab.filter_search_panel._search_facets_sidebar.set_review_warnings_only(True)
    before_terminal = None
    if guard == "state_shutdown":
        before_terminal = tab._dataset_state_manager.shutdown_annotation_refresh
    elif guard == "tab_shutdown":
        before_terminal = tab.shutdown
    deliver_execution_lookup(
        tab,
        {"same-phash": [1, 2]},
        outcome=WorkerOutcome.FAILED if guard == "lookup_failure" else WorkerOutcome.SUCCEEDED,
        before_terminal=before_terminal,
    )
    assert not tab._review_pending_ids
    assert not tab._review_load_timer.isActive()
    assert not tab._review_search_timer.isActive()
    tab._review_manager.start_worker.assert_not_called()
    tab._review_store.get_current_results.assert_not_called()


@pytest.mark.gui
def test_search_selection_counts_names_and_freezes_worker_scope(tab, dataset_state_manager, monkeypatch):
    selection = tab.selection_review_widget
    monkeypatch.setattr(
        tab.selected_image_details_widget._rating_score_widget, "populate_from_selection", Mock()
    )
    dataset_state_manager.blockSignals(True)
    dataset_state_manager.set_dataset_images(
        [{"id": 1, "stored_image_path": "one.png"}, {"id": 2, "stored_image_path": "two.png"}]
    )
    dataset_state_manager.blockSignals(False)
    dataset_state_manager.set_selected_images([1, 2])
    assert selection._image_ids == (1, 2)
    assert "2枚" in selection.start_button.text()
    assert "one.png" in selection.target_names_label.text()
    assert "two.png" in selection.target_names_label.text()
    assert tab.selected_image_details_widget.annotation_review_widget.evaluate_button.isHidden()
    selection._manager = Mock()
    selection._manager.start_worker.return_value = True
    monkeypatch.setattr(selection, "_confirm_scope", lambda *args: True)
    selection._on_start_requested()
    _worker_id, worker = selection._manager.start_worker.call_args.args
    assert worker._image_ids == (1, 2)
    dataset_state_manager.set_selected_images([2])
    assert selection._running_image_ids == (1, 2)
    assert worker._image_ids == (1, 2)
    assert selection._image_ids == (2,)
    selection.shutdown()


@pytest.mark.gui
@pytest.mark.parametrize(
    ("initial_ids", "modifiers", "expected_ids"),
    [
        ([], Qt.KeyboardModifier.NoModifier, (2, 3)),
        ([1], Qt.KeyboardModifier.NoModifier, (2, 3)),
        ([1], Qt.KeyboardModifier.ControlModifier, (1, 2, 3)),
        ([1], Qt.KeyboardModifier.ShiftModifier, (1, 2, 3)),
    ],
)
def test_search_rubber_band_selection_updates_confirmed_review_scope(
    tab, dataset_state_manager, monkeypatch, initial_ids, modifiers, expected_ids
):
    selection = tab.selection_review_widget
    monkeypatch.setattr(
        tab.selected_image_details_widget._rating_score_widget, "populate_from_selection", Mock()
    )
    dataset_state_manager.blockSignals(True)
    dataset_state_manager.set_dataset_images(
        [{"id": image_id, "stored_image_path": f"{image_id}.png"} for image_id in (1, 2, 3)]
    )
    dataset_state_manager.blockSignals(False)
    dataset_state_manager.set_selected_images(initial_ids)
    thumbnail = tab.thumbnail_selector
    thumbnail.graphics_view._drag_modifiers = modifiers
    dragged_items = [Mock(spec=ThumbnailItem, image_id=image_id) for image_id in (2, 3)]
    monkeypatch.setattr(thumbnail.scene, "selectedItems", lambda: dragged_items)

    thumbnail.scene.selectionChanged.emit()

    assert selection._image_ids == expected_ids
    assert f"{len(expected_ids)}枚" in selection.start_button.text()
    assert selection.start_button.isEnabled()
    assert all(f"{image_id}.png" in selection.target_names_label.text() for image_id in expected_ids)
    selection._manager = Mock()
    selection._manager.start_worker.return_value = True
    confirm = Mock(return_value=True)
    monkeypatch.setattr(selection, "_confirm_scope", confirm)
    selection._on_start_requested()
    assert confirm.call_args.args[0] == expected_ids
    _worker_id, worker = selection._manager.start_worker.call_args.args
    assert worker._image_ids == expected_ids

    thumbnail.graphics_view._drag_modifiers = Qt.KeyboardModifier.NoModifier
    dragged_items.clear()
    thumbnail.scene.selectionChanged.emit()
    assert selection._image_ids == ()
    assert selection._running_image_ids == expected_ids
    assert worker._image_ids == expected_ids
    selection.shutdown()


@pytest.mark.gui
def test_search_check_saved_event_refreshes_and_progress_reaches_window(tab, qtbot):
    selection = tab.selection_review_widget
    with qtbot.waitSignal(tab.review_running_status_changed) as signal:
        selection.running_status_changed.emit("チェック中 1 / 2 枚")
    assert signal.args == ["チェック中 1 / 2 枚"]
    selection.review_result_saved.emit(1)
    assert 1 in tab._review_pending_ids
    tab._review_load_timer.stop()


# == 1. 構築 ==================================================================


@pytest.mark.gui
def test_manual_review_reveals_hidden_preview_without_toggling_it_off(tab: SearchTabWidget) -> None:
    tab.framePreviewDetailPanel.hide()

    tab.show_preview_panel()
    assert not tab.framePreviewDetailPanel.isHidden()

    tab.show_preview_panel()
    assert not tab.framePreviewDetailPanel.isHidden()


@pytest.mark.gui
def test_tab_builds_work_area_widgets(tab: SearchTabWidget) -> None:
    """生成で 5 つの公開プロパティが実型で構築される。"""
    assert isinstance(tab.filter_search_panel, FilterSearchPanel)
    assert isinstance(tab.thumbnail_selector, ThumbnailSelectorWidget)
    assert isinstance(tab.image_preview_widget, ImagePreviewWidget)
    assert isinstance(tab.selected_image_details_widget, SelectedImageDetailsWidget)
    assert isinstance(tab.main_splitter, QSplitter)


@pytest.mark.gui
def test_clef_review_uses_injected_config_and_image_database(
    tab: SearchTabWidget, service_container: Mock, db_manager: Mock
) -> None:
    service = tab.selected_image_details_widget.annotation_review_widget._service
    assert service is not None
    assert service._config_service is service_container.config_service
    assert service._db_manager is db_manager


@pytest.mark.gui
def test_invalid_clef_settings_keep_search_tab_usable(
    qtbot, service_container: Mock, db_manager: Mock
) -> None:
    service_container.config_service.get_setting.side_effect = lambda section, key, default=None: (
        "invalid-model" if key == "model" else default
    )
    widget = SearchTabWidget(
        service_container=service_container,
        db_manager=db_manager,
        dataset_state_manager=DatasetStateManager(),
        staging_state_manager=StagingStateManager(),
        worker_service=Mock(),
    )
    qtbot.addWidget(widget)
    try:
        review = widget.selected_image_details_widget.annotation_review_widget
        assert not review.isHidden()
        assert "設定を確認" in review.status_label.text()
        assert not review.evaluate_button.isEnabled()
        assert widget.thumbnail_selector is not None
    finally:
        widget.shutdown()


@pytest.mark.gui
@pytest.mark.parametrize("original_configured", [False, True])
def test_settings_save_replaces_local_clef_files_and_invalidates_results(
    qtbot,
    service_container: Mock,
    db_manager: Mock,
    monkeypatch,
    tmp_path,
    original_configured,
    local_clef_settings,
) -> None:
    """First setup and rotation affect the next explicit request without a restart."""
    from lorairo.gui.window.main_window import MainWindow
    from lorairo.services.annotation_review_service import AnnotationReviewItem, AnnotationReviewResult
    from lorairo.services.annotation_review_store import StoredReviewResult

    # This test isolates settings/HTTP wiring; db_manager is a Mock rather than
    # a SQLAlchemy-backed project. Persistence has its own real-DB tests.
    review_store = Mock()
    review_store.get_current_result.return_value = None

    def save_review(result, threshold, **kwargs):
        review_store.get_current_result.return_value = StoredReviewResult(
            result, threshold, datetime.now(UTC)
        )
        return True

    review_store.save.side_effect = save_review
    monkeypatch.setattr(
        "lorairo.services.annotation_review_store.AnnotationReviewStore", Mock(return_value=review_store)
    )

    package = (
        Path(__file__).resolve().parents[4] / "local_packages/image-annotator-lib/src/image_annotator_lib"
    )
    monkeypatch.setattr(sys.modules["image_annotator_lib"], "__path__", [str(package)])
    from image_annotator_lib.decisions import LocalDecisionClient

    original_config = service_container.config_service
    original_settings = local_clef_settings if original_configured else {}
    original_config.get_setting.side_effect = lambda section, key, default=None: (
        original_settings.get(key, default) if section == "annotation_review" else default
    )
    saved_config = Mock()
    saved_config.get_setting.side_effect = lambda section, key, default=None: (
        local_clef_settings.get(key, default) if section == "annotation_review" else default
    )

    class ReloadingContainer:
        """Model the real container cache and its reload after settings save."""

        def __init__(self):
            self._config = original_config

        @property
        def config_service(self):
            if self._config is None:
                self._config = saved_config
            return self._config

        @config_service.deleter
        def config_service(self):
            self._config = None

        def __getattr__(self, name):
            return getattr(service_container, name)

    container = ReloadingContainer()
    widget = SearchTabWidget(
        service_container=container,
        db_manager=db_manager,
        dataset_state_manager=DatasetStateManager(),
        staging_state_manager=StagingStateManager(),
        worker_service=Mock(),
    )
    qtbot.addWidget(widget)
    review = widget.selected_image_details_widget.annotation_review_widget
    old_service = review._service
    review.set_image(5)
    review._display_result(
        AnnotationReviewResult(
            5,
            "old-result",
            "clef-flash",
            (AnnotationReviewItem("tag_1", "tag", "red_hair", 0.9, "ok"),),
            "completed",
        )
    )
    assert review.current_result is not None
    generation = review._generation
    requests = []
    try:
        # This is the actual MainWindow settings-save reload path, including cache deletion.
        # Annotate may be unavailable; search review must still refresh.
        window = SimpleNamespace(search_tab=widget, annotate_tab=None)
        with patch("lorairo.gui.window.main_window.get_service_container", return_value=container):
            MainWindow._reload_model_widget_after_settings(window)

        service = review._service
        assert service is not None and service is not old_service
        assert service._config_service is saved_config
        assert review._generation > generation
        assert review.current_result is None
        assert "未チェック" in review.status_label.text()
        assert requests == []
        assert service._local_paths == local_clef_settings

        image_path = tmp_path / "review.png"
        Image.new("RGB", (8, 8), "red").save(image_path)
        db_manager.get_image_metadata.return_value = {"id": 5, "stored_image_path": str(image_path)}
        db_manager.get_image_annotations.return_value = {"tags": [{"id": 1, "tag": "red_hair"}]}

        def respond(request):
            requests.append(request)
            payload = json.loads(request.content)
            return httpx.Response(
                200,
                json={
                    "model": "clef-flash",
                    "answers": {key: {"type": "noul", "noul": 0.9} for key in payload["questions"]},
                },
            )

        service._client_factory = partial(LocalDecisionClient, transport=httpx.MockTransport(respond))
        review._on_evaluate_requested()
        qtbot.waitUntil(lambda: "チェック済み" in review.status_label.text(), timeout=3000)

        assert len(requests) == 1
        assert str(requests[0].url) == "http://127.0.0.1:11437/v1/systemone"
        assert requests[0].headers["authorization"] == "Bearer test-runtime-key"
    finally:
        widget.shutdown()


@pytest.mark.gui
def test_failed_saved_clef_config_disables_review_without_breaking_search(
    tab: SearchTabWidget, service_container: Mock
) -> None:
    service_container.config_service.get_setting.side_effect = OSError("Cannot read saved config")

    tab.reload_annotation_review_service()

    review = tab.selected_image_details_widget.annotation_review_widget
    assert review._service is None
    assert "設定を確認" in review.status_label.text()
    assert "Cannot read saved config" in review.status_label.text()
    assert not review.evaluate_button.isEnabled()
    assert tab.thumbnail_selector is not None


class _UnexpectedWiringError(Exception):
    """SERVICE_WIRING_ERRORS のどれにも当たらない、想定外の例外 (#1610)。"""


_WIRING_ERRORS = [pytest.param(exc, id=exc.__name__) for exc in SERVICE_WIRING_ERRORS]


@pytest.mark.gui
@pytest.mark.parametrize("exception_type", _WIRING_ERRORS)
def test_review_reload_known_failure_disables_review_and_keeps_tab(
    tab: SearchTabWidget, service_container: Mock, exception_type: type[Exception]
) -> None:
    """Clef レビュー設定の読込で既知の失敗が起きてもタブは使え、理由はタブ内に出る (#1610)。"""
    service_container.config_service.get_setting.side_effect = exception_type("saved-config-broken")

    tab.reload_annotation_review_service()

    review = tab.selected_image_details_widget.annotation_review_widget
    assert review._service is None
    assert "saved-config-broken" in review.status_label.text()
    assert tab.thumbnail_selector is not None


@pytest.mark.gui
def test_review_reload_unexpected_failure_propagates(tab: SearchTabWidget, service_container: Mock) -> None:
    """想定外の例外は「設定を確認」表示へ偽装せず、呼び出し元へ伝播する (#1610)。"""
    service_container.config_service.get_setting.side_effect = _UnexpectedWiringError("bug")

    with pytest.raises(_UnexpectedWiringError):
        tab.reload_annotation_review_service()


def _raise_in_refinement_wiring(exc: Exception):
    def _raise(_self: SearchTabWidget) -> None:
        raise exc

    return _raise


@pytest.mark.gui
@pytest.mark.parametrize("exception_type", _WIRING_ERRORS)
def test_refinement_wiring_known_failure_keeps_tab_alive(
    qtbot,
    monkeypatch: pytest.MonkeyPatch,
    service_container: Mock,
    db_manager: Mock,
    dataset_state_manager: DatasetStateManager,
    exception_type: type[Exception],
) -> None:
    """refinement の配線で既知の失敗 (tagdb 不可等) が起きてもタブは構築できる (#1610)。"""
    monkeypatch.setattr(
        SearchTabWidget,
        "_resolve_refinement_service",
        _raise_in_refinement_wiring(exception_type("no tagdb")),
    )

    widget = SearchTabWidget(
        service_container=service_container,
        db_manager=db_manager,
        dataset_state_manager=dataset_state_manager,
        staging_state_manager=StagingStateManager(),
        worker_service=Mock(),
    )
    qtbot.addWidget(widget)

    assert widget.thumbnail_selector is not None
    assert widget.selected_image_details_widget._refinement_service is None


@pytest.mark.gui
def test_refinement_wiring_unexpected_failure_propagates(
    qtbot,
    monkeypatch: pytest.MonkeyPatch,
    service_container: Mock,
    db_manager: Mock,
    dataset_state_manager: DatasetStateManager,
) -> None:
    """想定外の例外は握らず、タブ構築 (MainWindow の初期化失敗経路) へ伝播する (#1610)。"""
    monkeypatch.setattr(
        SearchTabWidget,
        "_resolve_refinement_service",
        _raise_in_refinement_wiring(_UnexpectedWiringError()),
    )

    with pytest.raises(_UnexpectedWiringError):
        SearchTabWidget(
            service_container=service_container,
            db_manager=db_manager,
            dataset_state_manager=dataset_state_manager,
            staging_state_manager=StagingStateManager(),
            worker_service=Mock(),
        )


@pytest.mark.gui
def test_splitter_orientations_follow_ui_ssot(tab: SearchTabWidget) -> None:
    """work area=Horizontal / preview-details=Vertical / 折り畳み不可 (#865 SSoT)。"""
    assert tab.main_splitter.orientation() == Qt.Orientation.Horizontal
    assert tab.splitterPreviewDetails.orientation() == Qt.Orientation.Vertical
    assert tab.main_splitter.childrenCollapsible() is False


# == 2. DI 契約 ===============================================================


@pytest.mark.gui
def test_di_retains_injected_dependencies(
    tab: SearchTabWidget,
    service_container: Mock,
    db_manager: Mock,
    dataset_state_manager: DatasetStateManager,
) -> None:
    """注入した service_container / db_manager / dataset_state_manager / worker_service を保持する。"""
    assert tab._service_container is service_container
    assert tab._db_manager is db_manager
    assert tab._dataset_state_manager is dataset_state_manager
    assert tab._worker_service is not None


@pytest.mark.gui
def test_refinement_ignore_routes_to_injected_db_manager(
    tab: SearchTabWidget, service_container: Mock, db_manager: Mock
) -> None:
    """ignore 保存先が注入 db_manager の session factory に追従する (#978)。

    タブは container プロパティではなく ``create_refinement_service`` を
    注入 db_manager の session factory で呼び、その戻り値を詳細ペインへ配線する。
    """
    service_container.create_refinement_service.assert_called_once_with(
        db_manager.image_repo.session_factory
    )
    assert (
        tab.selected_image_details_widget._refinement_service
        is service_container.create_refinement_service.return_value
    )


@pytest.mark.gui
def test_di_graceful_with_none_state_managers(qtbot, service_container: Mock, db_manager: Mock) -> None:
    """dataset / staging / worker が None でも例外なく構築でき、refresh() も安全。"""
    widget = SearchTabWidget(
        service_container=service_container,
        db_manager=db_manager,
        dataset_state_manager=None,
        staging_state_manager=None,
        worker_service=None,
    )
    qtbot.addWidget(widget)

    assert widget._dataset_state_manager is None
    assert widget._worker_service is None
    # DB 状態バー再計算のみで、None 依存に触れず例外を出さない
    widget.refresh()


@pytest.mark.gui
def test_missing_db_manager_aborts_construction(qtbot, service_container: Mock) -> None:
    """検索は db_manager 必須。None だと SearchFilterService 生成で ValueError を送出する。"""
    with pytest.raises(ValueError):
        SearchTabWidget(
            service_container=service_container,
            db_manager=None,
            dataset_state_manager=DatasetStateManager(),
            staging_state_manager=StagingStateManager(),
            worker_service=None,
        )
    # 構築途中で失敗したウィジェットは例外の traceback と循環参照になり、次のテストで worker
    # スレッドの GC に回収されると Qt の破棄が別スレッドで走りセグフォする (#1077/#1090)。
    # メインスレッドでここで回収しておく。
    gc.collect()


# == 3. #865 splitter orientation 再適用 ======================================


@pytest.mark.gui
def test_apply_designed_orientations_recovers_from_restore_state(tab: SearchTabWidget) -> None:
    """restoreState で巻き戻った向きを .ui SSoT (Horizontal/Vertical) へ復元する (#865)。"""
    # restoreState は orientation も復元するため、旧 Vertical state を流し込むと向きが巻き戻る
    tab.main_splitter.setOrientation(Qt.Orientation.Vertical)
    stale_state = tab.main_splitter.saveState()
    tab.main_splitter.setOrientation(Qt.Orientation.Horizontal)
    tab.main_splitter.restoreState(stale_state)
    # #865 回帰の再現: restoreState で Vertical へ巻き戻る
    assert tab.main_splitter.orientation() == Qt.Orientation.Vertical
    tab.splitterPreviewDetails.setOrientation(Qt.Orientation.Horizontal)

    tab.apply_designed_splitter_orientations()

    assert tab.main_splitter.orientation() == Qt.Orientation.Horizontal
    assert tab.splitterPreviewDetails.orientation() == Qt.Orientation.Vertical


@pytest.mark.gui
def test_restore_layout_state_keeps_designed_orientation(tab: SearchTabWidget) -> None:
    """横保存状態を縦設計の splitter に restore しても designed orientation を維持する (#865)。"""
    from PySide6.QtCore import QSettings

    settings = QSettings("lorairo-test", "search-tab-layout")
    settings.clear()
    # preview は設計上 Vertical。横状態を保存してから復元する。
    tab.preview_splitter.setOrientation(Qt.Orientation.Horizontal)
    settings.setValue("splitter/preview_details", tab.preview_splitter.saveState())
    settings.setValue("splitter/main_work_area", tab.main_splitter.saveState())

    restored = tab.restore_layout_state(settings)

    assert restored is True
    # restore 後に designed orientation が再適用される
    assert tab.preview_splitter.orientation() == Qt.Orientation.Vertical
    assert tab.main_splitter.orientation() == Qt.Orientation.Horizontal


@pytest.mark.gui
def test_save_layout_state_writes_both_splitters(tab: SearchTabWidget) -> None:
    """main と preview の両 splitter を保存する (#869 preview 取りこぼし防止)。"""
    from PySide6.QtCore import QSettings

    settings = QSettings("lorairo-test", "search-tab-layout-save")
    settings.clear()
    tab.save_layout_state(settings)

    assert settings.value("splitter/main_work_area") is not None
    assert settings.value("splitter/preview_details") is not None


# == 4. 検索 / フィルタ統合 ===================================================


@pytest.mark.gui
def test_load_images_from_db_triggers_filter_panel_search(tab: SearchTabWidget) -> None:
    """load_images_from_db() は filterSearchPanel の検索トリガへ委譲する。"""
    tab._filter_search_panel._on_search_requested = Mock()

    tab.load_images_from_db()

    tab._filter_search_panel._on_search_requested.assert_called_once_with()


# == 5. サムネ → プレビュー / 上方 Signal =====================================


@pytest.mark.gui
def test_thumbnail_selection_forwards_to_preview(
    qtbot, service_container: Mock, db_manager: Mock, monkeypatch
) -> None:
    """thumbnail.image_selected → image_preview.load_image へ接続される。"""
    # 接続は構築時に bind されるため、構築前に load_image を Mock 化して捕捉する
    mock_load = Mock()
    monkeypatch.setattr(ImagePreviewWidget, "load_image", mock_load)
    widget = SearchTabWidget(
        service_container=service_container,
        db_manager=db_manager,
        dataset_state_manager=DatasetStateManager(),
        staging_state_manager=StagingStateManager(),
        worker_service=Mock(),
    )
    qtbot.addWidget(widget)

    path = Path("sample.png")
    widget.thumbnail_selector.image_selected.emit(path)

    mock_load.assert_called_once_with(path)


@pytest.mark.gui
def test_stage_selected_forwards_to_top_signal(tab: SearchTabWidget, qtbot) -> None:
    """thumbnail.stage_selected_requested → stage_to_annotation_requested を上方 emit する。"""
    with qtbot.waitSignal(tab.stage_to_annotation_requested, timeout=1000) as blocker:
        tab.thumbnail_selector.stage_selected_requested.emit([1, 2])
    assert blocker.args == [[1, 2]]


@pytest.mark.gui
def test_quick_tag_request_opens_dialog_in_tab(tab: SearchTabWidget, monkeypatch) -> None:
    """thumbnail.quick_tag_requested はタブ内の _show_quick_tag_dialog を起動する (#896)。"""
    opened: list[list[int]] = []
    monkeypatch.setattr(tab, "_show_quick_tag_dialog", lambda ids: opened.append(ids))

    tab.thumbnail_selector.quick_tag_requested.emit([7])

    assert opened == [[7]]


@pytest.mark.gui
def test_show_quick_tag_dialog_empty_ids_noop(tab: SearchTabWidget, monkeypatch) -> None:
    """空 image_ids ではダイアログを起動しない (#896)。"""
    from lorairo.gui.tab import search_tab as search_tab_module

    created: list[object] = []
    monkeypatch.setattr(search_tab_module, "QuickTagDialog", lambda *a, **k: created.append(object()))

    tab._show_quick_tag_dialog([])

    assert created == []


@pytest.mark.gui
def test_handle_quick_tag_add_success_emits_status(tab: SearchTabWidget, qtbot) -> None:
    """書込成功で status_message を emit し dataset キャッシュを更新する (#896)。"""
    tab._image_db_write_service = Mock()
    tab._image_db_write_service.add_tag_batch.return_value = True
    tab._dataset_state_manager = Mock()
    tab._dataset_state_manager.get_image_by_id.return_value = None

    with qtbot.waitSignal(tab.status_message, timeout=1000) as blocker:
        tab._handle_quick_tag_add([1, 2], "portrait")

    assert "portrait" in blocker.args[0]
    tab._image_db_write_service.add_tag_batch.assert_called_once_with([1, 2], "portrait")
    tab._dataset_state_manager.refresh_images.assert_called_once_with([1, 2])


@pytest.mark.gui
def test_handle_quick_tag_add_failure_shows_critical(tab: SearchTabWidget, monkeypatch) -> None:
    """書込失敗で QMessageBox.critical を表示する (#896)。"""
    tab._image_db_write_service = Mock()
    tab._image_db_write_service.add_tag_batch.return_value = False
    calls: list[bool] = []
    monkeypatch.setattr("lorairo.gui.tab.search_tab.show_critical", lambda *a, **k: calls.append(True))

    tab._handle_quick_tag_add([1], "x")

    assert calls == [True]


# == 6. 選択 → 詳細反映 =======================================================


@pytest.mark.gui
class TestSelectionToDetails:
    """選択件数に応じた詳細パネル表示更新 (0 件 / 1 件 / 複数件) の分岐検証。"""

    def test_no_selection_clears_display_when_no_current_image(self, tab: SearchTabWidget) -> None:
        """選択リストも詳細パネルの表示画像も無い場合のみ詳細を full clear する (#1222)。"""
        widget = Mock()
        widget.current_image_id = None
        tab._selected_image_details_widget = widget

        tab._handle_selection_changed_for_rating([])

        widget._clear_display.assert_called_once_with()

    def test_no_selection_keeps_display_when_widget_shows_image(self, tab: SearchTabWidget) -> None:
        """選択リストが空でも詳細ウィジェットが画像表示中なら full clear しない (#1222)。

        selected_image_ids (バッチ選択) と詳細ウィジェットの current_image_id (表示中の単一画像)
        は独立した状態。バッチ選択解除で selection_changed([]) が来ても、full clear
        (_clear_display → current_image_id=None) は tag_metadata/refinement worker の結果を
        image_id 照合で破棄させ、タグ/キャプションが空のまま復旧しなくなる。判定は詳細ウィジェット
        自身の current_image_id で行う (DSM の _all_images キャッシュ外から DB 直読みした表示画像も
        保持するため、#1228 Codex P2)。加えて rating エディタは batch モードから single モードへ
        戻す (deselect 後の Save が stale なバッチ選択に効かないように、#1228 Codex P2)。
        """
        widget = Mock()
        widget.current_image_id = 1033  # 詳細ウィジェットが画像表示中
        widget.current_details = Mock(
            image_id=1033,
            manual_rating_value="PG",
            manual_score_value=6,
            ai_rating_value="PG",
            ai_score_value=7,
        )
        tab._selected_image_details_widget = widget

        tab._handle_selection_changed_for_rating([])

        widget._clear_display.assert_not_called()
        # rating エディタを表示中画像で single モードへ戻す (batch モード残留を防ぐ)
        widget._rating_score_widget.populate_from_image_data.assert_called_once()
        called_arg = widget._rating_score_widget.populate_from_image_data.call_args[0][0]
        assert called_arg["id"] == 1033

    def test_single_selection_populates_from_image_data(self, tab: SearchTabWidget) -> None:
        widget = Mock()
        tab._selected_image_details_widget = widget
        image_data = {"id": 5, "rating": "PG"}
        tab._dataset_state_manager = Mock()
        tab._dataset_state_manager.get_image_by_id.return_value = image_data

        tab._handle_selection_changed_for_rating([5])

        widget.update_target_scope.assert_called_once_with(1, 5)
        tab._dataset_state_manager.get_image_by_id.assert_called_once_with(5)
        widget._rating_score_widget.populate_from_image_data.assert_called_once_with(image_data)

    def test_single_selection_skips_repopulate_when_already_showing_current_image(
        self, tab: SearchTabWidget
    ) -> None:
        """詳細パネルで既に単一表示中の current_image と同一 ID なら再 populate しない (#1543)。"""
        widget = Mock()
        widget.current_image_id = 5
        widget._rating_score_widget._is_batch_mode = False
        tab._selected_image_details_widget = widget
        tab._dataset_state_manager = Mock()
        tab._dataset_state_manager.current_image_id = 5

        tab._handle_selection_changed_for_rating([5])

        tab._dataset_state_manager.get_image_by_id.assert_not_called()
        widget._rating_score_widget.populate_from_image_data.assert_not_called()

    def test_single_selection_ensures_annotations_loaded_when_lazy(self, tab: SearchTabWidget) -> None:
        """未ロード (tags 無し) の単一選択では _ensure_annotations_loaded を呼んでから populate する (#1543)。"""
        widget = Mock()
        widget.current_image_id = None
        tab._selected_image_details_widget = widget
        image_data: dict[str, object] = {"id": 5, "stored_image_path": "5.png"}
        dsm = Mock()
        dsm.current_image_id = None
        dsm._annotation_invalidated_ids = set()
        dsm.get_image_by_id.return_value = image_data
        dsm._ensure_annotations_loaded.side_effect = lambda d: d.update(
            {"tags": [], "manual_rating_value": "R"}
        )
        tab._dataset_state_manager = dsm

        tab._handle_selection_changed_for_rating([5])

        dsm._ensure_annotations_loaded.assert_called_once_with(image_data)
        widget._rating_score_widget.populate_from_image_data.assert_called_once_with(image_data)

    def test_multiple_selection_populates_from_selection(self, tab: SearchTabWidget) -> None:
        widget = Mock()
        tab._selected_image_details_widget = widget
        tab._db_manager = Mock()

        tab._handle_selection_changed_for_rating([1, 2, 3])

        widget._rating_score_widget.populate_from_selection.assert_called_once_with(
            [1, 2, 3], tab._db_manager
        )


# == 7. rating / score 編集 (ImageDBWriteService 経由) =========================


@pytest.mark.gui
class TestRatingScoreEditing:
    """詳細パネル編集シグナルが ImageDBWriteService 経由で書き込まれる配線の検証。"""

    def test_rating_changed_writes_and_refreshes(self, tab: SearchTabWidget) -> None:
        tab._image_db_write_service = Mock()
        tab._image_db_write_service.update_rating.return_value = True
        tab._dataset_state_manager = Mock()

        tab._handle_rating_changed(5, "PG")

        tab._image_db_write_service.update_rating.assert_called_once_with(5, "PG")
        tab._dataset_state_manager.refresh_image_annotations.assert_called_once_with(5)
        tab._dataset_state_manager.refresh_image.assert_not_called()

    def test_score_changed_writes_and_refreshes(self, tab: SearchTabWidget) -> None:
        tab._image_db_write_service = Mock()
        tab._image_db_write_service.update_score.return_value = True
        tab._dataset_state_manager = Mock()

        tab._handle_score_changed(5, 80)

        tab._image_db_write_service.update_score.assert_called_once_with(5, 80)
        tab._dataset_state_manager.refresh_image_annotations.assert_called_once_with(5)
        tab._dataset_state_manager.refresh_image.assert_not_called()

    def test_batch_rating_changed_writes_batch(self, tab: SearchTabWidget) -> None:
        tab._image_db_write_service = Mock()
        tab._image_db_write_service.update_rating_batch.return_value = True
        tab._dataset_state_manager = Mock()

        tab._handle_batch_rating_changed([1, 2], "X")

        tab._image_db_write_service.update_rating_batch.assert_called_once_with([1, 2], "X")
        tab._dataset_state_manager.refresh_images.assert_called_once_with([1, 2])

    def test_batch_score_changed_writes_batch(self, tab: SearchTabWidget) -> None:
        tab._image_db_write_service = Mock()
        tab._image_db_write_service.update_score_batch.return_value = True
        tab._dataset_state_manager = Mock()

        tab._handle_batch_score_changed([1, 2], 50)

        tab._image_db_write_service.update_score_batch.assert_called_once_with([1, 2], 50)
        tab._dataset_state_manager.refresh_images.assert_called_once_with([1, 2])


# == 8. パネルトグル ==========================================================


@pytest.mark.gui
class TestPanelToggle:
    """フィルタ / プレビューパネルの表示トグルと splitter サイズ退避/復元の検証。"""

    def test_toggle_filter_panel_hides_then_restores(self, tab: SearchTabWidget) -> None:
        panel = tab.frameFilterSearchPanel
        assert panel.isHidden() is False

        tab.toggle_filter_panel()
        assert panel.isHidden() is True
        # 非表示化の直前に splitter サイズを退避している
        assert tab._main_splitter_sizes_before_filter_hide is not None

        tab.toggle_filter_panel()
        assert panel.isHidden() is False

    def test_toggle_preview_panel_hides_then_restores(self, tab: SearchTabWidget) -> None:
        panel = tab.framePreviewDetailPanel
        assert panel.isHidden() is False

        tab.toggle_preview_panel()
        assert panel.isHidden() is True
        assert tab._main_splitter_sizes_before_preview_hide is not None

        tab.toggle_preview_panel()
        assert panel.isHidden() is False


# == 9. 入口 Signal ===========================================================


@pytest.mark.gui
class TestEntrySignals:
    """取り込み / ステージ / エクスポートの入口ボタン → 上方 Signal。"""

    def test_import_button_emits_import_requested(self, tab: SearchTabWidget, qtbot) -> None:
        assert tab.pushButtonImport.text() == "取り込み…"
        with qtbot.waitSignal(tab.import_requested, timeout=1000):
            tab.pushButtonImport.click()

    def test_old_dataset_bar_widgets_are_gone(self, tab: SearchTabWidget) -> None:
        """旧帯 (パス表示・選択・設定) は #1680 で「取り込み…」ボタン 1 つに置き換えた。"""
        for name in (
            "lineEditDatasetPath",
            "pushButtonSelectDataset",
            "pushButtonSettings",
            "labelDataset",
        ):
            assert not hasattr(tab, name)

    def test_export_button_emits(self, tab: SearchTabWidget, qtbot) -> None:
        with qtbot.waitSignal(tab.export_requested, timeout=1000):
            tab.btnExportData.click()

    def test_stage_button_emits_with_selected_ids(self, tab: SearchTabWidget, qtbot) -> None:
        tab._dataset_state_manager = Mock()
        tab._dataset_state_manager.selected_image_ids = [3, 4]

        with qtbot.waitSignal(tab.stage_to_annotation_requested, timeout=1000) as blocker:
            tab.pushButtonStageToBatchTag.click()

        assert blocker.args == [[3, 4]]


# == 10. MainWindow → タブ スロット ===========================================


@pytest.mark.gui
class TestSlots:
    """MainWindow から駆動されるラベル更新スロットの検証。"""

    def test_set_db_info_updates_label(self, tab: SearchTabWidget) -> None:
        tab.set_db_info("DB: /tmp/x", "tooltip")
        assert tab.labelDbInfo.text() == "DB: /tmp/x"
        assert tab.labelDbInfo.toolTip() == "tooltip"

    def test_set_export_target_count_updates_label(self, tab: SearchTabWidget) -> None:
        tab.set_export_target_count(42)
        assert "42" in tab.labelExportTarget.text()


# == 11. 負アサート ===========================================================


@pytest.mark.gui
def test_tab_does_not_host_annotate_responsibilities(tab: SearchTabWidget) -> None:
    """SearchTab は pipeline / annotate batch-tag 表示の責務を抱えない (#869 境界)。"""
    # PipelineControlService / 推論台帳など annotate 固有の状態を持たない
    assert not hasattr(tab, "_pipeline_composition_service")
    assert not hasattr(tab, "batchTagAnnotationDisplay")

    # NOTE: AnnotationDataDisplayWidget は詳細パネルの閲覧面として SearchTab に属するため除外しない。
    # ここで弾くのは annotate バッチ実行系 (pipeline / 推論台帳 / バッチタグ付与) の widget。
    forbidden = {
        "PipelineStageTableWidget",
        "InferenceLedgerWidget",
        "BatchTagAddWidget",
        "PreflightSummaryWidget",
    }
    for child in tab.findChildren(QWidget):
        assert type(child).__name__ not in forbidden


def test_shutdown_stops_crop_launcher_and_details_workers(tab: SearchTabWidget) -> None:
    """shutdown はクロップ翻訳 worker と詳細ペインの worker を止める (#1355 Codex P2)。"""
    launcher = Mock()
    tab._crop_dialog_launcher = launcher
    details = Mock()
    tab._selected_image_details_widget = details

    tab.shutdown()

    launcher.shutdown.assert_called_once_with()
    details.shutdown.assert_called_once_with()


@pytest.mark.gui
def test_search_tab_opens_image_comparison_from_thumbnail_menu(tab, monkeypatch) -> None:
    """検索タブは比較項目を有効化し、比較要求をランチャーへ渡す (#1399)。"""
    assert tab._thumbnail_selector._compare_action_enabled is True
    opened: list[list[int]] = []
    monkeypatch.setattr(tab._image_comparison_launcher, "open", lambda ids: opened.append(ids) or True)
    tab._thumbnail_selector.compare_requested.emit([3, 4])
    assert opened == [[3, 4]]


@pytest.mark.gui
def test_search_rubber_band_selection_syncs_rating_score_batch_mode(
    tab: SearchTabWidget, dataset_state_manager, monkeypatch
) -> None:
    """ラバーバンド選択 (selection_synced) で Rating/Score カードがバッチモードに遷移する (#1535)。"""
    populate_mock = Mock()
    monkeypatch.setattr(
        tab.selected_image_details_widget._rating_score_widget,
        "populate_from_selection",
        populate_mock,
    )
    dataset_state_manager.set_dataset_images(
        [{"id": image_id, "stored_image_path": f"{image_id}.png"} for image_id in (1, 2, 3)]
    )
    thumbnail = tab.thumbnail_selector
    thumbnail.graphics_view._drag_modifiers = Qt.KeyboardModifier.NoModifier
    dragged_items = [Mock(spec=ThumbnailItem, image_id=image_id) for image_id in (1, 2)]
    monkeypatch.setattr(thumbnail.scene, "selectedItems", lambda: dragged_items)

    thumbnail.scene.selectionChanged.emit()

    populate_mock.assert_called_once_with([1, 2], tab._db_manager)


@pytest.mark.gui
def test_rating_score_error_surfaced_on_label_status(tab: SearchTabWidget, monkeypatch) -> None:
    """Issue #1553: Rating/Score 更新エラーが labelStatus に反映される。"""
    monkeypatch.setattr("lorairo.gui.tab.search_tab.show_warning", lambda *a, **kw: None)
    tab._notify_rating_score_error("スコアの更新に失敗しました")
    assert tab.labelStatus.text() == "スコアの更新に失敗しました"


@pytest.mark.gui
def test_details_save_failed_surfaced_on_label_status(tab: SearchTabWidget) -> None:
    """Issue #1553: 詳細パネルのタグ保存失敗が labelStatus に反映される。"""
    tab._on_details_save_failed("タグ保存に失敗しました")
    assert tab.labelStatus.text() == "タグ保存に失敗しました"


# -- プロジェクト横断の検索・コピー・版の作成の導線 (#1661) ----------------------


class _FakeDialog:
    """ダイアログの代わりに、渡された引数と exec の呼び出しを記録する。"""

    def __init__(self, *args, **kwargs) -> None:
        self.args = args
        self.kwargs = kwargs
        self.exec_calls = 0
        self.images_copied = Mock()
        self.version_built = Mock()

    def exec(self) -> int:
        self.exec_calls += 1
        return 0


@pytest.mark.gui
def test_action_toolbar_has_cross_project_and_version_buttons(tab) -> None:
    """アクションツールバーに「他のプロジェクトから探す…」「選んだ画像から版を作る…」がある。"""
    assert tab.pushButtonCrossProjectSearch.text() == "他のプロジェクトから探す…"
    assert tab.pushButtonBuildVersion.text() == "選んだ画像から版を作る…"
    assert tab.pushButtonCrossProjectSearch.isEnabled()
    assert tab.pushButtonBuildVersion.isEnabled()
    layout = tab.horizontalLayout_actionToolbar
    assert layout.indexOf(tab.pushButtonCrossProjectSearch) == 1
    assert layout.indexOf(tab.pushButtonBuildVersion) == 2


@pytest.mark.gui
def test_cross_project_button_opens_dialog_with_current_project_and_filter(
    tab, db_manager, service_container, monkeypatch, tmp_path
) -> None:
    """横断検索ダイアログへ現在のプロジェクト・セッション・フィルタ条件を渡し、取り込み後に再検索する。"""
    from lorairo.gui.tab import search_tab

    created: list[_FakeDialog] = []

    def make_dialog(*args, **kwargs):
        dialog = _FakeDialog(*args, **kwargs)
        created.append(dialog)
        return dialog

    monkeypatch.setattr(search_tab, "CrossProjectSearchDialog", make_dialog)
    monkeypatch.setattr(tab, "_current_project_root", lambda: tmp_path)
    reload = Mock()
    monkeypatch.setattr(tab, "load_images_from_db", reload)

    tab.pushButtonCrossProjectSearch.click()

    (dialog,) = created
    assert dialog.exec_calls == 1
    assert dialog.kwargs["target_root"] == tmp_path
    assert dialog.kwargs["target_session_factory"] is db_manager.image_repo.session_factory
    assert dialog.kwargs["project_service"] is service_container.project_management_service
    # 表示文と条件は、検索タブのフィルタ入力から作ったもの。Issue #1681: GUI の検索は
    # レーティング条件が無ければ R / X / XXX も含めてすべて対象にする
    assert dialog.kwargs["criteria_text"] == "すべての画像"
    criteria = dialog.kwargs["criteria_factory"]()
    assert criteria.keyword_groups is None
    assert criteria.include_nsfw is True
    (slot,) = dialog.images_copied.connect.call_args.args

    messages: list[str] = []
    tab.status_message.connect(messages.append)
    slot([7, 8])
    reload.assert_called_once_with()
    assert messages == ["他のプロジェクトから 2 枚を取り込みました"]


@pytest.mark.gui
def test_cross_project_button_with_invalid_filter_does_not_open(tab, monkeypatch) -> None:
    """フィルタ条件が不正ならダイアログを開かず、ステータスで知らせる。"""
    from lorairo.gui.tab import search_tab

    opened = Mock()
    monkeypatch.setattr(search_tab, "CrossProjectSearchDialog", opened)
    monkeypatch.setattr(tab.filter_search_panel, "build_cross_project_query", lambda: None)
    messages: list[str] = []
    tab.status_message.connect(messages.append)

    tab.pushButtonCrossProjectSearch.click()

    opened.assert_not_called()
    assert messages == ["検索条件を確認してください (他のプロジェクトを検索できません)"]


@pytest.mark.gui
def test_build_version_button_requires_selection(tab, monkeypatch) -> None:
    """画像を選んでいなければ版の作成ダイアログを開かない。"""
    from lorairo.gui.tab import search_tab

    opened = Mock()
    monkeypatch.setattr(search_tab, "DatasetVersionBuildDialog", opened)
    messages: list[str] = []
    tab.status_message.connect(messages.append)

    tab.pushButtonBuildVersion.click()

    opened.assert_not_called()
    assert messages == ["版に入れる画像を選んでください"]


@pytest.mark.gui
def test_build_version_button_opens_dialog_with_selected_images(
    tab, dataset_state_manager, monkeypatch
) -> None:
    """選択中の画像 ID を版の作成ダイアログへ渡し、作成後に利用データセットを取り直す。"""
    from lorairo.gui.tab import search_tab

    created: list[_FakeDialog] = []

    def make_dialog(*args, **kwargs):
        dialog = _FakeDialog(*args, **kwargs)
        created.append(dialog)
        return dialog

    monkeypatch.setattr(search_tab, "DatasetVersionBuildDialog", make_dialog)
    dataset_state_manager.set_dataset_images(
        [{"id": 3, "stored_image_path": "3.png"}, {"id": 5, "stored_image_path": "5.png"}]
    )
    dataset_state_manager.set_selected_images([5, 3])
    refresh = Mock()
    monkeypatch.setattr(tab.selected_image_details_widget, "refresh_dataset_usage", refresh)

    tab.pushButtonBuildVersion.click()

    (dialog,) = created
    assert dialog.exec_calls == 1
    assert list(dialog.args[1]) == list(dataset_state_manager.selected_image_ids)
    (slot,) = dialog.version_built.connect.call_args.args
    slot(12, [5, 3])
    refresh.assert_called_once_with()


@pytest.mark.gui
def test_details_panel_origin_section_is_wired(tab) -> None:
    """DB があれば詳細パネルの「由来」セクションを配線して表示する。"""
    assert tab.selected_image_details_widget.image_origin_widget.isHidden() is False


@pytest.mark.gui
def test_version_built_invalidates_annotations_and_reruns_search(
    tab, dataset_state_manager, monkeypatch
) -> None:
    """版の作成は通常タグを同期するので、版の画像のアノテーションを無効化して検索をやり直す。"""
    invalidate = Mock()
    monkeypatch.setattr(dataset_state_manager, "invalidate_annotations", invalidate)
    reload = Mock()
    monkeypatch.setattr(tab, "load_images_from_db", reload)
    monkeypatch.setattr(tab.selected_image_details_widget, "refresh_dataset_usage", Mock())

    tab._on_version_built(12, [5, 3])

    invalidate.assert_called_once_with([5, 3])
    reload.assert_called_once_with()


@pytest.mark.gui
def test_copy_refreshes_origin_of_displayed_image(tab, dataset_state_manager, monkeypatch) -> None:
    """表示中の画像がコピー (由来の追加) の対象なら、同じ画像 ID でも由来を読み直す。"""
    details = tab.selected_image_details_widget
    details.current_image_id = 7
    refresh_origins = Mock()
    monkeypatch.setattr(details, "refresh_image_origins", refresh_origins)
    invalidate = Mock()
    monkeypatch.setattr(dataset_state_manager, "invalidate_annotations", invalidate)
    monkeypatch.setattr(tab, "load_images_from_db", Mock())

    tab._on_cross_project_images_copied([7, 8])

    refresh_origins.assert_called_once_with()
    # link では既存の画像にアノテーションを足すので、キャッシュも無効化する
    invalidate.assert_called_once_with([7, 8])


@pytest.mark.gui
def test_copy_does_not_refresh_origin_of_unaffected_image(tab, monkeypatch) -> None:
    """表示中の画像がコピーの対象外なら由来を読み直さない。"""
    details = tab.selected_image_details_widget
    details.current_image_id = 99
    refresh_origins = Mock()
    monkeypatch.setattr(details, "refresh_image_origins", refresh_origins)
    monkeypatch.setattr(tab, "load_images_from_db", Mock())

    tab._on_cross_project_images_copied([7, 8])

    refresh_origins.assert_not_called()


@pytest.mark.gui
def test_refresh_after_project_merge_reloads_details_of_merged_images(
    tab, dataset_state_manager, monkeypatch
) -> None:
    """統合で既存の画像にまとめても画像 ID は変わらないので、由来とデータセット利用状況を読み直す (#1660)。"""
    details = tab.selected_image_details_widget
    details.current_image_id = 7
    refresh_origins = Mock()
    monkeypatch.setattr(details, "refresh_image_origins", refresh_origins)
    refresh_usage = Mock()
    monkeypatch.setattr(details, "refresh_dataset_usage", refresh_usage)
    invalidate = Mock()
    monkeypatch.setattr(dataset_state_manager, "invalidate_annotations", invalidate)
    reload = Mock()
    monkeypatch.setattr(tab, "load_images_from_db", reload)

    tab.refresh_after_project_merge([7, 8])

    invalidate.assert_called_once_with([7, 8])
    refresh_origins.assert_called_once_with()
    refresh_usage.assert_called_once_with()
    reload.assert_called_once_with()

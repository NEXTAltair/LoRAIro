"""MainWindow ユニットテスト

責任分離後のMainWindowのビジネスロジックをテスト
- データベースアクセスロジック
- エラーハンドリング
- サービス統合

Note: これらのテストはGUIコンポーネントを実際に作成せず、
ビジネスロジックのみをテストします。
"""

from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

# NOTE: #869 で以下のロジックは SearchTabWidget へ移送された。これらの振る舞い
# 検証は tests/unit/gui/tab/test_search_tab.py が担う:
#   - ImageDBWriteService 配線 (_setup_image_db_write_service) と
#     SelectedImageDetailsWidget / ImagePreviewWidget の DatasetStateManager 接続
#   - バッチ Rating/Score 書込 (_handle_batch_rating_changed / _handle_batch_score_changed)
#   - 選択変更 → 詳細表示クリア (_handle_selection_changed_for_rating)


class TestMainWindowAnnotationCompletion:
    """アノテーション完了ハンドラーテスト"""

    @pytest.fixture
    def mock_window_with_annotation(self):
        """アノテーション完了テスト用のモックMainWindow"""
        window = Mock()
        window._closing = False
        window.dataset_state_manager = Mock()
        window.db_manager = Mock()
        window.db_manager.repository = Mock()
        window.statusBar = Mock(return_value=Mock())
        return window

    @staticmethod
    def _make_execution_result(results):
        """AnnotationWorker.execute() が返す現行形式の結果を構築する (#1187)"""
        from lorairo.gui.workers.annotation_worker import AnnotationExecutionResult

        return AnnotationExecutionResult(
            results=results,
            total_images=len(results),
            models_used=["model1"],
        )

    def test_on_annotation_finished_schedules_annotation_refresh(self, mock_window_with_annotation):
        """完了ハンドラはモーダルを出さず内訳パネルへ結果を渡し、pHash で再取得を予約する (#1682)。"""
        from lorairo.gui.window.main_window import MainWindow

        result = self._make_execution_result(
            {
                "abc123def456": {"model1": Mock()},
                "xyz789ghi012": {"model1": Mock()},
            }
        )
        result.execution_notes = ["model1: CPU で実行しました"]

        MainWindow._on_annotation_finished(mock_window_with_annotation, result)

        # 完了サマリーダイアログは廃止。失敗画像 (無し) と補足を「内訳」パネルへ渡すだけ
        mock_window_with_annotation.run_details_dialog.set_run_result.assert_called_once_with(
            [], ["model1: CPU で実行しました"], []
        )
        mock_window_with_annotation.dataset_state_manager.refresh_annotations_after_execution.assert_called_once_with(
            {"abc123def456", "xyz789ghi012"}
        )
        mock_window_with_annotation.db_manager.image_repo.find_image_ids_by_phashes_multi.assert_not_called()
        mock_window_with_annotation.dataset_state_manager.refresh_images.assert_not_called()

    def test_on_annotation_finished_passes_failed_images_to_details_panel(
        self, mock_window_with_annotation
    ):
        """失敗画像は「内訳」パネルのやり直し対象として渡す (#1682)。"""
        from lorairo.gui.window.main_window import MainWindow
        from lorairo.gui.workers.annotation_worker import ModelErrorDetail

        result = self._make_execution_result({"abc": {"model1": Mock()}})
        result.model_errors = [
            ModelErrorDetail(
                model_name="model1", image_path="a.png", error_message="x", raw_image_path="/d/a.png"
            )
        ]

        MainWindow._on_annotation_finished(mock_window_with_annotation, result)

        # 失敗画像に加え、DB に残らない L1 エラーの詳細 (model_errors) も内訳パネルへ渡す (Codex P2)
        mock_window_with_annotation.run_details_dialog.set_run_result.assert_called_once_with(
            ["/d/a.png"], [], result.model_errors
        )

    def test_on_annotation_finished_handles_empty_result(self, mock_window_with_annotation):
        """空の結果でもエラーが発生しない"""
        from lorairo.gui.window.main_window import MainWindow

        result = self._make_execution_result({})

        MainWindow._on_annotation_finished(mock_window_with_annotation, result)

        mock_window_with_annotation.run_details_dialog.set_run_result.assert_called_once()
        # 結果が空なら pHash 検索は行わない
        assert not mock_window_with_annotation.db_manager.image_repo.find_image_ids_by_phashes_multi.called
        mock_window_with_annotation.dataset_state_manager.refresh_annotations_after_execution.assert_not_called()

    def test_on_annotation_finished_handles_missing_dependencies(self):
        """依存関係なし時は内訳パネル更新後に早期リターン"""
        from lorairo.gui.window.main_window import MainWindow

        mock_window = Mock()
        mock_window._closing = False
        mock_window.dataset_state_manager = None
        mock_window.db_manager = Mock()

        result = self._make_execution_result({"abc": {"model1": Mock()}})

        MainWindow._on_annotation_finished(mock_window, result)

        mock_window.run_details_dialog.set_run_result.assert_called_once()
        # find_image_ids_by_phashes_multi は呼ばれない
        assert not mock_window.db_manager.image_repo.find_image_ids_by_phashes_multi.called

    def test_on_annotation_finished_handles_refresh_start_failure(self, mock_window_with_annotation):
        """更新開始失敗を保存結果と区別し、成功ログを出さない。"""
        from lorairo.gui.window.main_window import MainWindow

        result = self._make_execution_result({"abc123": {"model1": Mock()}})
        mock_window_with_annotation.dataset_state_manager.refresh_annotations_after_execution.side_effect = Exception(
            "DB error"
        )

        with patch("lorairo.gui.window.main_window.logger") as mock_logger:
            mock_logger.opt.return_value = mock_logger  # opt(exception=True).error 経路を捕捉 (#1153)
            MainWindow._on_annotation_finished(mock_window_with_annotation, result)

            # エラーログが出力される
            mock_logger.error.assert_called_once()
            assert "画面更新開始失敗" in mock_logger.error.call_args[0][0]
            assert "保存結果とは別" in mock_logger.error.call_args[0][0]
            mock_logger.info.assert_not_called()

    def test_on_annotation_finished_ignores_completion_after_close(self, mock_window_with_annotation):
        from lorairo.gui.window.main_window import MainWindow

        mock_window_with_annotation._closing = True
        result = self._make_execution_result({"abc": {"model1": Mock()}})

        MainWindow._on_annotation_finished(mock_window_with_annotation, result)

        mock_window_with_annotation.run_details_dialog.set_run_result.assert_not_called()
        mock_window_with_annotation.dataset_state_manager.refresh_annotations_after_execution.assert_not_called()

    def test_restage_failed_paths_does_not_switch_tab(self, mock_window_with_annotation):
        """失敗画像の再ステージングはタブを移動しない (#1557, #1682)。"""
        from lorairo.gui.window.main_window import MainWindow

        mock_window_with_annotation.tabWidgetMainMode = Mock()
        mock_window_with_annotation.statusBar = Mock(return_value=Mock())
        mock_window_with_annotation.staging_state_manager = Mock()
        mock_window_with_annotation.db_manager.get_image_id_by_filepath.return_value = 42
        mock_window_with_annotation.dataset_state_manager.get_image_by_id.return_value = None
        mock_window_with_annotation.db_manager.get_image_metadata.return_value = {"id": 42}

        image_ids = MainWindow._restage_failed_annotation_paths(
            mock_window_with_annotation, ["/path/failed.jpg"]
        )

        assert image_ids == [42]
        mock_window_with_annotation.staging_state_manager.add_image_ids.assert_called_once_with([42])
        mock_window_with_annotation.tabWidgetMainMode.setCurrentWidget.assert_not_called()

    def test_retry_failed_annotation_runs_sync_with_explicit_failed_paths(
        self, mock_window_with_annotation
    ):
        """「失敗分をやり直す」は再ステージングし、失敗画像のパスだけを明示して同期実行する。

        #1682 Codex P2: アノテーションタブが非表示でも、検索の選択やステージング全体を
        対象にしない。
        """
        from lorairo.gui.window.main_window import MainWindow

        mock_window_with_annotation.annotate_tab.staged_id_path_map.return_value = {
            7: "/data/a.png",
            8: "/data/b.png",
            99: "/data/other_staged.png",
        }
        with (
            patch.object(MainWindow, "_restage_failed_annotation_paths", return_value=[7, 8]) as restage,
            patch.object(MainWindow, "_start_annotation_guarded") as start,
        ):
            MainWindow._retry_failed_annotation(mock_window_with_annotation, ["/a.png", "/b.png"])

        restage.assert_called_once_with(mock_window_with_annotation, ["/a.png", "/b.png"])
        start.assert_called_once_with(mock_window_with_annotation, "sync", ["/data/a.png", "/data/b.png"])

    def test_retry_failed_annotation_passes_paths_to_controller(self, mock_window_with_annotation):
        """やり直しは controller.start_annotation へ image_paths を渡す (#1682 Codex P2)。"""
        from lorairo.gui.window.main_window import MainWindow

        mock_window_with_annotation.annotate_tab.staged_id_path_map.return_value = {7: "/data/a.png"}
        mock_window_with_annotation.annotation_workflow_controller.start_annotation.return_value = True
        with patch.object(MainWindow, "_restage_failed_annotation_paths", return_value=[7]):
            MainWindow._retry_failed_annotation(mock_window_with_annotation, ["/a.png"])

        mock_window_with_annotation.annotation_workflow_controller.start_annotation.assert_called_once_with(
            "sync", image_paths=["/data/a.png"]
        )
        mock_window_with_annotation.annotate_tab.set_execution_running.assert_called_once_with(True)
        mock_window_with_annotation.run_details_dialog.start_new_run.assert_called_once_with()

    def test_retry_failed_annotation_does_not_run_when_nothing_restaged(self, mock_window_with_annotation):
        from lorairo.gui.window.main_window import MainWindow

        with (
            patch.object(MainWindow, "_restage_failed_annotation_paths", return_value=[]),
            patch.object(MainWindow, "_start_annotation_guarded") as start,
        ):
            MainWindow._retry_failed_annotation(mock_window_with_annotation, ["/missing.png"])

        start.assert_not_called()
        mock_window_with_annotation.statusBar.return_value.showMessage.assert_called_once()

    def test_retry_failed_annotation_does_not_run_when_files_missing(self, mock_window_with_annotation):
        """再ステージングできてもファイルが解決できなければ実行しない (検索選択へ補完しない)。"""
        from lorairo.gui.window.main_window import MainWindow

        mock_window_with_annotation.annotate_tab.staged_id_path_map.return_value = {}
        with (
            patch.object(MainWindow, "_restage_failed_annotation_paths", return_value=[7]),
            patch.object(MainWindow, "_start_annotation_guarded") as start,
        ):
            MainWindow._retry_failed_annotation(mock_window_with_annotation, ["/a.png"])

        start.assert_not_called()
        mock_window_with_annotation.statusBar.return_value.showMessage.assert_called_once()

    def test_close_stops_annotation_refresh_before_other_shutdown(self, qtbot):
        """実際のQt closeイベントで、終了フラグを立ててから取得を停止する。"""
        from PySide6.QtWidgets import QMainWindow

        from lorairo.gui.window.main_window import MainWindow

        with patch.object(MainWindow, "__init__", QMainWindow.__init__):
            window = MainWindow()
        qtbot.addWidget(window)
        window._closing = False
        window._save_window_state = Mock()
        window.dataset_state_manager = Mock()
        window.export_tab = None
        window.search_tab = None
        window.annotation_review_dialog = None
        window.annotate_tab = None
        window.batch_jobs_panel = None

        def check_closing():
            assert window._closing is True
            window._save_window_state.assert_not_called()

        window.dataset_state_manager.shutdown_annotation_refresh.side_effect = check_closing
        window.close()

        window.dataset_state_manager.shutdown_annotation_refresh.assert_called_once_with()
        window._save_window_state.assert_called_once_with()
        window.dataset_state_manager.shutdown_annotation_refresh.side_effect = None

    def test_setup_worker_pipeline_signals_includes_annotation(self):
        """WorkerService pipeline シグナル接続にアノテーション完了が含まれる"""
        from lorairo.gui.window.main_window import MainWindow

        mock_window = Mock()
        mock_window.worker_service = Mock()
        # required_signalsを全て持つようにモック (batch_import_* は BatchJobsPanel が
        # self-wire するため、ここでの接続対象には含めない、#874)
        for signal_name in [
            "batch_registration_started",
            "batch_registration_finished",
            "batch_registration_error",
            "batch_registration_canceled",
            "enhanced_annotation_finished",
            "enhanced_annotation_error",
            "enhanced_annotation_canceled",
            "enhanced_annotation_started",
            "batch_import_started",
            "worker_progress_updated",
            "worker_batch_progress",
            "operation_event",
        ]:
            setattr(mock_window.worker_service, signal_name, Mock())

        with patch("lorairo.gui.window.main_window.logger"):
            MainWindow._setup_worker_pipeline_signals(mock_window)

            for signal_name in [
                "batch_registration_started",
                "batch_registration_finished",
                "batch_registration_error",
                "batch_registration_canceled",
                "enhanced_annotation_finished",
                "enhanced_annotation_error",
                "enhanced_annotation_canceled",
                "worker_progress_updated",
                "worker_batch_progress",
                "operation_event",
            ]:
                getattr(mock_window.worker_service, signal_name).connect.assert_called_once()

    def test_worker_operation_event_updates_error_notification_for_current_failure(self):
        """current な operation failure は pipeline 委譲後にエラー通知を更新する"""
        from lorairo.gui.services.operation_events import OperationOutcome, OperationType
        from lorairo.gui.window.main_window import MainWindow

        mock_window = Mock()
        mock_window.error_notification_widget = Mock()
        mock_window._delegate_to_pipeline_control = Mock()
        event = SimpleNamespace(
            operation_type=OperationType.SEARCH,
            outcome=OperationOutcome.FAILED,
            is_current=True,
        )

        MainWindow._on_worker_operation_event(mock_window, event)

        mock_window._delegate_to_pipeline_control.assert_called_once_with("on_operation_event", event)
        mock_window.error_notification_widget.update_error_count.assert_called_once()

    def test_worker_operation_event_ignores_superseded_failure_notification(self):
        """superseded operation failure は stale なのでエラー通知数を更新しない"""
        from lorairo.gui.services.operation_events import OperationOutcome, OperationType
        from lorairo.gui.window.main_window import MainWindow

        mock_window = Mock()
        mock_window.error_notification_widget = Mock()
        mock_window._delegate_to_pipeline_control = Mock()
        event = SimpleNamespace(
            operation_type=OperationType.SEARCH,
            outcome=OperationOutcome.FAILED,
            is_current=False,
        )

        MainWindow._on_worker_operation_event(mock_window, event)

        mock_window._delegate_to_pipeline_control.assert_called_once_with("on_operation_event", event)
        mock_window.error_notification_widget.update_error_count.assert_not_called()

    def test_worker_operation_event_ignores_non_pipeline_failure_notification(self):
        """batch/annotation/import failure は dedicated handler 側でエラー通知を更新する"""
        from lorairo.gui.services.operation_events import OperationOutcome, OperationType
        from lorairo.gui.window.main_window import MainWindow

        mock_window = Mock()
        mock_window.error_notification_widget = Mock()
        mock_window._delegate_to_pipeline_control = Mock()
        event = SimpleNamespace(
            operation_type=OperationType.BATCH_REGISTRATION,
            outcome=OperationOutcome.FAILED,
            is_current=True,
        )

        MainWindow._on_worker_operation_event(mock_window, event)

        mock_window._delegate_to_pipeline_control.assert_called_once_with("on_operation_event", event)
        mock_window.error_notification_widget.update_error_count.assert_not_called()


class TestProjectFileSystemManagerInitialization:
    """GUI の FileSystemManager はプロジェクト確定時 (起動時) に初期化される (#1360)。"""

    def test_create_project_fsm_initializes_with_current_project_root(self, tmp_path, monkeypatch):
        """登録操作を経なくても FSM はプロジェクトルート配下で初期化済みになる。"""
        from lorairo.filesystem import FileSystemManager
        from lorairo.gui.window.main_window import MainWindow

        monkeypatch.setattr("lorairo.gui.window.main_window.get_current_project_root", lambda: tmp_path)

        fsm = MainWindow._create_project_file_system_manager()

        assert isinstance(fsm, FileSystemManager)
        assert fsm.initialized is True
        assert fsm.image_dataset_dir == tmp_path / "image_dataset"
        assert fsm.original_images_dir is not None
        assert fsm.original_images_dir.is_relative_to(tmp_path / "image_dataset" / "original_images")
        assert fsm.original_images_dir.is_dir()

    def test_create_project_fsm_returns_uninitialized_on_os_error(self, tmp_path, monkeypatch):
        """ディレクトリ作成失敗では起動を止めず、未初期化の FSM を返す。"""
        from lorairo.filesystem import FileSystemManager
        from lorairo.gui.window.main_window import MainWindow

        monkeypatch.setattr("lorairo.gui.window.main_window.get_current_project_root", lambda: tmp_path)

        def _raise_os_error(self: FileSystemManager, output_dir: object) -> None:
            raise PermissionError("read-only filesystem")

        monkeypatch.setattr(FileSystemManager, "initialize", _raise_os_error)

        fsm = MainWindow._create_project_file_system_manager()

        assert isinstance(fsm, FileSystemManager)
        assert fsm.initialized is False

    def test_initialize_services_shares_initialized_fsm_with_worker_service(
        self, qapp, tmp_path, monkeypatch
    ):
        """_initialize_services は初期化済み FSM を WorkerService と共有する。

        DatasetController には同じ ``self.file_system_manager`` が渡され、
        CropDialogLauncher は ``worker_service.fsm`` を使う (search_tab) ため、
        この同一性が GUI 全体の FSM 共有の起点になる。
        """
        from lorairo.gui.services.worker_service import WorkerService
        from lorairo.gui.window.main_window import MainWindow

        monkeypatch.setattr("lorairo.gui.window.main_window.get_current_project_root", lambda: tmp_path)
        container = Mock()
        container.db_manager = Mock()
        monkeypatch.setattr(
            "lorairo.gui.window.main_window.get_service_container", Mock(return_value=container)
        )
        monkeypatch.setattr("lorairo.gui.window.main_window.ConfigurationService", Mock())
        monkeypatch.setattr("lorairo.gui.window.main_window.DatasetStateManager", Mock())

        window = Mock()
        window._create_project_file_system_manager = MainWindow._create_project_file_system_manager

        MainWindow._initialize_services(window)

        window._handle_critical_initialization_failure.assert_not_called()
        assert window.file_system_manager.initialized is True
        assert window.file_system_manager.image_dataset_dir == tmp_path / "image_dataset"
        assert isinstance(window.worker_service, WorkerService)
        assert window.worker_service.fsm is window.file_system_manager

    def test_on_annotation_canceled_invalidates_persisted_phashes(self):
        from lorairo.gui.window.main_window import MainWindow
        from lorairo.gui.workers.annotation_worker import AnnotationWorker

        AnnotationWorker._unconsumed_persisted_phashes.clear()
        AnnotationWorker._unconsumed_persisted_phashes.add("phash_saved")

        window = Mock()
        window._closing = False
        window.dataset_state_manager = Mock()
        window.db_manager = Mock()

        MainWindow._on_annotation_canceled(window, "annotation_1")

        window.dataset_state_manager.refresh_annotations_after_execution.assert_called_once_with(
            {"phash_saved"}
        )
        assert AnnotationWorker._unconsumed_persisted_phashes == set()


class TestMainWindowSelectDeselectScoping:
    """全選択 (Ctrl+A) / 選択解除 (Ctrl+D) のアクティブタブ限定ディスパッチ (#1551)。"""

    @staticmethod
    def _make_window_stub():
        search_tab = SimpleNamespace(thumbnail_selector=Mock())
        export_tab = SimpleNamespace(thumbnail_selector=Mock())
        tab_workspace = Mock(name="tabWorkspace")
        tab_export = Mock(name="tabExport")
        tab_annotate = Mock(name="tabBatchTag")
        tab_map = Mock(name="tabMap")
        tab_widget = Mock()
        window = SimpleNamespace(
            tabWidgetMainMode=tab_widget,
            tabWorkspace=tab_workspace,
            tabExport=tab_export,
            tabBatchTag=tab_annotate,
            tabMap=tab_map,
            search_tab=search_tab,
            export_tab=export_tab,
            actionSelectAll=Mock(),
            actionDeselectAll=Mock(),
            _refresh_search_tab=Mock(),
            _refresh_batch_tag_staging=Mock(),
            _refresh_export_tab=Mock(),
            _refresh_dataset_tab=Mock(),
        )
        return window

    def test_select_and_deselect_all_dispatch_to_search_tab_when_active(self):
        """検索タブがアクティブなときは search_tab.thumbnail_selector のみ操作する。"""
        from lorairo.gui.window.main_window import MainWindow

        window = self._make_window_stub()
        window.tabWidgetMainMode.currentWidget.return_value = window.tabWorkspace

        MainWindow._on_select_all_triggered(window)
        MainWindow._on_deselect_all_triggered(window)

        window.search_tab.thumbnail_selector._select_all_items.assert_called_once_with()
        window.search_tab.thumbnail_selector._deselect_all_items.assert_called_once_with()
        window.export_tab.thumbnail_selector._select_all_items.assert_not_called()
        window.export_tab.thumbnail_selector._deselect_all_items.assert_not_called()

    def test_select_and_deselect_all_dispatch_to_export_tab_when_active(self):
        """エクスポートタブがアクティブなときは export_tab.thumbnail_selector のみ操作する。"""
        from lorairo.gui.window.main_window import MainWindow

        window = self._make_window_stub()
        window.tabWidgetMainMode.currentWidget.return_value = window.tabExport

        MainWindow._on_select_all_triggered(window)
        MainWindow._on_deselect_all_triggered(window)

        window.export_tab.thumbnail_selector._select_all_items.assert_called_once_with()
        window.export_tab.thumbnail_selector._deselect_all_items.assert_called_once_with()
        window.search_tab.thumbnail_selector._select_all_items.assert_not_called()
        window.search_tab.thumbnail_selector._deselect_all_items.assert_not_called()

    def test_select_and_deselect_all_noop_on_non_selector_tabs(self):
        """Annotate / Map 等の別タブ表示中はどのセレクタも操作しない。"""
        from lorairo.gui.window.main_window import MainWindow

        window = self._make_window_stub()
        for other_tab in (window.tabBatchTag, window.tabMap):
            window.tabWidgetMainMode.currentWidget.return_value = other_tab
            MainWindow._on_select_all_triggered(window)
            MainWindow._on_deselect_all_triggered(window)

        window.search_tab.thumbnail_selector._select_all_items.assert_not_called()
        window.search_tab.thumbnail_selector._deselect_all_items.assert_not_called()
        window.export_tab.thumbnail_selector._select_all_items.assert_not_called()
        window.export_tab.thumbnail_selector._deselect_all_items.assert_not_called()

    def test_tab_change_updates_selection_actions_enabled_state(self):
        """タブ切替時にサムネイルセレクタを持つタブでのみ全選択/選択解除を有効化する。"""
        from lorairo.gui.window.main_window import MainWindow

        window = self._make_window_stub()

        window.tabWidgetMainMode.widget.return_value = window.tabBatchTag
        MainWindow._on_main_tab_changed(window, 1)
        window.actionSelectAll.setEnabled.assert_called_with(False)
        window.actionDeselectAll.setEnabled.assert_called_with(False)

        window.tabWidgetMainMode.widget.return_value = window.tabExport
        MainWindow._on_main_tab_changed(window, 4)
        window.actionSelectAll.setEnabled.assert_called_with(True)
        window.actionDeselectAll.setEnabled.assert_called_with(True)

        window.tabWidgetMainMode.widget.return_value = window.tabWorkspace
        MainWindow._on_main_tab_changed(window, 0)
        window.actionSelectAll.setEnabled.assert_called_with(True)
        window.actionDeselectAll.setEnabled.assert_called_with(True)

    def test_connect_menu_actions_wires_select_and_deselect_dispatch_handlers(self):
        """_connect_menu_actions は直接 search_tab ではなく MainWindow のディスパッチへ接続する。"""
        from lorairo.gui.window.main_window import MainWindow

        window = self._make_window_stub()
        window.tabWidgetMainMode.currentWidget.return_value = window.tabWorkspace
        window._on_select_all_triggered = Mock()
        window._on_deselect_all_triggered = Mock()

        MainWindow._connect_menu_actions(window)

        window.actionSelectAll.triggered.connect.assert_called_once_with(window._on_select_all_triggered)
        window.actionDeselectAll.triggered.connect.assert_called_once_with(
            window._on_deselect_all_triggered
        )


class TestMainWindowCloseConfirmationAndCancel:
    """実行中ジョブがある場合の終了確認と全ワーカーキャンセル (#1556)。"""

    @staticmethod
    def _make_closable_window(qtbot):
        from PySide6.QtWidgets import QMainWindow

        from lorairo.gui.window.main_window import MainWindow

        with patch.object(MainWindow, "__init__", QMainWindow.__init__):
            window = MainWindow()
        qtbot.addWidget(window)
        window._closing = False
        window._save_window_state = Mock()
        window.dataset_state_manager = Mock()
        window.worker_service = Mock()
        window.worker_service.get_active_worker_count.return_value = 0
        window.export_tab = None
        window.search_tab = None
        window.annotation_review_dialog = None
        window.annotate_tab = None
        window.batch_jobs_panel = None
        window.annotation_workflow_controller = None
        return window

    def test_close_with_running_jobs_rejected_ignores_event_and_does_not_shutdown(self, qtbot, monkeypatch):
        """実行中ジョブがあり確認ダイアログで No を選んだ場合は終了を中断する。"""
        from PySide6.QtGui import QCloseEvent
        from PySide6.QtWidgets import QMessageBox

        window = self._make_closable_window(qtbot)
        window.worker_service.get_active_worker_count.return_value = 2
        question_mock = Mock(return_value=QMessageBox.StandardButton.No)
        monkeypatch.setattr(QMessageBox, "question", question_mock)

        event = QCloseEvent()
        window.closeEvent(event)

        question_mock.assert_called_once_with(
            window,
            "終了確認",
            "実行中のジョブが 2 件あります。中断して終了しますか？",  # noqa: RUF001
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        assert not event.isAccepted()
        assert window._closing is False
        window.worker_service.cancel_all_workers.assert_not_called()
        window.dataset_state_manager.shutdown_annotation_refresh.assert_not_called()
        window._save_window_state.assert_not_called()

    def test_close_with_running_jobs_confirmed_cancels_all_workers_and_closes(self, qtbot, monkeypatch):
        """実行中ジョブがあり確認ダイアログで Yes を選んだ場合は全ワーカーをキャンセルして終了する。"""
        from PySide6.QtGui import QCloseEvent
        from PySide6.QtWidgets import QMessageBox

        window = self._make_closable_window(qtbot)
        window.worker_service.get_active_worker_count.return_value = 1
        question_mock = Mock(return_value=QMessageBox.StandardButton.Yes)
        monkeypatch.setattr(QMessageBox, "question", question_mock)

        event = QCloseEvent()
        window.closeEvent(event)

        question_mock.assert_called_once()
        assert event.isAccepted()
        assert window._closing is True
        window.worker_service.cancel_all_workers.assert_called_once_with()
        window.dataset_state_manager.shutdown_annotation_refresh.assert_called_once_with()
        window._save_window_state.assert_called_once_with()

    def test_close_with_running_export_thread_prompts_and_counts_job(self, qtbot, monkeypatch):
        """エクスポートスレッド実行中も実行中ジョブ件数に含めて終了確認する。"""
        from PySide6.QtGui import QCloseEvent
        from PySide6.QtWidgets import QMessageBox

        window = self._make_closable_window(qtbot)
        export_thread = Mock()
        export_thread.isRunning.return_value = True
        window.export_tab = SimpleNamespace(_export_thread=export_thread, shutdown=Mock())
        question_mock = Mock(return_value=QMessageBox.StandardButton.No)
        monkeypatch.setattr(QMessageBox, "question", question_mock)

        event = QCloseEvent()
        window.closeEvent(event)

        question_mock.assert_called_once_with(
            window,
            "終了確認",
            "実行中のジョブが 1 件あります。中断して終了しますか？",  # noqa: RUF001
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        assert not event.isAccepted()
        window.export_tab.shutdown.assert_not_called()

    def test_close_with_busy_dataset_tab_prompts_and_counts_job(self, qtbot, monkeypatch):
        """データセットタブの版の書き出し・版操作の実行中も終了確認する (#1693 Codex P2)。"""
        from PySide6.QtGui import QCloseEvent
        from PySide6.QtWidgets import QMessageBox

        window = self._make_closable_window(qtbot)
        window.dataset_tab = SimpleNamespace(is_busy=True, shutdown=Mock())
        question_mock = Mock(return_value=QMessageBox.StandardButton.No)
        monkeypatch.setattr(QMessageBox, "question", question_mock)

        event = QCloseEvent()
        window.closeEvent(event)

        question_mock.assert_called_once_with(
            window,
            "終了確認",
            "実行中のジョブが 1 件あります。中断して終了しますか？",  # noqa: RUF001
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        assert not event.isAccepted()
        window.dataset_tab.shutdown.assert_not_called()

    def test_close_with_idle_dataset_tab_does_not_prompt(self, qtbot, monkeypatch):
        """データセットタブが待機中なら終了確認を出さずに閉じ、worker を止める (#1683)。"""
        from PySide6.QtGui import QCloseEvent
        from PySide6.QtWidgets import QMessageBox

        window = self._make_closable_window(qtbot)
        window.dataset_tab = SimpleNamespace(is_busy=False, shutdown=Mock())
        question_mock = Mock(return_value=QMessageBox.StandardButton.No)
        monkeypatch.setattr(QMessageBox, "question", question_mock)

        event = QCloseEvent()
        window.closeEvent(event)

        question_mock.assert_not_called()
        assert event.isAccepted()
        window.dataset_tab.shutdown.assert_called_once_with()

    def test_close_with_running_async_batch_dispatch_prompts_and_counts_job(self, qtbot, monkeypatch):
        """Batch API 非同期送信スレッド実行中も実行中ジョブ件数に含めて終了確認する (#1556 Codex P2)。"""
        from PySide6.QtGui import QCloseEvent
        from PySide6.QtWidgets import QMessageBox

        window = self._make_closable_window(qtbot)
        dispatch_thread = Mock()
        dispatch_thread.isRunning.return_value = True
        window.annotation_workflow_controller = SimpleNamespace(
            _async_dispatch_in_progress=True,
            _async_dispatch_thread=dispatch_thread,
        )
        question_mock = Mock(return_value=QMessageBox.StandardButton.No)
        monkeypatch.setattr(QMessageBox, "question", question_mock)

        event = QCloseEvent()
        window.closeEvent(event)

        question_mock.assert_called_once_with(
            window,
            "終了確認",
            "実行中のジョブが 1 件あります。中断して終了しますか？",  # noqa: RUF001
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        assert not event.isAccepted()
        window.worker_service.cancel_all_workers.assert_not_called()

    def test_close_with_running_provider_batch_collect_runners_prompts_and_counts_jobs(
        self, qtbot, monkeypatch
    ):
        """Provider Batch 結果回収スレッド実行中も実行中ジョブ件数に含めて終了確認する (#1556 Codex P2)。"""
        from PySide6.QtGui import QCloseEvent
        from PySide6.QtWidgets import QMessageBox

        window = self._make_closable_window(qtbot)
        running_thread_1 = Mock()
        running_thread_1.isRunning.return_value = True
        running_thread_2 = Mock()
        running_thread_2.isRunning.return_value = True
        stopped_thread = Mock()
        stopped_thread.isRunning.return_value = False
        batch_widget = SimpleNamespace(
            _collect_runners={
                101: (running_thread_1, Mock()),
                102: (running_thread_2, Mock()),
                103: (stopped_thread, Mock()),
            },
            shutdown=Mock(),
        )
        window.batch_jobs_panel = SimpleNamespace(provider_batch_job_widget=batch_widget)
        question_mock = Mock(return_value=QMessageBox.StandardButton.No)
        monkeypatch.setattr(QMessageBox, "question", question_mock)

        event = QCloseEvent()
        window.closeEvent(event)

        question_mock.assert_called_once_with(
            window,
            "終了確認",
            "実行中のジョブが 2 件あります。中断して終了しますか？",  # noqa: RUF001
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        assert not event.isAccepted()
        batch_widget.shutdown.assert_not_called()

    def test_close_with_no_running_jobs_cancels_all_workers_without_prompt(self, qtbot, monkeypatch):
        """実行中ジョブがない場合は確認ダイアログを出さずに cancel_all_workers を呼んで終了する。"""
        from PySide6.QtGui import QCloseEvent
        from PySide6.QtWidgets import QMessageBox

        window = self._make_closable_window(qtbot)
        question_mock = Mock(return_value=QMessageBox.StandardButton.No)
        monkeypatch.setattr(QMessageBox, "question", question_mock)

        event = QCloseEvent()
        window.closeEvent(event)

        question_mock.assert_not_called()
        assert event.isAccepted()
        assert window._closing is True
        window.worker_service.cancel_all_workers.assert_called_once_with()


class TestMainWindowWave5Features:
    """Issue #1547, #1550, #1565 のユニットテスト。"""

    def test_clamp_initial_window_size_clamps_1080p_overflow(self):
        """初期ウィンドウサイズが 1600x900 を超える場合 1440x860 以下へクランプする (#1565)。"""
        from lorairo.gui.window.main_window import MainWindow

        window = Mock()
        window.width.return_value = 1287
        window.height.return_value = 1178
        screen = Mock()
        avail = Mock()
        avail.width.return_value = 1920
        avail.height.return_value = 1040
        screen.availableGeometry.return_value = avail
        window.screen.return_value = screen

        MainWindow._clamp_initial_window_size(window)

        window.resize.assert_called_once_with(1287, 860)

    def test_populate_file_menu_adds_project_and_registration_actions(self, qapp):
        """File メニューにプロジェクト操作・画像登録・ログフォルダ等のアクションを追加する (#1547, #1550)。"""
        from PySide6.QtGui import QAction
        from PySide6.QtWidgets import QMainWindow, QMenu

        from lorairo.gui.window.main_window import MainWindow

        with patch.object(MainWindow, "__init__", QMainWindow.__init__):
            window = MainWindow()
        window.menuFile = QMenu("ファイル", window)
        window.actionExit = QAction("終了", window)
        window.menuFile.addAction(window.actionExit)

        MainWindow._populate_file_menu(window)

        action_names = [a.objectName() for a in window.menuFile.actions() if not a.isSeparator()]
        assert "actionOpenProject" in action_names
        assert "actionNewProject" in action_names
        assert "actionRegisterImages" in action_names
        assert "actionBatchImport" in action_names
        assert "actionGoToExport" in action_names
        assert "actionRefreshView" in action_names
        assert "actionOpenLogFolder" in action_names
        assert action_names[-1] == window.actionExit.objectName()

    def test_restore_window_state_preserves_geometry_on_version_mismatch(self):
        """SETTINGS_VERSION 不一致でも geometry / state / active_tab は復元し splitter のみスキップ (#1565)。"""
        from lorairo.gui.window.main_window import MainWindow

        window = Mock()
        window.SETTINGS_VERSION = MainWindow.SETTINGS_VERSION
        window.search_tab = Mock()
        window.tabWidgetMainMode = Mock()
        window.tabWidgetMainMode.count.return_value = 3
        tab0 = Mock()
        tab0.objectName.return_value = "tabWorkspace"
        tab1 = Mock()
        tab1.objectName.return_value = "tabBatchTag"
        window.tabWidgetMainMode.widget.side_effect = lambda idx: [tab0, tab1, Mock()][idx]
        window.tabWidgetMainMode.tabText.return_value = ""

        values = {
            "main_window/settings_version": MainWindow.SETTINGS_VERSION - 1,
            "main_window/geometry": b"geom",
            "main_window/state": b"state",
            "current_tab_name": "tabBatchTag",
        }
        with patch("lorairo.gui.window.main_window.QSettings") as mock_qsettings:
            mock_qsettings.return_value.value.side_effect = lambda k, *a, **kw: values.get(k)
            MainWindow._restore_window_state(window)

        window.restoreGeometry.assert_called_once_with(b"geom")
        window.restoreState.assert_called_once_with(b"state")
        window.tabWidgetMainMode.setCurrentIndex.assert_called_once_with(1)
        window.search_tab.restore_layout_state.assert_not_called()

    def test_show_about_dialog_includes_version_project_and_log_path(self, tmp_path):
        """About ダイアログにバージョン・プロジェクトパス・ログパスを含める (#1550)。"""
        from lorairo.gui.window.main_window import MainWindow

        window = Mock()
        with (
            patch("lorairo.gui.window.main_window.get_current_project_root", return_value=tmp_path),
            patch("lorairo.gui.window.main_window.QMessageBox.about") as mock_about,
        ):
            MainWindow._show_about_dialog(window)

        mock_about.assert_called_once()
        about_text = mock_about.call_args.args[2]
        assert "バージョン:" in about_text
        assert str(tmp_path.resolve()) in about_text
        assert "ログファイル:" in about_text

    def test_open_project_switches_container_persists_and_replaces_window(self, tmp_path):
        """_open_project は ServiceContainer 切替 → 設定保存 → ウィンドウ再生成の順で行う (#1547)。"""
        from lorairo.gui.window.main_window import MainWindow

        proj_dir = tmp_path / "my_project_20260707_001"
        proj_dir.mkdir()
        call_order: list[str] = []
        window = Mock()
        window.service_container.set_active_project_directory.side_effect = lambda _p: call_order.append(
            "switch"
        )
        window.config_service.save_settings.side_effect = lambda: call_order.append("persist")
        new_window = Mock()

        with (
            patch.object(MainWindow, "_project_switch_block_reason", return_value=None),
            patch.object(
                MainWindow,
                "_replace_with_project_window",
                side_effect=lambda _w: (call_order.append("replace"), new_window)[1],
            ),
            patch("lorairo.gui.window.main_window.QSettings") as mock_qsettings,
        ):
            selected = MainWindow._open_project(window, proj_dir)

        assert selected == proj_dir.resolve()
        assert call_order == ["switch", "persist", "replace"]
        window.service_container.set_active_project_directory.assert_called_once_with(proj_dir.resolve())
        mock_qsettings.return_value.setValue.assert_called_once_with(
            "project/active_project_dir", str(proj_dir.resolve())
        )
        window.config_service.update_setting.assert_called_once_with(
            "directories", "database_dir", str(proj_dir.resolve())
        )

    def test_open_project_rejected_while_jobs_running(self, tmp_path):
        """実行中の処理があれば理由をダイアログで示し、ダイアログ選択も DB 切替も行わない (#1547)。"""
        from lorairo.gui.window.main_window import MainWindow

        window = Mock()
        with (
            patch.object(
                MainWindow, "_project_switch_block_reason", return_value="実行中のジョブが 1 件あります。"
            ),
            patch("lorairo.gui.window.main_window.show_warning") as mock_warn,
            patch("lorairo.gui.window.main_window.QFileDialog.getExistingDirectory") as mock_dialog,
        ):
            result = MainWindow._open_project(window, tmp_path)

        assert result is None
        mock_warn.assert_called_once()
        assert "実行中のジョブが 1 件あります。" in mock_warn.call_args.args[2]
        mock_dialog.assert_not_called()
        window.service_container.set_active_project_directory.assert_not_called()

    def test_create_new_project_rejected_before_creating_directory(self):
        """切替不可のときは新規プロジェクトのディレクトリを作らない (#1547)。"""
        from lorairo.gui.window.main_window import MainWindow

        window = Mock()
        with (
            patch.object(MainWindow, "_project_switch_block_reason", return_value="busy"),
            patch("lorairo.gui.window.main_window.show_warning"),
            patch("lorairo.gui.window.main_window.get_project_dir") as mock_get_dir,
        ):
            result = MainWindow._create_new_project(window, "new_dataset")

        assert result is None
        mock_get_dir.assert_not_called()

    def test_create_new_project_persists_project_name_and_replaces_window(self, tmp_path):
        """新規プロジェクトは名前と DB ディレクトリを保存してからウィンドウを作り直す (#1547)。"""
        from lorairo.gui.window.main_window import MainWindow

        new_dir = tmp_path / "new_dataset_20260707_001"
        window = Mock()
        window.config_service.get_setting.side_effect = lambda _s, _k, default: default
        with (
            patch.object(MainWindow, "_project_switch_block_reason", return_value=None),
            patch.object(MainWindow, "_replace_with_project_window", return_value=Mock()) as mock_replace,
            patch("lorairo.gui.window.main_window.get_project_dir", return_value=new_dir),
            patch("lorairo.gui.window.main_window.QSettings"),
        ):
            result = MainWindow._create_new_project(window, "new_dataset")

        assert result == new_dir.resolve()
        window.service_container.set_active_project_directory.assert_called_once_with(new_dir.resolve())
        window.config_service.update_setting.assert_any_call(
            "directories", "database_project_name", "new_dataset"
        )
        window.config_service.update_setting.assert_any_call(
            "directories", "database_dir", str(new_dir.resolve())
        )
        mock_replace.assert_called_once_with(window)

    def test_create_new_project_writes_metadata_listed_by_project_service(self, tmp_path):
        """GUI 新規作成のあと .lorairo-project があり list_projects が返す (#1659)。"""
        import json

        from lorairo.gui.window.main_window import MainWindow
        from lorairo.services.project_management_service import ProjectManagementService

        base = tmp_path / "lorairo_data"
        new_dir = base / "otogi-lora_20261126_001"
        service = ProjectManagementService(projects_base_dir=base)
        window = Mock()
        window.config_service.get_setting.side_effect = lambda _s, _k, default: default
        window.service_container.project_management_service = service
        window.service_container.set_active_project_directory.side_effect = lambda _p: _p.mkdir(
            parents=True, exist_ok=True
        )
        with (
            patch.object(MainWindow, "_project_switch_block_reason", return_value=None),
            patch.object(MainWindow, "_replace_with_project_window", return_value=Mock()),
            patch("lorairo.gui.window.main_window.get_project_dir", return_value=new_dir),
            patch("lorairo.gui.window.main_window.QSettings"),
        ):
            result = MainWindow._create_new_project(window, "otogi-lora")

        assert result == new_dir.resolve()
        metadata = json.loads((new_dir / ".lorairo-project").read_text(encoding="utf-8"))
        assert metadata["name"] == "otogi-lora_20261126_001"
        assert [p.name for p in service.list_projects()] == ["otogi-lora_20261126_001"]

    def test_open_project_writes_metadata_for_folder_without_metadata(self, tmp_path):
        """メタデータの無い既存フォルダを GUI で開くと .lorairo-project が書かれ一覧に出る (#1659)。"""
        from lorairo.gui.window.main_window import MainWindow
        from lorairo.services.project_management_service import ProjectManagementService

        base = tmp_path / "lorairo_data"
        proj_dir = base / "legacy_20260101_001"
        proj_dir.mkdir(parents=True)
        service = ProjectManagementService(projects_base_dir=base)
        window = Mock()
        window.service_container.project_management_service = service
        with (
            patch.object(MainWindow, "_project_switch_block_reason", return_value=None),
            patch.object(MainWindow, "_replace_with_project_window", return_value=Mock()),
            patch("lorairo.gui.window.main_window.QSettings"),
        ):
            selected = MainWindow._open_project(window, proj_dir)

        assert selected == proj_dir.resolve()
        assert (proj_dir / ".lorairo-project").is_file()
        assert [p.name for p in service.list_projects()] == ["legacy_20260101_001"]

    def test_open_project_keeps_existing_cli_metadata_name(self, tmp_path):
        """CLI で作成済みのプロジェクトを開いても name を書き換えない (#1659)。"""
        import json

        from lorairo.gui.window.main_window import MainWindow
        from lorairo.services.project_management_service import ProjectManagementService

        service = ProjectManagementService(projects_base_dir=tmp_path / "lorairo_data")
        info = service.create_project("lolita_v5")
        window = Mock()
        window.service_container.project_management_service = service
        with (
            patch.object(MainWindow, "_project_switch_block_reason", return_value=None),
            patch.object(MainWindow, "_replace_with_project_window", return_value=Mock()),
            patch("lorairo.gui.window.main_window.QSettings"),
        ):
            MainWindow._open_project(window, info.path)

        metadata = json.loads((info.path / ".lorairo-project").read_text(encoding="utf-8"))
        assert metadata["name"] == "lolita_v5"

    def test_metadata_failure_does_not_block_project_switch(self, tmp_path):
        """メタデータを書けなくてもプロジェクトの切替自体は続行する (#1659)。"""
        from lorairo.gui.window.main_window import MainWindow

        window = Mock()
        window.service_container.project_management_service.ensure_project_metadata.side_effect = OSError(
            "read-only"
        )
        with (
            patch.object(MainWindow, "_replace_with_project_window", return_value=Mock()) as mock_replace,
            patch("lorairo.gui.window.main_window.QSettings"),
        ):
            result = MainWindow._activate_project_directory(window, tmp_path)

        assert result is not None
        mock_replace.assert_called_once_with(window)

    def test_gui_open_does_not_create_second_projects_row(self, tmp_path):
        """GUI でメタデータを補完しても projects テーブルに同じプロジェクトが 2 行できない (#1659)。"""
        from sqlalchemy import create_engine, func, select
        from sqlalchemy.orm import sessionmaker

        from lorairo.database.db_manager import ImageDatabaseManager
        from lorairo.database.repository.project import ProjectRepository
        from lorairo.database.schema import Base, Project
        from lorairo.gui.window.main_window import MainWindow
        from lorairo.services.project_management_service import ProjectManagementService

        base = tmp_path / "lorairo_data"
        proj_dir = base / "legacy_20260101_001"
        proj_dir.mkdir(parents=True)
        engine = create_engine("sqlite:///:memory:")
        Base.metadata.create_all(engine)
        session_factory = sessionmaker(engine)
        project_repo = ProjectRepository(session_factory=session_factory)

        def make_manager() -> ImageDatabaseManager:
            return ImageDatabaseManager(
                config_service=Mock(),
                fsm=None,
                model_repo=Mock(),
                project_repo=project_repo,
                error_record_repo=Mock(),
                image_repo=Mock(),
                annotation_repo=Mock(),
                provider_batch_repo=Mock(),
            )

        window = Mock()
        window.service_container.project_management_service = ProjectManagementService(
            projects_base_dir=base
        )
        with patch("lorairo.database.db_core.get_current_project_root", return_value=proj_dir):
            # GUI で開く前に画像登録済み (メタデータ無し → 論理名はフォルダ名)
            id_before = make_manager()._get_current_project_id()
            with (
                patch.object(MainWindow, "_project_switch_block_reason", return_value=None),
                patch.object(MainWindow, "_replace_with_project_window", return_value=Mock()),
                patch("lorairo.gui.window.main_window.QSettings"),
            ):
                MainWindow._open_project(window, proj_dir)
            # 開いた後に別の接続 (新しい db_manager) が登録しても同じ行を使う
            id_after = make_manager()._get_current_project_id()

        with session_factory() as session:
            count = session.execute(select(func.count()).select_from(Project)).scalar_one()
        assert id_before == id_after
        assert count == 1

    def test_activate_project_directory_aborts_when_database_cannot_open(self, tmp_path):
        """DB を開けない場合は切替を中断し、設定保存もウィンドウ再生成もしない (#1547)。"""
        from sqlalchemy.exc import OperationalError

        from lorairo.gui.window.main_window import MainWindow

        window = Mock()
        window.service_container.set_active_project_directory.side_effect = OperationalError(
            "SELECT 1", {}, Exception("file is not a database")
        )
        with (
            patch.object(MainWindow, "_replace_with_project_window") as mock_replace,
            patch("lorairo.gui.window.main_window.show_warning") as mock_warn,
            patch("lorairo.gui.window.main_window.QSettings") as mock_qsettings,
        ):
            result = MainWindow._activate_project_directory(window, tmp_path)

        assert result is None
        mock_warn.assert_called_once()
        mock_replace.assert_not_called()
        mock_qsettings.return_value.setValue.assert_not_called()
        window.config_service.save_settings.assert_not_called()

    def test_project_switch_block_reason_counts_jobs_and_batch_tag_writes(self, qapp):
        """実行中ジョブ・Batch キャンセル・バッチタグ書込を切替拒否理由として数える (#1547)。"""
        from PySide6.QtWidgets import QMainWindow

        from lorairo.gui.window.main_window import MainWindow

        with patch.object(MainWindow, "__init__", QMainWindow.__init__):
            window = MainWindow()
        try:
            window.worker_service = Mock()
            window.worker_service.get_active_worker_count.return_value = 0
            window.export_tab = None
            window.annotation_workflow_controller = None
            window.batch_jobs_panel = None
            window.annotate_tab = SimpleNamespace(has_pending_batch_tag_writes=lambda: False)
            assert MainWindow._project_switch_block_reason(window) is None

            window.worker_service.get_active_worker_count.return_value = 2
            window.annotate_tab = SimpleNamespace(has_pending_batch_tag_writes=lambda: True)
            reason = MainWindow._project_switch_block_reason(window)
            assert reason is not None
            assert "3 件" in reason
        finally:
            window.deleteLater()

    def test_project_switch_block_reason_detects_running_child_thread(self, qapp):
        """ウィンドウ配下の widget が持つ QThread が実行中なら切替を拒否する (#1547)。"""
        import threading

        from PySide6.QtCore import QThread
        from PySide6.QtWidgets import QMainWindow

        from lorairo.gui.window.main_window import MainWindow

        release = threading.Event()

        class _BlockingThread(QThread):
            def run(self) -> None:
                release.wait(10)

        with patch.object(MainWindow, "__init__", QMainWindow.__init__):
            window = MainWindow()
        window.worker_service = None
        window.export_tab = None
        window.annotation_workflow_controller = None
        window.batch_jobs_panel = None
        window.annotate_tab = None
        thread = _BlockingThread(window)
        thread.start()
        try:
            reason = MainWindow._project_switch_block_reason(window)
            assert reason is not None
            assert "バックグラウンド処理" in reason
        finally:
            release.set()
            assert thread.wait(10000)
            window.deleteLater()

    def test_replace_with_project_window_creates_new_window_and_closes_old(self, qapp):
        """切替後は新しい MainWindow を生成・表示し、旧ウィンドウを閉じて破棄対象にする (#1547)。"""
        from PySide6.QtWidgets import QMainWindow

        from lorairo.gui.widgets.model_selection_widget import ModelSelectionWidget
        from lorairo.gui.window import main_window as main_window_module
        from lorairo.gui.window.main_window import MainWindow

        with (
            patch.object(MainWindow, "__init__", QMainWindow.__init__),
            patch.object(MainWindow, "_save_window_state") as mock_save,
            patch.object(MainWindow, "start_tag_db_warmup") as mock_warmup,
            patch.object(ModelSelectionWidget, "reset_initial_model_registry_refresh") as mock_reset,
        ):
            old_window = MainWindow()
            old_window.show()
            new_window = MainWindow._replace_with_project_window(old_window)
            try:
                assert new_window is not old_window
                assert isinstance(new_window, MainWindow)
                assert new_window.isVisible()
                assert not old_window.isVisible()
                # closeEvent (通常の終了処理) が走ったこと。WA_DeleteOnClose は Qt が close 時に
                # deleteLater を予約して false へ戻すため属性では検証しない
                assert old_window._closing is True
                assert new_window in main_window_module._PROJECT_SWITCH_WINDOWS
                assert old_window not in main_window_module._PROJECT_SWITCH_WINDOWS
                mock_reset.assert_called_once_with()
                mock_warmup.assert_called_once_with()
                assert mock_save.call_count >= 1
            finally:
                main_window_module._PROJECT_SWITCH_WINDOWS.remove(new_window)
                new_window.close()
                new_window.deleteLater()

    def test_reset_initial_model_registry_refresh_allows_next_auto_sync(self):
        """切替先プロジェクトでも起動時と同じ初回モデル同期を予約できるようにする (#1547)。"""
        from lorairo.gui.widgets.model_selection_widget import ModelSelectionWidget

        original = ModelSelectionWidget._auto_refresh_started
        try:
            ModelSelectionWidget._auto_refresh_started = True
            ModelSelectionWidget.reset_initial_model_registry_refresh()
            assert ModelSelectionWidget._auto_refresh_started is False
        finally:
            ModelSelectionWidget._auto_refresh_started = original

    def test_annotate_tab_reports_pending_batch_tag_writes(self):
        """AnnotateTab はバッチタグ書込 runner の有無を公開する (#1547)。"""
        from lorairo.gui.tab.annotate_tab import AnnotateTabWidget

        assert (
            AnnotateTabWidget.has_pending_batch_tag_writes(SimpleNamespace(_batch_tag_runners=set()))
            is False
        )
        assert (
            AnnotateTabWidget.has_pending_batch_tag_writes(
                SimpleNamespace(_batch_tag_runners={(Mock(), Mock())})
            )
            is True
        )

    def test_set_active_project_directory_defers_project_user_tag_db_switch(self, tmp_path):
        """切替でタグDB初期化フラグを戻し、次回初期化で切替先の user DB を使う (#1547)。"""
        import lorairo.database.db_core as db_core
        from lorairo.services.service_container import ServiceContainer

        proj_a = tmp_path / "proj_a"
        proj_b = tmp_path / "proj_b"
        proj_a.mkdir()
        proj_b.mkdir()

        container = ServiceContainer()
        old_db_dir = db_core.DB_DIR
        old_default_mat = db_core._default_db_dir_materialized
        old_img_path = db_core.IMG_DB_PATH
        old_url = db_core.DATABASE_URL
        old_tag_init = db_core._tag_db_initialized
        old_user_path = db_core.USER_TAG_DB_PATH
        old_tag_mgmt = container._tag_management_service
        try:
            with (
                patch("genai_tag_db_tools.initialize_databases", return_value=[Mock()]) as mock_init_db,
                patch.object(container, "_dispose_active_engines"),
                patch.object(container.file_system_manager, "initialize"),
                # 見たいのはタグ DB 状態のリセットだけ。project DB の migration (1 回約 1 秒) は
                # 開けない場合のロールバックを隣のテストが別に検証しているので in-memory で代用する
                patch.object(
                    db_core,
                    "create_project_session_factory",
                    side_effect=lambda _path: sessionmaker(bind=create_engine("sqlite://")),
                ),
            ):
                container.set_active_project_directory(proj_a)
                db_core.ensure_tag_db_initialized()
                assert db_core.USER_TAG_DB_PATH == proj_a.resolve() / "user_tags.sqlite"

                container.set_active_project_directory(proj_b)
                assert db_core._tag_db_initialized is False
                assert db_core.USER_TAG_DB_PATH is None
                assert container.peek_tag_management_service() is None
                assert container._db_manager is None

                db_core.ensure_tag_db_initialized()
                assert db_core.USER_TAG_DB_PATH == proj_b.resolve() / "user_tags.sqlite"
                assert mock_init_db.call_count == 2
                assert mock_init_db.call_args_list[-1].kwargs["user_db_dir"] == proj_b.resolve()
        finally:
            db_core.DB_DIR = old_db_dir
            db_core._default_db_dir_materialized = old_default_mat
            db_core.IMG_DB_PATH = old_img_path
            db_core.DATABASE_URL = old_url
            db_core._tag_db_initialized = old_tag_init
            db_core.USER_TAG_DB_PATH = old_user_path
            container._tag_management_service = old_tag_mgmt

    def test_set_active_project_directory_rolls_back_when_database_cannot_open(self, tmp_path):
        """DB を開けない場合は切替前のグローバル状態とサービスへ戻して例外を送出する (#1547)。"""
        from sqlalchemy.exc import OperationalError

        import lorairo.database.db_core as db_core
        from lorairo.services.service_container import ServiceContainer

        container = ServiceContainer()
        old_img_path = db_core.IMG_DB_PATH
        old_db_dir = db_core.DB_DIR
        old_repo = container._image_repository
        with (
            patch.object(container, "_dispose_active_engines"),
            patch(
                "lorairo.database.db_core.create_project_session_factory",
                side_effect=OperationalError("SELECT 1", {}, Exception("file is not a database")),
            ),
            pytest.raises(OperationalError),
        ):
            container.set_active_project_directory(tmp_path / "broken")

        assert db_core.IMG_DB_PATH == old_img_path
        assert db_core.DB_DIR == old_db_dir
        assert container._image_repository is old_repo


if __name__ == "__main__":
    pytest.main([__file__])

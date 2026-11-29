# tests/unit/gui/controllers/test_dataset_controller.py
"""DatasetControllerのユニットテスト"""

from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from lorairo.gui.controllers.dataset_controller import DatasetController
from lorairo.gui.widgets.import_requests import KohyaImportRequest, PairImportRequest


@pytest.fixture
def mock_db_manager():
    """ImageDatabaseManagerのモック"""
    return Mock()


@pytest.fixture
def mock_file_system_manager():
    """FileSystemManagerのモック"""
    manager = Mock()
    manager.initialize_from_dataset_selection.return_value = Path("/test/lorairo_data/project_001")
    return manager


@pytest.fixture
def mock_worker_service():
    """WorkerServiceのモック"""
    service = Mock()
    service.start_batch_registration_with_fsm.return_value = "worker-id-123"
    return service


@pytest.fixture
def mock_parent():
    """親ウィンドウのモック"""
    return Mock()


@pytest.fixture
def controller(mock_db_manager, mock_file_system_manager, mock_worker_service, mock_parent):
    """DatasetController fixture"""
    return DatasetController(
        mock_db_manager,
        mock_file_system_manager,
        mock_worker_service,
        mock_parent,
    )


class TestDatasetController:
    """DatasetControllerのテストクラス"""

    def test_init(self, mock_db_manager, mock_file_system_manager, mock_worker_service, mock_parent):
        """初期化が正常に行われる"""
        controller = DatasetController(
            mock_db_manager,
            mock_file_system_manager,
            mock_worker_service,
            mock_parent,
        )
        assert controller.db_manager == mock_db_manager
        assert controller.file_system_manager == mock_file_system_manager
        assert controller.worker_service == mock_worker_service
        assert controller.parent == mock_parent

    def test_init_without_parent(self, mock_db_manager, mock_file_system_manager, mock_worker_service):
        """親なしでも初期化できる"""
        controller = DatasetController(
            mock_db_manager,
            mock_file_system_manager,
            mock_worker_service,
            None,
        )
        assert controller.db_manager == mock_db_manager
        assert controller.file_system_manager == mock_file_system_manager
        assert controller.worker_service == mock_worker_service
        assert controller.parent is None

    def test_select_and_register_images_success(
        self,
        controller,
        mock_file_system_manager,
        mock_worker_service,
    ):
        """正常系:ディレクトリ選択→バッチ登録開始"""
        # Arrange
        selected_dir = Path("/test/dataset")
        mock_dialog_callback = Mock(return_value=PairImportRequest(selected_dir))

        # Act
        controller.select_and_register_images(mock_dialog_callback)

        # Assert: callbackが呼ばれる
        mock_dialog_callback.assert_called_once()

        # Assert: FileSystemManagerが初期化される
        mock_file_system_manager.initialize_from_dataset_selection.assert_called_once_with(selected_dir)

        # Assert: WorkerServiceが呼ばれる
        mock_worker_service.start_batch_registration_with_fsm.assert_called_once_with(
            selected_dir, mock_file_system_manager, folder_tags={}, all_image_tags=()
        )

    def test_select_and_register_images_user_cancel(self, controller):
        """ユーザーがキャンセル時は処理を中断"""
        # Arrange
        mock_dialog_callback = Mock(return_value=None)

        # Act
        controller.select_and_register_images(mock_dialog_callback)

        # Assert: callbackが呼ばれる
        mock_dialog_callback.assert_called_once()

        # Assert: その後の処理は実行されない
        controller.file_system_manager.initialize_from_dataset_selection.assert_not_called()
        controller.worker_service.start_batch_registration_with_fsm.assert_not_called()

    @patch("lorairo.gui.controllers.dataset_controller.show_warning")
    def test_select_and_register_images_no_worker_service(self, mock_msgbox, mock_parent):
        """WorkerServiceがない場合は警告表示"""
        # Arrange
        controller = DatasetController(
            db_manager=Mock(),
            file_system_manager=Mock(),
            worker_service=None,  # WorkerServiceなし
            parent=mock_parent,
        )
        selected_dir = Path("/test/dataset")
        mock_dialog_callback = Mock(return_value=PairImportRequest(selected_dir))

        # Act
        controller.select_and_register_images(mock_dialog_callback)

        # Assert: 警告メッセージが表示される
        mock_msgbox.assert_called_once()
        call_args = mock_msgbox.call_args
        assert call_args[0][0] == mock_parent
        # 内部クラス名は本文に出さず、技術情報は detail へ回す (#1569)
        assert "WorkerService" not in call_args[0][2]
        assert "再起動" in call_args[0][2]
        assert "WorkerService" in call_args.kwargs["detail"]

    @patch("lorairo.gui.controllers.dataset_controller.show_warning")
    def test_select_and_register_images_no_filesystem_manager(self, mock_msgbox, mock_parent):
        """FileSystemManagerがない場合はエラー表示"""
        # Arrange
        controller = DatasetController(
            db_manager=Mock(),
            file_system_manager=None,  # FileSystemManagerなし
            worker_service=Mock(),
            parent=mock_parent,
        )
        selected_dir = Path("/test/dataset")
        mock_dialog_callback = Mock(return_value=PairImportRequest(selected_dir))

        # Act
        controller.select_and_register_images(mock_dialog_callback)

        # Assert: 警告メッセージが表示される
        mock_msgbox.assert_called_once()
        call_args = mock_msgbox.call_args
        assert call_args[0][0] == mock_parent
        assert "FileSystemManager" not in call_args[0][2]
        assert "再起動" in call_args[0][2]
        assert "FileSystemManager" in call_args.kwargs["detail"]

    def test_get_parent_versions_failure_notifies_status_bar(self, mock_parent):
        """親の版一覧の取得に失敗したら、空の候補を返しつつステータスバーへ通知する (#1569)。"""
        db_manager = Mock()
        db_manager.image_repo.session_factory = Mock(side_effect=RuntimeError("boom"))
        controller = DatasetController(
            db_manager=db_manager,
            file_system_manager=Mock(),
            worker_service=Mock(),
            parent=mock_parent,
        )
        with patch(
            "lorairo.gui.controllers.dataset_controller.DatasetRepository",
            side_effect=RuntimeError("boom"),
        ):
            result = controller.get_parent_versions_by_dataset()

        assert result == {}
        mock_parent.statusBar.return_value.showMessage.assert_called_once()
        assert "親の版一覧" in mock_parent.statusBar.return_value.showMessage.call_args[0][0]

    def test_select_and_register_images_worker_submission(
        self,
        controller,
        mock_file_system_manager,
        mock_worker_service,
    ):
        """Worker投入が正しく行われることを確認"""
        # Arrange
        selected_dir = Path("/test/dataset")
        mock_dialog_callback = Mock(return_value=PairImportRequest(selected_dir))
        worker_id = "test-worker-id"
        mock_worker_service.start_batch_registration_with_fsm.return_value = worker_id

        # Act
        controller.select_and_register_images(mock_dialog_callback)

        # Assert: Worker IDが返される
        mock_worker_service.start_batch_registration_with_fsm.assert_called_once_with(
            selected_dir, mock_file_system_manager, folder_tags={}, all_image_tags=()
        )

    @patch("lorairo.gui.controllers.dataset_controller.show_warning")
    def test_select_and_register_images_worker_submission_failed(
        self,
        mock_warning,
        controller,
        mock_worker_service,
    ):
        """Worker投入失敗時のハンドリング (#1569: 警告ダイアログも表示する)"""
        # Arrange
        selected_dir = Path("/test/dataset")
        mock_dialog_callback = Mock(return_value=PairImportRequest(selected_dir))
        mock_worker_service.start_batch_registration_with_fsm.return_value = None  # 失敗

        # Act
        controller.select_and_register_images(mock_dialog_callback)

        # Assert: エラーログとユーザー向け警告ダイアログが出力される
        mock_worker_service.start_batch_registration_with_fsm.assert_called_once()
        mock_warning.assert_called_once_with(
            controller.parent, "バッチ登録エラー", "バッチ登録の開始に失敗しました。"
        )

    @patch("lorairo.gui.controllers.dataset_controller.show_critical")
    def test_select_and_register_images_exception_handling(
        self,
        mock_msgbox,
        controller,
        mock_file_system_manager,
    ):
        """例外発生時のエラーハンドリング (#1569: detail に例外文字列を渡す)"""
        # Arrange
        selected_dir = Path("/test/dataset")
        mock_dialog_callback = Mock(return_value=PairImportRequest(selected_dir))
        mock_file_system_manager.initialize_from_dataset_selection.side_effect = Exception("Test error")

        # Act
        controller.select_and_register_images(mock_dialog_callback)

        # Assert: エラーメッセージが表示される
        mock_msgbox.assert_called_once_with(
            controller.parent,
            "バッチ登録エラー",
            "データセット登録の開始に失敗しました。",
            detail="Test error",
        )

    def test_select_and_register_images_no_parent(
        self,
        mock_db_manager,
        mock_file_system_manager,
        mock_worker_service,
    ):
        """親なしでも正常に動作する"""
        # Arrange
        controller = DatasetController(
            mock_db_manager,
            mock_file_system_manager,
            mock_worker_service,
            None,  # 親なし
        )
        selected_dir = Path("/test/dataset")
        mock_dialog_callback = Mock(return_value=PairImportRequest(selected_dir))

        # Act
        controller.select_and_register_images(mock_dialog_callback)

        # Assert: 正常に処理が完了する
        mock_file_system_manager.initialize_from_dataset_selection.assert_called_once()
        mock_worker_service.start_batch_registration_with_fsm.assert_called_once()

    def test_filesystem_manager_integration(
        self,
        controller,
        mock_file_system_manager,
        mock_worker_service,
    ):
        """FileSystemManagerの新しいメソッドが正しく呼ばれる"""
        # Arrange
        selected_dir = Path("/test/dataset")
        expected_output_dir = Path("/test/lorairo_data/project_001")
        mock_dialog_callback = Mock(return_value=PairImportRequest(selected_dir))
        mock_file_system_manager.initialize_from_dataset_selection.return_value = expected_output_dir

        # Act
        controller.select_and_register_images(mock_dialog_callback)

        # Assert: 新しいメソッドが正しいパラメータで呼ばれる
        mock_file_system_manager.initialize_from_dataset_selection.assert_called_once_with(selected_dir)

        # Assert: 初期化されたFileSystemManagerがWorkerに渡される
        mock_worker_service.start_batch_registration_with_fsm.assert_called_once_with(
            selected_dir, mock_file_system_manager, folder_tags={}, all_image_tags=()
        )


class TestDatasetControllerImportRequests:
    """取り込み要求の型による経路の分岐 (#1680)"""

    def test_pair_request_starts_registration_with_all_image_tags(
        self, controller, mock_worker_service, mock_file_system_manager, tmp_path
    ):
        request = PairImportRequest(tmp_path, all_image_tags=("mychar",), folder_tags={Path("sub"): ("a",)})
        controller.select_and_register_images(lambda: request)
        mock_worker_service.start_batch_registration_with_fsm.assert_called_once_with(
            tmp_path,
            mock_file_system_manager,
            folder_tags={Path("sub"): ("a",)},
            all_image_tags=("mychar",),
        )
        mock_worker_service.start_dataset_import.assert_not_called()

    def test_kohya_request_starts_dataset_import_once(
        self, controller, mock_worker_service, mock_file_system_manager, tmp_path
    ):
        request = KohyaImportRequest(tmp_path, dataset_name="mychar", parent_version_id=7)
        controller.select_and_register_images(lambda: request)
        mock_worker_service.start_dataset_import.assert_called_once_with(
            tmp_path, "mychar", "", [], mock_file_system_manager, None, parent_version_id=7
        )
        mock_worker_service.start_batch_registration_with_fsm.assert_not_called()

    def test_kohya_request_passes_configs_and_overrides(
        self, controller, mock_worker_service, mock_file_system_manager
    ):
        """設定 JSON と確定値を渡し、親の版が無ければ None を渡す (#1453 / #1452)。"""
        from lorairo.services.dataset_import_service import FolderOverride

        override = FolderOverride("10_a", include=True, num_repeats=3, trigger_word="trig")
        cfg = Path("/cfg/a.json")
        request = KohyaImportRequest(
            Path("/data/set"),
            dataset_name="ds",
            version_name="v1",
            config_files=(cfg,),
            folder_overrides=(override,),
        )
        controller.select_and_register_images(Mock(return_value=request))
        mock_worker_service.start_dataset_import.assert_called_once_with(
            Path("/data/set"),
            "ds",
            "v1",
            [cfg],
            mock_file_system_manager,
            [override],
            parent_version_id=None,
        )

    def test_cancelled_dialog_starts_nothing(self, controller, mock_worker_service):
        controller.select_and_register_images(lambda: None)
        mock_worker_service.start_batch_registration_with_fsm.assert_not_called()
        mock_worker_service.start_dataset_import.assert_not_called()

    def test_controller_does_not_subscribe_to_import_results(self, controller, mock_worker_service):
        """完了・失敗の受け取りは MainWindow (ResultHandlerService) が持つ (#1680)。"""
        mock_worker_service.dataset_import_finished.connect.assert_not_called()
        mock_worker_service.dataset_import_error.connect.assert_not_called()

    def test_dataset_import_start_failure_shows_critical(self, controller, mock_worker_service):
        mock_worker_service.start_dataset_import.side_effect = RuntimeError("boom")
        with patch("lorairo.gui.controllers.dataset_controller.show_critical") as crit:
            controller.select_and_register_images(
                Mock(return_value=KohyaImportRequest(Path("/data/set"), dataset_name="ds"))
            )
        crit.assert_called_once_with(
            controller.parent,
            "データセット取り込みエラー",
            "データセット取り込みの開始に失敗しました。",
            detail="boom",
        )

    def test_get_parent_versions_by_dataset_groups_repository_versions(self, controller, mock_db_manager):
        """DatasetRepository.list_versions の結果をデータセット名ごとにまとめる (#1478)。"""
        from lorairo.database.repository.dataset import VersionSummary

        mock_db_manager.image_repo.session_factory = lambda: None
        summaries = [
            VersionSummary(1, "v01", 10, "ds_a", None, None, 1, 5),
            VersionSummary(2, "v02", 10, "ds_a", 1, None, 1, 5),
            VersionSummary(3, "v01", 20, "ds_b", None, None, 2, 8),
        ]
        with patch("lorairo.gui.controllers.dataset_controller.DatasetRepository") as repo_cls:
            repo_cls.return_value.list_versions.return_value = summaries
            grouped = controller.get_parent_versions_by_dataset()

        assert grouped == {
            "ds_a": [(1, "v01"), (2, "v02")],
            "ds_b": [(3, "v01")],
        }

    def test_get_dataset_name_looks_up_versions(self, controller, mock_db_manager):
        """取り込み完了の表示用に、データセット ID から名前を引く (#1680)。"""
        from lorairo.database.repository.dataset import VersionSummary

        mock_db_manager.image_repo.session_factory = lambda: None
        with patch("lorairo.gui.controllers.dataset_controller.DatasetRepository") as repo_cls:
            repo_cls.return_value.list_versions.return_value = [
                VersionSummary(1, "v01", 10, "ds_a", None, None, 1, 5)
            ]
            assert controller.get_dataset_name(10) == "ds_a"
            assert controller.get_dataset_name(99) is None

    def test_get_dataset_name_returns_none_on_db_error(self, controller, mock_db_manager):
        from sqlalchemy.exc import SQLAlchemyError

        mock_db_manager.image_repo.session_factory = lambda: None
        with patch("lorairo.gui.controllers.dataset_controller.DatasetRepository") as repo_cls:
            repo_cls.return_value.list_versions.side_effect = SQLAlchemyError("boom")
            assert controller.get_dataset_name(10) is None

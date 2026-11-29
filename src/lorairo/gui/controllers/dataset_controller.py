# src/lorairo/gui/controllers/dataset_controller.py
"""データセット選択・登録制御Controller

MainWindowの`select_and_process_dataset`メソッドから分離。
データセット選択→登録処理のビジネスロジックを担当。
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

from PySide6.QtWidgets import QWidget
from sqlalchemy.exc import SQLAlchemyError

from ...database.repository.dataset import DatasetRepository
from ...utils.log import logger
from ..message_box import show_critical, show_warning
from ..widgets.import_requests import ImportRequest, KohyaImportRequest, PairImportRequest

if TYPE_CHECKING:
    from ...database.db_manager import ImageDatabaseManager
    from ...filesystem import FileSystemManager
    from ...gui.services.worker_service import WorkerService


class DatasetController:
    """データセット選択・登録制御Controller

    Args:
        db_manager: データベース管理サービス
        file_system_manager: ファイルシステム管理サービス
        worker_service: 非同期Worker管理サービス
        parent: 親ウィンドウ（MainWindow）
    """

    def __init__(
        self,
        db_manager: ImageDatabaseManager | None,
        file_system_manager: FileSystemManager | None,
        worker_service: WorkerService | None,
        parent: QWidget | None = None,
    ) -> None:
        self.db_manager = db_manager
        self.file_system_manager = file_system_manager
        self.worker_service = worker_service
        self.parent = parent
        # 取り込みの完了・失敗は MainWindow が ResultHandlerService で受け取る (#1680)

    def select_and_register_images(
        self,
        dialog_callback: Callable[[], ImportRequest | None],
    ) -> None:
        """取り込みダイアログを開き、選んだ作業の取り込みを始める。

        Args:
            dialog_callback: MainWindow で取り込みダイアログを実行する関数。
                ``KohyaImportRequest`` なら学習データセットの取り込み、``PairImportRequest`` なら
                画像とテキストの登録を始める。キャンセル時は None。
        """
        request = dialog_callback()
        if request is None:
            logger.info("取り込みダイアログがキャンセルされました")
            return

        if isinstance(request, KohyaImportRequest):
            logger.info(f"学習データセットの取り込みを選択: {request.directory}")
            self._start_dataset_import(request)
            return
        if isinstance(request, PairImportRequest):
            logger.info(f"画像とテキストの取り込みを選択: {request.directory}")
            self._start_batch_registration(request.directory, request.folder_tags, request.all_image_tags)

    def get_parent_versions_by_dataset(self) -> dict[str, list[tuple[int, str]]]:
        """既存データセットごとの版一覧 `(version_id, version_name)` を取得する。

        ダイアログ自身は DB に直接アクセスしないため、Controller 側で取得して渡す (#1478)。
        """
        image_repo = getattr(self.db_manager, "image_repo", None) if self.db_manager is not None else None
        session_factory = getattr(image_repo, "session_factory", None) if image_repo is not None else None
        if not callable(session_factory):
            return {}
        try:
            repository = DatasetRepository(session_factory=session_factory)
            versions = repository.list_versions()
        except Exception:
            logger.opt(exception=True).warning("親の版一覧の取得に失敗しました")
            self._show_status_message("親の版一覧を取得できませんでした。候補が空のまま表示されます", 8000)
            return {}
        by_dataset: dict[str, list[tuple[int, str]]] = {}
        for version in versions:
            by_dataset.setdefault(version.dataset_name, []).append(
                (version.version_id, version.version_name)
            )
        return by_dataset

    def get_dataset_name(self, dataset_id: int) -> str | None:
        """データセット ID からデータセット名を引く (取り込み完了の表示用、#1680)。

        Args:
            dataset_id: `datasets.id`。

        Returns:
            データセット名。引けなければ None。
        """
        image_repo = getattr(self.db_manager, "image_repo", None) if self.db_manager is not None else None
        session_factory = getattr(image_repo, "session_factory", None) if image_repo is not None else None
        if not callable(session_factory):
            return None
        try:
            versions = DatasetRepository(session_factory=session_factory).list_versions()
        except SQLAlchemyError:
            logger.opt(exception=True).warning(
                f"データセット名の取得に失敗しました: dataset_id={dataset_id}"
            )
            return None
        for version in versions:
            if version.dataset_id == dataset_id:
                return version.dataset_name
        return None

    def _start_dataset_import(self, request: KohyaImportRequest) -> None:
        """学習データセットの取り込みを開始する（内部メソッド）。

        Args:
            request: 学習データセットの取り込み要求 (設定JSONは 0 個でもよい)
        """
        if not self._validate_services():
            return

        try:
            file_system_manager = self.file_system_manager
            worker_service = self.worker_service
            assert file_system_manager is not None
            assert worker_service is not None

            file_system_manager.initialize_from_dataset_selection(request.directory)
            overrides = list(request.folder_overrides) if request.folder_overrides is not None else None
            worker_id = worker_service.start_dataset_import(
                request.directory,
                request.dataset_name or request.directory.name,
                request.version_name,
                list(request.config_files),
                file_system_manager,
                overrides,
                parent_version_id=request.parent_version_id,
            )
            logger.info(f"Kohya取り込み開始: worker_id={worker_id}, directory={request.directory}")
        except (RuntimeError, OSError, ValueError) as e:
            error_msg = f"データセット取り込みの開始に失敗しました: {e}"
            logger.opt(exception=True).error(error_msg)
            if self.parent:
                show_critical(
                    self.parent,
                    "データセット取り込みエラー",
                    "データセット取り込みの開始に失敗しました。",
                    detail=str(e),
                )

    def _show_status_message(self, message: str, timeout_ms: int = 8000) -> None:
        """親ウィンドウのステータスバーへメッセージを表示する (#1569)。"""
        status_bar_fn = getattr(self.parent, "statusBar", None) if self.parent else None
        if callable(status_bar_fn):
            bar = status_bar_fn()
            if bar is not None:
                bar.showMessage(message, timeout_ms)

    def _validate_services(self) -> bool:
        """必須サービスの検証

        Returns:
            bool: 全サービスが有効な場合True
        """
        if not self.worker_service:
            logger.warning("WorkerServiceが初期化されていません")
            if self.parent:
                show_warning(
                    self.parent,
                    "サービス未初期化",
                    "バッチ登録を開始できません。アプリを再起動してください。",
                    detail="WorkerService is not initialized",
                )
            return False

        if not self.file_system_manager:
            logger.warning("FileSystemManagerが初期化されていません")
            if self.parent:
                show_warning(
                    self.parent,
                    "サービス未初期化",
                    "バッチ登録を実行できません。アプリを再起動してください。",
                    detail="FileSystemManager is not initialized",
                )
            return False

        return True

    def _start_batch_registration(
        self,
        directory: Path,
        folder_tags: dict[Path, tuple[str, ...]],
        all_image_tags: tuple[str, ...] = (),
    ) -> None:
        """バッチ登録処理を開始（内部メソッド）

        Args:
            directory: 選択されたデータセットディレクトリ
            folder_tags: サブフォルダ (directory からの相対パス) → 共通タグ (Issue #1409)
            all_image_tags: 直下・サブフォルダを問わず全画像に付けるタグ (#1680)
        """
        # Step 1: サービス検証
        if not self._validate_services():
            return

        try:
            file_system_manager = self.file_system_manager
            worker_service = self.worker_service
            assert file_system_manager is not None
            assert worker_service is not None

            # FileSystemManagerの初期化（新しいメソッド使用）
            output_dir = file_system_manager.initialize_from_dataset_selection(directory)
            logger.info(f"FileSystemManager初期化完了: output_dir={output_dir}")

            # バッチ登録開始（初期化済みFileSystemManagerを渡す）
            worker_id = worker_service.start_batch_registration_with_fsm(
                directory, file_system_manager, folder_tags=folder_tags, all_image_tags=all_image_tags
            )

            if worker_id:
                logger.info(f"バッチ登録開始: worker_id={worker_id}, directory={directory}")
            else:
                logger.error("バッチ登録の開始に失敗しました")
                if self.parent:
                    show_warning(self.parent, "バッチ登録エラー", "バッチ登録の開始に失敗しました。")

        except Exception as e:
            error_msg = f"データセット登録の開始に失敗しました: {e}"
            logger.opt(exception=True).error(error_msg)
            if self.parent:
                show_critical(
                    self.parent,
                    "バッチ登録エラー",
                    "データセット登録の開始に失敗しました。",
                    detail=str(e),
                )

"""検索タブ (ワークベンチ) の専用ウィジェット (Epic #867 / #869)。

MainWindow の検索タブ (tabWorkspace) のオーケストレーション —
データセット選択 / DB 検索 / サムネ表示 / プレビュー・詳細編集 / 3 ペイン splitter /
ステージング・エクスポート導線 — を ``SearchTabWidget`` へ集約する。MainWindow には
worker dispatch・PipelineControlService 所有・staging fan-out・タブ間遷移・settings 等の
横断 glue だけを残す。

本実装 (Track A) は ``SearchTab.ui`` を ``setupUi`` で展開して
``class SearchTabWidget(QWidget, Ui_SearchTab)`` を構成し、各 widget の DI 配線・
検索/サムネ pipeline 配線・splitter (#865 orientation 再適用) をタブ内に閉じ込める。
**下記の公開シグネチャ (コンストラクタ DI / Signal / スロット / プロパティ) は
凍結契約であり変更しない**。MainWindow rewire (Track B) はこの契約に対してコードを書く。

== 凍結契約 ==
- コンストラクタ: ``SearchTabWidget(*, service_container, db_manager,
  dataset_state_manager, staging_state_manager, worker_service, parent=None)``
- Signal (タブ → MainWindow glue):
    - ``stage_to_annotation_requested = Signal(list)`` — 選択画像をアノテへステージ
    - ``status_message = Signal(str)`` — statusBar 表示要求 (quick tag 書込結果など、#896)
    - ``export_requested = Signal()`` — エクスポートタブ遷移
    - ``dataset_selection_requested = Signal()`` — データセット選択+登録 dispatch
    - ``settings_requested = Signal()`` — 設定ダイアログ
    - ``search_error_occurred = Signal(str)`` — pipeline エラー (error_notification 更新用)
- スロット (MainWindow → タブ):
    - ``refresh() -> None`` — タブ表示時の再計算
    - ``set_db_info(text: str, tooltip: str = "") -> None`` — DB 状態バー更新
    - ``set_dataset_path(path: str) -> None`` — データセットパス表示更新
    - ``set_export_target_count(count: int) -> None`` — エクスポート対象件数ラベル
    - ``load_images_from_db() -> None`` — 起動時/再読込時の検索開始
    - ``toggle_filter_panel() -> None`` / ``toggle_preview_panel() -> None`` —
      menubar action からのパネル開閉 (splitter サイズ退避/復元はタブが所有)
- プロパティ (タブ内配線・テスト・PipelineControlService 注入用):
    - ``filter_search_panel`` / ``thumbnail_selector`` / ``image_preview_widget``
      / ``selected_image_details_widget`` / ``main_splitter``
"""

from pathlib import Path
from typing import TYPE_CHECKING, Any

from PySide6.QtCore import QSettings, Qt, QTimer, Signal, Slot
from PySide6.QtGui import QCloseEvent
from PySide6.QtWidgets import QSplitter, QWidget
from sqlalchemy.exc import SQLAlchemyError

from ...database.db_core import get_current_project_root
from ...database.db_manager import ImageDatabaseManager
from ...database.repository.dataset import DatasetRepository
from ...database.repository.image_origin import ImageOriginRepository
from ...filesystem import FileSystemManager
from ...services.dataset_version_build_service import DatasetVersionBuildService
from ...services.model_selection_service import ModelSelectionService
from ...services.refinement_service import RefinementService
from ...services.service_container import SERVICE_WIRING_ERRORS, ServiceContainer
from ...services.tag_suggestion_service import TagSuggestionService
from ...utils.log import logger
from ..designer.SearchTab_ui import Ui_SearchTab
from ..message_box import show_critical, show_warning
from ..services.crop_dialog_launcher import CropDialogLauncher
from ..services.crop_relation_service import CropRelationService
from ..services.image_db_write_service import ImageDBWriteService
from ..services.search_filter_service import SearchFilterService
from ..services.worker_service import WorkerService
from ..state.dataset_state import DatasetStateManager
from ..state.staging_state import StagingStateManager
from ..widgets.annotation_review_batch_widget import AnnotationReviewBatchWidget
from ..widgets.cross_project_search_dialog import CrossProjectSearchDialog
from ..widgets.dataset_usage_widget import DatasetUsageEntry
from ..widgets.dataset_version_build_dialog import DatasetVersionBuildDialog
from ..widgets.ds_button import DsButton
from ..widgets.filter_search_panel import FilterSearchPanel
from ..widgets.image_comparison_dialog import ImageComparisonLauncher
from ..widgets.image_origin_widget import ImageOriginEntry
from ..widgets.image_preview import ImagePreviewWidget
from ..widgets.quick_tag_dialog import QuickTagDialog
from ..widgets.selected_image_details_widget import SelectedImageDetailsWidget
from ..widgets.thumbnail_selector_widget import ThumbnailSelectorWidget
from ..workers.manager import WorkerManager
from ..workers.search_review_loader import SearchReviewLoader, SearchReviewMetadataLoaded
from ..workers.terminal import CancelReason, WorkerOutcome, WorkerTerminalEvent

if TYPE_CHECKING:
    from genai_tag_db_tools.db.repository import MergedTagReader

    from ...services.annotation_review_service import AnnotationReviewService
    from ...services.annotation_review_store import AnnotationReviewStore


class SearchTabWidget(QWidget, Ui_SearchTab):
    """検索タブのルートウィジェット (Wireframes v11 Frame 1 · Search / Workbench)。

    ``SearchTab.ui`` を ``setupUi`` で展開し、データセット選択バー・DB 状態バー・
    3 ペイン work area (フィルタ / サムネ / プレビュー・詳細) ・アクションツールバーを
    常設する。各 widget の状態管理接続・検索フィルタ統合・rating/score 編集・パネル
    トグルをタブ内に閉じ込め、横断 glue は Signal で MainWindow へ委譲する。
    """

    stage_to_annotation_requested = Signal(list)
    status_message = Signal(str)  # statusBar 表示要求 (quick tag 書込結果など、#896)
    export_requested = Signal()
    dataset_selection_requested = Signal()
    settings_requested = Signal()
    search_error_occurred = Signal(str)
    review_running_status_changed = Signal(str)

    def __init__(
        self,
        *,
        service_container: ServiceContainer,
        db_manager: ImageDatabaseManager | None,
        dataset_state_manager: DatasetStateManager | None,
        staging_state_manager: StagingStateManager | None,
        worker_service: WorkerService | None,
        parent: QWidget | None = None,
    ) -> None:
        """検索タブを初期化する。

        Args:
            service_container: SearchFilterService 生成 / favorite filters / merged reader。
            db_manager: rating/score 書込・詳細取得。
            dataset_state_manager: 選択 SSoT (thumbnail/preview/details 接続)。
            staging_state_manager: エクスポート対象・ステージング件数。
            worker_service: 検索 → サムネ pipeline driver。
            parent: 親ウィジェット。
        """
        super().__init__(parent)
        self._service_container = service_container
        self._db_manager = db_manager
        self._dataset_state_manager = dataset_state_manager
        self._staging_state_manager = staging_state_manager
        self._worker_service = worker_service
        self._review_service: AnnotationReviewService | None = None
        self._review_store: AnnotationReviewStore | None = None
        self._review_generation = 0
        self._review_revisions: dict[int, int] = {}
        self._review_pending_ids: set[int] = set()
        self._review_load_id: str | None = None
        self._review_load_sequence = 0
        self._review_load_generation = 0
        self._review_load_revisions: dict[int, int] = {}
        self._review_closing = False
        self._review_manager = WorkerManager(self)
        self._review_manager.worker_terminal.connect(self._on_review_load_terminal)
        self._review_load_timer = QTimer(self)
        self._review_load_timer.setSingleShot(True)
        self._review_load_timer.setInterval(40)
        self._review_load_timer.timeout.connect(self._start_review_load)
        self._review_search_timer = QTimer(self)
        self._review_search_timer.setSingleShot(True)
        self._review_search_timer.setInterval(75)
        self._review_search_timer.timeout.connect(self.load_images_from_db)

        self.setupUi(self)
        self.selection_review_widget = AnnotationReviewBatchWidget(
            self.frameThumbnailGrid, selection_mode=True
        )
        self.verticalLayout_thumbnailGrid.insertWidget(1, self.selection_review_widget)
        self.selection_review_widget.review_result_saved.connect(self.refresh_annotation_review)
        self.selection_review_widget.running_status_changed.connect(self.review_running_status_changed)

        # rating/score 書込サービス (詳細パネル編集に使う)。_setup_image_db_write_service で生成。
        self._image_db_write_service: ImageDBWriteService | None = None
        # タグ入力欄の補完候補ソース (Issue #1439)。_setup_widgets で reader から生成。
        self._tag_suggestion_service: TagSuggestionService | None = None
        # クロップ導線 (#1346)。_setup_crop_integration で生成 (db_manager 未注入なら None)。
        self._crop_dialog_launcher: CropDialogLauncher | None = None
        # 画像の比較 (#1399)。サムネイル右クリックの「選択した画像を比較…」から開く (読み取り専用)。
        self._image_comparison_launcher = ImageComparisonLauncher(db_manager, self, dataset_state_manager)
        # パネルトグル時の splitter サイズ退避領域 (#865 とは別の表示/非表示制御)
        self._main_splitter_sizes_before_filter_hide: list[int] | None = None
        self._main_splitter_sizes_before_preview_hide: list[int] | None = None

        # .ui の object 名で公開される widget を内部参照へエイリアスする
        self._filter_search_panel: FilterSearchPanel = self.filterSearchPanel
        self._thumbnail_selector: ThumbnailSelectorWidget = self.thumbnailSelectorWidget
        self._image_preview_widget: ImagePreviewWidget = self.imagePreviewWidget
        self._selected_image_details_widget: SelectedImageDetailsWidget = self.selectedImageDetailsWidget
        self._main_splitter: QSplitter = self.splitterMainWorkArea

        # 各 widget の状態管理接続・検索フィルタ統合・編集サービス・Signal 配線
        self._setup_widgets()
        self._setup_search_filter_integration()
        self._setup_image_db_write_service()
        self._setup_crop_integration()
        self._connect_thumbnail_preview_signals()
        self._connect_details_widget_signals()
        self._connect_dataset_state_signals()
        self._connect_entry_signals()
        self._setup_cross_project_actions()

        # #865: .ui を SSoT とする splitter orientation を初期適用する
        self.apply_designed_splitter_orientations()

        # DB 状態バーの初期表示
        self._update_database_status_label()
        logger.info("✅ 検索タブ (SearchTabWidget) 初期化完了")

    # -- 初期化: widget 状態管理接続 ------------------------------------------

    def _setup_widgets(self) -> None:
        """サムネ/プレビュー/詳細/splitter の状態管理接続と初期サイズを設定する。"""
        dsm = self._dataset_state_manager

        # サムネイルセレクタ: 選択 SSoT を注入
        if dsm is not None:
            self._thumbnail_selector.set_dataset_state(dsm)
            logger.debug("ThumbnailSelectorWidget DatasetStateManager接続完了")
        else:
            logger.warning("DatasetStateManager未初期化 - ThumbnailSelectorWidget接続をスキップ")

        # 検索を介さない一覧更新 (クロップ保存直後など、#1346) でもサムネイルを要求できるよう、
        # 検索完了を待たずに WorkerService を注入する。
        if self._worker_service is not None:
            self._thumbnail_selector.set_worker_service(self._worker_service)
            logger.debug("ThumbnailSelectorWidget WorkerService接続完了")

        # 画像プレビュー: データシグナル接続
        if dsm is not None:
            self._image_preview_widget.connect_to_data_signals(dsm)
            logger.debug("ImagePreviewWidget データシグナル接続完了")

        # 選択画像詳細: DB Manager / MergedTagReader / 選択シグナル接続
        if self._db_manager is not None:
            self._selected_image_details_widget.set_db_manager(self._db_manager)
            self._wire_dataset_usage()
            self._wire_image_origins()
        self.reload_annotation_review_service()
        # tag DB の初期化 (HF Hub 確認) は GUI スレッドで行わない (#1438)。起動時は準備済みの
        # reader だけを使い、未準備なら補完/翻訳なしで始めて on_tag_db_ready() で後から注入する。
        self._apply_merged_reader(self._service_container.db_manager.annotation_repo.peek_merged_reader())
        # refinement リコメンド (#931): RefinementService を注入。ignore 保存先は注入された
        # db_manager の session factory に追従させ、「表示 DB」と「ignore 保存 DB」の乖離を防ぐ
        # (#978)。db_manager 未注入時のみ container のアクティブ DB へフォールバックする。
        # tagdb 初期化失敗 (base DB 欠損/オフライン初回起動等) でもタブ全体を巻き込まず、
        # merged-reader と同様に degrade する (refinement は付加機能のため非致命)。
        try:
            self._selected_image_details_widget.set_refinement_service(self._resolve_refinement_service())
        except SERVICE_WIRING_ERRORS as e:
            # tagdb 不可時の graceful degradation (#931): refinement は付加機能のため、
            # 配線で起こり得る既知の失敗 (SERVICE_WIRING_ERRORS) ではタブを生かす (#1610)。
            logger.warning(f"RefinementService 配線をスキップ (tagdb 不可?): {e}")
        # tagdb userdb 系書き込み (#989): 翻訳追加 / type 補正。未準備・tagdb 不可でも degrade する。
        self._wire_tag_management_service()
        if dsm is not None:
            self._selected_image_details_widget.connect_to_dataset_state_manager(dsm)
            logger.debug("SelectedImageDetailsWidget DatasetStateManager接続完了")

        # 3 ペイン work area (左:フィルタ 中:サムネ 右:プレビュー・詳細) の初期比率
        self._main_splitter.setSizes([216, 504, 480])
        self._main_splitter.setStretchFactor(0, 18)
        self._main_splitter.setStretchFactor(1, 42)
        self._main_splitter.setStretchFactor(2, 40)

        # 右カラム内のプレビュー/詳細スプリッター (上:プレビュー 下:詳細)
        self.splitterPreviewDetails.setSizes([550, 450])
        self.splitterPreviewDetails.setStretchFactor(0, 1)
        self.splitterPreviewDetails.setStretchFactor(1, 1)
        logger.debug("検索タブ splitter 初期化完了")

    def _apply_merged_reader(self, merged_reader: "MergedTagReader | None") -> None:
        """MergedTagReader を詳細ペイン / クイックタグ / アノテーションチェックへ注入する。

        Args:
            merged_reader: 準備済みの reader。None なら翻訳/補完なしのまま動作する。
        """
        self._selected_image_details_widget.set_merged_reader(merged_reader)
        # クイックタグ / アノテーションチェック関連タグ入力の補完候補ソース (Issue #1439)。
        # reader 不在時は None のまま、各入力欄は補完なしで動作する。
        self._tag_suggestion_service = (
            TagSuggestionService(merged_reader) if merged_reader is not None else None
        )
        self.selection_review_widget.set_tag_suggestion_service(self._tag_suggestion_service)

    def _wire_tag_management_service(self) -> None:
        """構築済みの TagManagementService があれば詳細ペインへ注入する (初期化は起動しない)。"""
        service = self._service_container.peek_tag_management_service()
        if service is None:
            logger.debug("TagManagementService 未準備 - タグ DB 準備完了後に配線する")
            return
        self._selected_image_details_widget.set_tag_management_service(service)

    def on_tag_db_ready(self) -> None:
        """背景で tag DB の準備が終わった後に、翻訳/補完/タグ管理/クロップ導線へ後付け注入する (#1438)。"""
        merged_reader = self._service_container.db_manager.annotation_repo.peek_merged_reader()
        self._apply_merged_reader(merged_reader)
        self._wire_tag_management_service()
        self._filter_search_panel.refresh_tag_suggestion_reader()
        if self._crop_dialog_launcher is not None:
            self._crop_dialog_launcher.set_merged_reader(merged_reader)

    @Slot()
    def reload_annotation_review_service(self) -> None:
        """Recreate Clef review with the container's current saved settings.

        Reusing the widget's injection path invalidates old results and cancels
        its existing worker without starting a request or reconnecting handlers.
        """
        if self._db_manager is None:
            return
        from ...services.annotation_review_service import AnnotationReviewService
        from ...services.annotation_review_store import AnnotationReviewStore

        try:
            self._review_store = AnnotationReviewStore(self._db_manager)
            self._review_service = AnnotationReviewService(
                self._service_container.config_service, self._db_manager
            )
            self._selected_image_details_widget.annotation_review_widget.set_store(self._review_store)
            self._selected_image_details_widget.set_annotation_review_service(self._review_service)
            self.selection_review_widget.set_services(
                self._review_service, self._review_store, load_history=False
            )
        except SERVICE_WIRING_ERRORS as error:
            # 理由はタブ内に表示されるためログのみ (#1599)
            logger.warning(f"Clef レビュー設定を読み込めませんでした: {error}")
            self._review_store = None
            self._review_service = None
            # Optional review remains unavailable while the dataset can still be browsed.
            self._selected_image_details_widget.annotation_review_widget.set_unavailable_reason(str(error))
            self.selection_review_widget.set_unavailable_reason(str(error))
            logger.warning("Clef review configuration could not be loaded: {}", error)
        self._review_generation += 1
        self._sync_search_review_context()
        dsm = self._dataset_state_manager
        if dsm is not None and dsm.image_count:
            self.refresh_annotation_reviews([image["id"] for image in dsm.all_images])

    def _sync_search_review_context(self) -> None:
        """Share freshness context with the search and background count workers."""
        if self._worker_service is not None:
            self._worker_service.set_search_review_context(self._review_service, self._review_store)
        service = self._filter_search_panel.search_filter_service
        if service is not None:
            service.set_review_context(self._review_service, self._review_store)

    @Slot(int)
    def refresh_annotation_review(self, image_id: int) -> None:
        """Reload one saved/edited image without synchronously checking fingerprints."""
        self.refresh_annotation_reviews([image_id])

    @Slot(list)
    def refresh_annotation_reviews(self, image_ids: list[int]) -> None:
        """Coalesce saves/annotation edits and refresh a warning-filtered search."""
        if self._review_closing:
            return
        for image_id in image_ids:
            self._review_revisions[image_id] = self._review_revisions.get(image_id, 0) + 1
            self._review_pending_ids.add(image_id)
        if image_ids:
            self._invalidate_review_badges(image_ids)
            self._review_load_timer.start()
            if self._filter_search_panel.get_current_conditions().get("annotation_review_warnings_only"):
                if self._worker_service is not None:
                    self._worker_service.invalidate_search_generation()
                self._review_search_timer.start()

    @Slot(list)
    def _on_execution_annotations_invalidated(self, cached_image_ids: list[int]) -> None:
        """Reload cached badges asynchronously and reconsider warning membership."""
        if self._review_closing:
            return
        self.refresh_annotation_reviews(cached_image_ids)
        # An updated image outside the cache can enter or leave this search.
        # Rerun the existing search worker without loading that image's review.
        if not cached_image_ids and self._filter_search_panel.get_current_conditions().get(
            "annotation_review_warnings_only"
        ):
            if self._worker_service is not None:
                self._worker_service.invalidate_search_generation()
            self._review_search_timer.start()

    @Slot(list)
    def _on_review_images_loaded(self, images: list[dict[str, Any]]) -> None:
        """Invalidate replaced-list callbacks and read missing/newer saved metadata."""
        self._review_generation += 1
        self._review_pending_ids.update(
            image["id"]
            for image in images
            if "annotation_review_status" not in image or image["id"] in self._review_revisions
        )
        if self._review_pending_ids:
            self._invalidate_review_badges(list(self._review_pending_ids))
            self._review_load_timer.start()

    def _invalidate_review_badges(self, image_ids: list[int]) -> None:
        """Remove old warning counts immediately while local freshness is loading."""
        dsm = self._dataset_state_manager
        if dsm is None:
            return
        for image_id in image_ids:
            image = dsm.get_image_by_id(image_id)
            if image is not None:
                image["annotation_review_status"] = (
                    "checking" if self._review_service is not None else "unavailable"
                )
                image["annotation_review_warning_count"] = 0
        self._thumbnail_selector.refresh_review_badges(image_ids)

    @Slot()
    def _start_review_load(self) -> None:
        if (
            self._review_closing
            or self._review_load_id is not None
            or self._review_service is None
            or self._review_store is None
            or not self._review_pending_ids
        ):
            return
        revisions = {
            image_id: self._review_revisions.get(image_id, 0) for image_id in self._review_pending_ids
        }
        self._review_pending_ids.clear()
        self._review_load_generation = self._review_generation
        self._review_load_revisions = revisions
        self._review_load_sequence += 1
        self._review_load_id = f"search_review_load_{self._review_load_sequence}"
        worker = SearchReviewLoader(
            self._review_service, self._review_store, self._review_generation, revisions
        )
        if not self._review_manager.start_worker(self._review_load_id, worker):
            self._review_load_id = None
            self._fail_review_load()
            logger.warning("Saved search review metadata could not be loaded")

    @Slot(object)
    def _on_review_load_terminal(self, event: WorkerTerminalEvent) -> None:
        if event.worker_id != self._review_load_id:
            return
        self._review_load_id = None
        if self._review_closing:
            return
        loaded = event.result
        if event.outcome == WorkerOutcome.SUCCEEDED and isinstance(loaded, SearchReviewMetadataLoaded):
            self._apply_review_metadata(loaded)
        else:
            self._fail_review_load()
            if event.outcome != WorkerOutcome.CANCELED:
                logger.warning("Saved search review metadata could not be loaded: {}", event.error)
        self._review_load_revisions = {}
        if self._review_pending_ids:
            self._review_load_timer.start()

    def _fail_review_load(self) -> None:
        """End checking badges without overwriting a newer edit or search."""
        self._apply_review_metadata(
            SearchReviewMetadataLoaded(
                self._review_load_generation,
                self._review_load_revisions,
                {
                    image_id: {
                        "annotation_review_status": "load_failed",
                        "annotation_review_warning_count": 0,
                    }
                    for image_id in self._review_load_revisions
                },
            )
        )

    def _apply_review_metadata(self, loaded: SearchReviewMetadataLoaded) -> None:
        dsm = self._dataset_state_manager
        if loaded.generation != self._review_generation or dsm is None:
            return
        changed: list[int] = []
        for image_id, metadata in loaded.metadata.items():
            if loaded.revisions[image_id] != self._review_revisions.get(image_id, 0):
                continue
            image = dsm.get_image_by_id(image_id)
            if image is not None:
                # Review fields are independent of source annotation metadata;
                # avoid re-emitting a selection for this badge-only update.
                image.update(metadata)
                changed.append(image_id)
        self._thumbnail_selector.refresh_review_badges(changed)
        if dsm.current_image_id in changed:
            refresh = getattr(
                self._selected_image_details_widget.annotation_review_widget,
                "refresh_saved_result",
                None,
            )
            if callable(refresh):
                refresh()

    def _resolve_refinement_service(self) -> RefinementService:
        """注入された db_manager の DB に ignore を保存する RefinementService を解決する (#978)。

        タブに注入された db_manager の session factory へ ignore 保存を追従させる。
        db_manager 未注入時のみ container のアクティブ DB プロパティへフォールバックする。

        Returns:
            ignore 保存先が表示 DB と一致した RefinementService。
        """
        if self._db_manager is not None:
            return self._service_container.create_refinement_service(
                self._db_manager.image_repo.session_factory
            )
        return self._service_container.refinement_service

    def _wire_dataset_usage(self) -> None:
        """画像詳細の「学習に使ったデータセット」に取得手段を配線する (#1647)。"""
        if self._db_manager is None:
            return
        repository = DatasetRepository(session_factory=self._db_manager.image_repo.session_factory)

        def load_entries(image_id: int) -> list[DatasetUsageEntry]:
            return [
                DatasetUsageEntry(
                    dataset_name=usage.dataset_name,
                    version_name=usage.version_name,
                    dir_name=usage.dir_name,
                    num_repeats=usage.num_repeats,
                    elements=tuple(
                        element
                        for text in usage.texts
                        if text.extension == ".txt"
                        for element in text.elements
                        if element
                    ),
                )
                for usage in repository.list_image_usage(image_id)
            ]

        self._selected_image_details_widget.set_dataset_usage_provider(load_entries)

    def _wire_image_origins(self) -> None:
        """画像詳細の「由来」(別プロジェクトのコピー元) に取得手段を配線する (#1661)。"""
        if self._db_manager is None:
            return
        repository = ImageOriginRepository(session_factory=self._db_manager.image_repo.session_factory)

        def load_origins(image_id: int) -> list[ImageOriginEntry]:
            return [
                ImageOriginEntry(origin.source_project_name, origin.source_image_id)
                for origin in repository.list_origins([image_id])[image_id]
            ]

        self._selected_image_details_widget.set_image_origin_provider(load_origins)

    def _setup_search_filter_integration(self) -> None:
        """filterSearchPanel に SearchFilterService / WorkerService / お気に入りフィルタを注入する。

        検索機能は必須のため、SearchFilterService 生成に失敗した場合は例外を送出して
        タブ構築を中止する (MainWindow 側で致命的エラーとして扱われる)。
        """
        search_filter_service = self._create_search_filter_service()
        self._filter_search_panel.set_search_filter_service(search_filter_service)
        self._sync_search_review_context()

        if self._worker_service is not None:
            self._filter_search_panel.set_worker_service(self._worker_service)
            logger.info("✅ SearchFilterService統合完了 (WorkerService統合済み)")
        else:
            logger.info("✅ SearchFilterService統合完了 (同期検索モード)")

        favorite_filters_service = self._service_container.favorite_filters_service
        self._filter_search_panel.set_favorite_filters_service(favorite_filters_service)
        if hasattr(self._filter_search_panel, "search_cancel_requested"):
            self._filter_search_panel.search_cancel_requested.connect(self._on_search_cancel_requested)
        logger.debug("FavoriteFiltersService統合完了")

    @Slot()
    def _on_search_cancel_requested(self) -> None:
        """検索/サムネイル読み込みの中止要求を処理する (#1549, Codex P1 #4532600298)。"""
        if self._worker_service is not None:
            if hasattr(self._worker_service, "cancel_all_search_and_thumbnail_workers"):
                self._worker_service.cancel_all_search_and_thumbnail_workers()
        if hasattr(self._thumbnail_selector, "cancel_loading"):
            self._thumbnail_selector.cancel_loading()
        window = self.window()
        if hasattr(window, "pipeline_control_service") and window.pipeline_control_service:
            window.pipeline_control_service.cancel_current_pipeline()

    def _create_search_filter_service(self) -> SearchFilterService:
        """SearchFilterService を生成する (ServiceContainer 経由でモデル選択を構築)。

        Returns:
            設定済みの SearchFilterService インスタンス。

        Raises:
            ValueError: db_manager が未初期化、または生成に失敗した場合。
        """
        if self._db_manager is None:
            raise ValueError("ImageDatabaseManager is required but not available")

        repo = self._service_container.db_manager.model_repo
        model_selection_service = ModelSelectionService.create(db_repository=repo)
        return SearchFilterService(
            db_manager=self._db_manager, model_selection_service=model_selection_service
        )

    def _setup_image_db_write_service(self) -> None:
        """ImageDBWriteService を生成し、詳細パネルの編集シグナルを接続する。

        SelectedImageDetailsWidget が編集シグナル (rating_updated / score_updated /
        save_requested) を持たない (閲覧専用) 構成では接続をスキップする。
        """
        if self._db_manager is None:
            logger.warning("db_manager未初期化 - ImageDBWriteService設定をスキップ")
            return

        self._image_db_write_service = ImageDBWriteService(self._db_manager)
        widget = self._selected_image_details_widget
        if (
            hasattr(widget, "rating_updated")
            and hasattr(widget, "score_updated")
            and hasattr(widget, "save_requested")
        ):
            widget.rating_updated.connect(self._on_rating_update_requested)
            widget.score_updated.connect(self._on_score_update_requested)
            widget.save_requested.connect(self._on_save_requested)
            logger.debug("ImageDBWriteService 編集シグナル接続完了")
        else:
            logger.debug("SelectedImageDetailsWidget は閲覧専用 - 編集シグナル未接続")

    # -- 初期化: Signal 配線 ---------------------------------------------------

    def shutdown(self) -> None:
        """タブが持つ worker を停止する (ウィンドウ閉鎖時、MainWindow.closeEvent から呼ぶ)。

        クロップダイアログのタグ翻訳 worker (#1355) と詳細ペインの worker を止め、
        QThread がウィジェットより長生きして Qt teardown 警告になるのを防ぐ。
        """
        if self._review_closing:
            return
        self._review_closing = True
        self._review_generation += 1
        self._review_pending_ids.clear()
        self._review_load_timer.stop()
        self._review_search_timer.stop()
        self._review_manager.cancel_all_workers(reason=CancelReason.SHUTDOWN, total_grace_ms=1000)
        if self._crop_dialog_launcher is not None:
            self._crop_dialog_launcher.shutdown()
        self._image_comparison_launcher.shutdown()
        self.selection_review_widget.shutdown()
        self._selected_image_details_widget.shutdown()
        self._filter_search_panel.shutdown()

    def closeEvent(self, event: QCloseEvent) -> None:
        self.shutdown()
        super().closeEvent(event)

    def _setup_crop_integration(self) -> None:
        """クロップ導線 (#1346) を配線する。

        一覧の右クリックとプレビューのボタンは ``crop_requested(image_id)`` を上げるだけで、
        ダイアログ生成・保存・結果の中継は :class:`CropDialogLauncher` が担う。詳細カラムの
        関連画像セクションには :class:`CropRelationService` を注入する。
        """
        if self._db_manager is None:
            logger.warning("db_manager 未初期化 - クロップ導線をスキップ")
            return

        # 登録経路 (WorkerService / DatasetController) と同じ FileSystemManager を共有する。
        # GUI の FSM は MainWindow 起動時にプロジェクトルートで初期化される (#1360)。
        # ServiceContainer 側の FSM は GUI では初期化されない (set_active_project は CLI 経路のみ)。
        worker_fsm = getattr(self._worker_service, "fsm", None)
        fsm = (
            worker_fsm
            if isinstance(worker_fsm, FileSystemManager)
            else self._service_container.file_system_manager
        )
        # 候補/採用タグの翻訳表示 (#1355)。get_merged_reader は tagdb 不可なら None を返す
        # (詳細カラムと同じ graceful degradation)。
        # 準備済みの reader のみ (未準備なら翻訳なし。準備完了後に on_tag_db_ready で注入, #1438)。
        merged_reader = self._db_manager.annotation_repo.peek_merged_reader()
        self._crop_dialog_launcher = CropDialogLauncher(
            db_manager=self._db_manager,
            fsm=fsm,
            merged_reader=merged_reader,
            parent=self,
        )
        self._crop_dialog_launcher.crop_saved.connect(self._on_crop_saved)

        self._thumbnail_selector.set_crop_action_enabled(True)
        self._thumbnail_selector.crop_requested.connect(self._on_crop_requested)
        self._image_preview_widget.set_crop_action_visible(True)
        self._image_preview_widget.crop_requested.connect(self._on_crop_requested)

        self._selected_image_details_widget.set_crop_relation_service(CropRelationService(self._db_manager))
        self._selected_image_details_widget.related_image_activated.connect(
            self._on_related_image_activated
        )
        logger.debug("クロップ導線 (一覧/プレビュー → CropDialogLauncher) 配線完了")

    @Slot(int)
    def _on_crop_requested(self, image_id: int) -> None:
        """一覧 / プレビューからのクロップ要求でダイアログを開く。

        Args:
            image_id: クロップ元となる画像 ID (子画像を指定すれば孫を作る)。
        """
        if self._crop_dialog_launcher is None:
            logger.warning("クロップ導線未配線 - クロップ要求を無視")
            return
        self._crop_dialog_launcher.open_for_image(image_id, parent=self)

    @Slot(int, int)
    def _on_crop_saved(self, parent_image_id: int, child_image_id: int) -> None:
        """クロップ保存成功を一覧・詳細へ反映する。

        再検索 (``load_images_from_db``) は使わない。フィルタ未指定だと検索自体が
        スキップされ、一覧に子画像が載らないため (Codex P2)。DB から子のメタデータを
        引いて一覧の画像集合へ直接追加し、サムネイルの現在ページを読み直す。

        Args:
            parent_image_id: 切り出し元となった画像 ID。
            child_image_id: 作成されたクロップ画像 ID。
        """
        dsm = self._dataset_state_manager
        if dsm is None:
            # 選択 SSoT が無いタブ構成でも、詳細カラムの親子表示だけは追従させる
            self._selected_image_details_widget.refresh_related_images()
        else:
            metadata = self._fetch_child_metadata(child_image_id)
            if metadata is not None:
                dsm.add_image(metadata)
                self._thumbnail_selector.refresh_current_page()
            dsm.set_current_image(child_image_id)
        self.status_message.emit(
            f"クロップ画像を作成しました (元: {parent_image_id} → 新規: {child_image_id})"
        )

    def _fetch_child_metadata(self, child_image_id: int) -> dict[str, Any] | None:
        """一覧へ載せるためのクロップ画像メタデータを取得する。

        Args:
            child_image_id: 作成されたクロップ画像 ID。

        Returns:
            画像メタデータ。取得できなければ None (一覧追加をスキップする)。
        """
        if self._db_manager is None:
            return None
        try:
            metadata: dict[str, Any] | None = self._db_manager.get_image_metadata(child_image_id)
        except SQLAlchemyError:
            logger.opt(exception=True).error(
                f"クロップ画像のメタデータ取得に失敗しました: image_id={child_image_id}"
            )
            return None
        if metadata is None:
            logger.warning(f"クロップ画像のメタデータが見つかりません: image_id={child_image_id}")
        return metadata

    @Slot(int)
    def _on_related_image_activated(self, image_id: int) -> None:
        """関連画像セクションの行クリックで対象画像へ遷移する。

        Args:
            image_id: 遷移先の画像 ID。
        """
        if self._dataset_state_manager is None:
            logger.warning("DatasetStateManager 未初期化 - 関連画像への遷移をスキップ")
            return
        self._dataset_state_manager.set_current_image(image_id)

    def _connect_thumbnail_preview_signals(self) -> None:
        """サムネイル → プレビュー間の接続と、ステージ/クイックタグの上方 emit を行う。"""
        self._thumbnail_selector.image_selected.connect(self._image_preview_widget.load_image)
        self._thumbnail_selector.selection_synced.connect(self._update_review_selection)
        self._thumbnail_selector.selection_synced.connect(self._handle_selection_changed_for_rating)
        if hasattr(self._thumbnail_selector, "stage_selected_requested"):
            self._thumbnail_selector.stage_selected_requested.connect(self.stage_to_annotation_requested)
        if hasattr(self._thumbnail_selector, "quick_tag_requested"):
            # #896: クイックタグはタブ内で完結 (ダイアログ起動 + 書込)。MainWindow へは bubble しない。
            self._thumbnail_selector.quick_tag_requested.connect(self._show_quick_tag_dialog)
        self._thumbnail_selector.compare_requested.connect(self._open_image_comparison)
        self._thumbnail_selector.set_compare_action_enabled(True)
        logger.debug("サムネイル → プレビュー接続完了")

    @Slot(list)
    def _open_image_comparison(self, image_ids: list[int]) -> None:
        """選択した画像で比較画面を開く (#1399)。

        Args:
            image_ids: 選択中の画像 ID (先頭 2 枚を左右に置き、残りは候補)。
        """
        if not self._image_comparison_launcher.open(image_ids):
            self.status_message.emit("比較には異なる画像を 2 枚以上選んでください")

    # -- クイックタグ書込 (#896: MainWindow から移送) -------------------------

    def _show_quick_tag_dialog(self, image_ids: list[int]) -> None:
        """サムネ右クリックのクイックタグダイアログを表示する。

        Args:
            image_ids: タグを追加する画像 ID のリスト。
        """
        if not image_ids:
            logger.warning("Quick tag dialog requested with empty image list")
            return

        dialog = QuickTagDialog(image_ids, parent=self, tag_suggestion_service=self._tag_suggestion_service)
        dialog.tag_add_requested.connect(self._handle_quick_tag_add)
        dialog.exec()

    def _handle_quick_tag_add(self, image_ids: list[int], tag: str) -> None:
        """クイックタグダイアログからのタグ追加要求を処理する。

        書込は rating/score 編集と同じ ``ImageDBWriteService`` を再利用し、成功時は
        ``dataset_state_manager`` のキャッシュを更新する (#896, 書込共有口=案A)。

        Args:
            image_ids: 対象画像の ID リスト。
            tag: 追加するタグ (正規化済み)。
        """
        logger.info(f"Quick tag add: tag='{tag}' for {len(image_ids)} images")

        if self._image_db_write_service is None:
            logger.warning("ImageDBWriteService not initialized")
            success = False
        else:
            success = self._image_db_write_service.add_tag_batch(image_ids, tag)
            if success and self._dataset_state_manager is not None:
                self._dataset_state_manager.refresh_images(image_ids)
                self.refresh_annotation_reviews(image_ids)

        if success:
            self.status_message.emit(f"クイックタグ '{tag}' を追加しました")
            logger.info(f"Quick tag add completed: tag='{tag}', {len(image_ids)} images updated")
        else:
            show_critical(self, "タグ追加失敗", f"クイックタグ '{tag}' の追加に失敗しました。")
            logger.error(f"Failed quick tag add: tag='{tag}', image_count={len(image_ids)}")

    def _connect_details_widget_signals(self) -> None:
        """SelectedImageDetailsWidget の Rating/Score シグナルをタブ内ハンドラへ接続する。"""
        widget = self._selected_image_details_widget
        widget.rating_changed.connect(self._handle_rating_changed)
        widget.score_changed.connect(self._handle_score_changed)
        widget.batch_rating_changed.connect(self._handle_batch_rating_changed)
        widget.batch_score_changed.connect(self._handle_batch_score_changed)
        if hasattr(widget, "save_failed"):
            widget.save_failed.connect(self._on_details_save_failed)
        logger.debug("SelectedImageDetailsWidget シグナル接続完了")

    @Slot(str)
    def _on_details_save_failed(self, message: str) -> None:
        """詳細パネルの書き込み失敗通知をステータスへ反映する (#1553)。"""
        if hasattr(self, "labelStatus") and self.labelStatus is not None:
            self.labelStatus.setText(message)
        self.status_message.emit(message)

    def _connect_dataset_state_signals(self) -> None:
        """DatasetStateManager の選択変更を rating/score バッチ表示更新へ接続する。"""
        if self._dataset_state_manager is None:
            return
        self._dataset_state_manager.selection_changed.connect(self._handle_selection_changed_for_rating)
        self._dataset_state_manager.selection_changed.connect(self._update_review_selection)
        self._update_review_selection(list(self._dataset_state_manager.selected_image_ids))
        self._dataset_state_manager.images_loaded.connect(self._on_review_images_loaded)
        self._dataset_state_manager.execution_annotations_invalidated.connect(
            self._on_execution_annotations_invalidated
        )
        logger.debug("DatasetStateManager selection_changed シグナル接続完了")

    @Slot(list)
    def _update_review_selection(self, image_ids: list[int]) -> None:
        """Keep the next check's scope visible without changing an active batch."""
        self.selection_review_widget.set_image_ids(image_ids)
        dsm = self._dataset_state_manager
        names: dict[int, str] = {}
        if dsm is not None:
            for image_id in image_ids:
                image = dsm.get_image_by_id(image_id)
                if image is not None:
                    path = image.get("stored_image_path") or image.get("original_image_path")
                    if path:
                        names[image_id] = Path(path).name
        self.selection_review_widget.set_image_names(names)

    def _connect_entry_signals(self) -> None:
        """データセット選択 / 設定 / ステージ / エクスポートの入口を上方 Signal へ橋渡しする。"""
        self.pushButtonSelectDataset.clicked.connect(self._on_select_dataset_clicked)
        self.pushButtonSettings.clicked.connect(self._on_settings_clicked)
        self.pushButtonStageToBatchTag.clicked.connect(self._on_stage_to_annotation_clicked)
        self.btnExportData.clicked.connect(self._on_export_clicked)
        logger.debug("検索タブ 入口 Signal 接続完了")

    @Slot()
    def _on_select_dataset_clicked(self) -> None:
        """データセット選択ボタン → MainWindow へ選択+登録 dispatch を要求する。"""
        self.dataset_selection_requested.emit()

    @Slot()
    def _on_settings_clicked(self) -> None:
        """設定ボタン → MainWindow へ設定ダイアログ表示を要求する。"""
        self.settings_requested.emit()

    @Slot()
    def _on_stage_to_annotation_clicked(self) -> None:
        """「選択をステージングへ」 → 現在選択中の画像 ID を載せて上方 emit する。"""
        image_ids = (
            list(self._dataset_state_manager.selected_image_ids)
            if self._dataset_state_manager is not None
            else []
        )
        self.stage_to_annotation_requested.emit(image_ids)

    @Slot()
    def _on_export_clicked(self) -> None:
        """エクスポートボタン → MainWindow へエクスポートタブ遷移を要求する。"""
        self.export_requested.emit()

    # -- プロジェクト横断の検索・コピー・版の作成 (#1661) -------------------

    def _setup_cross_project_actions(self) -> None:
        """アクションツールバーに「他のプロジェクトから探す」「選んだ画像から版を作る」を置く。"""
        self.pushButtonCrossProjectSearch = DsButton(
            "他のプロジェクトから探す…", kind="secondary", parent=self.frameActionToolbar
        )
        self.pushButtonCrossProjectSearch.setObjectName("pushButtonCrossProjectSearch")
        self.pushButtonCrossProjectSearch.setToolTip(
            "現在のフィルタ条件で他のプロジェクトを検索し、選んだ画像をこのプロジェクトへコピーします"
        )
        self.pushButtonBuildVersion = DsButton(
            "選んだ画像から版を作る…", kind="secondary", parent=self.frameActionToolbar
        )
        self.pushButtonBuildVersion.setObjectName("pushButtonBuildVersion")
        self.pushButtonBuildVersion.setToolTip("選択中の画像で、データセットの版 (1 フォルダ) を作ります")
        self.horizontalLayout_actionToolbar.insertWidget(1, self.pushButtonCrossProjectSearch)
        self.horizontalLayout_actionToolbar.insertWidget(2, self.pushButtonBuildVersion)
        enabled = self._db_manager is not None
        self.pushButtonCrossProjectSearch.setEnabled(enabled)
        self.pushButtonBuildVersion.setEnabled(enabled)
        self.pushButtonCrossProjectSearch.clicked.connect(self.open_cross_project_search)
        self.pushButtonBuildVersion.clicked.connect(self.open_version_build)

    def _current_project_root(self) -> Path:
        """現在のプロジェクト (取り込み先) のディレクトリ。"""
        return get_current_project_root().resolve()

    def create_cross_project_search_dialog(self) -> CrossProjectSearchDialog | None:
        """現在のフィルタ条件で、他のプロジェクトを探すダイアログを作る (開かない)。

        Returns:
            ダイアログ。DB 未接続、またはフィルタ条件が不正なら None。
        """
        if self._db_manager is None:
            return None
        query = self._filter_search_panel.build_cross_project_query()
        if query is None:
            self.status_message.emit("検索条件を確認してください (他のプロジェクトを検索できません)")
            return None
        criteria_factory, criteria_text = query
        dialog = CrossProjectSearchDialog(
            project_service=self._service_container.project_management_service,
            target_root=self._current_project_root(),
            target_session_factory=self._db_manager.image_repo.session_factory,
            criteria_factory=criteria_factory,
            criteria_text=criteria_text,
            parent=self,
        )
        dialog.images_copied.connect(self._on_cross_project_images_copied)
        return dialog

    @Slot()
    def open_cross_project_search(self) -> None:
        """「他のプロジェクトから探す…」: 横断検索ダイアログを開く。"""
        dialog = self.create_cross_project_search_dialog()
        if dialog is not None:
            dialog.exec()

    @Slot(list)
    def _on_cross_project_images_copied(self, image_ids: list[int]) -> None:
        """他のプロジェクトから取り込んだら、影響した画像を読み直して検索結果を更新する。

        既存の画像への由来の追加 (link) では、画像 ID は変わらずアノテーションと由来だけが増える。
        検索をやり直しても表示中の画像は同じ画像として扱われ由来を読み直さないため、明示的に読み直す。

        Args:
            image_ids: 取り込み先で複製・由来を追加した画像 ID。
        """
        self.status_message.emit(f"他のプロジェクトから {len(image_ids)} 枚を取り込みました")
        self._reload_changed_images(image_ids)

    def refresh_after_project_merge(self, image_ids: list[int]) -> None:
        """このプロジェクトへ他のプロジェクトを統合した後に、影響した画像を読み直す (#1660)。

        ハッシュ一致で既存の画像にまとめた場合、画像 ID は変わらずアノテーション・由来・
        データセットの所属が増える。コピーの完了時と同じく明示的に読み直し、統合で版が増えるので
        データセット利用状況も読み直す。

        Args:
            image_ids: 統合先で取り込んだ画像と、まとめた先の画像の ID。
        """
        self.status_message.emit(f"プロジェクトを統合しました ({len(image_ids)} 枚)")
        self._selected_image_details_widget.refresh_dataset_usage()
        self._reload_changed_images(image_ids)

    def _reload_changed_images(self, image_ids: list[int]) -> None:
        """アノテーションのキャッシュを捨て、表示中の画像の由来を読み直して、検索をやり直す。"""
        if self._dataset_state_manager is not None:
            self._dataset_state_manager.invalidate_annotations(image_ids)
        details = self._selected_image_details_widget
        if details.current_image_id in image_ids:
            details.refresh_image_origins()
        self.load_images_from_db()

    def create_version_build_dialog(self) -> DatasetVersionBuildDialog | None:
        """選択中の画像から版を作るダイアログを作る (開かない)。

        Returns:
            ダイアログ。DB 未接続、または画像が選ばれていなければ None。
        """
        if self._db_manager is None:
            return None
        image_ids = (
            list(self._dataset_state_manager.selected_image_ids)
            if self._dataset_state_manager is not None
            else []
        )
        if not image_ids:
            self.status_message.emit("版に入れる画像を選んでください")
            return None
        session_factory = self._db_manager.image_repo.session_factory
        service = DatasetVersionBuildService(
            session_factory, DatasetRepository(session_factory=session_factory)
        )
        dialog = DatasetVersionBuildDialog(service, image_ids, parent=self)
        dialog.version_built.connect(self._on_version_built)
        return dialog

    @Slot()
    def open_version_build(self) -> None:
        """「選んだ画像から版を作る…」: 版の作成ダイアログを開く。"""
        dialog = self.create_version_build_dialog()
        if dialog is not None:
            dialog.exec()

    @Slot(int, list)
    def _on_version_built(self, version_id: int, image_ids: list[int]) -> None:
        """版を作ったら、版の画像のアノテーションを無効化して検索をやり直す。

        版の作成は ``KOHYA_DATASET`` の通常タグを最新版へ同期する (ADR 0104) ため、読み込み済みの
        アノテーションと検索結果が古くなる。

        Args:
            version_id: 作った版の ID。
            image_ids: 版に入れた画像 ID。
        """
        self.status_message.emit(f"データセットの版を作成しました (版 ID {version_id})")
        if self._dataset_state_manager is not None:
            self._dataset_state_manager.invalidate_annotations(image_ids)
        self.refresh_annotation_reviews(image_ids)
        self._selected_image_details_widget.refresh_dataset_usage()
        self.load_images_from_db()

    # -- プロパティ (タブ内配線・テスト・pipeline 注入用) ----------------------

    @property
    def filter_search_panel(self) -> FilterSearchPanel:
        """フィルタ検索パネルを返す。"""
        return self._filter_search_panel

    @property
    def thumbnail_selector(self) -> ThumbnailSelectorWidget:
        """サムネイルセレクタを返す (PipelineControlService 注入用)。"""
        return self._thumbnail_selector

    @property
    def image_preview_widget(self) -> ImagePreviewWidget:
        """画像プレビューを返す。"""
        return self._image_preview_widget

    @property
    def selected_image_details_widget(self) -> SelectedImageDetailsWidget:
        """選択画像の詳細 (rating/score 編集) を返す。"""
        return self._selected_image_details_widget

    @property
    def main_splitter(self) -> QSplitter:
        """3 ペイン横 splitter を返す (QSettings 復元・パネルトグル用)。"""
        return self._main_splitter

    @property
    def preview_splitter(self) -> QSplitter:
        """プレビュー/詳細の縦 splitter を返す (QSettings 保存・復元用)。"""
        return self.splitterPreviewDetails

    # -- #865: splitter orientation 再適用 ------------------------------------

    def apply_designed_splitter_orientations(self) -> None:
        """splitter の orientation を .ui 設計値へ再適用する (#865)。

        ``QSplitter.restoreState()`` は sizes だけでなく orientation も復元するため、
        QSettings に保存された旧レイアウトの向きが新レイアウトを巻き戻す回帰がある。
        Track B が ``main_splitter`` 経由で restoreState を呼んだ後に本メソッドを呼ぶと、
        .ui を SSoT とする向き (work area=Horizontal / preview-details=Vertical) を
        確実に復旧できる。
        """
        self._main_splitter.setOrientation(Qt.Orientation.Horizontal)
        self.splitterPreviewDetails.setOrientation(Qt.Orientation.Vertical)

    # -- #896: splitter サイズ状態の自治 (QSettings save/restore) --------------

    def save_layout_state(self, settings: QSettings) -> None:
        """splitter サイズ状態を QSettings に保存する (#869: 両 splitter 必須)。

        Args:
            settings: 書き込み先 QSettings。
        """
        settings.setValue("splitter/main_work_area", self._main_splitter.saveState())
        settings.setValue("splitter/preview_details", self.splitterPreviewDetails.saveState())

    def restore_layout_state(self, settings: QSettings) -> bool:
        """splitter サイズ状態を QSettings から復元する。

        ``QSplitter.restoreState()`` は orientation も復元するため、復元後に
        ``apply_designed_splitter_orientations()`` で .ui 設計値へ戻す (#865)。

        Args:
            settings: 読み出し元 QSettings。

        Returns:
            いずれかの splitter を復元した場合 True。
        """
        restored = False
        main_state = settings.value("splitter/main_work_area")
        if main_state:
            self._main_splitter.restoreState(main_state)
            restored = True
        preview_state = settings.value("splitter/preview_details")
        if preview_state:
            self.splitterPreviewDetails.restoreState(preview_state)
            restored = True
        if restored:
            self.apply_designed_splitter_orientations()
        return restored

    # -- スロット (MainWindow → タブ) ----------------------------------------

    @Slot()
    def refresh(self) -> None:
        """タブ表示時の再計算 (results/errors と同型)。"""
        self._update_database_status_label()

    @Slot(str, str)
    def set_db_info(self, text: str, tooltip: str = "") -> None:
        """DB 状態バーのテキストとツールチップを更新する。"""
        self.labelDbInfo.setText(text)
        self.labelDbInfo.setToolTip(tooltip)

    @Slot(str)
    def set_dataset_path(self, path: str) -> None:
        """データセットパス表示を更新する。"""
        self.lineEditDatasetPath.setText(path)

    @Slot(int)
    def set_export_target_count(self, count: int) -> None:
        """エクスポート対象件数ラベルを更新する (staging fan-out から駆動)。"""
        self.labelExportTarget.setText(f"エクスポート対象: {count} 枚")

    @Slot()
    def load_images_from_db(self) -> None:
        """起動時/再読込時に現在のフィルタ条件で検索を開始する。

        検索は filterSearchPanel が SSoT として WorkerService 経由で実行し、
        その結果は worker イベント → MainWindow の PipelineControlService 経由で
        サムネイルへ反映される (タブは pipeline を所有しない)。
        """
        # 取り込み・版の作成・統合の後にも呼ばれるため、データセットの版などの選択肢を読み直す (#1681)
        self._filter_search_panel.refresh_search_facets()
        # 検索トリガは filterSearchPanel が一手に持つ (条件構築は UI 状態に依存するため)。
        if hasattr(self._filter_search_panel, "_on_search_requested"):
            self._filter_search_panel._on_search_requested()
        else:
            logger.warning("filterSearchPanel に検索トリガが見つかりません - 検索をスキップ")

    @Slot()
    def toggle_filter_panel(self) -> None:
        """フィルタパネルの表示/非表示を切り替える (splitter サイズ退避/復元)。"""
        panel = self.frameFilterSearchPanel
        # isVisible() は祖先の表示状態に影響されるため、widget 自身の hide 状態
        # (isHidden) を基準にトグルする (タブ未表示時でも正しく反転する)。
        new_visible = panel.isHidden()
        if not new_visible:
            self._main_splitter_sizes_before_filter_hide = self._main_splitter.sizes()
        panel.setVisible(new_visible)
        if new_visible and self._main_splitter_sizes_before_filter_hide is not None:
            self._main_splitter.setSizes(self._main_splitter_sizes_before_filter_hide)
        logger.debug(f"フィルタパネル表示: {new_visible}")

    @Slot()
    def show_preview_panel(self) -> None:
        """Reveal the manual editor without toggling an already visible panel."""
        if self.framePreviewDetailPanel.isHidden():
            self.toggle_preview_panel()

    @Slot()
    def toggle_preview_panel(self) -> None:
        """プレビュー/詳細パネルの表示/非表示を切り替える (splitter サイズ退避/復元)。"""
        panel = self.framePreviewDetailPanel
        # isVisible() は祖先の表示状態に影響されるため、widget 自身の hide 状態
        # (isHidden) を基準にトグルする (タブ未表示時でも正しく反転する)。
        new_visible = panel.isHidden()
        if not new_visible:
            self._main_splitter_sizes_before_preview_hide = self._main_splitter.sizes()
        panel.setVisible(new_visible)
        if new_visible and self._main_splitter_sizes_before_preview_hide is not None:
            self._main_splitter.setSizes(self._main_splitter_sizes_before_preview_hide)
        logger.debug(f"プレビューパネル表示: {new_visible}")

    # -- DB 状態バー ----------------------------------------------------------

    def _update_database_status_label(self) -> None:
        """DB 状態バーを現在のプロジェクトディレクトリに合わせて更新する。"""
        from ...database.db_core import IMG_DB_PATH, get_current_project_root, get_user_tag_db_path

        try:
            project_root = get_current_project_root().resolve()
            image_db_path = IMG_DB_PATH.resolve()
            tooltip_lines = [f"画像DB: {image_db_path}"]
            tag_db_path = get_user_tag_db_path()
            if tag_db_path:
                tooltip_lines.append(f"タグDB: {tag_db_path.resolve()}")
            self.set_db_info(f"データベース: {project_root}", "\n".join(tooltip_lines))
        except (OSError, RuntimeError) as e:
            logger.warning(f"データベース表示の更新に失敗: {e}")

    # -- rating/score 編集ハンドラ -------------------------------------------

    def _notify_rating_score_error(self, message: str) -> None:
        """Rating/Score 更新失敗をステータス表示および警告ダイアログへ通知する (#1553)。"""
        if hasattr(self, "labelStatus") and self.labelStatus is not None:
            self.labelStatus.setText(message)
        self.status_message.emit(message)
        show_warning(self, "更新失敗", message)

    def _on_rating_update_requested(self, image_id: int, rating: str) -> None:
        """詳細パネルの Rating 更新シグナルハンドラ (ImageDBWriteService 経由)。"""
        if self._image_db_write_service is None:
            logger.warning("ImageDBWriteService未初期化")
            return
        try:
            success = self._image_db_write_service.update_rating(image_id, rating)
        except Exception as e:
            logger.opt(exception=True).error(
                f"Rating更新例外: image_id={image_id}, rating={rating}, error={e}"
            )
            self._notify_rating_score_error(f"レーティングの更新に失敗しました: {e}")
            return
        if success:
            logger.debug(f"Rating更新: image_id={image_id}, rating={rating}")
        else:
            logger.error(f"Rating更新失敗: image_id={image_id}, rating={rating}")
            self._notify_rating_score_error("レーティングの更新に失敗しました")

    def _on_score_update_requested(self, image_id: int, score: int) -> None:
        """詳細パネルの Score 更新シグナルハンドラ (ImageDBWriteService 経由)。"""
        if self._image_db_write_service is None:
            logger.warning("ImageDBWriteService未初期化")
            return
        try:
            success = self._image_db_write_service.update_score(image_id, score)
        except Exception as e:
            logger.opt(exception=True).error(
                f"Score更新例外: image_id={image_id}, score={score}, error={e}"
            )
            self._notify_rating_score_error(f"スコアの更新に失敗しました: {e}")
            return
        if success:
            logger.debug(f"Score更新: image_id={image_id}, score={score}")
        else:
            logger.error(f"Score更新失敗: image_id={image_id}, score={score}")
            self._notify_rating_score_error("スコアの更新に失敗しました")

    def _on_save_requested(self, save_data: dict[str, Any]) -> None:
        """詳細パネルの保存要求 (rating + score の一括書込) を処理する。"""
        if self._image_db_write_service is None:
            logger.warning("ImageDBWriteService未初期化")
            return
        image_id = save_data.get("image_id")
        if image_id is None:
            logger.warning("保存要求に image_id がありません")
            return
        rating = save_data.get("rating")
        score = save_data.get("score")
        if rating:
            self._image_db_write_service.update_rating(image_id, rating)
        if score is not None:
            self._image_db_write_service.update_score(image_id, score)
        logger.debug(f"保存完了: image_id={image_id}, rating={rating}, score={score}")

    def _refresh_single_image_annotations(self, image_id: int) -> None:
        """単一画像のアノテーションキャッシュのみを更新する (#1543)。

        DatasetStateManager が refresh_image_annotations を持てばそれを優先し、
        パス/基本メタの再取得を省く (テスト用 Mock 等で refresh_image_annotations が
        無い場合は refresh_image へフォールバックする)。
        """
        dsm = self._dataset_state_manager
        if dsm is None:
            return
        refresh_annotations = getattr(dsm, "refresh_image_annotations", None)
        if callable(refresh_annotations):
            refresh_annotations(image_id)
        else:
            dsm.refresh_image(image_id)

    def _handle_rating_changed(self, image_id: int, rating: str) -> None:
        """単一 Rating 変更を書き込み、成功時にキャッシュを更新する。"""
        if self._image_db_write_service is None:
            logger.warning("ImageDBWriteService未初期化")
            return
        try:
            success = self._image_db_write_service.update_rating(image_id, rating)
        except Exception as e:
            logger.opt(exception=True).error(
                f"Rating更新例外: image_id={image_id}, rating={rating}, error={e}"
            )
            self._notify_rating_score_error(f"レーティングの更新に失敗しました: {e}")
            return
        if success:
            self._refresh_single_image_annotations(image_id)
            logger.debug(f"Rating更新成功: image_id={image_id}, rating={rating}")
        else:
            logger.error(f"Rating更新失敗: image_id={image_id}, rating={rating}")
            self._notify_rating_score_error("レーティングの更新に失敗しました")

    def _handle_score_changed(self, image_id: int, score: int) -> None:
        """単一 Score 変更を書き込み、成功時にキャッシュを更新する。"""
        if self._image_db_write_service is None:
            logger.warning("ImageDBWriteService未初期化")
            return
        try:
            success = self._image_db_write_service.update_score(image_id, score)
        except Exception as e:
            logger.opt(exception=True).error(
                f"Score更新例外: image_id={image_id}, score={score}, error={e}"
            )
            self._notify_rating_score_error(f"スコアの更新に失敗しました: {e}")
            return
        if success:
            self._refresh_single_image_annotations(image_id)
            logger.debug(f"Score更新成功: image_id={image_id}, score={score}")
        else:
            logger.error(f"Score更新失敗: image_id={image_id}, score={score}")
            self._notify_rating_score_error("スコアの更新に失敗しました")

    def _handle_batch_rating_changed(self, image_ids: list[int], rating: str) -> None:
        """複数選択への Rating バッチ変更を書き込み、成功時にキャッシュを一括更新する。"""
        logger.info(f"バッチRating変更: {len(image_ids)}件, rating='{rating}'")
        if self._image_db_write_service is None:
            logger.warning("ImageDBWriteService未初期化")
            return
        try:
            success = self._image_db_write_service.update_rating_batch(image_ids, rating)
        except Exception as e:
            logger.opt(exception=True).error(
                f"バッチRating更新例外: count={len(image_ids)}, rating={rating}, error={e}"
            )
            self._notify_rating_score_error(f"一括レーティング更新に失敗しました: {e}")
            return
        if success:
            if self._dataset_state_manager is not None:
                self._dataset_state_manager.refresh_images(image_ids)
            logger.info("バッチRating更新完了")
        else:
            logger.error(f"バッチRating更新失敗: count={len(image_ids)}, rating={rating}")
            self._notify_rating_score_error("一括レーティング更新に失敗しました")

    def _handle_batch_score_changed(self, image_ids: list[int], score: int) -> None:
        """複数選択への Score バッチ変更を書き込み、成功時にキャッシュを一括更新する。"""
        logger.info(f"バッチScore変更: {len(image_ids)}件, score={score}")
        if self._image_db_write_service is None:
            logger.warning("ImageDBWriteService未初期化")
            return
        try:
            success = self._image_db_write_service.update_score_batch(image_ids, score)
        except Exception as e:
            logger.opt(exception=True).error(
                f"バッチScore更新例外: count={len(image_ids)}, score={score}, error={e}"
            )
            self._notify_rating_score_error(f"一括スコア更新に失敗しました: {e}")
            return
        if success:
            if self._dataset_state_manager is not None:
                self._dataset_state_manager.refresh_images(image_ids)
            logger.info("バッチScore更新完了")
        else:
            logger.error(f"バッチScore更新失敗: count={len(image_ids)}, score={score}")
            self._notify_rating_score_error("一括スコア更新に失敗しました")

    def _sync_rating_for_empty_selection(self, widget: Any, rating_widget: Any) -> None:
        """選択リストが空の場合の詳細パネル・Rating ウィジェット同期 (#1222/#1228/#1553)。"""
        if widget.current_image_id is not None:
            if hasattr(widget, "update_target_scope"):
                widget.update_target_scope(1, widget.current_image_id)
            details = widget.current_details
            if details is not None:
                rating_widget.populate_from_image_data(
                    {
                        "id": details.image_id,
                        "rating": details.manual_rating_value or "----",
                        "score_value": details.manual_score_value,
                        "ai_rating": details.ai_rating_value or "----",
                        "ai_score_value": details.ai_score_value,
                    }
                )
            logger.debug(
                "選択リスト空だが詳細パネルが画像表示中 - full clear 抑止 + rating 単一化 (#1222/#1228)"
            )
            return
        widget._clear_display()
        logger.debug("選択なし・表示画像なし - 詳細表示をクリア")

    def _handle_selection_changed_for_rating(self, image_ids: list[int]) -> None:
        """選択変更に応じて詳細パネルの rating/score 表示を更新する。

        0 件: 表示クリア / 1 件: 単一表示 / 2 件以上: バッチ表示。

        Args:
            image_ids: 選択画像 ID リスト。
        """
        widget = self._selected_image_details_widget
        if not hasattr(widget, "_rating_score_widget"):
            return
        rating_widget = widget._rating_score_widget

        if len(image_ids) == 0:
            self._sync_rating_for_empty_selection(widget, rating_widget)
        elif len(image_ids) == 1:
            if hasattr(widget, "update_target_scope"):
                widget.update_target_scope(1, image_ids[0])
            self._populate_single_selection_rating(image_ids[0], widget, rating_widget)
        else:
            if hasattr(widget, "update_target_scope"):
                widget.update_target_scope(len(image_ids))
            if self._db_manager is not None:
                rating_widget.populate_from_selection(image_ids, self._db_manager)
                logger.debug(f"バッチモード: {len(image_ids)}件")

    def _populate_single_selection_rating(
        self, selected_id: int, widget: SelectedImageDetailsWidget, rating_widget: Any
    ) -> None:
        """単一画像選択時の rating/score 表示更新を行う (#1543)。"""
        dsm = self._dataset_state_manager
        if dsm is None:
            return
        if (
            dsm.current_image_id == selected_id
            and widget.current_image_id == selected_id
            and not getattr(rating_widget, "_is_batch_mode", False)
        ):
            logger.debug(
                f"単一選択: 詳細パネルで同一画像を単一モード表示中のため再populateをスキップ image_id={selected_id}"
            )
            return
        image_data = dsm.get_image_by_id(selected_id)
        if not image_data:
            return
        invalidated_ids = getattr(dsm, "_annotation_invalidated_ids", None)
        is_invalidated = (
            isinstance(invalidated_ids, set | frozenset | list | tuple) and selected_id in invalidated_ids
        )
        if not is_invalidated and not any(
            k in image_data for k in ("tags", "rating", "manual_rating_value", "ai_rating_value")
        ):
            ensure_loaded = getattr(dsm, "_ensure_annotations_loaded", None)
            if callable(ensure_loaded):
                ensure_loaded(image_data)
        rating_widget.populate_from_image_data(image_data)
        logger.debug(f"単一選択: rating widget更新 image_id={selected_id}")

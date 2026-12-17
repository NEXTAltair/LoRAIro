"""エクスポートタブの専用ウィジェット (Epic #942 #949 / 旧 #867 #872 #896)。

エクスポート前タグ編集パネル。検索タブ同型の **3ペイン横 splitter + 下部
ExportOverlayBar** で構成する (ADR 0080 2層タグ編集モデル)。

レイアウト:
    左   StagingTagPanel(#947)        : ステージング集合のタグ×件数集計・行内アクション
    中   ThumbnailSelectorWidget(再利用): ステージング画像のサムネグリッド
    右   ImagePreviewWidget + SelectedImageDetailsWidget(再利用、縦 splitter)
    下   ExportOverlayBar(#948)         : 先頭へ付ける語の補完・overlay・スコープ・エクスポートの 1 行バー
                                         (出力プレビューは必要時に開く, #1685)

#1685: 左ペインに翻訳言語切替と DB 一括タグ追加 (適用先: 選択中 / 絞り込み結果 / 全ステージング)、
上部の開閉式バーにキャプション一括編集、右ペインにキャプション直接編集欄を置く。

対象 = ステージング集合 (ADR 0055/0019)。対象 ID は ``StagingStateManager``
(ADR 0074) を SSoT とし、``staged_images_changed`` 購読でライブ更新する (#896)。

骨格 (#949 PR1) に続き、ウィジェット間のシグナル配線を行う (#949 follow-up):
タグ絞り込み→中央サムネ + scope counts / ⊘ 出力除外・⇄ 置換 (橙=一時) → overlay /
✎ reject(DB) (青=永続) → 全 staged 画像の DB soft-reject / サムネ選択 → ライブ
プレビュー / スコープ (全/絞込) → エクスポート対象。
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any

from loguru import logger
from PySide6.QtCore import QSettings, Qt, QThread, Signal, Slot
from PySide6.QtGui import QCloseEvent, QShowEvent
from PySide6.QtWidgets import (
    QFileDialog,
    QHBoxLayout,
    QMessageBox,
    QPushButton,
    QSplitter,
    QVBoxLayout,
    QWidget,
)

from ...database.db_core import resolve_stored_path
from ...domain.tag_source import filter_tags_by_source
from ...services.caption_batch_edit import CAPTION_EDIT_MODES, CaptionEditMode, apply_caption_batch_edit
from ...services.export_overlay import ExportOverlayPlan, ExportTagOverlay, ScopedOverlayRule
from ...services.service_container import SERVICE_WIRING_ERRORS
from ...services.staging_tag_aggregation import StagingTagAggregationService
from ...services.tag_suggestion_service import TagSuggestionService
from ..message_box import show_critical, show_information, show_warning
from ..services.image_db_write_service import ImageDBWriteService
from ..state.dataset_state import DatasetStateManager
from ..state.staging_state import StagingStateManager
from ..widgets.caption_batch_edit_bar import CaptionBatchEditBar
from ..widgets.dataset_export_worker import DatasetExportWorker
from ..widgets.export_overlay_bar import ExportOverlayBar
from ..widgets.image_preview import ImagePreviewWidget
from ..widgets.selected_image_details_widget import SelectedImageDetailsWidget
from ..widgets.staging_tag_panel import DB_SCOPE_FILTERED, DB_SCOPE_SELECTED, StagingTagPanel
from ..widgets.thumbnail_selector_widget import ThumbnailSelectorWidget

if TYPE_CHECKING:
    from ...database.db_manager import ImageDatabaseManager
    from ...services.refinement_service import RefinementService
    from ...services.service_container import ServiceContainer

# QSettings 永続化キー (splitter ごとに独立。タブ抽出での取りこぼし防止のため明示)。
_SETTINGS_MAIN_SPLITTER = "ExportTab/mainSplitterState"
_SETTINGS_PREVIEW_SPLITTER = "ExportTab/previewSplitterState"
_SETTINGS_LAST_OUTPUT_DIR = "export/last_output_dir"

# キャプション一括編集バーが送るモード値 → CaptionEditMode (#1685)。
_CAPTION_EDIT_MODE_BY_VALUE: dict[str, CaptionEditMode] = {
    value: value for value, _label in CAPTION_EDIT_MODES
}

# DB 一括操作の適用先スコープの表示名 (確認ダイアログ・警告文用, #1685)。
_SCOPE_DISPLAY_NAMES: dict[str, str] = {
    "all": "ステージング中",
    DB_SCOPE_FILTERED: "絞り込み結果の",
    DB_SCOPE_SELECTED: "選択中の",
}


class ExportTabWidget(QWidget):
    """エクスポートタブのルートウィジェット (Epic #942 エクスポート前タグ編集パネル)。

    3ペイン splitter + 下部 ExportOverlayBar を組み、エクスポート対象 ID を
    ステージング集合へ自治同期する。初期対象は注入された ``StagingStateManager``
    から読み、以降は ``staged_images_changed`` 購読でライブ更新する (#896)。
    """

    # アノテーション点検ダイアログを開く要求 (#1682)。MainWindow がダイアログを表示する。
    annotation_review_requested = Signal()
    # 版の管理 (旧「Kohya 版を書き出す…」) をデータセットタブで開く要求 (#1683)。
    # MainWindow がデータセットタブへ切り替える。
    dataset_tab_requested = Signal()

    def __init__(
        self,
        *,
        service_container: ServiceContainer,
        db_manager: ImageDatabaseManager | None = None,
        staging_state_manager: StagingStateManager | None = None,
        parent: QWidget | None = None,
    ) -> None:
        """エクスポートタブを初期化する。

        Args:
            service_container: サービス依存注入コンテナ (merged reader / export service)。
            db_manager: タグ集計・id→path 解決・詳細パネルの DB 取得/編集。
            staging_state_manager: エクスポート対象の SSoT (ADR 0074)。初期対象を読み、
                ``staged_images_changed`` 購読でライブ更新する。None なら空集合で構築。
            parent: 親ウィジェット。

        Note:
            選択 SSoT は **タブローカルな** ``DatasetStateManager`` を内部生成する。
            検索タブと共有 manager を使うと、本タブの populate がグローバル画像集合を
            ステージング集合だけに上書きし検索タブの選択/プレビューを壊すため (#961 P1)。
        """
        super().__init__(parent)
        self._service_container = service_container
        self._db_manager = db_manager
        self._staging_state_manager = staging_state_manager

        # タブローカル選択 SSoT (共有 manager を汚染しない、#961 P1)。
        self._dataset_state_manager = DatasetStateManager()
        if db_manager is not None:
            self._dataset_state_manager.set_db_manager(db_manager)

        # 非同期エクスポート worker/thread (export_requested で起動、参照保持で GC 防止)。
        self._export_worker: DatasetExportWorker | None = None
        self._export_thread: QThread | None = None
        saved_export_dir = QSettings("LoRAIro", "LoRAIro").value(_SETTINGS_LAST_OUTPUT_DIR, "", str)
        self._last_export_dir: str = str(saved_export_dir) if saved_export_dir else ""

        # 現在のエクスポート対象 (ステージング集合と同期)。
        self._image_ids: list[int] = (
            staging_state_manager.get_image_ids() if staging_state_manager is not None else []
        )
        self._staging_refresh_pending = False
        # ステージング集合のメタデータ・低解像度パスキャッシュ (タグ絞り込み時の N+1 再クエリ防止, #1546)。
        self._staged_metadata_by_id: dict[int, dict[str, Any]] = {}
        self._staged_low_res_paths: dict[int, str] = {}

        # 左ペインのタグ絞り込み状態 (#949)。None = 絞り込みなし (全 staged 表示)。
        self._active_filter_tag: str | None = None
        self._filtered_ids: list[int] = list(self._image_ids)
        # エクスポート適用スコープ ("all" = 全 staged / "filtered" = 絞り込み結果のみ)。
        self._scope: str = "all"
        # ライブプレビュー直近状態 (#949 Codex P2)。current_image_data_changed が通常選択か
        # 詳細ペインの in-place タグ編集かを「同一 image_id でタグ集合が変化したか」で判別する。
        self._last_preview_image_id: int | None = None
        self._last_preview_tags: frozenset[str] | None = None
        # プレビューを出所指定で再計算するため、直近の選択画像のタグ行 (全出所) と score_labels を保持する (ADR 0118 / 0119)
        self._last_preview_tag_rows: list[dict[str, Any]] = []
        self._last_preview_score_labels: list[dict[str, Any]] = []

        # 左ペインのタグ集計サービス (db_manager がある場合のみ)。
        self._aggregation_service: StagingTagAggregationService | None = (
            StagingTagAggregationService(db_manager) if db_manager is not None else None
        )

        self._build_ui()
        self._setup_widgets()
        self._apply_initial_sizes()
        self._restore_splitter_state()

        # 初期ステージング集合をサムネ/集計へ反映。
        self._populate(self._image_ids)

        # ステージング集合 (SSoT) をライブ購読する。clear() も changed([]) を発行するため、
        # staged_images_changed の購読だけで set / clear 双方を同期できる。
        if staging_state_manager is not None:
            staging_state_manager.staged_images_changed.connect(self.set_image_ids)

        logger.info("✅ エクスポートタブ (ExportTabWidget) 初期化完了")

    # ------------------------------------------------------------------
    # UI 構築
    # ------------------------------------------------------------------

    def _build_ui(self) -> None:
        """3ペイン splitter + 下部 ExportOverlayBar を構築する。"""
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # 上部の操作行 (アノテーション点検・データセットタブへの切り替え)
        kohya_row = QHBoxLayout()
        kohya_row.setContentsMargins(6, 4, 6, 4)
        # アノテーション点検 (Clef) のタグ編集補助 (#1682、旧結果タブから移設)。
        # ステージング集合を対象に点検ダイアログを開く (本体は MainWindow が所有する)。
        self._annotation_review_button = QPushButton("アノテーション点検…")
        self._annotation_review_button.setObjectName("annotationReviewButton")
        self._annotation_review_button.setToolTip(
            "ステージング中の画像のアノテーションを点検し、タグの修正候補を確認する"
        )
        self._annotation_review_button.clicked.connect(self.annotation_review_requested)
        kohya_row.addWidget(self._annotation_review_button)
        kohya_row.addStretch(1)
        # 版の一覧・書き出しはデータセットタブへ移した (#1683)。ここは切り替えの導線だけ置く
        self._kohya_export_button = QPushButton("データセットの版を管理…")
        self._kohya_export_button.setObjectName("openDatasetTabButton")
        self._kohya_export_button.setToolTip(
            "データセットタブへ切り替え、取り込んだ版の一覧・Kohya-ss 形式での書き出しを行う"
        )
        self._kohya_export_button.clicked.connect(self.dataset_tab_requested)
        kohya_row.addWidget(self._kohya_export_button)
        root.addLayout(kohya_row)

        # キャプション一括編集 (#1685)。開閉式バーで、既定は閉じて縦幅を編集領域へ譲る。
        caption_row = QHBoxLayout()
        caption_row.setContentsMargins(6, 0, 6, 4)
        self._caption_batch_toggle = QPushButton("✎ キャプション一括編集…")
        self._caption_batch_toggle.setObjectName("captionBatchToggleButton")
        self._caption_batch_toggle.setCheckable(True)
        self._caption_batch_toggle.setToolTip(
            "複数画像のキャプションを先頭/末尾追記・置換・未設定への設定で一括編集する"
        )
        self._caption_batch_toggle.setEnabled(self._db_manager is not None)
        caption_row.addWidget(self._caption_batch_toggle)
        caption_row.addStretch(1)
        root.addLayout(caption_row)
        self._caption_batch_bar = CaptionBatchEditBar()
        self._caption_batch_bar.setVisible(False)
        self._caption_batch_toggle.toggled.connect(self._caption_batch_bar.setVisible)
        root.addWidget(self._caption_batch_bar)

        # 横 3ペイン: 左 StagingTagPanel / 中 サムネ / 右 縦splitter[プレビュー, 詳細]
        self._main_splitter = QSplitter(Qt.Orientation.Horizontal)
        self._main_splitter.setObjectName("exportMainSplitter")

        self._staging_tag_panel = StagingTagPanel(service=self._aggregation_service)
        self._thumbnail_selector = ThumbnailSelectorWidget()
        self._image_preview_widget = ImagePreviewWidget()
        self._selected_image_details_widget = SelectedImageDetailsWidget()

        self._preview_splitter = QSplitter(Qt.Orientation.Vertical)
        self._preview_splitter.setObjectName("exportPreviewSplitter")
        self._preview_splitter.addWidget(self._image_preview_widget)
        self._preview_splitter.addWidget(self._selected_image_details_widget)

        self._main_splitter.addWidget(self._staging_tag_panel)
        self._main_splitter.addWidget(self._thumbnail_selector)
        self._main_splitter.addWidget(self._preview_splitter)

        root.addWidget(self._main_splitter, 1)

        # 下部 overlay バー (trigger 補完・overlay・スコープ・プレビュー・エクスポート)。
        merged_reader = self._resolve_merged_reader()
        self._overlay_bar = ExportOverlayBar(reader=merged_reader)
        self._overlay_bar.export_requested.connect(self._on_export_requested)
        self._overlay_bar.cancel_requested.connect(self._on_cancel_export_requested)
        self._overlay_bar.validate_requested.connect(self._on_validate_requested)
        self._overlay_bar.tag_sources_changed.connect(self._on_tag_sources_changed)
        root.addWidget(self._overlay_bar)

    @Slot()
    def refresh_after_dataset_tags_mutated(self) -> None:
        """版の学習テキストのタグ反映・取り消し後に集計・選択状態・プレビューを更新する (#1490)。

        タグ反映・取り消しはデータセットタブで行う (#1683)。MainWindow が
        ``DatasetTabWidget.tags_mutated`` をこのスロットへつなぐ。
        """
        if not self._image_ids:
            return
        active = self._active_filter_tag
        self._invalidate_staged_metadata_cache()
        self._ensure_staged_metadata_cached(self._image_ids)
        if self._aggregation_service is not None:
            self._staging_tag_panel.load_tags(self._image_ids)
        if self._dataset_state_manager is not None:
            self._dataset_state_manager.refresh_images(self._image_ids)
        self._on_filter_tag_changed(active)

    def _setup_widgets(self) -> None:
        """再利用ウィジェットを各 manager へ接続する (検索タブ _setup_widgets と同型)。"""
        dsm = self._dataset_state_manager

        if dsm is not None:
            self._thumbnail_selector.set_dataset_state(dsm)
            self._image_preview_widget.connect_to_data_signals(dsm)

        if self._db_manager is not None:
            self._selected_image_details_widget.set_db_manager(self._db_manager)
        # キャプションをダイアログなしで直接編集・新規追加する欄 (#1685)。
        self._selected_image_details_widget.enable_inline_caption_editor()
        merged_reader = self._resolve_merged_reader()
        if merged_reader is not None:
            self._selected_image_details_widget.set_merged_reader(merged_reader)
            # 置換先・一括追加タグ入力の補完 (Issue #1439 / #1685)。reader 不在時は補完なしで動作する。
            self._staging_tag_panel.set_tag_suggestion_service(TagSuggestionService(merged_reader))
            # 左ペインの翻訳表示 (言語ドロップボックス, #1685)。
            self._staging_tag_panel.set_merged_reader(merged_reader)
        # refinement リコメンド (#931): RefinementService を注入。ignore 保存先は注入された
        # db_manager の session factory に追従させ、「表示 DB」と「ignore 保存 DB」の乖離を防ぐ
        # (#978)。db_manager 未注入時のみ container のアクティブ DB へフォールバックする。
        # tagdb 初期化失敗でもタブを巻き込まず degrade する (refinement は付加機能のため非致命)。
        try:
            self._selected_image_details_widget.set_refinement_service(self._resolve_refinement_service())
        except SERVICE_WIRING_ERRORS as e:
            # graceful degradation (#931): 配線で起こり得る既知の失敗 (SERVICE_WIRING_ERRORS) では
            # タブを生かす (#1610)。
            logger.warning(f"RefinementService 配線をスキップ (tagdb 不可?): {e}")
        # tagdb userdb 系書き込み (#989): 翻訳追加 / type 補正。未準備・tagdb 不可でも degrade する。
        self._wire_tag_management_service()
        if dsm is not None:
            self._selected_image_details_widget.connect_to_dataset_state_manager(dsm)

        self._connect_panel_signals()

    def _wire_tag_management_service(self) -> None:
        """構築済みの TagManagementService があれば詳細ペインへ注入する (初期化は起動しない, #1438)。"""
        service = self._service_container.peek_tag_management_service()
        if service is None:
            logger.debug("TagManagementService 未準備 - タグ DB 準備完了後に配線する")
            return
        self._selected_image_details_widget.set_tag_management_service(service)

    def on_tag_db_ready(self) -> None:
        """背景で tag DB の準備が終わった後に、翻訳/補完/overlay convert/タグ管理を後付け注入する (#1438)。"""
        merged_reader = self._resolve_merged_reader()
        if merged_reader is not None:
            self._selected_image_details_widget.set_merged_reader(merged_reader)
            self._staging_tag_panel.set_tag_suggestion_service(TagSuggestionService(merged_reader))
            self._staging_tag_panel.set_merged_reader(merged_reader)
            self._overlay_bar.set_reader(merged_reader)
        self._wire_tag_management_service()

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

    def _connect_panel_signals(self) -> None:
        """StagingTagPanel / overlay bar / 選択 のシグナルを配線する (#949 follow-up)。

        - 左ペインのタグ絞り込み → 中央サムネ + scope counts
        - ⊘ 出力除外 / ⇄ 置換 (橙=一時) → ExportOverlayBar の overlay
        - ✎ reject(DB) / 一括タグ追加 (青=永続) → 適用先スコープの画像へ DB 書き込み (#1685)
        - キャプション一括編集バー → 適用先スコープの画像のキャプションを DB 更新 (#1685)
        - サムネ選択 (DSM 経由) → ExportOverlayBar のライブプレビュー
        - スコープ切替 → エクスポート対象の全/絞込
        """
        panel = self._staging_tag_panel
        panel.filter_tag_changed.connect(self._on_filter_tag_changed)
        panel.overlay_exclude_requested.connect(self._overlay_bar.add_overlay_exclude)
        panel.overlay_replace_requested.connect(self._overlay_bar.add_overlay_replace)
        panel.db_reject_everywhere_requested.connect(self._on_db_reject_everywhere)
        panel.db_add_tags_requested.connect(self._on_db_add_tags)
        self._caption_batch_bar.apply_requested.connect(self._on_caption_batch_apply)
        # 選択中の画像数を適用先コンボの件数表示へ反映する (#1685)。
        self._dataset_state_manager.selection_changed.connect(self._on_selection_changed)

        self._dataset_state_manager.current_image_data_changed.connect(self._on_current_image_data_changed)
        # 選択クリア (絞り込み/ステージング変更で対象外になった場合) も overlay プレビューへ伝える。
        # clear_current_image() は current_image_cleared を emit する (data_changed ではない) ため
        # 個別に購読する (Codex P2)。
        self._dataset_state_manager.current_image_cleared.connect(self._on_current_image_cleared)
        self._overlay_bar.scope_changed.connect(self._on_scope_changed)

    def _apply_initial_sizes(self) -> None:
        """splitter の初期比率を設定する (検索タブと同じ 18/42/40・55/45)。"""
        self._main_splitter.setSizes([216, 504, 480])
        self._main_splitter.setStretchFactor(0, 18)
        self._main_splitter.setStretchFactor(1, 42)
        self._main_splitter.setStretchFactor(2, 40)

        self._preview_splitter.setSizes([550, 450])
        self._preview_splitter.setStretchFactor(0, 1)
        self._preview_splitter.setStretchFactor(1, 1)

    def _resolve_merged_reader(self) -> Any:
        """準備済みの MergedTagReader を返す。未準備・失敗時は None (graceful degradation)。

        tag DB の初期化 (HF Hub 確認) は GUI スレッドで起動しない (#1438)。
        """
        try:
            return self._service_container.db_manager.annotation_repo.peek_merged_reader()
        except (AttributeError, RuntimeError) as e:
            logger.warning(f"MergedTagReader 取得に失敗 (convert なしで継続): {e}")
            return None

    # ------------------------------------------------------------------
    # ステージング集合 → サムネ / 集計 供給
    # ------------------------------------------------------------------

    def _invalidate_staged_metadata_cache(self) -> None:
        """ステージング集合のメタデータ・低解像度パスキャッシュを無効化する (#1546)。"""
        self._staged_metadata_by_id.clear()
        self._staged_low_res_paths.clear()

    def _fetch_staged_metadata(self, missing_ids: list[int]) -> dict[int, dict[str, Any]]:
        """指定 ID 群のメタデータを一括取得または単件フォールバックで返す (#1546)。"""
        if self._db_manager is None:
            return {}
        batch_fn = getattr(self._db_manager, "get_images_metadata_batch", None)
        if callable(batch_fn):
            batch_result = batch_fn(missing_ids)
            if isinstance(batch_result, list) and all(isinstance(item, dict) for item in batch_result):
                return {item["id"]: item for item in batch_result if isinstance(item.get("id"), int)}
        fetched: dict[int, dict[str, Any]] = {}
        for iid in missing_ids:
            metadata = self._db_manager.get_image_metadata(iid)
            if isinstance(metadata, dict):
                fetched[iid] = metadata
        return fetched

    def _fetch_staged_low_res_paths(self, missing_ids: list[int]) -> dict[int, str]:
        """指定 ID 群の低解像度画像パスを一括取得して返す (#1546)。"""
        if self._db_manager is None:
            return {}
        low_res_fn = getattr(self._db_manager, "get_low_res_image_paths_batch", None)
        if not callable(low_res_fn):
            return {}
        low_res_result = low_res_fn(missing_ids)
        if not isinstance(low_res_result, dict):
            return {}
        return {
            raw_id: low_res_path
            for raw_id, low_res_path in low_res_result.items()
            if isinstance(raw_id, int) and isinstance(low_res_path, str) and low_res_path
        }

    def _ensure_staged_metadata_cached(self, image_ids: list[int]) -> None:
        """未キャッシュの image_ids についてメタデータと低解像度パスを一括取得する (#1546)。"""
        if self._db_manager is None:
            return
        missing_ids = [iid for iid in image_ids if iid not in self._staged_metadata_by_id]
        if not missing_ids:
            return
        self._staged_metadata_by_id.update(self._fetch_staged_metadata(missing_ids))
        self._staged_low_res_paths.update(self._fetch_staged_low_res_paths(missing_ids))

    def _populate(self, image_ids: list[int]) -> None:
        """ステージング集合をタグ集計・サムネグリッド・選択 SSoT へ反映する。

        ステージング集合が変わるたびにタグ絞り込みはリセットし (全 staged 表示)、
        中央サムネと scope counts を全件で再構築する。
        """
        self._invalidate_staged_metadata_cache()
        self._ensure_staged_metadata_cached(image_ids)

        # 左ペイン: タグ集計
        if self._aggregation_service is not None:
            self._staging_tag_panel.load_tags(image_ids)

        # ステージング集合の変化で絞り込みは解除する (#949)。
        self._active_filter_tag = None
        self._filtered_ids = list(image_ids)
        self._render_thumbnails(image_ids)
        self._update_scope_counts()
        self._update_available_resolutions(image_ids)
        self._reload_tag_sources(image_ids)
        self._reload_score_label_sources(image_ids)

    def _reload_score_label_sources(self, image_ids: list[int]) -> None:
        """対象画像にある score_labels 保有モデルを取り直して出力バーの選択肢にする (ADR 0119)。"""
        sources = (
            self._service_container.dataset_export_service.get_score_label_sources(image_ids)
            if image_ids
            else []
        )
        self._overlay_bar.set_score_label_sources(sources)

    def _reload_tag_sources(self, image_ids: list[int]) -> None:
        """対象画像にあるタグの出所を取り直して出力バーの選択肢にする (ADR 0118)。

        ステージング集合の変化だけでなく、タグの追加・reject で出所の構成が変わったときにも呼ぶ。
        外した出所は外したまま保たれる。
        """
        sources = (
            self._service_container.dataset_export_service.get_tag_sources(image_ids) if image_ids else []
        )
        self._overlay_bar.set_tag_sources(sources)

    @Slot()
    def _on_tag_sources_changed(self) -> None:
        """含めるタグの出所の選択が変わったら、選択画像の出力プレビューを選択に合わせる (ADR 0118)。"""
        if self._last_preview_image_id is None:
            return
        self._overlay_bar.set_selected_score_labels(self._last_preview_score_labels)
        self._overlay_bar.set_selected_image(
            self._last_preview_image_id,
            self._preview_tag_names(self._last_preview_tag_rows),
        )

    def _preview_tag_names(self, tag_rows: list[dict[str, Any]]) -> list[str]:
        """タグ行から、選択中の出所に絞った出現順 unique のタグ名を返す。"""
        selected = filter_tags_by_source(tag_rows, self._overlay_bar.selected_tag_model_ids())
        return self._unique_tag_names(selected)

    @staticmethod
    def _unique_tag_names(tag_rows: list[dict[str, Any]]) -> list[str]:
        """タグ行から出現順を保った unique なタグ名を返す。"""
        seen: set[str] = set()
        names: list[str] = []
        for tag in tag_rows:
            name = tag.get("tag")
            if name and name not in seen:
                seen.add(name)
                names.append(name)
        return names

    def _update_available_resolutions(self, image_ids: list[int]) -> None:
        """対象画像に実在する解像度で overlay bar の選択肢を更新する (#1106)。

        ハードコードの候補ではなく ``get_available_resolutions`` の union を提示し、
        処理されていない解像度を選べてしまう不整合を防ぐ。対象未確定 (空) の
        ときは overlay bar 側で既定候補にフォールバックする。
        """
        resolutions: set[int] = set()
        if image_ids:
            mapping = self._service_container.dataset_export_service.get_available_resolutions(image_ids)
            for res_list in mapping.values():
                resolutions.update(int(res) for res in res_list)
        self._overlay_bar.set_available_resolutions(sorted(resolutions))

    def _render_thumbnails(self, image_ids: list[int]) -> None:
        """指定 ID 集合のサムネグリッドと選択 SSoT を再構築する (#949)。

        ``_populate`` (全 staged) とタグ絞り込み (部分集合) の両方から呼ばれる。
        絞り込みで現在選択画像が表示集合から外れた場合は current image をクリアし、
        右ペイン/プレビューが非表示画像を表示し続けるのを防ぐ (#961 P2)。
        ステージング済みメタデータはキャッシュから引き、タグ絞り込みごとの N+1 クエリを防ぐ (#1546)。
        """
        current_id = self._dataset_state_manager.current_image_id
        if current_id is not None and current_id not in set(image_ids):
            self._dataset_state_manager.clear_current_image()

        if self._db_manager is None:
            return
        self._ensure_staged_metadata_cached(image_ids)
        metadata_list: list[dict[str, Any]] = []
        path_items: list[tuple[str, int]] = []
        for image_id in image_ids:
            metadata = self._staged_metadata_by_id.get(image_id)
            if metadata is None:
                continue
            metadata_list.append(metadata)
            stored_path = self._staged_low_res_paths.get(image_id) or metadata.get("stored_image_path")
            if stored_path:
                # stored_image_path はプロジェクトルート相対のことがあるため解決する (#961 P2)。
                resolved = resolve_stored_path(str(stored_path))
                path_items.append((str(resolved), image_id))

        self._dataset_state_manager.set_dataset_images(metadata_list)
        self._thumbnail_selector.load_thumbnails_from_paths(path_items)

    # ------------------------------------------------------------------
    # Public API (MainWindow / テストが配線)
    # ------------------------------------------------------------------

    @Slot(list)
    def set_image_ids(self, image_ids: list[int]) -> None:
        """エクスポート対象の画像 ID を更新し、サムネ・集計へ反映する。"""
        self._image_ids = list(image_ids)
        if not self.isVisible():
            self._staging_refresh_pending = True
            return
        self._staging_refresh_pending = False
        self._populate(self._image_ids)

    def showEvent(self, event: QShowEvent) -> None:
        """非表示中に溜めた staging 更新を表示時に一度だけ反映する。"""
        super().showEvent(event)
        if not self._staging_refresh_pending:
            return
        self._staging_refresh_pending = False
        self._populate(self._image_ids)

    def refresh(self) -> None:
        """ステージング集合を再読込してエクスポート対象へ反映する (ADR 0055 安全網)。

        タブ表示時にシグナル取りこぼしがあっても、SSoT である
        ``StagingStateManager`` を読み直して対象件数の整合を取る (#896)。
        他タブや詳細ペインでのタグ/メタデータ編集を反映するため、ID集合が不変であっても
        メタデータキャッシュを無効化して最新データを再取得・更新する (#1546 Codex P2)。
        """
        self._invalidate_staged_metadata_cache()
        if self._staging_state_manager is not None:
            image_ids = self._staging_state_manager.get_image_ids()
            if self.isVisible() and not self._staging_refresh_pending and image_ids == self._image_ids:
                prev_filter = self._active_filter_tag
                self._ensure_staged_metadata_cached(image_ids)
                if self._aggregation_service is not None:
                    self._staging_tag_panel.load_tags(image_ids)
                if prev_filter is not None:
                    self._on_filter_tag_changed(prev_filter)
                else:
                    self._render_thumbnails(image_ids)
                    self._update_scope_counts()
                return
            self.set_image_ids(image_ids)
        elif self.isVisible():
            self._ensure_staged_metadata_cached(self._image_ids)
            target_ids = self._filtered_ids if self._active_filter_tag is not None else self._image_ids
            self._render_thumbnails(target_ids)
        else:
            self._staging_refresh_pending = True

    def current_export_ids(self) -> list[int]:
        """現在のエクスポート対象 ID を返す (テスト・検証用)。"""
        return list(self._image_ids)

    # ------------------------------------------------------------------
    # StagingTagPanel / overlay bar / 選択 シグナルハンドラ (#949 follow-up)
    # ------------------------------------------------------------------

    def _compute_filtered_ids(self, tag: str) -> list[int]:
        """指定タグを持つ staged 画像 ID を **staging 順を保って** 返す (#949, Codex P3)。

        ``images_with_tag`` は set 経由で順序が崩れるため、``_image_ids`` の挿入順に
        並べ直してサムネ表示やオーバーレイ scope が staging 順を保つようにする。
        """
        if self._aggregation_service is None:
            return list(self._image_ids)
        matched = set(self._aggregation_service.images_with_tag(self._image_ids, tag))
        return [image_id for image_id in self._image_ids if image_id in matched]

    @Slot(object)
    def _on_filter_tag_changed(self, tag: str | None) -> None:
        """左ペインのタグ絞り込みを中央サムネへ反映する (#949)。

        tag=None で全 staged を表示、tag 指定でそのタグを持つ staged 画像のみ表示する。
        絞り込み結果は scope counts と (scope=filtered 時の) オーバーレイ適用範囲に使う。
        """
        if tag is None or self._aggregation_service is None:
            self._active_filter_tag = None
            self._filtered_ids = list(self._image_ids)
        else:
            self._active_filter_tag = tag
            self._filtered_ids = self._compute_filtered_ids(tag)
        self._render_thumbnails(self._filtered_ids)
        self._update_scope_counts()

    def _update_scope_counts(self) -> None:
        """overlay スコープと DB 一括操作の適用先コンボの件数表示を更新する (#949 / #1685)。"""
        self._overlay_bar.set_scope_counts(len(self._image_ids), len(self._filtered_ids))
        selected = len(self._selected_staged_ids())
        self._staging_tag_panel.set_db_scope_counts(len(self._image_ids), len(self._filtered_ids), selected)
        self._caption_batch_bar.set_scope_counts(len(self._image_ids), len(self._filtered_ids), selected)

    @Slot(list)
    def _on_selection_changed(self, _selected_ids: list[int]) -> None:
        """サムネ選択の変化で適用先コンボの「選択中」件数を更新する (#1685)。"""
        self._update_scope_counts()

    def _selected_staged_ids(self) -> list[int]:
        """サムネで選択中の画像のうちステージング中のものを staging 順で返す (#1685)。"""
        selected = set(self._dataset_state_manager.selected_image_ids)
        if not selected:
            current = self._dataset_state_manager.current_image_id
            selected = {current} if current is not None else set()
        return [image_id for image_id in self._image_ids if image_id in selected]

    def _resolve_scope_ids(self, scope: str) -> list[int]:
        """DB 一括操作の適用先スコープを画像 ID (staging 順) に解決する (#1685)。

        Args:
            scope: ``"all"`` (全ステージング) / ``"filtered"`` (絞り込み結果) / ``"selected"`` (選択中)。

        Returns:
            対象の画像 ID。未知のスコープは全ステージングとして扱う。
        """
        if scope == DB_SCOPE_SELECTED:
            return self._selected_staged_ids()
        if scope == DB_SCOPE_FILTERED:
            return list(self._filtered_ids)
        return list(self._image_ids)

    def _refresh_after_db_mutation(self, image_ids: list[int]) -> None:
        """DB 一括操作の後に集計・サムネキャッシュ・選択画像を最新化する (#949 / #1685)。

        ``load_tags()`` は内部で絞り込みをリセットし filter_tag_changed(None) を同期 emit して
        _active_filter_tag を None に上書きするため、再適用前にアクティブタグを退避する (Codex P2)。

        Args:
            image_ids: 書き込み対象だった画像 ID。
        """
        active = self._active_filter_tag
        self._invalidate_staged_metadata_cache()
        self._ensure_staged_metadata_cached(self._image_ids)
        if self._aggregation_service is not None:
            self._staging_tag_panel.load_tags(self._image_ids)
        self._dataset_state_manager.refresh_images(image_ids)
        self._on_filter_tag_changed(active)
        self._reload_tag_sources(self._image_ids)

    @Slot(str)
    def _on_db_reject_everywhere(self, tag: str) -> None:
        """選択タグを適用先スコープの画像で DB soft-reject し、集計/サムネを更新する (#949 / #1685)。

        青=DB 永続操作。取り消し不可のため確認ダイアログを出す。適用先は左ペインの
        「DB 一括操作の適用先」(既定は全ステージング)。
        """
        if self._db_manager is None or not self._image_ids:
            return
        scope = self._staging_tag_panel.db_target_scope()
        target_ids = self._resolve_scope_ids(scope)
        if not target_ids:
            show_warning(self, "DB reject", "適用先の画像がありません。")
            return
        scope_name = _SCOPE_DISPLAY_NAMES.get(scope, "ステージング中")
        reply = QMessageBox.question(
            self,
            "DB reject",
            f"タグ「{tag}」を{scope_name} {len(target_ids)} 枚すべてで DB から reject します。\n"
            "この操作は取り消せません。続行しますか?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return
        rejected = self._db_manager.soft_reject_tag_batch(target_ids, tag)
        logger.info(f"DB reject: tag={tag!r}, scope={scope}, 対象={len(target_ids)}枚, reject={rejected}枚")
        self._refresh_after_db_mutation(target_ids)

    @Slot(list, str)
    def _on_db_add_tags(self, tags: list[str], scope: str) -> None:
        """入力タグを適用先スコープの画像へ DB 保存で一括追加する (#1685)。

        書き込みは検索・アノテーションタブの一括追加と同じ ``ImageDBWriteService.add_tag_batch``
        (タグごとに 1 トランザクション、重複はスキップ) を使う。

        Args:
            tags: 正規化済みのタグ。
            scope: 適用先スコープ。
        """
        if self._db_manager is None or not tags:
            return
        target_ids = self._resolve_scope_ids(scope)
        if not target_ids:
            show_warning(self, "一括タグ追加", "適用先の画像がありません。")
            return
        writer = ImageDBWriteService(self._db_manager)
        failed = [tag for tag in tags if not writer.add_tag_batch(target_ids, tag)]
        logger.info(
            f"一括タグ追加: tags={len(tags)}件, scope={scope}, 対象={len(target_ids)}枚, 失敗={len(failed)}件"
        )
        self._refresh_after_db_mutation(target_ids)
        if failed:
            show_warning(
                self,
                "一括タグ追加",
                "次のタグを追加できませんでした:\n" + ", ".join(failed),
            )

    @Slot(str, str, str, str)
    def _on_caption_batch_apply(self, mode: str, text: str, find: str, scope: str) -> None:
        """キャプション一括編集を適用先スコープの画像へ DB 保存で適用する (#1685)。

        各画像のエクスポート用キャプション 1 行を書き換え、無い画像には新規作成する
        (``apply_caption_batch_edit``)。DB 永続のため件数を示して確認する。

        Args:
            mode: 編集モード (``CaptionEditMode`` の値)。
            text: 追記・設定する文字列、または置換後の文字列。
            find: 置換モードの置換前文字列。
            scope: 適用先スコープ。
        """
        if self._db_manager is None:
            return
        target_ids = self._resolve_scope_ids(scope)
        if not target_ids:
            show_warning(self, "キャプション一括編集", "適用先の画像がありません。")
            return
        scope_name = _SCOPE_DISPLAY_NAMES.get(scope, "ステージング中")
        reply = QMessageBox.question(
            self,
            "キャプション一括編集",
            f"{scope_name} {len(target_ids)} 枚のキャプションを DB に保存して一括編集します。続行しますか?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return
        # 書き換えの基準は DB の最新値にする (直前の直接編集などを取りこぼさない)。
        for image_id in target_ids:
            self._staged_metadata_by_id.pop(image_id, None)
        self._ensure_staged_metadata_cached(target_ids)
        captions_by_image = {
            image_id: list(self._staged_metadata_by_id.get(image_id, {}).get("captions", []))
            for image_id in target_ids
        }
        edit_mode = _CAPTION_EDIT_MODE_BY_VALUE.get(mode)
        if edit_mode is None:
            logger.warning(f"未知のキャプション一括編集モードのため中止: {mode!r}")
            return
        result = apply_caption_batch_edit(
            ImageDBWriteService(self._db_manager), captions_by_image, target_ids, edit_mode, text, find
        )
        logger.info(
            f"キャプション一括編集: mode={mode}, 対象={len(target_ids)}枚, 更新={len(result.updated)}, "
            f"変更なし={len(result.skipped)}, 失敗={len(result.failed)}"
        )
        if result.updated:
            self._refresh_after_db_mutation(result.updated)
        summary = f"更新: {len(result.updated)} 枚 / 変更なし: {len(result.skipped)} 枚 / 失敗: {len(result.failed)} 枚"
        if result.failed:
            show_warning(self, "キャプション一括編集 (一部失敗)", summary)
        else:
            show_information(self, "キャプション一括編集", summary)

    @Slot(dict)
    def _on_current_image_data_changed(self, image_data: dict[str, Any]) -> None:
        """選択画像を ExportOverlayBar へ渡しライブプレビューを更新する (#949)。

        詳細ペインのタグ編集 (#980 の refresh_image_annotations 経由) でも本シグナルが届く。
        同一 image_id でタグ集合が変化した場合は in-place 編集とみなし、集計・絞り込み・
        counts を最新化する (フィルタ中タグを編集した画像が古い表示で残るのを防ぐ、Codex P2)。
        """
        if not image_data:
            self._overlay_bar.set_selected_image(None, [])
            self._last_preview_image_id = None
            self._last_preview_tags = None
            self._last_preview_tag_rows = []
            self._last_preview_score_labels = []
            return
        image_id = image_data.get("id")
        # 同一タグが複数モデル由来で重複し得るため、export の _resolve_export_tags と同じく
        # 出現順を保った unique 化を行う。プレビューに "smile, smile" が出るのを防ぐ (Codex P2)。
        tag_rows = [t for t in image_data.get("tags", []) if isinstance(t, dict)]
        score_labels = [sl for sl in image_data.get("score_labels", []) if isinstance(sl, dict)]
        self._last_preview_tag_rows = tag_rows
        self._last_preview_score_labels = score_labels
        # in-place 編集判定には出所指定の影響を受けない全出所のタグ名を使い、プレビューだけを出所で絞る。
        db_tags = self._unique_tag_names(tag_rows)
        self._overlay_bar.set_selected_score_labels(score_labels)
        self._overlay_bar.set_selected_image(image_id, self._preview_tag_names(tag_rows))

        # in-place 編集判定: 同一画像でタグ集合が変わったとき集計/絞り込みを再計算する (Codex P2)。
        tags_key = frozenset(db_tags)
        is_inplace_edit = (
            image_id is not None
            and image_id == self._last_preview_image_id
            and self._last_preview_tags is not None
            and tags_key != self._last_preview_tags
        )
        self._last_preview_image_id = image_id
        self._last_preview_tags = tags_key
        if is_inplace_edit:
            self._refresh_after_annotation_edit()

    def _refresh_after_annotation_edit(self) -> None:
        """詳細ペイン編集で現在画像のタグが変化したとき集計・絞り込み・counts を最新化する (#949)。

        ``load_tags()`` は絞り込みをリセットし ``filter_tag_changed(None)`` を同期 emit するため、
        退避したアクティブタグを再適用してサムネ/counts を整合させる。
        """
        active = self._active_filter_tag
        if self._last_preview_image_id is not None:
            self._staged_metadata_by_id.pop(self._last_preview_image_id, None)
            self._ensure_staged_metadata_cached([self._last_preview_image_id])
        if self._aggregation_service is not None:
            self._staging_tag_panel.load_tags(self._image_ids)
        self._on_filter_tag_changed(active)
        self._reload_tag_sources(self._image_ids)

    @Slot()
    def _on_current_image_cleared(self) -> None:
        """選択クリア時に ExportOverlayBar のライブプレビューも空にする (#949, Codex P2)。"""
        self._last_preview_image_id = None
        self._last_preview_tags = None
        self._last_preview_tag_rows = []
        self._last_preview_score_labels = []
        self._overlay_bar.set_selected_image(None, [])

    @Slot(str)
    def _on_scope_changed(self, scope: str) -> None:
        """エクスポート適用スコープ ("all" | "filtered") を更新する (#949)。"""
        self._scope = scope

    def _effective_export_ids(self) -> list[int]:
        """changed-since を反映した実エクスポート対象 ID を返す。

        エクスポート対象は **常にステージング集合** (ADR 0019/0055)。"絞込" スコープは
        オーバーレイの適用範囲であってエクスポート対象を削るものではないため、ここでは
        scope でフィルタしない (Codex P1)。changed-since のみ反映し、validate/export の
        たびに再計算して stale な対象で書き出す事故を防ぐ (#962 / #621)。
        """
        base_ids = list(self._image_ids)
        if not self._overlay_bar.changed_since_enabled():
            return base_ids
        since = self._overlay_bar.changed_since()
        return self._service_container.dataset_export_service.filter_changed_since(
            base_ids,
            since,
        )

    # ------------------------------------------------------------------
    # エクスポート実行 (ExportOverlayBar からの要求受け)
    # ------------------------------------------------------------------
    # PR1 ではステージング集合をそのまま書き出す (従来のエクスポート挙動と同等)。
    # overlay (trigger/exclude/replace) と scope の適用は PR2 で配線する。

    @Slot()
    def _on_validate_requested(self) -> None:
        """検証要求: エクスポート対象件数を確認しユーザーへ提示する。"""
        if not self._image_ids:
            show_warning(self, "エクスポート検証", "エクスポート対象がありません。")
            return
        effective_ids = self._effective_export_ids()
        count = len(effective_ids)
        if count == 0:
            show_warning(
                self,
                "エクスポート検証",
                "changed-since 条件に一致するエクスポート対象がありません。",
            )
            return
        show_information(self, "エクスポート検証", f"エクスポート対象: {count} 枚")

    def _overlay_rule(self, overlay: ExportTagOverlay) -> ScopedOverlayRule:
        """scope に応じた overlay 適用ルールを返す (#949, Codex P1)。

        scope="all" は全 staged 画像へ適用 (image_ids=None)。scope="filtered" は現在の
        タグ絞り込みに一致する画像だけへ適用し、非一致画像は overlay なしで出力する。
        scope ID は export 時点の DB から再計算し、詳細編集/DB reject 後も最新の対象へ適用する。
        """
        if (
            self._scope == "filtered"
            and self._active_filter_tag is not None
            and self._aggregation_service is not None
        ):
            scope_ids = set(self._compute_filtered_ids(self._active_filter_tag))
            return ScopedOverlayRule(scope_ids, overlay)
        return ScopedOverlayRule(None, overlay)

    @Slot()
    def _on_export_requested(self) -> None:
        """エクスポート要求: 出力先を選び、非同期 worker で書き出す。"""
        if not self._image_ids:
            show_warning(self, "エクスポート", "エクスポート対象がありません。")
            return
        if self._export_thread is not None and self._export_thread.isRunning():
            show_information(self, "エクスポート", "エクスポート処理が実行中です。")
            return

        effective_ids = self._effective_export_ids()
        if not effective_ids:
            show_warning(
                self,
                "エクスポート",
                "changed-since 条件に一致するエクスポート対象がありません。",
            )
            return

        # 含めるタグの出所 (ADR 0118)。None は全出所 (従来どおり)。空集合はタグが 1 件も出ないので止める。
        tag_model_ids = self._overlay_bar.selected_tag_model_ids()
        if tag_model_ids is not None and not tag_model_ids:
            show_warning(self, "エクスポート", "含めるタグの出所が 1 つも選ばれていません。")
            return

        resolution = self._overlay_bar.selected_resolution()
        if not self._validate_export_resolution(effective_ids, resolution):
            return

        initial_dir = self._last_export_dir or self._default_export_directory()
        directory = QFileDialog.getExistingDirectory(
            self,
            "エクスポート先ディレクトリを選択",
            initial_dir,
        )
        if not directory:
            return

        output_path = Path(directory)
        if output_path.exists() and output_path.is_dir() and any(output_path.iterdir()):
            reply = QMessageBox.question(
                self,
                "エクスポート",
                "指定した出力先フォルダには既にファイルが存在します。上書き・追加出力しますか？",  # noqa: RUF001
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if reply != QMessageBox.StandardButton.Yes:
                return

        self._last_export_dir = directory
        QSettings("LoRAIro", "LoRAIro").setValue(_SETTINGS_LAST_OUTPUT_DIR, directory)

        export_format = self._overlay_bar.selected_format()
        # ExportOverlayBar は canonical 値 (txt_separate/txt_merged/txt_candidates/json) を返す。
        merge_caption = export_format == "txt_merged"

        # 出力 overlay (trigger/exclude/replace) を組む。空 overlay は None でレガシー挙動を維持。
        # scope="filtered" のときは overlay を絞り込み一致画像だけに適用する scoped rule にし、
        # 非一致の staged 画像は overlay なしでそのまま書き出す (エクスポート対象は削らない、Codex P1)。
        # scope ID は export 時点の DB から再計算し、詳細編集後も最新の対象へ適用する。
        overlay = self._overlay_bar.current_overlay()
        overlay_plan = None if overlay.is_noop else ExportOverlayPlan(rules=[self._overlay_rule(overlay)])

        worker = DatasetExportWorker(
            export_service=self._service_container.dataset_export_service,
            image_ids=effective_ids,
            output_path=output_path,
            resolution=resolution,
            export_format=export_format,
            merge_caption=merge_caption,
            overlay_plan=overlay_plan,
            tag_model_ids=tag_model_ids,
            quality_tag_model=self._overlay_bar.selected_quality_tag_model(),
        )
        worker.progress.connect(self._on_export_progress)
        worker.finished.connect(self._on_export_finished)
        worker.cancelled.connect(self._on_export_cancelled)
        worker.error.connect(self._on_export_error)
        self._export_worker = worker
        self._overlay_bar.set_exporting(True, f"エクスポート開始 (0/{len(effective_ids)})")
        self._start_export_worker(worker)
        logger.info(f"エクスポート開始: {len(effective_ids)}枚 → {directory} (format={export_format})")

    def _default_export_directory(self) -> str:
        """ConfigurationService の export_dir 設定から初期ディレクトリ文字列を返す (#1566)。"""
        config_service = getattr(self._service_container, "config_service", None)
        if config_service is None or not hasattr(config_service, "get_export_directory"):
            return ""
        try:
            configured_dir = config_service.get_export_directory()
        except Exception:
            return ""
        if isinstance(configured_dir, (str, Path)):
            path_str = str(configured_dir).strip()
            if path_str:
                return path_str
        return ""

    def _validate_export_resolution(self, image_ids: list[int], resolution: int) -> bool:
        """指定解像度の処理済み画像が揃っているか事前検証する (#1106)。

        1 枚も無ければ警告してエクスポートを中止し、一部欠落なら続行確認する。

        Args:
            image_ids: エクスポート対象の image_id。
            resolution: エクスポートする解像度 (px)。

        Returns:
            エクスポートを続行してよいなら True。
        """
        report = self._service_container.dataset_export_service.validate_export_requirements(
            image_ids, resolution
        )
        valid_images = report.get("valid_images", 0)
        missing_processed = report.get("missing_processed", 0)

        if valid_images == 0:
            show_warning(
                self,
                "エクスポート",
                f"{resolution}px の処理済み画像が 1 枚も見つかりません。\n"
                "解像度を変更するか、対象画像の画像処理を実行してください。",
            )
            return False

        if missing_processed:
            reply = QMessageBox.question(
                self,
                "エクスポート",
                f"{resolution}px の処理済み画像が無い画像が {missing_processed} 枚あります。\n"
                "これらを除いてエクスポートを続行しますか?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            return reply == QMessageBox.StandardButton.Yes

        return True

    def _start_export_worker(self, worker: DatasetExportWorker) -> None:
        """worker を専用 QThread で起動する (テストは本メソッドを差し替えて同期実行する)。"""
        thread = QThread()
        self._export_thread = thread
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.finished.connect(thread.quit)
        worker.cancelled.connect(thread.quit)
        worker.error.connect(thread.quit)
        thread.start()

    @Slot(int, str)
    def _on_export_progress(self, percent: int, message: str) -> None:
        """エクスポート進捗: overlay bar の進捗バーとステータスを更新する (#1561)。"""
        self._overlay_bar.set_export_progress(percent, message)

    @Slot()
    def _on_cancel_export_requested(self) -> None:
        """エクスポートのキャンセル要求を worker へ伝える (#1561)。"""
        if self._export_worker is not None:
            self._export_worker.cancel()
            self._overlay_bar._cancel_btn.setEnabled(False)
            self._overlay_bar.set_export_progress(
                self._overlay_bar._progress_bar.value(), "キャンセル中..."
            )

    @Slot()
    def _on_export_cancelled(self) -> None:
        """エクスポートキャンセル完了: スレッドを後始末しキャンセルを通知する (#1561)。"""
        self._teardown_export_thread()
        self._overlay_bar.set_exporting(False, "エクスポートをキャンセルしました")
        show_information(self, "エクスポートキャンセル", "エクスポートをキャンセルしました。")

    @Slot(str)
    def _on_export_finished(self, export_path: str) -> None:
        """エクスポート完了: スレッドを後始末し、ExportResult の内訳をユーザーへ提示する (#1561)。"""
        worker = self._export_worker
        report = worker.report if worker is not None else None
        export_format = worker.export_format if worker is not None else "txt_separate"
        self._teardown_export_thread()

        if report is not None:
            req_fmt = {"json"} if export_format == "json" else {"txt"}
            summary = report.summary(required_formats=req_fmt)
            exported = int(summary["exported"])
            skipped = int(summary["skipped"])
            failed = int(summary["failed"])
            counts_line = f"成功: {exported} 件 / スキップ: {skipped} 件 / 失敗: {failed} 件"
            missing_ids = summary.get("quality_tag_missing_ids")
            if missing_ids is not None:
                counts_line = f"{counts_line}\n品質タグ未付与: {len(missing_ids)} 件"
            if failed > 0:
                self._overlay_bar.set_exporting(
                    False, f"一部失敗 (成功 {exported} / スキップ {skipped} / 失敗 {failed})"
                )
                show_warning(
                    self,
                    "エクスポート結果 (一部失敗)",
                    f"エクスポートが一部失敗で終了しました:\n{export_path}\n\n{counts_line}",
                )
                return
            self._overlay_bar.set_exporting(False, f"エクスポート完了 ({exported} 件)")
            show_information(
                self,
                "エクスポート完了",
                f"エクスポートが完了しました:\n{export_path}\n\n{counts_line}",
            )
            return

        self._overlay_bar.set_exporting(False, "エクスポート完了")
        show_information(self, "エクスポート完了", f"エクスポートが完了しました:\n{export_path}")

    @Slot(str)
    def _on_export_error(self, message: str) -> None:
        """エクスポート失敗: スレッドを後始末しエラーを提示する。"""
        self._teardown_export_thread()
        cleaned = (
            message.removeprefix("エクスポートエラー:")
            .removeprefix("エクスポート処理でエラーが発生しました:")
            .strip()
        )
        self._overlay_bar.set_exporting(False, "エクスポート失敗")
        show_critical(self, "エクスポート失敗", f"エクスポートに失敗しました:\n{cleaned}")

    def _disconnect_export_worker_signals(self, worker: DatasetExportWorker) -> None:
        """停止中の worker から UI スロットを切断し、後始末中の再入・遅延通知を防ぐ (#1561)。"""
        for signal_obj, slot in (
            (worker.progress, self._on_export_progress),
            (worker.finished, self._on_export_finished),
            (worker.cancelled, self._on_export_cancelled),
            (worker.error, self._on_export_error),
        ):
            try:
                signal_obj.disconnect(slot)
            except (RuntimeError, TypeError):
                pass

    def _teardown_export_thread(self) -> None:
        """エクスポート worker を協調キャンセルして QThread の停止完了まで待機・破棄する (#1561)。"""
        worker = self._export_worker
        thread = self._export_thread
        if worker is not None:
            worker.cancel()
            self._disconnect_export_worker_signals(worker)
        if thread is not None:
            thread.quit()
            thread.wait()
            if hasattr(thread, "deleteLater"):
                thread.deleteLater()
            self._export_thread = None
        if worker is not None:
            if hasattr(worker, "deleteLater"):
                worker.deleteLater()
            self._export_worker = None
        self._overlay_bar.set_exporting(False)

    def shutdown(self) -> None:
        """実行中のエクスポート thread を停止する (ウィンドウ閉鎖時に呼ぶ、#961 P2)。

        埋め込みウィジェットの ``closeEvent`` はウィンドウ閉鎖で必ずしも発火しないため、
        MainWindow の closeEvent からも本メソッドを呼んで thread の取り残しを防ぐ。
        詳細ペインの refinement worker も停止する (タブ単独クローズ経路対策、#931 P2)。
        """
        self._teardown_export_thread()
        self._selected_image_details_widget.shutdown()

    def closeEvent(self, event: QCloseEvent) -> None:
        """タブ単体クローズ時にエクスポート thread を後始末する (#961 P2)。"""
        self.shutdown()
        super().closeEvent(event)

    # ------------------------------------------------------------------
    # アクセサ (タブ内配線・テスト用)
    # ------------------------------------------------------------------

    @property
    def staging_tag_panel(self) -> StagingTagPanel:
        """左ペイン StagingTagPanel を返す。"""
        return self._staging_tag_panel

    @property
    def thumbnail_selector(self) -> ThumbnailSelectorWidget:
        """中央 ThumbnailSelectorWidget を返す。"""
        return self._thumbnail_selector

    @property
    def image_preview_widget(self) -> ImagePreviewWidget:
        """右上 ImagePreviewWidget を返す。"""
        return self._image_preview_widget

    @property
    def selected_image_details_widget(self) -> SelectedImageDetailsWidget:
        """右下 SelectedImageDetailsWidget を返す。"""
        return self._selected_image_details_widget

    @property
    def overlay_bar(self) -> ExportOverlayBar:
        """下部 ExportOverlayBar を返す。"""
        return self._overlay_bar

    @property
    def main_splitter(self) -> QSplitter:
        """3ペイン横 splitter を返す (QSettings 復元・パネルトグル用)。"""
        return self._main_splitter

    @property
    def preview_splitter(self) -> QSplitter:
        """プレビュー/詳細の縦 splitter を返す (QSettings 保存・復元用)。"""
        return self._preview_splitter

    # ------------------------------------------------------------------
    # splitter 永続化 (QSettings)
    # ------------------------------------------------------------------

    def _restore_splitter_state(self) -> None:
        """QSettings から splitter 状態を復元し、#865 の orientation 巻き戻しを補正する。"""
        settings = QSettings()
        main_state = settings.value(_SETTINGS_MAIN_SPLITTER)
        if main_state is not None:
            self._main_splitter.restoreState(main_state)
        preview_state = settings.value(_SETTINGS_PREVIEW_SPLITTER)
        if preview_state is not None:
            self._preview_splitter.restoreState(preview_state)
        # restoreState は orientation も復元するため、設計上の向きを再適用する (#865)。
        self._main_splitter.setOrientation(Qt.Orientation.Horizontal)
        self._preview_splitter.setOrientation(Qt.Orientation.Vertical)

    def save_splitter_state(self) -> None:
        """splitter 状態を QSettings に保存する (MainWindow の closeEvent から呼ぶ)。"""
        settings = QSettings()
        settings.setValue(_SETTINGS_MAIN_SPLITTER, self._main_splitter.saveState())
        settings.setValue(_SETTINGS_PREVIEW_SPLITTER, self._preview_splitter.saveState())

"""
Selected Image Details Widget - 選択画像詳細表示ウィジェット

DatasetStateManagerからの画像データを受信し、選択された画像の詳細情報を表示するウィジェット。
DatasetStateManager.current_image_data_changedを正規経路としてUI更新を実装。

主要機能:
- 画像メタデータの詳細表示（ファイル名、サイズ、作成日時等）
- Rating/Score の読み取り専用表示
- アノテーションデータ（タグ・キャプション）の読み取り専用表示

アーキテクチャ:
- DatasetStateManagerを選択画像メタデータの正規ソースとして使用
- DatasetStateManager.current_image_data_changedシグナル受信
- ImageDetails構造体による型安全なデータ管理
- AnnotationDataDisplayWidget統合による表示機能
"""

from collections.abc import Callable
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any

from PySide6.QtCore import QElapsedTimer, QPoint, Qt, QTimer, Signal, Slot
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QDialogButtonBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMenu,
    QScrollArea,
    QSizePolicy,
    QTextEdit,
    QToolButton,
    QVBoxLayout,
    QWidget,
)
from sqlalchemy.exc import SQLAlchemyError

from ...database.schema import REJECT_REASON_INCORRECT, REJECT_REASON_NOT_NEEDED
from ...gui.designer.SelectedImageDetailsWidget_ui import Ui_SelectedImageDetailsWidget
from ...services.caption_batch_edit import save_caption
from ...services.date_formatter import format_datetime_for_display
from ...services.tag_suggestion_service import TagSuggestionService
from ...utils.language_keys import language_alias_keys
from ...utils.log import logger
from ..message_box import show_information, show_warning
from ..services.crop_relation_service import CropRelationService
from ..services.image_db_write_service import ImageDBWriteService
from .annotation_data_display_widget import (
    AnnotationData,
    AnnotationDataDisplayWidget,
    ImageDetails,
)
from .annotation_review_widget import AnnotationReviewWidget
from .dataset_usage_widget import DatasetUsageEntry, DatasetUsageWidget
from .generation_metadata_display_widget import GenerationMetadataDisplayWidget
from .image_origin_widget import ImageOriginEntry, ImageOriginWidget
from .inline_caption_editor import InlineCaptionEditor
from .rating_score_edit_widget import RatingScoreEditWidget
from .related_images_widget import RelatedImagesWidget
from .tag_panel_widget import ACTION_TOOL_BUTTON_QSS

if TYPE_CHECKING:
    from genai_tag_db_tools.db.repository import MergedTagReader

    from ...services.annotation_review_service import AnnotationReviewService
    from ...services.refinement_service import RefinementService
    from ...services.tag_management_service import TagManagementService
    from ..state.dataset_state import DatasetStateManager
    from ..workers.manager import WorkerManager
    from ..workers.refinement_worker import RefinementResult
    from ..workers.tag_metadata_worker import TagMetadataResult
    from ..workers.terminal import WorkerTerminalEvent


class SelectedImageDetailsWidget(QWidget):
    """
    選択画像詳細情報表示ウィジェット

    DatasetStateManagerから送信される画像メタデータを受信し、選択画像の詳細情報を表示。
    DatasetStateManager.current_image_data_changedを正規経路として非同期データ更新を実装。

    データフロー:
    1. DatasetStateManager.current_image_data_changed -> _on_image_data_received()
    2. メタデータ解析 -> _build_image_details_from_metadata()
    3. UI更新 -> _update_details_display()

    View-only mode:
    - 編集機能なし（read-only ラベルのみ）
    - データ表示のみ

    UI構成:
    - groupBoxImageInfo: ファイル名、サイズ、作成日時表示
    - groupBoxRatingScore: Rating/Score 表示（read-only ラベル）
    - annotationDataDisplay: タグ・キャプション表示（AnnotationDataDisplayWidget）

    型安全性:
    - ImageDetails dataclassによる構造化データ管理
    - 全メタデータフィールドの型チェック・デフォルト値処理
    - None安全なデータアクセスパターン実装
    """

    # シグナル
    image_details_loaded = Signal(ImageDetails)  # 画像詳細読み込み完了
    rating_changed = Signal(int, str)  # (image_id, rating) - 単一選択時
    score_changed = Signal(int, int)  # (image_id, score) - 単一選択時
    batch_rating_changed = Signal(list, str)  # (image_ids, rating) - 複数選択時
    batch_score_changed = Signal(list, int)  # (image_ids, score) - 複数選択時
    # 関連画像 (クロップ親子) の行クリックによる遷移要求 (#1346)。引数は遷移先 image_id。
    related_image_activated = Signal(int)
    annotations_changed = Signal(int)
    save_failed = Signal(str)

    def __init__(
        self,
        parent: QWidget | None = None,
    ):
        """
        SelectedImageDetailsWidget初期化

        UIコンポーネントの初期化、内部状態の設定、シグナル接続を実行。
        Qt Designer UIファイルからの自動生成UIと手動制御UIコンポーネントを統合。

        Args:
            parent: 親ウィジェット

        初期状態:
            - current_details: None（未選択状態）
            - current_image_id: None
            - UI: 空表示状態
        """
        super().__init__(parent)
        logger.debug("SelectedImageDetailsWidget.__init__() called")

        # DatasetStateManagerへの参照（後でconnect_to_dataset_state_managerで設定）
        self._dataset_state_manager: DatasetStateManager | None = None

        # タグ翻訳用（後でset_merged_readerで設定）
        self._merged_reader: MergedTagReader | None = None
        self._available_languages: list[str] = []

        # 内部状態
        self.current_details: ImageDetails | None = None
        self.current_image_id: int | None = None
        self._summary_layout: QVBoxLayout | None = None
        self._target_scope_label: QLabel | None = None
        self._image_info_toggle: QToolButton | None = None
        self._copy_details_button: QToolButton | None = None
        self._reload_from_db_button: QToolButton | None = None

        # refinement リコメンド (#931): set_refinement_service で配線。
        self._refinement_service: RefinementService | None = None
        self._refinement_worker_manager: WorkerManager | None = None
        self._refinement_generation: int = 0  # worker_id 一意化 + レース照合の世代
        # tag metadata worker の single-flight 状態 (#1046、refinement と同型)
        self._tag_metadata_generation: int = 0
        self._tag_metadata_inflight_id: str | None = None
        self._tag_metadata_pending: tuple[int, list[dict[str, Any]], int] | None = None
        # 翻訳候補の非同期取得 (#1232)。翻訳管理ポップアップの候補読み込みを worker へ退避し、
        # GUI スレッドのブロック (約1秒) を解消する。single-flight (言語切替で置換)。
        self._trans_candidates_generation: int = 0
        self._trans_candidates_inflight_id: str | None = None
        self._trans_candidates_callback: Callable[[list[str], str | None], None] | None = None
        self._current_tag_canonicals: list[str] = []
        # single-flight 制御 (#1024): 実行中 worker は常に1本。追加要求は最新1件だけ
        # pending に保持し、実行中 worker には協調キャンセルを要求する。
        self._refinement_inflight_id: str | None = None
        self._refinement_pending: tuple[int, list[str], int] | None = None

        # tagdb userdb 系書き込み (#989): set_tag_management_service で配線。
        self._tag_management_service: TagManagementService | None = None
        self._image_db_write_service: ImageDBWriteService | None = None
        # キャプション直接編集欄 (#1685): enable_inline_caption_editor() で有効化 (エクスポートタブ)。
        self._inline_caption_editor: InlineCaptionEditor | None = None

        # クロップ親子関係 (#1346): set_crop_relation_service で配線。未配線ならセクション非表示。
        self._crop_relation_service: CropRelationService | None = None
        # 学習に使ったデータセットの取得 (#1647): set_dataset_usage_provider で配線。未配線なら非表示。
        self._dataset_usage_provider: Callable[[int], list[DatasetUsageEntry]] | None = None
        # 由来 (別プロジェクトからのコピー元) の取得 (#1661): set_image_origin_provider で配線。
        self._image_origin_provider: Callable[[int], list[ImageOriginEntry]] | None = None

        # shutdown 後に遅延起動 (QTimer.singleShot) が worker を再起動しないためのフラグ (#1206)
        self._closing: bool = False

        # 翻訳/メタデータ再取得トリガー (#1205): 手動ボタン・user DB 変更検知 (poll) の
        # 2 経路を refresh_tag_metadata() に集約する。WindowActivate 監視 (旧 #1205 案2) は
        # アプリ内モーダルダイアログの close でも誤発火し 1 タグ編集ごとに全タグ再評価を
        # 誘発したため撤去した (#1257 原因B)。外部 CLI 編集の反映は poll (案3) に委ねる。
        self._current_tags_list: list[dict[str, Any]] = []
        self._current_tag_types: dict[str, str] = {}
        self._refresh_rate_limiter = QElapsedTimer()  # 連続トリガーの合流 (1 秒未満は無視)
        self._user_db_signature: tuple[int, int] | None = None  # (mtime_ns, size) (#1205 案3)
        self._user_db_poll_timer = QTimer(self)
        self._user_db_poll_timer.setInterval(2000)
        self._user_db_poll_timer.timeout.connect(self._poll_user_db_change)
        self._user_db_poll_timer.start()

        # _reload_current_image() 経由での強制メタデータ再取得フラグ (#1543 Codex P2)
        self._force_tag_metadata_refresh: bool = False

        # UI設定
        self.ui = Ui_SelectedImageDetailsWidget()
        self.ui.setupUi(self)
        self.annotation_display: AnnotationDataDisplayWidget = self.ui.annotationDataDisplay
        self.annotation_display.set_group_box_visibility(scores=False)

        # RatingScoreEditWidget統合（モックアップの実装パターン）
        self._rating_score_widget = RatingScoreEditWidget()
        self._integrate_rating_score_widget()

        self._setup_connections()
        self._remove_duplicate_detail_tabs()
        self._setup_original_meta_rows()
        self._apply_readable_layout()
        self._clear_display()

        logger.debug("SelectedImageDetailsWidget initialized")

    def _setup_original_meta_rows(self) -> None:
        """画像情報グリッドにメタ行 (拡張子/アスペクト比/アルファ/画像ID/pHash) を追加する。

        登録時にリサイズ・拡張子変換されるため、オリジナル画像のメタデータを表示する
        (Issue #813)。画像ID と pHash は DB 調査・重複確認用 (Issue #1058)。
        .ui は再生成せず、既存 gridLayoutImageInfo に行を増設する。
        """
        grid = self.ui.gridLayoutImageInfo
        group = self.ui.groupBoxImageInfo
        next_row = grid.rowCount()
        self.labelExtensionValue = QLabel("-", group)
        self.labelAspectValue = QLabel("-", group)
        self.labelAlphaValue = QLabel("-", group)
        # DB 調査・Issue 報告・重複確認用の識別子 (Issue #1058)
        self.labelImageIdValue = QLabel("-", group)
        self.labelPhashValue = QLabel("-", group)
        rows = (
            ("拡張子", self.labelExtensionValue),
            ("アスペクト比", self.labelAspectValue),
            ("アルファ", self.labelAlphaValue),
            ("画像ID", self.labelImageIdValue),
            ("pHash", self.labelPhashValue),
        )
        for offset, (caption, value_label) in enumerate(rows):
            key_label = QLabel(caption, group)
            grid.addWidget(key_label, next_row + offset, 0, 1, 1)
            grid.addWidget(value_label, next_row + offset, 1, 1, 1)

    def _remove_duplicate_detail_tabs(self) -> None:
        """重複表示になるタブを削除する。"""
        tab_widget = self.ui.tabWidgetDetails
        for tab in (self.ui.tabTags, self.ui.tabCaptions):
            index = tab_widget.indexOf(tab)
            if index != -1:
                tab_widget.removeTab(index)

    def _integrate_rating_score_widget(self) -> None:
        """RatingScoreEditWidgetをAnnotationDataDisplayの直後に配置（モックアップパターン）

        Note: 実際のレイアウト配置は _apply_readable_layout() で行われます
        """
        logger.debug("RatingScoreEditWidget will be integrated in _apply_readable_layout()")

    def _apply_readable_layout(self) -> None:
        """読みやすさ優先のレイアウトに調整する。"""
        self._align_summary_labels()
        self._setup_copyable_summary_labels()

        container = QWidget(self)
        layout = QVBoxLayout(container)
        layout.setContentsMargins(10, 6, 10, 8)
        layout.setSpacing(4)

        self._target_scope_label = QLabel("対象: 未選択", container)
        self._target_scope_label.setObjectName("labelDetailsTargetScope")
        layout.addWidget(self._target_scope_label)

        self._image_info_toggle = QToolButton(container)
        self._image_info_toggle.setText("画像情報")
        self._image_info_toggle.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self._image_info_toggle.setArrowType(Qt.ArrowType.RightArrow)
        self._image_info_toggle.setCheckable(True)
        self._image_info_toggle.setChecked(False)
        self._image_info_toggle.setCursor(Qt.CursorShape.PointingHandCursor)
        self._image_info_toggle.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self._image_info_toggle.setStyleSheet("text-align: left;")
        self._image_info_toggle.toggled.connect(self._toggle_image_info_section)

        # コピー/再読込は低頻度の補助操作なので、専用行を占有せず「画像情報」見出し行の
        # 右端にアイコンボタンとして相乗りさせる (#1210 案A: 縦の占有 3 行 → 0 行)。
        # QToolButton は既定でアイコンのみ表示。グリフ文字をラベルとして出すため TextOnly 必須
        # (未指定だと一部 Qt スタイルで空ボタンに見える、Codex #1224 P2)。
        self._copy_details_button = QToolButton(container)
        self._copy_details_button.setText("📋")
        self._copy_details_button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextOnly)
        self._copy_details_button.setToolTip("詳細をコピー")
        self._copy_details_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self._copy_details_button.setStyleSheet(ACTION_TOOL_BUTTON_QSS)
        self._copy_details_button.setEnabled(False)
        self._copy_details_button.clicked.connect(self.copy_current_details_to_clipboard)

        # CLI 等の外部プロセスの DB 書き込みを明示リロードで反映する (Issue #1171 / ADR 0067 §4)
        self._reload_from_db_button = QToolButton(container)
        self._reload_from_db_button.setText("⟳")
        self._reload_from_db_button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextOnly)
        self._reload_from_db_button.setToolTip(
            "DBから再読込: 選択画像のアノテーションキャッシュを破棄して DB から再取得します"
            " (CLI 書き込みの反映用)"
        )
        self._reload_from_db_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self._reload_from_db_button.setStyleSheet(ACTION_TOOL_BUTTON_QSS)
        self._reload_from_db_button.setEnabled(False)
        self._reload_from_db_button.clicked.connect(self._on_reload_from_db_requested)

        # 「翻訳を再取得」(#1205 案1) は翻訳表示に対する操作なので、タグ欄の「言語:」バー
        # 右端へ移設した (#1210 案A)。ボタン実体は TagPanelWidget が持ち、押下は
        # translation_refresh_requested Signal で届く (接続は _setup_connections)。

        self.ui.groupBoxImageInfo.setTitle("")
        self.ui.groupBoxImageInfo.setVisible(False)

        header_row = QHBoxLayout()
        header_row.setContentsMargins(0, 0, 0, 0)
        header_row.setSpacing(2)
        header_row.addWidget(self._image_info_toggle, 1)
        header_row.addWidget(self._copy_details_button)
        header_row.addWidget(self._reload_from_db_button)
        layout.addLayout(header_row)
        layout.addWidget(self.ui.groupBoxImageInfo)
        # annotationDataDisplay は内容相応の高さに収める (Expanding だと余剰を吸い込み
        # レーティング詳細と評価スコア編集の間に隙間が残るため縦は Preferred、#827)。
        self.ui.annotationDataDisplay.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred
        )
        layout.addWidget(self.ui.annotationDataDisplay)
        layout.addWidget(self._rating_score_widget)
        self.annotation_review_widget = AnnotationReviewWidget(container)
        self.annotation_review_widget.set_check_controls_visible(False)
        self.annotation_review_widget.result_displayed.connect(self._apply_review_highlights)
        self.annotation_review_widget.annotations_changed.connect(
            lambda image_id: self._reload_current_image()
        )
        self.annotation_review_widget.setVisible(False)
        layout.addWidget(self.annotation_review_widget)

        # 関連画像 (クロップ親子、#1346)。CropRelationService 未配線のタブでは非表示のまま。
        self._related_images_widget = RelatedImagesWidget(container)
        self._related_images_widget.image_activated.connect(self.related_image_activated.emit)
        self._related_images_widget.setVisible(False)
        layout.addWidget(self._related_images_widget)

        # 学習に使ったデータセット (#1647)。行の選択でタグ欄の該当タグを強調する。
        self._dataset_usage_widget = DatasetUsageWidget(container)
        self._dataset_usage_widget.highlight_changed.connect(self.annotation_display.set_tag_highlight)
        self._dataset_usage_widget.setVisible(False)
        layout.addWidget(self._dataset_usage_widget)

        # 由来 (#1661)。別プロジェクトからコピーした画像のコピー元を出す。未配線なら非表示。
        self._image_origin_widget = ImageOriginWidget(container)
        self._image_origin_widget.setVisible(False)
        layout.addWidget(self._image_origin_widget)

        # 生成メタデータ詳細表示 (#1483)
        self.generation_metadata_widget = GenerationMetadataDisplayWidget(container)
        self._generation_metadata_widget = self.generation_metadata_widget
        layout.addWidget(self.generation_metadata_widget)
        # 全 widget をトップ詰めにし、余剰高さは末尾 spacer (= プレーン背景) へ逃がす (#827)。
        # widgetResizable=True で Qt が FlowLayout の heightForWidth を正しく計算するため、
        # レーティング詳細と評価スコア編集の間に隙間が出ず、タグが多くてもクリップしない
        # (#833: #831 の手動サイジングは FlowLayout と相性が悪く巨大な隙間を生んだため撤去)。
        layout.addStretch(1)

        scroll_area = QScrollArea(self)
        scroll_area.setFrameShape(QFrame.Shape.NoFrame)
        scroll_area.setWidgetResizable(True)
        scroll_area.setWidget(container)

        self.ui.verticalLayoutMain.removeWidget(self.ui.tabWidgetDetails)
        self.ui.tabWidgetDetails.setVisible(False)
        self.ui.verticalLayoutMain.addWidget(scroll_area)
        self._summary_layout = layout

    def _align_summary_labels(self) -> None:
        """概要表示のラベル位置を揃えて視認性を上げる。"""
        align = Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
        for label in (
            self.ui.labelFileName,
            self.ui.labelImageSize,
            self.ui.labelFileSize,
            self.ui.labelCreatedDate,
        ):
            label.setAlignment(align)

        label_width = max(
            label.fontMetrics().horizontalAdvance(label.text())
            for label in (
                self.ui.labelFileName,
                self.ui.labelImageSize,
                self.ui.labelFileSize,
                self.ui.labelCreatedDate,
            )
        )
        label_width += 8

        for label in (
            self.ui.labelFileName,
            self.ui.labelImageSize,
            self.ui.labelFileSize,
            self.ui.labelCreatedDate,
        ):
            label.setMinimumWidth(label_width)

        self.ui.gridLayoutImageInfo.setColumnStretch(0, 0)
        self.ui.gridLayoutImageInfo.setColumnStretch(1, 1)
        self.ui.gridLayoutImageInfo.setHorizontalSpacing(12)
        self.ui.gridLayoutImageInfo.setVerticalSpacing(6)

        if hasattr(self.annotation_display, "verticalLayoutMain"):
            self.annotation_display.verticalLayoutMain.setContentsMargins(0, 0, 0, 0)
            self.annotation_display.verticalLayoutMain.setSpacing(4)

    def _setup_copyable_summary_labels(self) -> None:
        for label in (
            self.ui.labelFileNameValue,
            self.ui.labelImageSizeValue,
            self.ui.labelFileSizeValue,
            self.ui.labelCreatedDateValue,
            self.ui.labelTagsContent,
            self.labelImageIdValue,
            self.labelPhashValue,
        ):
            self._make_label_copyable(label)

        self.ui.textEditCaptionsContent.setReadOnly(True)

    def _make_label_copyable(self, label: QLabel) -> None:
        label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse | Qt.TextInteractionFlag.TextSelectableByKeyboard
        )
        label.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        label.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        label.customContextMenuRequested.connect(
            lambda position, target=label: self._show_label_context_menu(target, position)
        )

    def _show_label_context_menu(self, label: QLabel, position: QPoint) -> None:
        menu = QMenu(label)
        copy_action = menu.addAction("コピー")
        copy_action.setEnabled(bool(self._label_clipboard_text(label)))
        copy_action.triggered.connect(
            lambda: QApplication.clipboard().setText(self._label_clipboard_text(label))
        )
        menu.exec(label.mapToGlobal(position))

    @staticmethod
    def _label_clipboard_text(label: QLabel) -> str:
        """QLabel の選択テキストを優先し、未選択時は全テキストを返す。"""
        selected_text = label.selectedText()
        return selected_text if selected_text else label.text()

    def _toggle_image_info_section(self, expanded: bool) -> None:
        if self._image_info_toggle:
            arrow = Qt.ArrowType.DownArrow if expanded else Qt.ArrowType.RightArrow
            self._image_info_toggle.setArrowType(arrow)
        self.ui.groupBoxImageInfo.setVisible(expanded)

    def _setup_connections(self) -> None:
        """
        UIコンポーネントのシグナル接続設定

        Qt Designerで設定されていないシグナルを追加接続。
        Rating/Score関連のハンドラは .ui 側の接続定義を使用。
        """
        # AnnotationDataDisplayWidgetからのシグナル接続
        self.annotation_display.data_loaded.connect(self._on_annotation_data_loaded)
        # 言語バー右端の翻訳再取得ボタン (#1210 案A、実体は TagPanelWidget)
        self.annotation_display.translation_refresh_requested.connect(self.refresh_tag_metadata)

        # RatingScoreEditWidgetのシグナルを外部に転送
        self._rating_score_widget.rating_changed.connect(self.rating_changed.emit)
        self._rating_score_widget.score_changed.connect(self.score_changed.emit)
        self._rating_score_widget.batch_rating_changed.connect(self.batch_rating_changed.emit)
        self._rating_score_widget.batch_score_changed.connect(self.batch_score_changed.emit)

        logger.debug("SelectedImageDetailsWidget signals connected")

    @Slot()
    def _on_annotation_data_loaded(self) -> None:
        """
        AnnotationDataDisplayWidgetからのデータ読み込み完了通知ハンドラ

        AnnotationDataDisplayWidgetの内部処理完了を受けて追加処理を実行可能。
        現在は特別な処理なし。
        """
        logger.debug("Annotation data loaded in AnnotationDataDisplayWidget")

    def set_merged_reader(self, reader: "MergedTagReader | None") -> None:
        """MergedTagReaderを設定し、言語セレクターを初期化する。

        Args:
            reader: タグ翻訳取得用のMergedTagReader。Noneの場合は翻訳機能無効。
        """
        self._merged_reader = reader
        self._available_languages = reader.get_tag_languages() if reader is not None else []
        self.annotation_display.initialize_language_selector(self._available_languages)
        # 手動タグ追加入力の補完候補も同じ reader から引く (Issue #1439)。
        self.annotation_display.set_tag_suggestion_service(
            TagSuggestionService(reader) if reader is not None else None
        )
        logger.debug(f"MergedTagReader設定完了: 利用可能言語={self._available_languages}")
        # 起動時の tag DB 背景準備中に画像を選ぶと reader 不在で翻訳/type 解決が skip される。
        # 後から reader が届いた時点で表示中画像のメタデータを取り直す (#1438 Codex P2)。
        if reader is not None and self.current_image_id is not None and self._current_tags_list:
            self._trigger_tag_metadata_fetch(self._current_tags_list)

    def set_db_manager(self, db_manager: Any) -> None:
        """soft-reject 導線用に ImageDatabaseManager を設定し編集モードを有効化する (Issue #792)。

        Args:
            db_manager: タグ soft-reject / 復活 / 手動追加を実行する Manager。
        """
        self._db_manager = db_manager
        self.annotation_display.set_tag_edit_enabled(True)
        self.annotation_display.tag_disable_requested.connect(self._on_tag_disable)
        self.annotation_display.tag_exclude_requested.connect(self._on_tag_exclude)
        self.annotation_display.tag_restore_requested.connect(self._on_tag_restore)
        self.annotation_display.tag_add_requested.connect(self._on_tag_add)
        self.annotation_display.tags_exclude_requested.connect(self._on_tags_exclude)
        self.annotation_display.tags_toggle_requested.connect(self._on_tags_toggle)
        self.annotation_display.tag_replace_requested.connect(self._on_tag_replace)
        self.annotation_display.tag_move_to_caption_requested.connect(self._on_tag_move_to_caption)
        self._image_db_write_service = ImageDBWriteService(db_manager)
        self.annotation_display.caption_review_panel.set_editable(True)
        self.annotation_display.caption_edit_requested.connect(self._edit_caption)
        logger.debug("SelectedImageDetailsWidget: soft-reject 編集モードを有効化")

    def set_crop_relation_service(self, service: CropRelationService) -> None:
        """クロップ親子関係の取得サービスを配線し、関連画像セクションを表示する (#1346)。

        Args:
            service: `crop_relations` から親 / 子を引く GUI サービス。
        """
        self._crop_relation_service = service
        self._related_images_widget.setVisible(True)
        self.refresh_related_images()
        logger.debug("SelectedImageDetailsWidget: 関連画像セクションを有効化")

    def refresh_related_images(self) -> None:
        """現在表示中の画像の親 / 子を取り直して関連画像セクションへ反映する (#1346)。

        クロップ保存直後など、DB 側の親子関係が変わった後に呼ぶ。サービス未配線または
        未選択のときは「なし」表示へ戻す。
        """
        service = self._crop_relation_service
        image_id = self.current_image_id
        if service is None or image_id is None:
            self._related_images_widget.clear()
            return
        try:
            parent_entry = service.get_parent(image_id)
            child_entries = service.get_children(image_id)
        except SQLAlchemyError:
            # 関連画像は付加情報なので、取得失敗でも詳細表示全体は落とさず「なし」に留める。
            logger.opt(exception=True).error(f"関連画像の取得に失敗しました: image_id={image_id}")
            self._related_images_widget.clear()
            return
        self._related_images_widget.set_related(parent_entry, child_entries)

    def set_dataset_usage_provider(self, provider: Callable[[int], list[DatasetUsageEntry]] | None) -> None:
        """画像が使われたデータセット・版・フォルダの取得手段を配線する (#1647)。

        Args:
            provider: ``images.id`` を受け取り表示行を返す callable。None でセクションを隠す。
        """
        self._dataset_usage_provider = provider
        self._dataset_usage_widget.setVisible(provider is not None)
        self.refresh_dataset_usage()

    def refresh_dataset_usage(self) -> None:
        """現在表示中の画像の「学習に使ったデータセット」を取り直して表へ反映する (#1647)。

        表の選択 (タグ欄の強調) は解除する。取得手段が未配線、または未選択なら空表示へ戻す。
        """
        provider = self._dataset_usage_provider
        image_id = self.current_image_id
        self.annotation_display.set_tag_highlight(None)
        if provider is None or image_id is None:
            self._dataset_usage_widget.clear()
            return
        try:
            entries = provider(image_id)
        except SQLAlchemyError:
            # 付加情報なので、取得失敗でも詳細表示全体は落とさず空表示に留める。
            logger.opt(exception=True).error(
                f"学習に使ったデータセットの取得に失敗しました: image_id={image_id}"
            )
            self._dataset_usage_widget.clear()
            return
        self._dataset_usage_widget.set_entries(entries)

    def set_image_origin_provider(self, provider: Callable[[int], list[ImageOriginEntry]] | None) -> None:
        """画像の由来 (別プロジェクトのコピー元) の取得手段を配線する (#1661)。

        Args:
            provider: ``images.id`` を受け取り由来を返す callable。None でセクションを隠す。
        """
        self._image_origin_provider = provider
        self._image_origin_widget.setVisible(provider is not None)
        self.refresh_image_origins()

    def refresh_image_origins(self) -> None:
        """現在表示中の画像の由来を取り直して表示する (#1661)。"""
        provider = self._image_origin_provider
        image_id = self.current_image_id
        if provider is None or image_id is None:
            self._image_origin_widget.clear()
            return
        try:
            entries = provider(image_id)
        except SQLAlchemyError:
            # 付加情報なので、取得失敗でも詳細表示全体は落とさず空表示に留める。
            logger.opt(exception=True).error(f"画像の由来の取得に失敗しました: image_id={image_id}")
            self._image_origin_widget.clear()
            return
        self._image_origin_widget.set_entries(entries)

    @property
    def image_origin_widget(self) -> ImageOriginWidget:
        """由来セクション (テスト・確認用)。"""
        return self._image_origin_widget

    def set_annotation_review_service(self, service: "AnnotationReviewService") -> None:
        """Inject the explicit, read-only Clef review service into the details panel."""
        self.annotation_review_widget.set_service(service)
        if getattr(self, "_db_manager", None) is not None:
            from ...services.annotation_review_adoption_service import AnnotationReviewAdoptionService
            from ...services.annotation_review_store import AnnotationReviewStore

            self.annotation_review_widget.set_adoption_service(
                AnnotationReviewAdoptionService(
                    self._db_manager, service, AnnotationReviewStore(self._db_manager)
                )
            )
        self.annotation_review_widget.setVisible(True)

    @Slot(object)
    def _apply_review_highlights(self, result: Any) -> None:
        from ...services.annotation_review_service import AnnotationReviewResult

        self.annotation_display.set_annotation_review_result(
            result
            if isinstance(result, AnnotationReviewResult) and result.image_id == self.current_image_id
            else None
        )

    def enable_inline_caption_editor(self) -> InlineCaptionEditor:
        """キャプションをダイアログなしで直接編集・新規追加する欄を有効化する (#1685)。

        キャプション欄の先頭に編集欄を差し込む。保存は ``set_db_manager`` で配線した
        書き込みサービスを使うため、DB 未配線のままでは保存できない (警告を出す)。
        2 回目以降の呼び出しは既存の編集欄を返す。

        Returns:
            差し込んだ編集欄。
        """
        if self._inline_caption_editor is not None:
            return self._inline_caption_editor
        editor = InlineCaptionEditor(self.annotation_display.groupBoxCaption)
        self.annotation_display.verticalLayoutCaption.insertWidget(0, editor)
        editor.save_requested.connect(self._on_inline_caption_save_requested)
        self._inline_caption_editor = editor
        current = self.current_details
        if current is not None and current.annotation_data is not None:
            editor.set_image(current.image_id, current.annotation_data.captions)
        else:
            editor.set_image(None, [])
        logger.debug("SelectedImageDetailsWidget: キャプション直接編集欄を有効化")
        return editor

    @property
    def inline_caption_editor(self) -> InlineCaptionEditor | None:
        """キャプション直接編集欄 (未有効化なら None)。"""
        return self._inline_caption_editor

    @Slot(int, str)
    def _on_inline_caption_save_requested(self, image_id: int, text: str) -> None:
        """直接編集欄の保存要求を DB へ書き込む (#1685)。

        エクスポートで使う 1 行を書き換え、無ければ手動キャプション行を新規作成する
        (``save_caption``、既存の ``edit_caption`` / ``save_manual_caption`` を使う)。
        保存後は現在画像を再読込してタグ集計・プレビュー側にも変更を伝える。

        Args:
            image_id: 保存対象の画像 ID。
            text: 新しいキャプション。
        """
        editor = self._inline_caption_editor
        if editor is None or image_id != self.current_image_id:
            return
        if self._image_db_write_service is None:
            show_warning(self, "保存できません", "データベースが未接続のためキャプションを保存できません。")
            return
        if editor.has_conflict():
            # 編集中に一括編集などでキャプションが変わった。下書きで黙って上書きしない (#1685 Codex P2)。
            show_warning(
                self,
                "保存できません",
                "編集中にキャプションが他の操作で変更されました。"
                "「元に戻す」で最新の内容を読み込んでから編集し直してください。",
            )
            return
        if save_caption(self._image_db_write_service, image_id, editor.captions(), text):
            logger.debug(f"キャプションを直接編集で保存: image_id={image_id}")
            editor.mark_saved(text)
            self._reload_current_image()
            return
        show_warning(
            self,
            "保存できません",
            "キャプションが他の操作で変更された可能性があります。再読み込みしてから編集してください。",
        )

    @Slot(int, str)
    def _edit_caption(self, caption_id: int, original: str) -> None:
        image_id = self.current_image_id
        if image_id is None or self._image_db_write_service is None:
            return
        dialog = QDialog(self)
        dialog.setWindowTitle("キャプションを編集")
        dialog.resize(520, 280)
        layout = QVBoxLayout(dialog)
        editor = QTextEdit(dialog)
        editor.setPlainText(original)
        layout.addWidget(editor)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel, dialog
        )
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        if self.current_image_id != image_id:
            return
        if self._image_db_write_service.edit_caption(
            image_id, caption_id, editor.toPlainText(), expected_text=original
        ):
            self._reload_current_image()
        else:
            show_warning(
                self,
                "保存できません",
                "キャプションが変更されたか、空の文章です。再読み込みして編集してください。",
            )

    def set_refinement_service(
        self, service: "RefinementService", worker_manager: "WorkerManager | None" = None
    ) -> None:
        """refinement リコメンドサービスを配線する (#931)。

        検索/エクスポートタブの詳細ペインへ注入される。画像選択時に非同期評価を起動し、
        chip の「この理由を無視」を受けて ignore を永続化・再評価する。

        Args:
            service: refinement 評価/ignore を担う Qt-free サービス。
            worker_manager: 非同期評価用。None なら専用 WorkerManager を生成する。
        """
        self._refinement_service = service
        if worker_manager is not None and self._refinement_worker_manager is None:
            self._refinement_worker_manager = worker_manager
            self._connect_worker_terminal_handlers(worker_manager)
        else:
            self._ensure_worker_manager()
        self.annotation_display.refinement_ignored.connect(self._on_refinement_ignored)
        logger.debug("SelectedImageDetailsWidget: refinement サービスを配線")

    def _ensure_worker_manager(self) -> "WorkerManager":
        """共有 WorkerManager を遅延生成して返す (#1046 Codex P2)。

        tag metadata worker は refinement service 未配線でも動く必要があるため、
        manager 生成を set_refinement_service から分離する。terminal 接続は
        生成時に1回だけ行う (#1024 single-flight の枠解放)。
        """
        if self._refinement_worker_manager is None:
            from ..workers.manager import WorkerManager as _WorkerManager

            self._refinement_worker_manager = _WorkerManager(self)
            self._connect_worker_terminal_handlers(self._refinement_worker_manager)
        return self._refinement_worker_manager

    def _connect_worker_terminal_handlers(self, manager: "WorkerManager") -> None:
        """worker 終端 (成功/キャンセル/エラー問わず) で in-flight 枠を解放する接続。"""
        manager.worker_terminal.connect(self._on_refinement_terminal)
        manager.worker_terminal.connect(self._on_tag_metadata_terminal)
        manager.worker_terminal.connect(self._on_translation_candidates_terminal)

    def set_tag_management_service(self, service: "TagManagementService") -> None:
        """tagdb userdb 系書き込みサービスを配線する (#989 / #1237)。

        翻訳追加 (`translation_add_requested`)、翻訳削除 (`translation_delete_requested`)、
        翻訳抑制 (`translation_suppress_requested`)、type 補正 (`tag_metadata_edit_requested`)
        を受けて canonical→tag_id を解決し、user DB overlay へ書き込む。保存先は image DB 系
        (この画像の soft-reject 等) とは独立で、canonical 主キーで全画像に反映される。

        Args:
            service: canonical 解決 + user DB 書き込みを担う TagManagementService。
        """
        self._tag_management_service = service
        self.annotation_display.translation_add_requested.connect(self._on_translation_add)
        self.annotation_display.translation_preferred_requested.connect(self._on_translation_preferred)
        self.annotation_display.translation_delete_requested.connect(self._on_translation_delete)
        self.annotation_display.translation_suppress_requested.connect(self._on_translation_suppress)
        self.annotation_display.tag_metadata_edit_requested.connect(self._on_tag_metadata_edit)
        # 翻訳管理ダイアログの候補訳 provider を注入する (#1084)。canonical+language で
        # 候補訳と現在の主訳を返す。ダイアログは DB 非依存のまま候補を表示できる。
        self.annotation_display.set_translation_candidates_provider(service.list_translation_candidates)
        # 候補取得を worker へ退避する非同期 provider も注入する (#1232)。注入があると
        # ダイアログは同期 provider を使わず、ポップアップ表示がブロックしない。
        self.annotation_display.set_translation_candidates_async_provider(
            self._start_translation_candidates_fetch
        )
        # タグ種別編集ダイアログへユーザー登録済みカスタム type 一覧を注入する (#1242)。
        self.annotation_display.set_type_choices_provider(self._get_custom_type_choices)
        logger.debug("SelectedImageDetailsWidget: tagdb userdb 書き込みサービスを配線")

    def _get_custom_type_choices(self) -> list[str]:
        """タグ種別編集ダイアログへ渡すカスタム type 名一覧を取得する (#1242)。

        LoRAIro format (format_id=1000) で user DB に登録済みの type 名を都度取得する。
        ダイアログを開く導線から毎回呼ばれるため新規登録した type も次回オープンから
        反映される。取得失敗はダイアログを開けなくしないため空リストへ縮退する。

        Returns:
            user DB 登録済みのカスタム type 名一覧。未配線 / 取得失敗時は空リスト。
        """
        service = self._tag_management_service
        if service is None:
            return []
        try:
            return service.get_format_specific_types()
        except (SQLAlchemyError, ValueError, RuntimeError) as e:
            logger.warning(f"カスタム type 一覧の取得に失敗 (候補なしで続行): {e}")
            return []

    def _start_translation_candidates_fetch(
        self,
        canonical: str,
        language: str,
        on_result: Callable[[list[str], str | None], None],
    ) -> None:
        """翻訳候補を worker で非同期取得し、完了時に on_result へ渡す (#1232)。

        翻訳管理ダイアログが候補を要求するたびに呼ばれる。実行中の候補 worker は 1 本に
        制限し (single-flight)、言語切替による新要求は旧 worker を協調キャンセルして最新
        だけを反映する。service 未配線なら即座に空候補で応答する。

        Args:
            canonical: 候補を列挙する canonical タグ。
            language: 言語コード ("ja" / "en")。
            on_result: 完了時に GUI スレッドで ``(候補訳, 主訳)`` を渡すコールバック。
        """
        service = self._tag_management_service
        if service is None:
            on_result([], None)
            return
        manager = self._ensure_worker_manager()
        from ..workers.translation_candidates_worker import TranslationCandidatesWorker

        self._trans_candidates_generation += 1
        generation = self._trans_candidates_generation
        self._trans_candidates_callback = on_result
        if self._trans_candidates_inflight_id is not None:
            from ..workers.terminal import CancelReason

            manager.request_cancel_worker(
                self._trans_candidates_inflight_id, reason=CancelReason.SEARCH_REPLACED
            )
        worker = TranslationCandidatesWorker(
            service.list_translation_candidates, canonical, language, generation
        )
        worker_id = f"trans_candidates_{generation}"
        self._trans_candidates_inflight_id = worker_id
        # 終端 (成功/失敗/キャンセル) は worker_terminal 経由で一本化して受ける (#1247)。
        # worker.finished だけを直接購読すると error_occurred / canceled を拾えず、
        # 想定外例外時にダイアログが「読み込み中…」のまま固着する。
        manager.start_worker(worker_id, worker)

    @Slot(object)
    def _on_translation_candidates_terminal(self, event: "WorkerTerminalEvent") -> None:
        """翻訳候補 worker の終端 (成功/失敗/キャンセル) を一本化して処理する (#1247)。

        成功時は候補をダイアログへ渡し、失敗/キャンセル終端では空候補で応答して
        「読み込み中…」プレースホルダを解除する (固着回避)。共有 WorkerManager 経由で
        他種 worker の終端も流れてくるため worker_id で照合し、いずれの終端でも
        ``_trans_candidates_inflight_id`` を確実に解放する。

        Args:
            event: WorkerManager が発行する終端イベント。
        """
        if event.worker_id != self._trans_candidates_inflight_id:
            return  # 別 worker / 言語切替済みの stale 終端は無視 (worker_id が最新を指す)
        from ..workers.terminal import WorkerOutcome
        from ..workers.translation_candidates_worker import TranslationCandidatesResult

        self._trans_candidates_inflight_id = None
        callback = self._trans_candidates_callback
        if callback is None:
            return
        result = event.result
        if event.outcome is WorkerOutcome.SUCCEEDED and isinstance(result, TranslationCandidatesResult):
            callback(result.candidates, result.preferred)
        else:
            # 失敗/キャンセル終端では候補が得られない。空候補で応答してダイアログの
            # 「読み込み中…」プレースホルダを解除し、固着させない (#1232 follow-up)。
            callback([], None)

    def _trigger_tag_metadata_fetch(self, tags_list: list[dict[str, Any]]) -> None:
        """翻訳/使用頻度/type を非同期解決する worker を起動する (#1046)。

        reader 未設定・画像未選択・タグ無しのときは何もしない。実行中 worker は
        常に1本に制限し (#1024 single-flight)、実行中の新要求は協調キャンセル +
        pending 上書きで最新だけを保持する (refinement と同型)。
        """
        if self._merged_reader is None:
            return
        manager = self._ensure_worker_manager()
        if self.current_image_id is None or not tags_list:
            # タグ無し画像への切替でも世代を進めて実行中の解決を打ち切り、
            # 旧画像向けの stale worker が走り続けないようにする (Codex P2)
            self._tag_metadata_generation += 1
            self._tag_metadata_pending = None
            self.annotation_display.set_tag_metadata_pending(False)
            if self._tag_metadata_inflight_id is not None:
                from ..workers.terminal import CancelReason

                manager.request_cancel_worker(
                    self._tag_metadata_inflight_id, reason=CancelReason.REFINEMENT_REPLACED
                )
            return

        self._tag_metadata_generation += 1
        # 解決が反映される (apply_tag_metadata) まで「翻訳を修正」の空翻訳フォールバックを
        # 保留する。読み込み中を「翻訳なし」と誤認させない (PR #1086 Codex P2)
        self.annotation_display.set_tag_metadata_pending(True)
        request = (self.current_image_id, list(tags_list), self._tag_metadata_generation)
        if self._tag_metadata_inflight_id is not None:
            from ..workers.terminal import CancelReason

            manager.request_cancel_worker(
                self._tag_metadata_inflight_id, reason=CancelReason.REFINEMENT_REPLACED
            )
            self._tag_metadata_pending = request  # 常に最新要求で上書き
            return
        self._start_tag_metadata_worker(request)

    def _start_tag_metadata_worker(self, request: tuple[int, list[dict[str, Any]], int]) -> None:
        """tag metadata worker を1本起動し in-flight として記録する (#1046)。"""
        if self._merged_reader is None:
            return
        manager = self._ensure_worker_manager()
        from ..workers.tag_metadata_worker import TagMetadataWorker

        image_id, tags_list, generation = request
        worker = TagMetadataWorker(
            self._merged_reader,
            image_id=image_id,
            tags_list=tags_list,
            generation=generation,
        )
        worker.finished.connect(self._on_tag_metadata_finished)
        worker_id = f"tag_metadata_{generation}"
        self._tag_metadata_inflight_id = worker_id
        manager.start_worker(worker_id, worker)

    @Slot(object)
    def _on_tag_metadata_terminal(self, event: "WorkerTerminalEvent") -> None:
        """tag metadata worker の終端で in-flight 枠を解放し pending を起動する (#1046)。"""
        if event.worker_id != self._tag_metadata_inflight_id:
            return
        self._tag_metadata_inflight_id = None
        pending = self._tag_metadata_pending
        self._tag_metadata_pending = None
        if pending is None:
            # 後続要求が無ければ「読み込み中」フラグを解除する。失敗/キャンセル終端では
            # apply_tag_metadata が呼ばれず、解除しないと「翻訳を修正」が読み込み中案内で
            # 固まり続ける (PR #1086 Codex P2)。成功終端では finished (キュー順で先着) →
            # apply_tag_metadata が解除済みのため冪等。
            self.annotation_display.set_tag_metadata_pending(False)
            return
        if pending[0] != self.current_image_id:
            return  # 画像切替済みの stale 要求は起動しない (フラグは新画像側の trigger が管理)
        # worker_terminal シグナル配送中に start_worker (QThread 生成/connect) を同期実行すると、
        # 旧 worker の teardown と競合してメインスレッドが恒久ブロックし得る (#1206 py-spy 実測)。
        # イベントループ 1 巡後に遅延起動し、シグナル配送コンテキストから切り離す。
        QTimer.singleShot(0, lambda: self._start_tag_metadata_worker_deferred(pending))

    def _start_tag_metadata_worker_deferred(self, request: tuple[int, list[dict[str, Any]], int]) -> None:
        """遅延起動された pending tag metadata 要求を、発火時点の状態で再検証して起動する (#1206)。

        terminal イベントから発火までの間に shutdown / 新 worker 起動 / 画像切替が
        起こり得るため、terminal ハンドラでの検証とは別に発火時点で再検証する。

        Args:
            request: (image_id, tags_list, generation) の解決要求。
        """
        if self._closing or self._tag_metadata_inflight_id is not None:
            return  # shutdown 済み、または新しい要求が既に起動済み → stale pending は破棄
        if request[0] != self.current_image_id:
            return
        self._start_tag_metadata_worker(request)

    def _on_tag_metadata_finished(self, result: "TagMetadataResult") -> None:
        """worker 完了: 最新世代かつ表示中画像と一致する結果のみ表示へ反映する (#1046)。"""
        if result.generation != self._tag_metadata_generation:
            return  # 後続の解決が既に始まっている → 古い結果は破棄
        if result.image_id != self.current_image_id:
            return  # 画像が既に切り替わった → 破棄 (レース対策)
        self._current_tag_types = dict(result.tag_types)
        self.annotation_display.apply_tag_metadata(
            result.translations,
            result.usage_counts,
            result.tag_types,
            resolved_tag_ids=result.resolved_tag_ids,
        )

    def _trigger_refinement_evaluation(self) -> None:
        """現在画像のタグを非同期 refinement 評価する (#931)。

        サービス未配線・画像未選択・タグ無しのときは何もしない。worker_id は世代で
        一意化し、完了時に image_id 照合で古い結果を破棄する (レース対策)。

        実行中 worker は常に1本に制限する (#1024 single-flight)。実行中に新しい要求が
        来たら旧 worker へ協調キャンセルを要求し (待機せず GUI をブロックしない)、
        最新要求だけを pending に保持して worker 終端時に起動する。タグ操作の連打で
        worker が無制限に積み上がり tag DB を取り合う渋滞を防ぐ。
        """
        service = self._refinement_service
        manager = self._refinement_worker_manager
        if service is None or manager is None:
            return
        if self.current_image_id is None or not self._current_tag_canonicals:
            return

        self._refinement_generation += 1
        request = (
            self.current_image_id,
            list(self._current_tag_canonicals),
            self._refinement_generation,
        )
        if self._refinement_inflight_id is not None:
            from ..workers.terminal import CancelReason

            manager.request_cancel_worker(
                self._refinement_inflight_id, reason=CancelReason.REFINEMENT_REPLACED
            )
            self._refinement_pending = request  # 常に最新要求で上書き
            return
        self._start_refinement_worker(request)

    def _start_refinement_worker(self, request: tuple[int, list[str], int]) -> None:
        """refinement worker を1本起動し in-flight として記録する (#1024)。

        Args:
            request: (image_id, tags, generation) の評価要求。
        """
        service = self._refinement_service
        manager = self._refinement_worker_manager
        if service is None or manager is None:
            return
        from ..workers.refinement_worker import RefinementWorker

        image_id, tags, generation = request
        worker = RefinementWorker(
            service,
            image_id=image_id,
            tags=tags,
            generation=generation,
        )
        worker.finished.connect(self._on_refinement_finished)
        worker_id = f"refinement_{generation}"
        self._refinement_inflight_id = worker_id
        manager.start_worker(worker_id, worker)

    @Slot(object)
    def _on_refinement_terminal(self, event: "WorkerTerminalEvent") -> None:
        """refinement worker の終端で in-flight 枠を解放し pending を起動する (#1024)。

        成功/キャンセル/エラーのどの終端でも枠を解放する。共有 WorkerManager 経由で
        他種 worker のイベントも流れてくるため worker_id で照合する。

        Args:
            event: WorkerManager が発行する終端イベント。
        """
        if event.worker_id != self._refinement_inflight_id:
            return
        self._refinement_inflight_id = None
        pending = self._refinement_pending
        self._refinement_pending = None
        if pending is None:
            return
        # 選択解除や無タグ画像への移動で要求が stale になっていたら起動しない (Codex P2)。
        # 別のタグあり画像へ移った場合は新しい trigger が pending を上書き済みで整合する。
        if pending[0] != self.current_image_id or not self._current_tag_canonicals:
            return
        # tag metadata と同様、シグナル配送中の同期 start_worker を避け遅延起動する (#1206)。
        QTimer.singleShot(0, lambda: self._start_refinement_worker_deferred(pending))

    def _start_refinement_worker_deferred(self, request: tuple[int, list[str], int]) -> None:
        """遅延起動された pending refinement 要求を、発火時点の状態で再検証して起動する (#1206)。

        Args:
            request: (image_id, tags, generation) の評価要求。
        """
        if self._closing or self._refinement_inflight_id is not None:
            return  # shutdown 済み、または新しい要求が既に起動済み → stale pending は破棄
        if request[0] != self.current_image_id or not self._current_tag_canonicals:
            return
        self._start_refinement_worker(request)

    @Slot(object)
    def _on_refinement_finished(self, result: "RefinementResult") -> None:
        """worker 完了: 最新世代かつ表示中画像と一致する結果のみ chip に反映する (#931)。

        image_id だけでは A→B→A の再選択で古い worker の結果が新しい結果を上書きしうるため、
        起動世代 (generation) も照合して superseded な結果を破棄する。
        """
        if result.generation != self._refinement_generation:
            return  # 後続の評価が既に始まっている → 古い結果は破棄
        if result.image_id != self.current_image_id:
            return  # 画像が既に切り替わった → 破棄 (レース対策)
        self.annotation_display.apply_refinements(
            result.recommendations, candidate_counts=result.candidate_counts
        )

    def shutdown(self) -> None:
        """実行中の refinement worker をキャンセルする (#931)。

        ウィジェット/ウィンドウ破棄時に呼び、QThread が widget より長生きして Qt teardown
        警告/クラッシュになるのを防ぐ。MainWindow.closeEvent から呼ばれる。

        pending を先にクリアし、キャンセルの terminal イベントが pending worker を
        起動してしまう再入を防ぐ (#1024)。_closing は既に予約済みの遅延起動
        (QTimer.singleShot) が shutdown 後に worker を再起動するのを防ぐ (#1206)。
        """
        self._closing = True
        self.annotation_review_widget.shutdown()
        self._user_db_poll_timer.stop()
        self._refinement_pending = None
        self._tag_metadata_pending = None
        manager = self._refinement_worker_manager
        if manager is not None:
            manager.cancel_all_workers()

    @Slot(str, str, bool)
    def _on_refinement_ignored(self, canonical: str, reason_code: str, this_image_only: bool) -> None:
        """chip の「無視」を選択スコープで永続化し、現在画像を再評価する (#931/#1053)。

        Args:
            canonical: 対象タグ。
            reason_code: 抑制する reason。
            this_image_only: True なら現在画像限定、False なら全画像 (従来挙動)。
        """
        service = self._refinement_service
        if service is None:
            return
        image_id = self.current_image_id if this_image_only else None
        service.ignore(canonical, reason_code, image_id=image_id)
        self._trigger_refinement_evaluation()

    def _populate_rejected_tags(self) -> None:
        """現在画像の soft-rejected タグを reject_reason 付きで反映する (Issue #792 / #1003)。

        ``get_rejected_tags`` の dict (``reject_reason`` を含む) をそのまま渡し、
        TagPanelWidget 側が無効化 (打ち消し線) / 除外・置換 (非表示) を DB 由来で
        再構築する。メモリ state に依存しないため別画像往復でも表示が保持される。
        """
        db_manager = getattr(self, "_db_manager", None)
        if db_manager is None or self.current_image_id is None:
            return
        rejected = db_manager.get_rejected_tags(self.current_image_id)
        self.annotation_display.set_rejected_tags(rejected)

    @Slot()
    def refresh_tag_metadata(self) -> None:
        """表示中画像のタグ付随メタデータ (翻訳/使用頻度/type) を tag DB から再取得する (#1205)。

        外部プロセス (CLI の翻訳追加等) の書き込みは reader からは読めるが (#1172)、
        再取得のトリガーが画像再選択しか無かった。手動ボタン・ウィンドウフォーカス復帰・
        user DB 変更検知の 3 経路が本メソッドへ合流する。single-flight (#1024/#1046) が
        実行中 worker の置換を処理するため多重実行にはならないが、トリガー連打の無駄な
        キャンセル/再起動を避けるため 1 秒未満の再入は無視する。
        """
        if self.current_image_id is None or not self._current_tags_list:
            return
        if self._refresh_rate_limiter.isValid() and self._refresh_rate_limiter.elapsed() < 1000:
            return
        self._refresh_rate_limiter.start()
        logger.debug(f"タグメタデータ再取得: image_id={self.current_image_id} (#1205)")
        # 外部書き込みが新しい言語キーの初回翻訳だった場合、available_languages (reader
        # 注入時の 1 回取得) に現れず selector から選べない (Codex P2)。言語一覧を再取得し、
        # 現在の選択を保ったまま selector を更新する (翻訳追加フローと同型、prefer なし)。
        if self._merged_reader is not None:
            languages = self._merged_reader.get_tag_languages()
            if languages != self._available_languages:
                self._available_languages = languages
                self.annotation_display.update_language_selector(self._available_languages)
        self._trigger_tag_metadata_fetch(self._current_tags_list)
        # 外部編集で翻訳/type が直っても refinement のキャッシュ済み ⚠ (翻訳品質 /
        # TYPE_MISMATCH) は残るため、GUI 内の翻訳修正フローと同様にキャッシュを破棄して
        # 再評価する (Codex P2)。
        if self._refinement_service is not None:
            self._refinement_service.clear_cache()
        self._trigger_refinement_evaluation()

    def _poll_user_db_change(self) -> None:
        """user_tags.sqlite の変更を mtime/size で軽量検知し、変化時に再取得する (#1205 case3)。

        2 秒間隔の os.stat 1 回のみ (DB 接続は張らない)。初回観測はベースライン記録に
        とどめ、再取得は署名が変化したときだけ行う。tag DB 未初期化・ファイル欠如は
        黙ってスキップする (次回 poll で再確認)。
        """
        from ...database.db_core import get_user_tag_db_path

        db_path = get_user_tag_db_path()
        if db_path is None:
            return
        try:
            stat = db_path.stat()
        except OSError:
            return
        signature = (stat.st_mtime_ns, stat.st_size)
        if self._user_db_signature is None:
            self._user_db_signature = signature
            return
        if signature != self._user_db_signature:
            self._user_db_signature = signature
            logger.debug("user_tags.sqlite の変更を検知: タグメタデータを再取得 (#1205)")
            # 外部プロセス (CLI) が新しい custom type を登録した可能性があるため、type 名
            # キャッシュを無効化して次回の type 編集ダイアログに反映させる (#1257 原因C)。
            if self._tag_management_service is not None:
                self._tag_management_service.invalidate_format_type_cache()
            self.refresh_tag_metadata()

    def _rebaseline_user_db_signature(self) -> None:
        """widget 自身の user DB 書き込み後、poll のベースライン署名を進める (#1225)。

        ``_poll_user_db_change`` は user_tags.sqlite の (mtime_ns, size) 変化を「外部
        (CLI) 書き込み」とみなして ``refresh_tag_metadata`` の重い worker 再起動カスケード
        (選択ごと 2〜3 秒) を誘発する。widget 自身の書き込み (主訳変更 / 翻訳追加 /
        type 補正) は ``_reload_current_image`` で表示へ即時反映済みなので、書き込み直後に
        ベースラインを現在のファイル署名へ進め、自分の書き込みを外部変更として誤検知させない。
        user_tags.sqlite は rollback-journal モード (image DB と違い WAL ではない) のため、
        commit 直後にファイル本体の mtime/size が確定し os.stat で新署名を観測できる。外部
        プロセスの後続書き込みは署名が再び変わるため、従来どおり次回 poll で検知される。
        """
        from ...database.db_core import get_user_tag_db_path

        db_path = get_user_tag_db_path()
        if db_path is None:
            return
        try:
            stat = db_path.stat()
        except OSError:
            return
        self._user_db_signature = (stat.st_mtime_ns, stat.st_size)

    def _on_reload_from_db_requested(self) -> None:
        """「DBから再読込」ボタン: 選択画像のキャッシュを無効化して DB から再取得する (Issue #1171)。

        CLI 等の外部プロセスが DB を書き換えても GUI のメモリキャッシュには自動反映
        されない (ADR 0067 §4: 手動リロード方針)。本操作は DatasetStateManager の
        ``invalidate_annotations`` で現在画像のアノテーションキャッシュを破棄し、即時
        DB 再取得 + ``current_image_data_changed`` 再発行で表示を最新化する。
        DSM 未接続時は従来の ``_reload_current_image`` (詳細ペイン単体再取得) に委譲する。
        """
        if self.current_image_id is None:
            return
        dsm = self._dataset_state_manager
        if dsm is not None:
            dsm.invalidate_annotations([self.current_image_id])
            return
        self._reload_current_image()

    def _reload_current_image(self) -> None:
        """編集後に現在画像のメタデータを再取得して表示を更新する (Issue #792)。

        DatasetStateManager が接続されている場合は ``refresh_image_annotations`` 経由で
        アノテーションのみ再取得し、キャッシュ (``_all_images``) も最新化する (#980)。
        これがないと検索フェーズで遅延ロードされたアノテーションが古いまま残り、別画像→
        同画像の再選択で編集前のタグが復活して「DB に反映されていない」ように見える回帰に
        なる。``stored_image_path`` 等のパスフィールドは保持するため、processed 解像度の
        プレビューが元画像へ切り替わることはない。DSM 未接続なら詳細ペイン単体で DB から
        再取得して表示だけ更新する。
        """
        if self.current_image_id is None:
            return
        self._force_tag_metadata_refresh = True
        self.annotations_changed.emit(self.current_image_id)
        dsm = self._dataset_state_manager
        if dsm is not None:
            # アノテーションのみ DB 再取得 + キャッシュ merge + current_image_data_changed 発行。
            # 接続済みの _on_image_data_received 経由で表示も更新される。
            dsm.refresh_image_annotations(self.current_image_id)
            return
        db_manager = getattr(self, "_db_manager", None)
        if db_manager is None:
            return
        metadata = db_manager.image_repo.get_image_metadata(self.current_image_id)
        if metadata:
            self._on_image_data_received(metadata)

    def _execute_tag_write(self, fn: Callable[[], Any], error_prefix: str) -> bool:
        """タグ書き込みを実行し、False 返却または例外時に save_failed を発行する (#1553)。"""
        try:
            result = fn()
        except Exception as e:
            msg = f"{error_prefix}: {e}"
            logger.opt(exception=True).error(msg)
            self.save_failed.emit(msg)
            return False
        if result is False:
            msg = f"{error_prefix}に失敗しました"
            logger.error(msg)
            self.save_failed.emit(msg)
            return False
        return True

    @Slot(str)
    def _on_tag_disable(self, tag: str) -> None:
        """タグ無効化 (not_needed) 要求を Manager に委譲し再描画する (Issue #1003)。"""
        if self.current_image_id is None:
            return
        image_id = self.current_image_id
        if self._execute_tag_write(
            lambda: self._db_manager.soft_reject_tag(image_id, tag, reason=REJECT_REASON_NOT_NEEDED),
            f"タグ無効化 ({tag})",
        ):
            self._reload_current_image()

    @Slot(str)
    def _on_tag_exclude(self, tag: str) -> None:
        """タグ除外 (incorrect) 要求を Manager に委譲し再描画する (Issue #1003)。"""
        if self.current_image_id is None:
            return
        image_id = self.current_image_id
        if self._execute_tag_write(
            lambda: self._db_manager.soft_reject_tag(image_id, tag, reason=REJECT_REASON_INCORRECT),
            f"タグ除外 ({tag})",
        ):
            self._reload_current_image()

    @Slot(str)
    def _on_tag_restore(self, tag: str) -> None:
        """タグ復活要求を Manager に委譲し再描画する。"""
        if self.current_image_id is None:
            return
        image_id = self.current_image_id
        if self._execute_tag_write(
            lambda: self._db_manager.restore_tag(image_id, tag),
            f"タグ復活 ({tag})",
        ):
            self._reload_current_image()

    @Slot(str)
    def _on_tag_add(self, tag: str) -> None:
        """手動タグ追加要求を Manager に委譲し再描画する。"""
        if self.current_image_id is None:
            return
        image_id = self.current_image_id
        if self._execute_tag_write(
            lambda: self._db_manager.add_manual_tag(image_id, tag),
            f"タグ追加 ({tag})",
        ):
            self._reload_current_image()

    @Slot(list)
    def _on_tags_exclude(self, canonicals: list[str]) -> None:
        """複数選択のバッチ除外 (incorrect) 要求を Manager に委譲し再描画する (#997 / #1003)。

        `_on_tag_exclude` の複数版。選択件数分の reload / refinement 再評価を避けるため、
        DB 書き込みをループしたあと `_reload_current_image` は1回だけ呼ぶ。
        """
        if self.current_image_id is None:
            return
        image_id = self.current_image_id
        any_succeeded = False
        for tag in canonicals:
            if self._execute_tag_write(
                partial(
                    self._db_manager.soft_reject_tag,
                    image_id,
                    tag,
                    reason=REJECT_REASON_INCORRECT,
                ),
                f"タグ除外 ({tag})",
            ):
                any_succeeded = True
        if any_succeeded:
            self._reload_current_image()

    @Slot(list, list)
    def _on_tags_toggle(self, to_disable: list[str], to_restore: list[str]) -> None:
        """バッチ「無効化⇄復活」要求を Manager に委譲し再描画する (#997 / #1003)。

        選択中の各タグを個別に現在状態の反転にするため、混在選択では disable/restore が
        両方発生し得る。無効化側は reason='not_needed'。両方の DB 書き込みをループした
        あと `_reload_current_image` は1回だけ呼ぶ (2 Signal に分けて別々に reload すると
        2回走ってしまう、Codex #1001 P2)。
        """
        if self.current_image_id is None:
            return
        image_id = self.current_image_id
        any_succeeded = False
        for tag in to_disable:
            if self._execute_tag_write(
                partial(
                    self._db_manager.soft_reject_tag,
                    image_id,
                    tag,
                    reason=REJECT_REASON_NOT_NEEDED,
                ),
                f"タグ無効化 ({tag})",
            ):
                any_succeeded = True
        for tag in to_restore:
            if self._execute_tag_write(
                partial(self._db_manager.restore_tag, image_id, tag),
                f"タグ復活 ({tag})",
            ):
                any_succeeded = True
        if any_succeeded:
            self._reload_current_image()

    @Slot(str, str)
    def _on_tag_replace(self, from_tag: str, to_tag: str) -> None:
        """refinement 修正候補の適用 (タグ置換) を Manager に委譲し再描画する (#1007)。

        置換元タグは reject_reason='replaced' で非表示になり、置換先タグが手動タグとして
        採用される (既存の ``replace_tag_for_images_batch`` 経路を再利用、Issue #1003)。
        reload は1回だけ呼び、reload 経由で refinement も再評価される。
        """
        if self.current_image_id is None:
            return
        image_id = self.current_image_id
        if self._execute_tag_write(
            lambda: self._db_manager.replace_tag(image_id, from_tag, to_tag),
            f"タグ置換 ({from_tag} -> {to_tag})",
        ):
            self._reload_current_image()

    @Slot(str)
    def _on_tag_move_to_caption(self, tag: str) -> None:
        """タグ文字列を caption に追記し、元タグを除外 soft-reject する (#1240)。"""
        if self.current_image_id is None or self._image_db_write_service is None:
            return
        moved_tag = tag.strip()
        if not moved_tag:
            return
        current_caption = self.annotation_display.current_data.caption.strip()
        new_caption = f"{current_caption}, {moved_tag}" if current_caption else moved_tag
        # 手動保存専用の経路を使い、同じ文章の reject 済み手動行があれば復元して採用する (#1698)。
        if not self._image_db_write_service.save_manual_caption(self.current_image_id, new_caption):
            logger.warning(
                f"タグのキャプション移動をスキップ: caption 保存に失敗 image_id={self.current_image_id}, tag='{tag}'"
            )
            return
        self._db_manager.soft_reject_tag(self.current_image_id, moved_tag, reason=REJECT_REASON_INCORRECT)
        self._reload_current_image()

    @Slot(str, str, str)
    def _on_translation_add(self, canonical: str, language: str, translation: str) -> None:
        """翻訳追加要求を user DB へ dispatch し再表示する (#989)。

        canonical を tag_id へ解決して user DB overlay へ翻訳を書き込む。保存先は image DB
        系と独立 (canonical 主キー・画像 ID 非依存)。書き込み後は ``_reload_current_image``
        で現在画像を再描画する。再描画は merged_reader から翻訳を都度引き直すため新しい翻訳が
        反映される。``set_merged_reader`` は呼ばない: 言語セレクタを再初期化して english に
        戻してしまい、非英語表示中に追加した翻訳が canonical 表示へ巻き戻る (Codex #995 P2)。
        現在の言語選択を保ったまま新翻訳を表示する。
        """
        service = self._tag_management_service
        if service is None:
            return
        tag_id = service.resolve_tag_id(canonical)
        if tag_id is None:
            logger.warning(f"翻訳追加をスキップ (tag_id 未解決): canonical='{canonical}'")
            return
        service.add_translation(tag_id, language, translation)
        # widget 自身の user DB 書き込みを poll が外部変更と誤検知してカスケードするのを防ぐ (#1225)
        self._rebaseline_user_db_signature()
        # 翻訳修正 (#1054) 後に stale な翻訳品質 ⚠ が残らないよう、編集した 1 タグ分の
        # refinement キャッシュだけを無効化する。recommend_for_tags は (tag, format) 単位で
        # キャッシュするため、reload だけでは旧リコメンドが再表示され続ける。全消去 (#1257
        # 原因A) は他タグまで再評価を誘発するため canonical スコープに絞る。
        if self._refinement_service is not None:
            self._refinement_service.invalidate_tag(canonical)
        # 新しい言語キー ("en" 等) の初回追加は available_languages (reader 注入時の
        # 1回取得) に含まれず、reload しても selector に現れない (Codex P2)。言語一覧を
        # 再取得し、現在の選択を保ったまま selector を更新する (english への巻き戻りを
        # 起こす set_merged_reader は呼ばない、Codex #995 P2 と両立)。
        if language not in self._available_languages:
            if self._merged_reader is not None:
                self._available_languages = self._merged_reader.get_tag_languages()
            if language not in self._available_languages:
                self._available_languages = [*self._available_languages, language]
        # 原文 (english) 表示中なら保存言語へ切り替え、登録結果を即時可視化する
        # (原文モードは翻訳を表示しないため。非英語表示中は選択を保つ。Codex P2)
        self.annotation_display.update_language_selector(self._available_languages, prefer=language)
        self._reload_current_image()

    @Slot(str, str, str)
    def _on_translation_preferred(self, canonical: str, language: str, translation: str) -> None:
        """主訳 (優先翻訳) 変更要求を user DB へ dispatch し再表示する (#1084)。

        canonical→tag_id 解決と主訳の永続化は TagManagementService が担う。書き込み後は
        当該言語へ切り替えて (`update_language_selector`) から現在画像を再取得し、
        TagMetadataWorker の畳み込みが新しい主訳を優先して chip へ反映する。保存先は
        image DB 系と独立 (canonical 主キー・画像 ID 非依存)。
        """
        service = self._tag_management_service
        if service is None:
            return
        if not service.set_preferred_translation(canonical, language, translation):
            logger.warning(f"主訳変更をスキップ (tag_id 未解決): canonical='{canonical}'")
            return
        # widget 自身の user DB 書き込みを poll が外部変更と誤検知してカスケードするのを防ぐ (#1225)
        self._rebaseline_user_db_signature()
        # 主訳変更で翻訳品質 (誤翻訳等) の refinement 判定が変わり得るため、stale な ⚠ を
        # 残さないよう、編集した 1 タグ分の refinement キャッシュだけを無効化する (#1229 Codex P2)。
        # 以前は poll 経由の refresh_tag_metadata がこの無効化を担っていたが、#1225 の再ベースライン
        # で poll が抑止されたため、翻訳追加 / type 補正パスと同様にこのパスでも明示的に無効化する。
        # 全消去 (#1257 原因A) は避け canonical スコープに絞る。再評価は _reload_current_image →
        # _on_image_data_received → _trigger_refinement_evaluation 経由で走る。
        if self._refinement_service is not None:
            self._refinement_service.invalidate_tag(canonical)
        # 翻訳追加パスと同様に、保存言語がセレクタ候補へ出せる状態にしてから切り替える
        # (Codex P2)。"english" は原文表示の sentinel なので同値扱いから除外する:
        # legacy キーが "english" しか無い場合に "en" を alias fallback で原文へ寄せると、
        # 主訳変更後も原文表示のままで「何も起きない」ように見える。ja↔japanese のような
        # 非 sentinel の同値キーが既にあれば追加しない (重複項目を作らない)。
        non_sentinel_aliases = set(language_alias_keys(language)) - {"english"}
        if not (non_sentinel_aliases & set(self._available_languages)):
            if self._merged_reader is not None:
                self._available_languages = self._merged_reader.get_tag_languages()
            if not (non_sentinel_aliases & set(self._available_languages)):
                self._available_languages = [*self._available_languages, language]
        # 主訳を変えた言語を表示中にして変更を即時可視化する。非英語表示中でも
        # 編集した言語へ強制的に切り替える (Codex P2: 切り替えないと変更が見えない)。
        self.annotation_display.update_language_selector(
            self._available_languages, prefer=language, force_prefer=True
        )
        self._reload_current_image()

    @Slot(str, str, str)
    def _on_translation_delete(self, canonical: str, language: str, translation: str) -> None:
        """誤登録翻訳の削除要求を user DB へ dispatch し再表示する (#1237)。

        canonical を tag_id へ解決して user DB overlay から翻訳 patch 行を削除する。
        削除は確認済み (TagPanelWidget 側で `QMessageBox.question` 済み) の破壊的操作。
        保存先は image DB 系と独立 (canonical 主キー・画像 ID 非依存)。

        `delete_translation` は user overlay に無い行 (base DB 由来、または未登録)
        に対して `False` を返し何も変更しない。base DB 由来の訳はこの経路では削除
        できないため、確認済みで実行しても無言で何も起きないと「削除したのに戻る」ように
        見える (code-reviewer 指摘)。`False` のときは書き込み系の後処理 (再ベースライン/
        キャッシュ無効化/reload) を一切行わず、`show_information` で代替手段
        (`translation_suppress_requested`) を案内する。
        """
        service = self._tag_management_service
        if service is None:
            return
        tag_id = service.resolve_tag_id(canonical)
        if tag_id is None:
            logger.warning(f"翻訳削除をスキップ (tag_id 未解決): canonical='{canonical}'")
            return
        if not service.delete_translation(tag_id, language, translation):
            logger.info(
                "翻訳削除は no-op (user overlay に無し、元データベース由来の可能性): "
                "canonical='{}', language={}",
                canonical,
                language,
            )
            show_information(
                self,
                "この翻訳は削除できません",
                f"'{canonical}' ({language}) の翻訳 '{translation}' は元データベース由来のため"
                "削除できません。\n表示から隠すには、翻訳を修正ダイアログの"
                "「表示から隠す (抑制)」を使ってください。",
            )
            return
        # widget 自身の user DB 書き込みを poll が外部変更と誤検知してカスケードするのを防ぐ (#1225)
        self._rebaseline_user_db_signature()
        # 削除で翻訳品質 (missing 等) の refinement 判定が変わり得るため、stale な表示が
        # 残らないよう、編集した 1 タグ分の refinement キャッシュだけを無効化する
        # (翻訳追加/主訳変更パスと同方針、#1257 原因A で全消去から canonical スコープへ)。
        if self._refinement_service is not None:
            self._refinement_service.invalidate_tag(canonical)
        # 当該言語の翻訳が全て消えて available_languages から落ちている可能性があるため
        # 再取得する。選択中の言語は変えない (prefer 未指定で現在の選択を保つ)。
        if self._merged_reader is not None:
            self._available_languages = self._merged_reader.get_tag_languages()
        self.annotation_display.update_language_selector(self._available_languages)
        self._reload_current_image()

    @Slot(str, str, str)
    def _on_translation_suppress(self, canonical: str, language: str, translation: str) -> None:
        """base DB 由来の誤訳を merged 表示から隠す抑制要求を dispatch する (#1237)。

        canonical を tag_id へ解決して tombstone を書き込む (base DB 自体は変更しない)。
        抑制は確認済み (TagPanelWidget 側で `QMessageBox.question` 済み) の破壊的操作。
        `delete_translation` が `False` を返す base DB 由来の誤訳を隠す代替手段として使う。
        書き込み後は翻訳削除/追加と同じ後処理 (再ベースライン + refinement キャッシュ
        無効化 + 言語一覧再取得 + reload) を行う。
        """
        service = self._tag_management_service
        if service is None:
            return
        tag_id = service.resolve_tag_id(canonical)
        if tag_id is None:
            logger.warning(f"翻訳抑制をスキップ (tag_id 未解決): canonical='{canonical}'")
            return
        service.suppress_translation(tag_id, language, translation)
        # widget 自身の user DB 書き込みを poll が外部変更と誤検知してカスケードするのを防ぐ (#1225)
        self._rebaseline_user_db_signature()
        # 抑制で翻訳品質 (missing 等) の refinement 判定が変わり得るため、stale な表示が
        # 残らないよう、編集した 1 タグ分の refinement キャッシュだけを無効化する
        # (翻訳削除/追加と同方針、#1257 原因A で全消去から canonical スコープへ)。
        if self._refinement_service is not None:
            self._refinement_service.invalidate_tag(canonical)
        # 当該言語の翻訳が merged 表示から全て消えて available_languages から落ちている
        # 可能性があるため再取得する。選択中の言語は変えない (prefer 未指定で選択を保つ)。
        if self._merged_reader is not None:
            self._available_languages = self._merged_reader.get_tag_languages()
        self.annotation_display.update_language_selector(self._available_languages)
        self._reload_current_image()

    @Slot(str, str)
    def _on_tag_metadata_edit(self, canonical: str, type_name: str) -> None:
        """タグ種別 (type) 補正要求を user DB へ dispatch し再評価する (#989)。

        canonical を tag_id へ解決して user DB overlay の type を補正する。補正後は
        refinement キャッシュを無効化してから再評価し、TYPE_MISMATCH 警告が解消される
        ようにする。キャッシュを消さないと RefinementService が旧リコメンドを返し続け、
        補正後も警告が残る (Codex #995 P2、tag_management_widget の type 更新フローと整合)。
        """
        service = self._tag_management_service
        if service is None:
            return
        tag_id = service.resolve_tag_id(canonical)
        if tag_id is None:
            logger.warning(f"type 補正をスキップ (tag_id 未解決): canonical='{canonical}'")
            return
        service.update_single_tag_type(tag_id, type_name)
        # widget 自身の user DB 書き込みを poll が外部変更と誤検知してカスケードするのを防ぐ (#1225)
        self._rebaseline_user_db_signature()
        # type 補正で TYPE_MISMATCH 判定が変わるため、編集した 1 タグ分の refinement キャッシュ
        # だけを無効化する (全消去 #1257 原因A を避け canonical スコープに絞る)。
        if self._refinement_service is not None:
            self._refinement_service.invalidate_tag(canonical)
        self._reload_current_image()
        self._trigger_refinement_evaluation()

    def connect_to_dataset_state_manager(self, state_manager: "DatasetStateManager") -> None:
        """DatasetStateManagerの選択画像メタデータシグナルに接続する。

        接続経路の詳細をログに記録し、問題診断を可能にする。
        connect()の戻り値を検証し、接続失敗を検出する。

        Args:
            state_manager: DatasetStateManagerインスタンス
        """
        logger.debug(
            f"connect_to_dataset_state_manager() 呼び出し開始 - "
            f"widget instance: {id(self)}, state_manager: {id(state_manager)}"
        )

        if not state_manager:
            logger.error("DatasetStateManager is None - 接続中止")
            return

        self._dataset_state_manager = state_manager

        # シグナル接続（戻り値を確認）
        connection = state_manager.current_image_data_changed.connect(self._on_image_data_received)
        connection_valid = bool(connection)

        logger.debug(f"connect()戻り値: valid={connection_valid}, type={type(connection)}")

        if not connection_valid:
            logger.error("Qt接続失敗 - connect()が無効なConnectionを返しました")
            return

        # シグナル配線の完了は接続時1回だけ INFO で残す (logging.md)
        logger.info(f"current_image_data_changed シグナル接続完了 - from {id(state_manager)} to {id(self)}")

    @Slot(dict)
    def _on_image_data_received(self, image_data: dict[str, Any]) -> None:
        """
        DatasetStateManagerからの画像データ受信ハンドラ。

        Args:
            image_data: 画像メタデータ辞書

        処理:
        1. 空データチェック（選択解除時）
        2. ImageDetails構造体への変換
        3. UI更新処理の実行

        Notes:
            - DatasetStateManager.current_image_data_changedが正規経路
            - ImageDetails dataclass による型安全な処理
        """
        if not image_data:
            logger.debug("SelectedImageDetailsWidget: 空データ受信 - 表示をクリア")
            self._clear_display()
            return

        prev_image_id = self.current_image_id
        prev_tags_list = list(self._current_tags_list)
        image_id = image_data.get("id")
        same_image = image_id is not None and image_id == prev_image_id
        if not same_image:
            self._current_tag_types = {}
        self.current_image_id = image_id
        self.annotation_review_widget.set_image(image_id)
        logger.debug(
            f"SelectedImageDetailsWidget(instance={id(self)}): current_image_data_changed シグナル受信 - image_id: {image_id}"
        )

        force_tag_refresh = self._force_tag_metadata_refresh
        self._force_tag_metadata_refresh = False
        new_tags_list = list(image_data.get("tags", []))
        tags_unchanged = same_image and new_tags_list == prev_tags_list and not force_tag_refresh
        details = self._build_image_details_from_metadata(image_data)
        if tags_unchanged and details.annotation_data is not None and self._current_tag_types:
            details.annotation_data.tag_types = dict(self._current_tag_types)
        self._update_details_display(details)
        self._populate_rejected_tags()
        if not same_image:
            self.refresh_related_images()
            self.refresh_dataset_usage()
            self.refresh_image_origins()
            self._update_generation_metadata(image_id, image_data)
        # 翻訳/使用頻度/type を background で解決し、完了時に反映する (#1046)
        self._current_tags_list = new_tags_list
        # refinement 評価 (#931): 表示中タグの canonical を集めて非同期評価する。
        self._current_tag_canonicals = [
            t["tag"] for t in new_tags_list if isinstance(t, dict) and t.get("tag")
        ]
        # 同一画像の rating/score 編集などタグが不変の更新では、重い tag DB / refinement
        # worker の再起動をスキップする (#1543)。
        if not tags_unchanged:
            self._trigger_tag_metadata_fetch(self._current_tags_list)
            self._trigger_refinement_evaluation()

    def set_generation_metadata(self, metadata: Any, sources: Any = None) -> None:
        """生成メタデータを詳細ウィジェットに直接設定する (Issue #1483)。"""
        self.generation_metadata_widget.set_generation_metadata(metadata, sources)

    def _update_generation_metadata(
        self, image_id: int | None, image_data: dict[str, Any] | None = None
    ) -> None:
        """現在選択中の画像の生成メタデータを取得して表示を更新する (Issue #1483)。"""
        if image_data and "generation_metadata" in image_data:
            self.generation_metadata_widget.set_generation_metadata(
                image_data.get("generation_metadata"),
                image_data.get("generation_metadata_sources"),
            )
            return

        db_manager = getattr(self, "_db_manager", None)
        if db_manager is None or image_id is None:
            self.generation_metadata_widget.clear_display()
            return

        get_meta = getattr(db_manager, "get_generation_metadata", None)
        if not callable(get_meta):
            self.generation_metadata_widget.clear_display()
            return

        try:
            gen_meta = get_meta(image_id)
        except Exception as e:
            logger.warning(f"生成メタデータの取得に失敗: image_id={image_id}, error={e}")
            self.generation_metadata_widget.clear_display()
            return

        if not self._is_valid_generation_metadata(gen_meta):
            self.generation_metadata_widget.clear_display()
            return

        sources: list[Any] | None = None
        get_sources = getattr(db_manager, "get_generation_metadata_sources", None)
        if callable(get_sources):
            try:
                raw_sources = get_sources(image_id)
                if isinstance(raw_sources, list | tuple):
                    sources = list(raw_sources)
            except Exception as e:
                logger.debug(f"生成メタデータ原データの取得をスキップ: image_id={image_id}, error={e}")

        self.generation_metadata_widget.set_generation_metadata(gen_meta, sources)

    @staticmethod
    def _is_valid_generation_metadata(gen_meta: Any) -> bool:
        """ORM / Domain / dict の有効な生成メタデータかを検証する (未設定 Mock を除外)。"""
        if gen_meta is None:
            return False
        if isinstance(gen_meta, dict):
            return True
        status = getattr(gen_meta, "status", None)
        if isinstance(status, str):
            return True
        status_val = getattr(status, "value", None)
        return isinstance(status_val, str)

    def _build_image_details_from_metadata(self, metadata: dict[str, Any]) -> ImageDetails:
        """
        メタデータ辞書からImageDetails構造体を構築

        Args:
            metadata: データベースから取得した画像メタデータ辞書
                     metadata["annotations"]["tags"] = list[dict] 形式

        Returns:
            ImageDetails: 型安全な画像詳細情報構造体

        処理:
        1. 必須フィールドの抽出と型変換
        2. オプショナルフィールドのNone安全な処理
        3. Repository層で変換済みのアノテーション情報を使用
        4. AnnotationData構造体の構築
        5. ImageDetails構造体の組み立て

        型安全性:
        - 全フィールドの型チェック
        - デフォルト値の適用
        - None値の適切な処理
        """
        # 基本情報
        image_id = metadata.get("id")
        file_path_str = self._get_display_file_path(metadata)
        file_name = Path(file_path_str).name if file_path_str else ""

        # オリジナル画像の解像度 (Image テーブル = original。登録時にリサイズ/変換されるため
        # ここでは必ずオリジナル値を表示する。Issue #813)
        width = metadata.get("width", 0)
        height = metadata.get("height", 0)
        image_size = f"{width} × {height} px" if width and height else ""
        aspect_ratio = self._format_aspect_ratio(width, height)
        original_extension = self._format_original_extension(metadata)
        alpha_text = self._format_alpha(metadata)

        file_size = self._get_file_size_bytes(metadata, image_id)
        if file_size is not None and file_size > 0:
            size_kb = file_size / 1024
            file_size_str = f"{size_kb / 1024:.2f} MB" if size_kb >= 1024 else f"{size_kb:.2f} KB"
        else:
            file_size_str = ""

        created_at = metadata.get("created_at")
        created_date = format_datetime_for_display(created_at) if created_at else ""

        # Rating / Score（Issue #4: Repository側で整形済みの値を使用）
        rating_value = metadata.get("rating_value", "")
        score_value = metadata.get("score_value", 0)
        # Issue #825: AI/手動を分離した値 (スコアカードの AI セクションは純粋 AI 値、
        # 人間セクションは手動値のみを表示する)。
        ai_rating_value = metadata.get("ai_rating_value", "")
        manual_rating_value = metadata.get("manual_rating_value", "")
        ai_score_value = metadata.get("ai_score_value")
        manual_score_value = metadata.get("manual_score_value")

        # アノテーション情報（Repository層で変換済み・直接キーアクセス）
        # Repository層は metadata に直接 tags, captions などのキーを追加
        # ADR 0068 (改訂): Tag.tag は保存時に danbooru canonical へ焼き込み済みのため
        # 表示は verbatim で行う (表示時の変換コストを排除)。
        tags_list = metadata.get("tags", [])
        caption_text = metadata.get("caption_text", "")
        tags_text = metadata.get("tags_text", "")

        # ADR 0028: canonical scorer の score_labels を AnnotationData に渡す
        score_labels_list = metadata.get("score_labels", [])
        # Issue #334: model 別 rating record を詳細表示へ渡す
        ratings_list = metadata.get("ratings", [])
        # ADR 0029: 統一品質 tier (derived view) を AnnotationData に渡す
        quality_summary = metadata.get("quality_summary", {})

        # 翻訳・使用頻度・type は TagMetadataWorker が background で解決する (#1046)。
        # まず原文のみで即時表示し、worker 完了時に apply_tag_metadata で反映する
        # (メインスレッドで tag DB を待たない。2段階描画)
        tag_translations: dict[int, dict[str, str]] = {}
        tag_usage_counts: dict[int, dict[str, int]] = {}
        tag_types: dict[str, str] = {}

        annotation_data = AnnotationData(
            tags=tags_list,  # ← list[dict] をそのまま渡す
            caption=caption_text,
            captions=metadata.get("captions", []),
            aesthetic_score=score_value,
            overall_score=0,  # Rating値は文字列なのでoverall_scoreには使用しない
            score_labels=score_labels_list,
            ratings=ratings_list,
            quality_summary=quality_summary,
            tag_translations=tag_translations,
            available_languages=self._available_languages,
            tag_usage_counts=tag_usage_counts,
            tag_types=tag_types,
        )

        details = ImageDetails(
            image_id=image_id,
            file_name=file_name,
            file_path=file_path_str,
            image_size=image_size,
            file_size=file_size_str,
            created_date=created_date,
            rating_value=rating_value,
            score_value=score_value,
            ai_rating_value=ai_rating_value,
            manual_rating_value=manual_rating_value,
            ai_score_value=ai_score_value,
            manual_score_value=manual_score_value,
            caption=caption_text,
            tags=tags_text,
            original_extension=original_extension,
            aspect_ratio=aspect_ratio,
            alpha_text=alpha_text,
            phash=str(metadata.get("phash") or ""),
            annotation_data=annotation_data,
        )

        logger.debug(
            f"Built ImageDetails: id={details.image_id}, tags={len(annotation_data.tags)}, "
            f"caption_len={len(caption_text)}"
        )

        return details

    @staticmethod
    def _format_aspect_ratio(width: Any, height: Any) -> str:
        """オリジナル解像度から既約アスペクト比 (例 "16:9") を返す (Issue #813)。"""
        try:
            w = int(width)
            h = int(height)
        except (TypeError, ValueError):
            return ""
        if w <= 0 or h <= 0:
            return ""
        from math import gcd

        g = gcd(w, h)
        return f"{w // g}:{h // g}"

    @staticmethod
    def _format_original_extension(metadata: dict[str, Any]) -> str:
        """オリジナル画像の拡張子表示 (Image.extension / format 由来、Issue #813)。"""
        ext = metadata.get("extension")
        if isinstance(ext, str) and ext.strip():
            normalized = ext.strip()
            return normalized if normalized.startswith(".") else f".{normalized}"
        fmt = metadata.get("format")
        if isinstance(fmt, str) and fmt.strip():
            return fmt.strip().upper()
        return ""

    @staticmethod
    def _format_alpha(metadata: dict[str, Any]) -> str:
        """アルファチャンネル有無の表示 (Image.has_alpha / mode 由来、Issue #813)。"""
        has_alpha = metadata.get("has_alpha")
        mode = metadata.get("mode")
        mode_text = f" ({mode})" if isinstance(mode, str) and mode.strip() else ""
        if has_alpha is True:
            return f"あり{mode_text or ' (RGBA)'}"
        if has_alpha is False:
            return f"なし{mode_text or ' (RGB)'}"
        return "不明"

    @staticmethod
    def _get_display_file_path(metadata: dict[str, Any]) -> str:
        """表示用ファイルパスを metadata から取得する。

        DatasetStateManager の正規キーは stored_image_path。file_path は旧経路との
        互換 fallback として扱う。
        """
        stored_path = metadata.get("stored_image_path")
        if stored_path:
            return str(stored_path).replace("\\", "/")

        file_path = metadata.get("file_path")
        if file_path:
            logger.debug(
                "metadata に stored_image_path が無いため file_path を使用: "
                f"image_id={metadata.get('id')}, file_path={file_path}"
            )
            return str(file_path).replace("\\", "/")

        logger.debug(
            "metadata に表示可能な画像パスがありません: "
            f"image_id={metadata.get('id')}, keys={list(metadata.keys())}"
        )
        return ""

    @staticmethod
    def _get_file_size_bytes(metadata: dict[str, Any], image_id: Any) -> int | None:
        """metadata または stored_image_path の実ファイルからファイルサイズを取得する。"""
        raw_file_size = metadata.get("file_size")
        if isinstance(raw_file_size, int | float) and raw_file_size > 0:
            return int(raw_file_size)

        stored_path = metadata.get("stored_image_path")
        if not stored_path:
            logger.debug(
                "file_size 補完不可: stored_image_path がありません: "
                f"image_id={image_id}, keys={list(metadata.keys())}"
            )
            return None

        try:
            from ...database.db_core import resolve_stored_path

            resolved_path = resolve_stored_path(str(stored_path))
            if resolved_path.exists():
                size = resolved_path.stat().st_size
                metadata["file_size"] = size
                return size
            logger.debug(
                f"file_size 補完不可: ファイルが存在しません: image_id={image_id}, path={resolved_path}"
            )
        except OSError as e:
            logger.debug(
                f"file_size 補完不可: stat 失敗: image_id={image_id}, path={stored_path}, error={e}"
            )

        return None

    def update_target_scope(self, count: int, image_id: int | None = None) -> None:
        """詳細ペインの対象範囲ラベルを更新する (#1553)。"""
        if self._target_scope_label is None:
            return
        if count <= 0:
            self._target_scope_label.setText("対象: 未選択")
        elif count == 1:
            target_id = image_id if image_id is not None else self.current_image_id
            if target_id is not None:
                self._target_scope_label.setText(f"対象: 画像 #{target_id} (1枚)")
            else:
                self._target_scope_label.setText("対象: 未選択")
        else:
            self._target_scope_label.setText(f"対象: 選択中 {count}枚")

    def _update_details_display(self, details: ImageDetails) -> None:
        """
        ImageDetails構造体に基づいてUI表示を更新

        Args:
            details: 表示する画像詳細情報

        UI更新対象:
        - labelFileNameValue: ファイル名
        - labelImageSizeValue: 解像度（幅x高さ）
        - labelFileSizeValue: ファイルサイズ（KB/MB）
        - labelCreatedDateValue: 登録日時
        - comboBoxRating: Rating選択
        - sliderScore: Score調整
        - annotationDataDisplay: タグ・キャプション
        """
        self.current_details = details
        self.current_image_id = details.image_id
        self.update_target_scope(1 if details.image_id is not None else 0, details.image_id)

        # ファイル名
        file_name = details.file_name if details.file_name else "-"
        self.ui.labelFileNameValue.setText(file_name)

        # 解像度
        resolution_text = details.image_size if details.image_size else "-"
        self.ui.labelImageSizeValue.setText(resolution_text)

        # ファイルサイズ (already formatted as string)
        size_text = details.file_size if details.file_size else "-"
        self.ui.labelFileSizeValue.setText(size_text)

        # 作成日時
        created_date_text = details.created_date if details.created_date else "-"
        self.ui.labelCreatedDateValue.setText(created_date_text)

        # オリジナル画像メタ (Issue #813)
        self.labelExtensionValue.setText(details.original_extension or "-")
        self.labelAspectValue.setText(details.aspect_ratio or "-")
        self.labelAlphaValue.setText(details.alpha_text or "-")
        self.labelImageIdValue.setText(str(details.image_id) if details.image_id is not None else "-")
        self.labelPhashValue.setText(details.phash or "-")

        # Rating / Score
        self._update_rating_score_display(details)

        # タグ/キャプション（プレーン表示用）
        tags_text = details.tags if details.tags else "-"
        if self.ui.tabWidgetDetails.indexOf(self.ui.tabTags) != -1:
            self.ui.labelTagsContent.setText(tags_text)

        caption_text = details.caption if details.caption else ""
        if self.ui.tabWidgetDetails.indexOf(self.ui.tabCaptions) != -1:
            self.ui.textEditCaptionsContent.setPlainText(caption_text)

        # アノテーションデータ（リッチ表示用）
        # image_id を渡し、同一画像の reject reload では ✕ の非表示状態を保持する
        # (別画像へ切り替えたときだけ表示状態がリセットされる。PR #992 Codex P2)。
        if details.annotation_data:
            self.annotation_display.update_data(details.annotation_data, image_id=details.image_id)
        if self._inline_caption_editor is not None:
            captions = details.annotation_data.captions if details.annotation_data else []
            self._inline_caption_editor.set_image(details.image_id, captions)

        logger.debug(f"SelectedImageDetailsWidget表示更新完了: image_id={details.image_id}")
        if self._copy_details_button:
            self._copy_details_button.setEnabled(True)
        if self._reload_from_db_button:
            self._reload_from_db_button.setEnabled(True)
        # 翻訳再取得ボタンは言語バーへ移設済み (#1210)。有効化も委譲する。
        self.annotation_display.set_translation_refresh_enabled(True)
        self.image_details_loaded.emit(details)

    def _update_rating_score_display(self, details: ImageDetails) -> None:
        """
        Rating/Scoreの表示更新（RatingScoreEditWidget使用）

        Args:
            details: 画像詳細情報

        処理:
        1. RatingScoreEditWidgetのデータ更新

        Notes:
            - モックアップパターン: RatingScoreEditWidgetで編集可能
            - score_value: DB値（0.0-10.0）をそのまま渡す
        """
        # RatingScoreEditWidgetにデータを設定 (Issue #825)。
        # AI セクション (read-only) は純粋な AI 値 (ai_rating_value / ai_score_value) を、
        # 人間セクション (手動編集) は手動値 (manual_rating_value / manual_score_value) を表示する。
        # 手動値が無ければ未設定 (rating は "----"、score は "--") で表示し、AI 値とは独立させる。
        self._rating_score_widget.populate_from_image_data(
            {
                "id": details.image_id,
                "rating": details.manual_rating_value or "----",
                "score_value": details.manual_score_value,
                "ai_rating": details.ai_rating_value or "----",
                "ai_score_value": details.ai_score_value,
            }
        )

        logger.debug(
            f"Rating/Score updated: manual_rating={details.manual_rating_value!r}, "
            f"manual_score={details.manual_score_value}, ai_rating={details.ai_rating_value!r}, "
            f"ai_score={details.ai_score_value}"
        )

    def _clear_display(self) -> None:
        """
        表示内容をクリア（未選択状態）

        処理:
        1. 内部状態のリセット
        2. 全UI要素を初期状態に戻す

        UI初期化対象:
        - labelFileNameValue: "-"
        - labelImageSizeValue: "-"
        - labelFileSizeValue: "-"
        - labelCreatedDateValue: "-"
        - RatingScoreEditWidget: クリア
        - annotationDataDisplay: クリア
        """
        self.current_details = None
        self.current_image_id = None
        self.update_target_scope(0)
        self._current_tags_list = []
        self._current_tag_types = {}
        self._current_tag_canonicals = []
        self.annotation_review_widget.set_image(None)

        self.ui.labelFileNameValue.setText("-")
        self.ui.labelImageSizeValue.setText("-")
        self.ui.labelFileSizeValue.setText("-")
        self.labelExtensionValue.setText("-")
        self.labelAspectValue.setText("-")
        self.labelAlphaValue.setText("-")
        self.labelImageIdValue.setText("-")
        self.labelPhashValue.setText("-")
        self.ui.labelCreatedDateValue.setText("-")
        if self.ui.tabWidgetDetails.indexOf(self.ui.tabTags) != -1:
            self.ui.labelTagsContent.setText("-")
        if self.ui.tabWidgetDetails.indexOf(self.ui.tabCaptions) != -1:
            self.ui.textEditCaptionsContent.clear()

        # RatingScoreEditWidgetをリセット
        self._rating_score_widget.populate_from_image_data(
            {
                "id": None,
                "rating": "----",
                "score": 0,
            }
        )

        # AnnotationDataDisplayWidgetのクリア
        self.annotation_display.clear_data()
        if self._inline_caption_editor is not None:
            self._inline_caption_editor.set_image(None, [])
        # 関連画像 (クロップ親子) のクリア (#1346)
        self._related_images_widget.clear()
        # 学習に使ったデータセットのクリア (#1647)
        self._dataset_usage_widget.clear()
        # 由来のクリア (#1661)
        self._image_origin_widget.clear()
        # 生成メタデータ表示のクリア (#1483)
        self.generation_metadata_widget.clear_display()
        if self._copy_details_button:
            self._copy_details_button.setEnabled(False)
        if self._reload_from_db_button:
            self._reload_from_db_button.setEnabled(False)

        logger.debug("SelectedImageDetailsWidget display cleared")

    def get_current_details(self) -> ImageDetails | None:
        """現在表示中の画像詳細情報を返す"""
        return self.current_details

    @Slot()
    def copy_current_details_to_clipboard(self) -> bool:
        """現在表示中の画像詳細全体をクリップボードへコピーする。"""
        if self.current_details is None:
            logger.debug("詳細コピー要求: current_details がありません")
            return False

        rating_value, score_value = self._get_live_rating_score_for_clipboard()
        QApplication.clipboard().setText(
            self._format_current_details_for_clipboard(
                self.current_details,
                rating_value=rating_value,
                score_value=score_value,
                tags_value=self.annotation_display.displayed_tags_text(),
            )
        )
        logger.debug(f"画像詳細をクリップボードへコピー: image_id={self.current_details.image_id}")
        return True

    def _get_live_rating_score_for_clipboard(self) -> tuple[str, str]:
        """現在表示中のRating/Score編集ウィジェット値をコピー用に取得する。"""
        rating = self._rating_score_widget.ui.comboBoxRating.currentText()
        if rating == RatingScoreEditWidget._NO_RATING_TEXT:
            rating = ""
        return rating, self._rating_score_widget.ui.labelScoreValue.text()

    @staticmethod
    def _format_current_details_for_clipboard(
        details: ImageDetails,
        *,
        rating_value: str | None = None,
        score_value: str | int | float | None = None,
        tags_value: str | None = None,
    ) -> str:
        display_rating = details.rating_value if rating_value is None else rating_value
        display_score = details.score_value if score_value is None else score_value
        display_tags = details.tags if tags_value is None else tags_value
        lines = [
            f"Image ID: {details.image_id if details.image_id is not None else '-'}",
            f"File name: {details.file_name or '-'}",
            f"File path: {details.file_path or '-'}",
            f"Resolution: {details.image_size or '-'}",
            f"File size: {details.file_size or '-'}",
            f"Created date: {details.created_date or '-'}",
            f"Rating: {display_rating or '-'}",
            f"Score: {display_score if display_score is not None else '-'}",
        ]

        if details.annotation_data is not None:
            quality_tier = details.annotation_data.quality_summary.get("tier")
            if quality_tier:
                lines.append(f"Quality tier: {quality_tier}")

            if details.annotation_data.score_labels:
                score_labels = [
                    f"{entry.get('model', 'Unknown')}: {entry.get('label', '-')}"
                    for entry in details.annotation_data.score_labels
                ]
                lines.append(f"Score labels: {', '.join(score_labels)}")

            if details.annotation_data.ratings:
                ratings = []
                for entry in details.annotation_data.ratings:
                    model = entry.get("model") or entry.get("model_name") or "Unknown"
                    normalized = entry.get("normalized_rating", "-")
                    raw = entry.get("raw_rating_value", "-")
                    confidence = entry.get("confidence_score")
                    confidence_text = f"{confidence:.2f}" if confidence is not None else "-"
                    source = entry.get("source", "AI")
                    ratings.append(
                        f"{model}: {normalized} (raw={raw}, confidence={confidence_text}, source={source})"
                    )
                lines.append(f"Ratings: {', '.join(ratings)}")

        lines.extend(
            [
                f"Tags: {display_tags or '-'}",
                f"Caption: {details.caption or '-'}",
            ]
        )
        return "\n".join(lines)


if __name__ == "__main__":
    import sys

    from PySide6.QtWidgets import QApplication

    # アプリケーションのエントリポイント
    def main() -> None:
        """アプリケーションのメイン実行関数"""
        app = QApplication(sys.argv)

        # ウィジェットのインスタンスを作成
        widget = SelectedImageDetailsWidget()

        # --- テスト用のダミーデータ ---
        dummy_annotation = AnnotationData(
            tags=[
                {
                    "tag": "1girl",
                    "model_name": "wd-v1-4",
                    "source": "AI",
                    "confidence_score": 0.95,
                    "is_edited_manually": False,
                },
                {
                    "tag": "solo",
                    "model_name": "wd-v1-4",
                    "source": "AI",
                    "confidence_score": 0.90,
                    "is_edited_manually": False,
                },
            ],
            caption="A beautiful illustration of a girl.",
            aesthetic_score=6.5,
            overall_score=850,
            score_type="Aesthetic",
        )

        dummy_details = ImageDetails(
            image_id=1,
            file_name="example_image_01.png",
            image_size="512x768",
            file_size="850 KB",
            created_date="2024-05-20 14:30:00",
            rating_value="PG",
            score_value=850,
            annotation_data=dummy_annotation,
        )
        # --- ここまでダミーデータ ---

        # データをウィジェットにロード
        # 本来は image_db_write_service 経由でロードされるが、
        # 単体テストのため、内部メソッドを直接呼び出してUIを更新する
        widget.current_image_id = dummy_details.image_id
        widget.current_details = dummy_details
        widget._update_details_display(dummy_details)

        # ウィジェットを表示
        widget.setWindowTitle("Selected Image Details - Test")
        widget.show()

        sys.exit(app.exec())

    main()

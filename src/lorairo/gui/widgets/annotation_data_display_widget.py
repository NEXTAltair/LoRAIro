"""
Annotation Data Display Widget

汎用アノテーション結果表示コンポーネント
タグ・キャプション・スコア情報の統一表示を提供

タグ欄の責務は ADR 0083 / Issue #987 で ``TagPanelWidget`` へ切り出した。本ウィジェットは
``groupBoxTags`` 内に ``TagPanelWidget`` を埋め込み、タグ関連の public メソッド / Signal を
委譲再公開する薄い親として振る舞う (Caption / Score / Rating / QualityTier は本ウィジェットが保持)。
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from PySide6.QtCore import QPoint, Qt, Signal, Slot
from PySide6.QtGui import QKeySequence, QResizeEvent, QShortcut
from PySide6.QtWidgets import (
    QAbstractItemView,
    QAbstractScrollArea,
    QApplication,
    QComboBox,
    QGroupBox,
    QHeaderView,
    QLabel,
    QMenu,
    QSizePolicy,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ...domain.tag_source import filter_tags_by_source
from ...gui.designer.AnnotationDataDisplayWidget_ui import Ui_AnnotationDataDisplayWidget
from ...utils.log import logger
from .caption_review_panel import CaptionReviewPanel
from .ds_badge import DsBadge
from .tag_panel_widget import SelectableTagChip, TagPanelWidget

__all__ = [
    "AnnotationData",
    "AnnotationDataDisplayWidget",
    "ImageDetails",
]

if TYPE_CHECKING:
    from genai_tag_db_tools.models import RefinementRecommendation

    from ...services.tag_suggestion_service import TagSuggestionService
    from .tag_cloud_widget import FlowLayout

_CAPTION_PLACEHOLDER_TEXT = "キャプションが表示されます"
_CAPTION_PLACEHOLDER_QSS = "QLabel { color: #7f8c8d; font-style: italic; }"


@dataclass
class AnnotationData:
    """アノテーション表示用データ"""

    tags: list[dict[str, Any]] = field(default_factory=list)  # Repository層から提供される詳細情報
    caption: str = ""
    aesthetic_score: float | None = None
    overall_score: int = 0
    score_type: str = "Aesthetic"
    # ADR 0028: canonical scorer の categorical label を {model, label, ...} ペアで保持
    score_labels: list[dict[str, Any]] = field(default_factory=list)
    # Issue #334: model-native rating record を model 別に保持
    ratings: list[dict[str, Any]] = field(default_factory=list)
    # ADR 0029: 統一品質 tier (raw annotation からの derived view)
    quality_summary: dict[str, Any] = field(default_factory=dict)
    # 翻訳データ: {tag_id: {language: translated_text}}
    tag_translations: dict[int, dict[str, str]] = field(default_factory=dict)
    # 利用可能な言語リスト（get_tag_languages()から取得）
    available_languages: list[str] = field(default_factory=list)
    # 使用頻度 第2軸 (metric_source, #990): {tag_id: {format_name: count}}
    tag_usage_counts: dict[int, dict[str, int]] = field(default_factory=dict)
    # canonical -> tagdb type 名 ("character"/"general" 等、小文字)。
    # チップの type 別グループソートに使う (Issue #1056)
    tag_types: dict[str, str] = field(default_factory=dict)
    captions: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class ImageDetails:
    """選択画像の詳細情報"""

    image_id: int | None = None
    file_name: str = ""
    file_path: str = ""
    image_size: str = ""  # "1920x1080" format
    file_size: str = ""  # "2.5 MB" format
    created_date: str = ""  # "2025-07-29 15:30:00" format
    rating_value: str = ""  # "PG", "R", etc. (解決済み: 手動優先・無ければAI)
    score_value: int = 0  # 0-1000 range (解決済み: 手動優先・無ければAI)
    # Issue #825: スコアカードの AI/手動セクション分離表示用
    ai_rating_value: str = ""  # AI 判定 rating (無ければ空)
    manual_rating_value: str = ""  # 手動 rating (無ければ空)
    ai_score_value: float | None = None  # AI スコア (DB値 0.0-10.0、無ければ None)
    manual_score_value: float | None = None  # 手動スコア (DB値 0.0-10.0、無ければ None)
    caption: str = ""  # Image caption text
    tags: str = ""  # Comma-separated tags
    # オリジナル画像メタデータ (Issue #813): 登録時にリサイズ/拡張子変換されるため original を表示
    original_extension: str = ""  # ".png" / ".jpg" 等 (Image.extension 由来)
    aspect_ratio: str = ""  # "16:9" 等 (original width:height の既約比)
    alpha_text: str = ""  # "あり (RGBA)" / "なし (RGB)" / "不明"
    phash: str = ""  # Image.phash (重複検出の突き合わせ用、Issue #1058)
    annotation_data: AnnotationData | None = field(default=None)

    def __post_init__(self) -> None:
        if self.annotation_data is None:
            self.annotation_data = AnnotationData()


class AnnotationDataDisplayWidget(QWidget, Ui_AnnotationDataDisplayWidget):
    """
    アノテーション結果の汎用表示ウィジェット

    機能:
    - タグ (TagPanelWidget へ委譲) / キャプション / スコア情報の統一表示
    - 読み取り専用表示
    - データクリア・更新機能
    """

    # シグナル
    data_loaded = Signal(AnnotationData)  # データロード完了
    data_cleared = Signal()  # データクリア完了
    # タグ操作 (TagPanelWidget から委譲再公開、ADR 0083 §2 / #1003)。引数は canonical。
    tag_disable_requested = Signal(str)  # 無効化 (reason='not_needed')
    tag_exclude_requested = Signal(str)  # 除外 (reason='incorrect')
    tag_restore_requested = Signal(str)  # soft-rejected タグを復活
    tag_add_requested = Signal(str)  # 手動タグ追加 (生入力)
    # 複数選択のバッチ操作 (#997)。引数は canonical タグ文字列のリスト。
    tags_exclude_requested = Signal(list)  # まとめて除外 (incorrect)
    tags_toggle_requested = Signal(list, list)  # (to_disable, to_restore) まとめて無効化⇄復活
    tag_replace_requested = Signal(str, str)  # 修正候補を適用 = 置換 (from, to) (#1007)
    tag_move_to_caption_requested = Signal(str)  # タグをキャプションへ移動 (#1240)
    caption_edit_requested = Signal(int, str)
    # refinement リコメンドを無視 (canonical, reason_code, this_image_only) (#931/#1053)
    refinement_ignored = Signal(str, str, bool)
    translation_add_requested = Signal(str, str, str)  # canonical, language, translation (#989)
    # 主訳 (優先翻訳) 変更 (canonical, language, translation) (#1084)
    translation_preferred_requested = Signal(str, str, str)
    # 誤登録翻訳の削除 (canonical, language, translation) (#1237)
    translation_delete_requested = Signal(str, str, str)
    # base DB 由来の誤訳を merged 表示から隠す抑制 (canonical, language, translation) (#1237)
    translation_suppress_requested = Signal(str, str, str)
    tag_metadata_edit_requested = Signal(str, str)  # canonical, type (#989)
    # 翻訳/使用頻度/type の再取得要求 (TagPanelWidget から委譲再公開、#1210 案A)
    translation_refresh_requested = Signal()

    # タグチップ箱の高さ上限 (#835)。TagPanelWidget と同値を持ち、後方互換のため公開する。
    _TAGS_MAX_HEIGHT = 220

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setupUi(self)

        # 現在のデータ
        self.current_data: AnnotationData = AnnotationData()
        # 表示中の画像 ID (出所切り替えでの再描画に使う)
        self._displayed_image_id: int | None = None
        # 親が反映した Clef レビュー結果 (出所切り替えの再描画で警告表示を失わないよう保持する)
        self._review_result: Any = None

        # UI初期化
        self._setup_tag_panel()
        self._setup_widget_properties()
        self._setup_caption_compact_view()
        self._setup_score_labels_compact_view()
        self._setup_quality_tier_badge()
        self._setup_ratings_table_view()
        self._adjust_content_heights()

        logger.debug("AnnotationDataDisplayWidget initialized")

    # ─── タグ欄 (TagPanelWidget 委譲) ──────────────────────────────────

    def _setup_tag_panel(self) -> None:
        """タグ欄を ``TagPanelWidget`` に委譲する (ADR 0083 / Issue #987)。

        .ui 由来の ``tableWidgetTags`` は TagPanelWidget が自前で持つため除去し、
        ``groupBoxTags`` の ``verticalLayoutTags`` に TagPanelWidget を埋め込む。
        後方互換のためタグ系の内部ウィジェット参照と Signal を本ウィジェットへ橋渡しする。
        """
        # .ui の旧タグテーブルを破棄する (TagPanelWidget 側の隠しテーブルへ一本化)。
        self.verticalLayoutTags.removeWidget(self.tableWidgetTags)
        self.tableWidgetTags.setParent(None)
        self.tableWidgetTags.deleteLater()

        # タグの出所 (取り込み・手動・タガーなど) の表示切り替え (ADR 0118)。
        # 既定は全出所の統合表示で、出所が 2 つ以上ある画像だけ表示する。
        self._source_combo = QComboBox(self.groupBoxTags)
        self._source_combo.setObjectName("tagSourceCombo")
        self._source_combo.setToolTip("タグを出所 (取り込み・手動・タガーなど) で切り替えて表示する")
        self._source_combo.setVisible(False)
        self._source_combo.currentIndexChanged.connect(self._on_source_changed)
        self.verticalLayoutTags.addWidget(self._source_combo)

        self._tag_panel = TagPanelWidget(self.groupBoxTags)
        self.verticalLayoutTags.addWidget(self._tag_panel)

        # 後方互換: タグ系内部ウィジェットの参照を再公開する (既存テスト / 親が参照)。
        # _tags_chip_layout はここで一度だけ挟まない (プロパティとして下に定義): #1241 で
        # TagPanelWidget が再描画のたび FlowLayout を差し替えるようになったため、
        # 一度きりの代入だと古い (破棄済み) FlowLayout を握ったままになる。
        self.tableWidgetTags = self._tag_panel.tableWidgetTags
        self._lang_bar = self._tag_panel._lang_bar
        self._lang_combo = self._tag_panel._lang_combo
        self._tags_chip_container = self._tag_panel._tags_chip_container
        self._tags_scroll = self._tag_panel._tags_scroll
        self._tags_translation_note = self._tag_panel._tags_translation_note
        self._tags_compact_label = self._tag_panel._tags_compact_label
        self._tag_add_input = self._tag_panel._tag_add_input

        # タグ操作 Signal を委譲再公開する (親 SelectedImageDetailsWidget の dispatch 維持)。
        self._tag_panel.tag_disable_requested.connect(self.tag_disable_requested)
        self._tag_panel.tag_exclude_requested.connect(self.tag_exclude_requested)
        self._tag_panel.tag_restore_requested.connect(self.tag_restore_requested)
        self._tag_panel.tag_add_requested.connect(self.tag_add_requested)
        self._tag_panel.tags_exclude_requested.connect(self.tags_exclude_requested)
        self._tag_panel.tags_toggle_requested.connect(self.tags_toggle_requested)
        self._tag_panel.tag_replace_requested.connect(self.tag_replace_requested)
        self._tag_panel.tag_move_to_caption_requested.connect(self.tag_move_to_caption_requested)
        self._tag_panel.refinement_ignored.connect(self.refinement_ignored)
        self._tag_panel.translation_add_requested.connect(self.translation_add_requested)
        self._tag_panel.translation_preferred_requested.connect(self.translation_preferred_requested)
        self._tag_panel.translation_delete_requested.connect(self.translation_delete_requested)
        self._tag_panel.translation_suppress_requested.connect(self.translation_suppress_requested)
        self._tag_panel.tag_metadata_edit_requested.connect(self.tag_metadata_edit_requested)
        self._tag_panel.translation_refresh_requested.connect(self.translation_refresh_requested)

    @property
    def _tag_chips(self) -> list[SelectableTagChip]:
        """現在描画中のタグ chip (TagPanelWidget が再生成のたび差し替える)。"""
        return self._tag_panel._tag_chips

    @property
    def _tags_chip_layout(self) -> FlowLayout:
        """フラット表示時の直近 FlowLayout (#1241: TagPanelWidget が再描画のたび差し替える)。"""
        return self._tag_panel._tags_chip_layout

    @property
    def _last_refinements(self) -> dict[str, RefinementRecommendation]:
        """保持中の refinement リコメンド (TagPanelWidget が SSoT)。"""
        return self._tag_panel._last_refinements

    def initialize_language_selector(self, available_languages: list[str]) -> None:
        """言語コンボボックスを初期化する (TagPanelWidget へ委譲)。"""
        self._tag_panel.initialize_language_selector(available_languages)

    def set_tag_edit_enabled(self, enabled: bool) -> None:
        """タグ soft-reject 編集モードを切り替える (TagPanelWidget へ委譲)。"""
        self._tag_panel.set_tag_edit_enabled(enabled)

    def set_tag_suggestion_service(self, service: TagSuggestionService | None) -> None:
        """手動タグ追加入力の補完候補ソースを設定する (TagPanelWidget へ委譲、#1439)。"""
        self._tag_panel.set_tag_suggestion_service(service)

    def set_translation_refresh_enabled(self, enabled: bool) -> None:
        """翻訳再取得ボタンの有効/無効を切り替える (TagPanelWidget へ委譲、#1210)。"""
        self._tag_panel.set_translation_refresh_enabled(enabled)

    def set_rejected_tags(self, rejected_tags: list[dict[str, Any]]) -> None:
        """soft-rejected タグを reject_reason 付きで設定する (TagPanelWidget へ委譲、#1003)。"""
        self._tag_panel.set_rejected_tags(rejected_tags)

    def update_language_selector(
        self,
        available_languages: list[str],
        *,
        prefer: str | None = None,
        force_prefer: bool = False,
    ) -> None:
        """言語コンボの候補を選択を保ったまま更新する (TagPanelWidget へ委譲、#1050)。"""
        self._tag_panel.update_language_selector(
            available_languages, prefer=prefer, force_prefer=force_prefer
        )

    def set_translation_candidates_provider(
        self, provider: Callable[[str, str], tuple[list[str], str | None]] | None
    ) -> None:
        """翻訳管理ダイアログの候補訳 provider を設定する (TagPanelWidget へ委譲、#1084)。"""
        self._tag_panel.set_translation_candidates_provider(provider)

    def set_translation_candidates_async_provider(
        self,
        provider: Callable[[str, str, Callable[[list[str], str | None], None]], None] | None,
    ) -> None:
        """翻訳候補の非同期 provider を設定する (TagPanelWidget へ委譲、#1232)。"""
        self._tag_panel.set_translation_candidates_async_provider(provider)

    def set_type_choices_provider(self, provider: Callable[[], list[str]] | None) -> None:
        """タグ種別編集ダイアログのカスタム type 一覧 provider を設定する (TagPanelWidget へ委譲、#1242)。"""
        self._tag_panel.set_type_choices_provider(provider)

    def apply_tag_metadata(
        self,
        translations: dict[int, dict[str, str]],
        usage_counts: dict[int, dict[str, int]],
        tag_types: dict[str, str],
        resolved_tag_ids: dict[str, int] | None = None,
    ) -> None:
        """worker で解決した翻訳/使用頻度/type を反映する (TagPanelWidget へ委譲、#1046)。

        ``resolved_tag_ids`` は tag_id=None 行の canonical→tag_id 解決結果 (#1704)。
        """
        self._tag_panel.apply_tag_metadata(
            translations, usage_counts, tag_types, resolved_tag_ids=resolved_tag_ids
        )

    def set_tag_metadata_pending(self, pending: bool) -> None:
        """翻訳メタデータの background 解決中フラグを設定する (TagPanelWidget へ委譲、#1054)。"""
        self._tag_panel.set_tag_metadata_pending(pending)

    def apply_refinements(
        self,
        recommendations: dict[str, RefinementRecommendation],
        candidate_counts: dict[str, dict[str, int]] | None = None,
    ) -> None:
        """各タグ chip に refinement リコメンドを反映する (TagPanelWidget へ委譲、#931)。"""
        self._tag_panel.apply_refinements(recommendations, candidate_counts=candidate_counts)

    @Slot(object)
    def set_tag_highlight(self, tags: set[str] | None) -> None:
        """学習データセットの行選択に一致するタグ chip を強調する (TagPanelWidget へ委譲、#1647)。"""
        self._tag_panel.set_highlight_tags(tags)

    def displayed_tags_text(self) -> str:
        """現在の言語選択で表示されているタグ文字列を返す (TagPanelWidget へ委譲)。"""
        return self._tag_panel.displayed_tags_text()

    @Slot()
    def copy_selected_tags_to_clipboard(self) -> bool:
        """選択中タグ (無選択なら全タグ) をコピーする (TagPanelWidget へ委譲、#814)。"""
        return self._tag_panel.copy_selected_tags_to_clipboard()

    @Slot()
    def copy_selected_tag_cells_to_clipboard(self) -> bool:
        """タグテーブルの選択セルを TSV コピーする (TagPanelWidget へ委譲)。"""
        return self._tag_panel.copy_selected_tag_cells_to_clipboard()

    def set_annotation_review_result(self, result: Any) -> None:
        """Apply a freshness-checked saved result to the existing annotation rows."""
        from ...services.annotation_review_service import AnnotationReviewResult

        self._review_result = result
        self._tag_panel.set_annotation_review_result(result)
        caption_ids: set[int] = set()
        if isinstance(result, AnnotationReviewResult) and result.status in (
            "completed",
            "partial",
            "cancelled",
        ):
            for item in result.items:
                if item.kind == "caption" and item.status == "warning":
                    row_id = item.candidate_id.removeprefix("caption_")
                    if row_id.isdecimal():
                        caption_ids.add(int(row_id))
        self.caption_review_panel.set_warning_ids(caption_ids)

    def set_review_warnings(self, tag_ids: set[int], caption_ids: set[int]) -> None:
        """Highlight current source rows, without inventing word-level locations."""
        tags = {
            str(row["tag"]) for row in self.current_data.tags if row.get("id") in tag_ids and row.get("tag")
        }
        self._tag_panel.set_review_warning_tags(tags)
        self.caption_review_panel.set_warning_ids(caption_ids)

    def _render_tag_chips(self, chip_items: list[tuple[str, str, bool]], *, is_translated: bool) -> None:
        """タグチップを再描画する (TagPanelWidget へ委譲、#931 のテスト互換)。"""
        self._tag_panel._render_tag_chips(chip_items, is_translated=is_translated)

    # ─── ウィジェット共通 ─────────────────────────────────────────────

    def _setup_widget_properties(self) -> None:
        """ウィジェットプロパティ設定 (タグ欄を除く)。"""
        self.textEditCaption.setReadOnly(True)
        self.textEditCaption.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._make_label_copyable(self.labelScoreTypeValue)
        self._make_label_copyable(self.labelOverallValue)

    def _setup_caption_compact_view(self) -> None:
        self.caption_review_panel = CaptionReviewPanel(self.groupBoxCaption)
        self.caption_review_panel.edit_requested.connect(self.caption_edit_requested)
        self.verticalLayoutCaption.insertWidget(0, self.caption_review_panel)
        self.caption_review_panel.setVisible(False)
        self._caption_compact_label = QLabel(self.groupBoxCaption)
        self._caption_compact_label.setWordWrap(True)
        self._set_caption_compact_text("", is_placeholder=True)
        self._caption_compact_label.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)
        self._make_label_copyable(self._caption_compact_label)
        self.verticalLayoutCaption.insertWidget(0, self._caption_compact_label)
        self.textEditCaption.setVisible(False)

    def _set_caption_compact_text(self, caption: str, *, is_placeholder: bool) -> None:
        """compact caption label に本文または placeholder を区別して表示する。"""
        if is_placeholder:
            self._caption_compact_label.setText(_CAPTION_PLACEHOLDER_TEXT)
            self._caption_compact_label.setStyleSheet(_CAPTION_PLACEHOLDER_QSS)
            return
        self._caption_compact_label.setText(caption)
        self._caption_compact_label.setStyleSheet("")

    def _setup_score_labels_compact_view(self) -> None:
        """スコアラベル compact pill コンテナの初期化 (ADR 0028)。

        各 scorer model 1 pill で `[model] label` 形式の QLabel を動的に配置する。
        score_labels が空のときは placeholder ("-") のみ表示し、container を hide する。
        """
        from PySide6.QtWidgets import QHBoxLayout

        self._score_labels_container = QWidget(self.groupBoxScoreLabels)
        layout = QHBoxLayout(self._score_labels_container)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(4)
        layout.addStretch(1)  # pill を左寄せするための末尾 stretch
        self._score_labels_layout = layout
        self._score_labels_container.setVisible(False)
        self.verticalLayoutScoreLabels.addWidget(self._score_labels_container)

    def _setup_quality_tier_badge(self) -> None:
        """品質 tier badge の初期化 (ADR 0029)。

        ``groupBoxScoreLabels`` 内、per-scorer pill コンテナの上に単一 QLabel を配置する。
        ``quality_summary`` が空のときは hide する。
        """
        self._quality_tier_label = QLabel(self.groupBoxScoreLabels)
        self._quality_tier_label.setText("品質: -")
        self._quality_tier_label.setVisible(False)
        self._make_label_copyable(self._quality_tier_label)
        # pill コンテナの前 (上) に挿入
        self.verticalLayoutScoreLabels.insertWidget(0, self._quality_tier_label)

    def _setup_ratings_table_view(self) -> None:
        """モデル別 rating record の read-only table を初期化する (Issue #334)。"""
        self.groupBoxRatings = QGroupBox("レーティング詳細", self)
        ratings_layout = QVBoxLayout(self.groupBoxRatings)
        ratings_layout.setSpacing(4)
        ratings_layout.setObjectName("verticalLayoutRatings")

        self.labelRatingsPlaceholder = QLabel("-", self.groupBoxRatings)
        self.labelRatingsPlaceholder.setWordWrap(True)
        self.labelRatingsPlaceholder.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)
        self._make_label_copyable(self.labelRatingsPlaceholder)
        ratings_layout.addWidget(self.labelRatingsPlaceholder)

        self.tableWidgetRatings = QTableWidget(self.groupBoxRatings)
        self.tableWidgetRatings.setObjectName("tableWidgetRatings")
        self.tableWidgetRatings.setColumnCount(5)
        for column, label in enumerate(["Model", "Normalized", "Raw", "Confidence", "Source"]):
            self.tableWidgetRatings.setHorizontalHeaderItem(column, QTableWidgetItem(label))
        self.tableWidgetRatings.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.tableWidgetRatings.setAlternatingRowColors(True)
        self.tableWidgetRatings.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.tableWidgetRatings.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectItems)
        self.tableWidgetRatings.setSizeAdjustPolicy(QAbstractScrollArea.SizeAdjustPolicy.AdjustToContents)
        self.tableWidgetRatings.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.tableWidgetRatings.horizontalHeader().setStretchLastSection(True)
        self.tableWidgetRatings.horizontalHeader().setSectionResizeMode(
            QHeaderView.ResizeMode.ResizeToContents
        )
        self.tableWidgetRatings.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.tableWidgetRatings.customContextMenuRequested.connect(self._show_ratings_table_context_menu)
        self._ratings_copy_shortcut = QShortcut(QKeySequence.StandardKey.Copy, self.tableWidgetRatings)
        self._ratings_copy_shortcut.activated.connect(self.copy_selected_rating_cells_to_clipboard)
        self.tableWidgetRatings.setVisible(False)
        ratings_layout.addWidget(self.tableWidgetRatings)

        self.verticalLayoutMain.addWidget(self.groupBoxRatings)
        # 親 (SelectedImageDetailsWidget) が本 widget を縦に展開させるため、末尾 stretch を
        # 置いて余剰高さを最下部に逃がす。これが無いと最後尾の groupBoxRatings が
        # 余白を吸収して「レーティング詳細」が過大表示される (#823)。
        self.verticalLayoutMain.addStretch(1)

    def _make_label_copyable(self, label: QLabel) -> None:
        """読み取り専用 QLabel を選択・コピー可能にする。"""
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

    @Slot(QPoint)
    def _show_ratings_table_context_menu(self, position: QPoint) -> None:
        menu = QMenu(self.tableWidgetRatings)
        copy_action = menu.addAction("選択範囲をコピー")
        copy_action.setEnabled(bool(self.tableWidgetRatings.selectedRanges()))
        copy_action.triggered.connect(self.copy_selected_rating_cells_to_clipboard)
        menu.exec(self.tableWidgetRatings.viewport().mapToGlobal(position))

    @Slot()
    def copy_selected_rating_cells_to_clipboard(self) -> bool:
        """rating 詳細テーブルの選択セルを TSV としてクリップボードへコピーする。"""
        ranges = self.tableWidgetRatings.selectedRanges()
        if not ranges:
            return False

        lines: list[str] = []
        for selected_range in ranges:
            for row in range(selected_range.topRow(), selected_range.bottomRow() + 1):
                values: list[str] = []
                for column in range(selected_range.leftColumn(), selected_range.rightColumn() + 1):
                    item = self.tableWidgetRatings.item(row, column)
                    values.append(item.text() if item else "")
                lines.append("\t".join(values))

        QApplication.clipboard().setText("\n".join(lines))
        return True

    # ─── データ更新 ──────────────────────────────────────────────────

    def update_data(self, data: AnnotationData, image_id: int | None = None) -> None:
        """アノテーションデータで表示を更新

        Args:
            data: 表示するアノテーションデータ。
            image_id: 表示中画像の識別子。同一画像の reject reload で ✕ の非表示状態を
                保持するため TagPanelWidget へ伝搬する (PR #992 Codex P2)。
        """
        try:
            self.current_data = data
            self._displayed_image_id = image_id
            self._refresh_source_combo(data.tags)

            # タグ表示更新 (TagPanelWidget へ委譲)。image_id が変わったときだけ表示状態を
            # リセットし、同一画像の reject reload では ✕ の非表示などを保持する。
            # 使用頻度の第2軸 (metric_source, #990) は set_tags へ統合して 1 度で描画する。
            self._render_tags(data)

            # キャプション表示更新
            self._update_caption_display(data.caption)
            self.caption_review_panel.set_rows(data.captions)
            self._caption_compact_label.setVisible(not bool(data.captions))

            # スコア表示更新
            self._update_scores_display(data.aesthetic_score, data.overall_score, data.score_type)

            # スコアラベル表示更新 (ADR 0028)
            self._update_score_labels_display(data.score_labels)

            # レーティング詳細表示更新 (Issue #334)
            self._update_ratings_display(data.ratings)

            # 品質 tier badge 更新 (ADR 0029)
            self._update_quality_tier_display(data.quality_summary)

            self._adjust_content_heights()

            self.data_loaded.emit(data)
            logger.debug(
                f"Annotation data updated - tags: {len(data.tags)}, "
                f"caption: {bool(data.caption)}, score_labels: {len(data.score_labels)}, "
                f"ratings: {len(data.ratings)}"
            )

        except Exception as e:
            logger.opt(exception=True).error(f"Error updating annotation data: {e}")

    def _refresh_source_combo(self, tags: list[dict[str, Any]]) -> None:
        """出所コンボを、表示する画像のタグにある出所で組み直す (ADR 0118)。

        先頭は全出所の統合表示。直前に選んだ出所が新しい画像にもあれば選択を保ち、無ければ
        統合表示に戻す。出所が 2 つに満たない画像ではコンボを隠す。
        """
        previous = self._source_combo.currentData()
        names: dict[int, str] = {}
        for tag in tags:
            model_id = tag.get("model_id")
            if isinstance(model_id, int) and model_id not in names:
                names[model_id] = str(tag.get("model_name") or "Unknown")
        self._source_combo.blockSignals(True)
        self._source_combo.clear()
        self._source_combo.addItem("出所: すべて (統合表示)", None)
        for model_id, name in names.items():
            self._source_combo.addItem(f"出所: {name}", model_id)
        # コンボを隠すとき (出所が 2 つに満たない) は統合表示へ戻す。絞り込みが残ったまま
        # 隠すと、出所不明のタグが消えたまま統合表示へ戻せなくなる。
        selectable = len(names) >= 2
        restored = self._source_combo.findData(previous) if previous is not None and selectable else 0
        self._source_combo.setCurrentIndex(max(restored, 0))
        self._source_combo.blockSignals(False)
        self._source_combo.setVisible(selectable)

    def _render_tags(self, data: AnnotationData, *, keep_tag_types: bool = False) -> None:
        """選択中の出所に絞ったタグを TagPanelWidget へ渡す。出所未選択なら全タグを渡す。

        Args:
            data: 表示するアノテーションデータ。
            keep_tag_types: True なら ``data.tag_types`` を渡さず、TagPanelWidget が保持する
                type 情報を使う。出所の切り替えだけの再描画では、background worker が解決済みの
                type (``apply_tag_metadata`` が TagPanelWidget にだけ反映したもの) を、
                ``data`` の古い空の値で消さないために使う。
        """
        selected = self._source_combo.currentData()
        tags = data.tags if selected is None else filter_tags_by_source(data.tags, {selected})
        self._tag_panel.set_tags(
            tags,
            data.tag_translations,
            data.available_languages,
            image_id=self._displayed_image_id,
            usage_counts=data.tag_usage_counts,
            tag_types=None if keep_tag_types else data.tag_types,
        )

    @Slot(int)
    def _on_source_changed(self, _index: int) -> None:
        """出所の選択が変わったら、同じ画像のタグを選択に合わせて描画し直す。"""
        self._render_tags(self.current_data, keep_tag_types=True)
        # set_tags は警告表示を消すので、保持している判定を新しい表示行に対して付け直す。
        # 判定の鮮度 (画像 ID・表示中タグ行との一致) は TagPanelWidget 側が確認する。
        if self._review_result is not None:
            self._tag_panel.set_annotation_review_result(self._review_result)

    def _update_caption_display(self, caption: str) -> None:
        """キャプション表示を更新"""
        try:
            if caption:
                self._set_caption_compact_text(caption, is_placeholder=False)
                self.textEditCaption.setText(caption)
            else:
                self._set_caption_compact_text("", is_placeholder=True)
                self.textEditCaption.setText("")
                self.textEditCaption.setPlaceholderText(_CAPTION_PLACEHOLDER_TEXT)

        except Exception as e:
            logger.error(f"Error updating caption display: {e}")

    def _update_scores_display(
        self, aesthetic_score: float | None, overall_score: int, score_type: str = "Aesthetic"
    ) -> None:
        """スコア表示を更新"""
        try:
            # スコアタイプラベル更新
            self.labelScoreType.setText(f"{score_type}:")

            # Aestheticスコア表示 (Issue #626: 0-10 表示尺度、小数1桁)
            if aesthetic_score is not None:
                self.labelScoreTypeValue.setText(f"{aesthetic_score:.1f}")
            else:
                self.labelScoreTypeValue.setText("-")

            # 総合スコア表示
            self.labelOverallValue.setText(str(overall_score))

        except Exception as e:
            logger.error(f"Error updating scores display: {e}")

    def _update_score_labels_display(self, score_labels: list[dict[str, Any]]) -> None:
        """スコアラベル compact pill 表示を更新する (ADR 0028)。

        各 scorer model 1 pill で ``[model] label`` 形式の QLabel を生成する。
        ADR 0028 に従い scalar shorthand は持たず、全 scorer を並列に列挙する
        (UC-C 不一致発見 / UC-A 多数決の前提)。

        Args:
            score_labels: ``[{"label": str, "model": str, ...}, ...]`` 構造の list。
                          空 list の場合は placeholder を表示し container を hide する。
        """
        try:
            layout = self._score_labels_layout
            # 既存 pill を削除 (末尾の stretch だけ残す)
            while layout.count() > 1:
                item = layout.takeAt(0)
                if item is None:
                    break
                pill_widget = item.widget()
                if pill_widget is not None:
                    pill_widget.deleteLater()

            if not score_labels:
                self.labelScoreLabelsPlaceholder.setVisible(True)
                self._score_labels_container.setVisible(False)
                return

            self.labelScoreLabelsPlaceholder.setVisible(False)
            self._score_labels_container.setVisible(True)

            for entry in score_labels:
                model = entry.get("model", "Unknown")
                label = entry.get("label", "-")
                # #1105: badge_qss 直書き → DsBadge へ統一
                pill = DsBadge(f"[{model}] {label}", parent=self._score_labels_container)
                self._make_label_copyable(pill)
                # stretch の前 (= layout 末尾) に挿入
                layout.insertWidget(layout.count() - 1, pill)

            logger.debug(f"Updated score_labels display: {len(score_labels)} pills")

        except Exception as e:
            logger.error(f"Error updating score_labels display: {e}")

    def _update_quality_tier_display(self, summary: dict[str, Any]) -> None:
        """品質 tier badge を更新する (ADR 0029)。

        ``quality_summary`` は ``lorairo.domain.quality_tier.compute_quality_summary``
        が返す形状の dict。空 dict / ``no_score`` / ``unknown`` / 通常 tier の各ケースを
        graceful に扱う。

        Args:
            summary: ``compute_quality_summary`` 戻り値の dict。空 dict (= フィールド
                自体が無い旧データ互換) のときは badge を hide する。
        """
        try:
            tier = summary.get("tier") if summary else None
            if not tier:
                self._quality_tier_label.setVisible(False)
                return

            known_count = summary.get("known_count", 0)
            is_unanimous = summary.get("is_unanimous", False)

            if known_count == 0:
                # tier は "no score" / "unknown" sentinel
                self._quality_tier_label.setText(f"品質: {tier}")
            else:
                suffix = " (全 scorer 一致)" if is_unanimous else ""
                self._quality_tier_label.setText(f"品質: {tier} ({known_count} scorer){suffix}")

            self._quality_tier_label.setVisible(True)

        except Exception as e:
            logger.error(f"Error updating quality tier display: {e}")

    def _update_ratings_display(self, ratings: list[dict[str, Any]]) -> None:
        """モデル別 rating record を table 表示する (Issue #334)。"""
        try:
            self.tableWidgetRatings.setRowCount(len(ratings))
            self.tableWidgetRatings.setSortingEnabled(False)

            if not ratings:
                self.labelRatingsPlaceholder.setVisible(True)
                self.tableWidgetRatings.setVisible(False)
                return

            self.labelRatingsPlaceholder.setVisible(False)
            self.tableWidgetRatings.setVisible(True)

            for row, entry in enumerate(ratings):
                confidence = entry.get("confidence_score")
                confidence_text = f"{confidence:.2f}" if confidence is not None else "-"
                values = [
                    entry.get("model") or entry.get("model_name") or "Unknown",
                    entry.get("normalized_rating") or "-",
                    entry.get("raw_rating_value") or "-",
                    confidence_text,
                    entry.get("source") or "AI",
                ]
                for column, value in enumerate(values):
                    item = QTableWidgetItem(str(value))
                    if column == 3:
                        item.setData(Qt.ItemDataRole.UserRole, confidence if confidence is not None else -1)
                    self.tableWidgetRatings.setItem(row, column, item)

            self.tableWidgetRatings.setSortingEnabled(True)
            self.tableWidgetRatings.resizeColumnsToContents()
            self._adjust_ratings_height()

            logger.debug(f"Updated ratings display: {len(ratings)} rows")

        except Exception as e:
            logger.error(f"Error updating ratings display: {e}")

    @Slot()
    def clear_data(self) -> None:
        """表示データをクリア"""
        try:
            # データリセット
            self.current_data = AnnotationData()
            self._displayed_image_id = None
            self._review_result = None
            self._refresh_source_combo([])

            # タグ欄クリア (TagPanelWidget へ委譲)
            self._tag_panel.clear()

            self.textEditCaption.clear()
            self.textEditCaption.setPlaceholderText(_CAPTION_PLACEHOLDER_TEXT)
            self._set_caption_compact_text("", is_placeholder=True)
            self.caption_review_panel.set_rows([])

            self.labelScoreTypeValue.setText("-")
            self.labelOverallValue.setText("0")

            # スコアラベル pill もクリア
            self._update_score_labels_display([])
            self._update_ratings_display([])
            # 品質 tier badge もクリア (ADR 0029)
            self._update_quality_tier_display({})

            self._adjust_content_heights()

            self.data_cleared.emit()
            logger.debug("Annotation data display cleared")

        except Exception as e:
            logger.opt(exception=True).error(f"Error clearing annotation data: {e}")

    def get_current_data(self) -> AnnotationData:
        """現在表示中のデータを取得"""
        return self.current_data

    def set_read_only(self, read_only: bool) -> None:
        """読み取り専用モード設定"""
        self.textEditCaption.setReadOnly(read_only)

    def set_group_box_visibility(
        self,
        tags: bool = True,
        caption: bool = True,
        scores: bool = True,
        score_labels: bool = True,
        ratings: bool = True,
    ) -> None:
        """各グループボックスの表示/非表示制御 (Issue #284 / #334)。"""
        self.groupBoxTags.setVisible(tags)
        self.groupBoxCaption.setVisible(caption)
        self.groupBoxScores.setVisible(scores)
        self.groupBoxScoreLabels.setVisible(score_labels)
        self.groupBoxRatings.setVisible(ratings)

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        self._adjust_caption_height()

    def _adjust_content_heights(self) -> None:
        self._adjust_caption_height()
        self._adjust_ratings_height()

    def _adjust_ratings_height(self) -> None:
        if not self.tableWidgetRatings.isVisible():
            return
        self.tableWidgetRatings.resizeRowsToContents()
        header_height = self.tableWidgetRatings.horizontalHeader().height()
        rows_height = sum(
            self.tableWidgetRatings.rowHeight(row) for row in range(self.tableWidgetRatings.rowCount())
        )
        frame = self.tableWidgetRatings.frameWidth() * 2
        padding = 6
        target = header_height + rows_height + frame + padding
        min_height = header_height + frame + padding
        if target < min_height:
            target = min_height
        self.tableWidgetRatings.setFixedHeight(target)

    def _adjust_caption_height(self) -> None:
        if not self.textEditCaption.isVisible():
            text = self._caption_compact_label.text()
            if not text:
                text = "キャプションが表示されます"
            width = self._caption_compact_label.width()
            if width <= 0:
                return
            rect = self._caption_compact_label.fontMetrics().boundingRect(
                0, 0, width, 10000, Qt.TextFlag.TextWordWrap, text
            )
            padding = 10
            min_height = int(self._caption_compact_label.fontMetrics().lineSpacing() * 2 + padding)
            target = int(rect.height() + padding + 0.5)
            if target < min_height:
                target = min_height
            self._caption_compact_label.setFixedHeight(target)
            return

        document = self.textEditCaption.document()
        document.setTextWidth(self.textEditCaption.viewport().width())
        doc_height = document.size().height()
        frame = self.textEditCaption.frameWidth() * 2
        padding = 10
        min_height = int(self.textEditCaption.fontMetrics().lineSpacing() * 3 + frame + padding)
        target = int(doc_height + frame + padding + 0.5)
        if target < min_height:
            target = min_height
        self.textEditCaption.setFixedHeight(target)


if __name__ == "__main__":
    # Tier2: ダミーデータ投入とシグナル受信ログの最小確認
    import sys

    from PySide6.QtWidgets import QApplication, QMainWindow

    from ...utils.log import initialize_logging

    # ログはコンソール優先
    initialize_logging({"level": "DEBUG", "file": None})
    app = QApplication(sys.argv)

    window = QMainWindow()
    window.setWindowTitle("AnnotationDataDisplayWidget テスト (Tier2)")
    widget = AnnotationDataDisplayWidget()
    window.setCentralWidget(widget)
    window.resize(480, 360)

    # シグナル受信確認（デバッグログ）
    def _on_data_loaded(data: AnnotationData) -> None:
        from lorairo.utils.log import logger

        logger.debug(
            f"[Signal] data_loaded: tags={len(data.tags)}, caption={bool(data.caption)}, aesth={data.aesthetic_score}"
        )

    def _on_data_cleared() -> None:
        from lorairo.utils.log import logger

        logger.debug("[Signal] data_cleared")

    widget.data_loaded.connect(_on_data_loaded)
    widget.data_cleared.connect(_on_data_cleared)

    # ダミーデータを流し込み
    dummy = AnnotationData(
        tags=[
            {
                "tag": "1girl",
                "model_name": "wd-v1-4",
                "source": "AI",
                "confidence_score": 0.95,
                "is_edited_manually": False,
            },
            {
                "tag": "flower",
                "model_name": "wd-v1-4",
                "source": "AI",
                "confidence_score": 0.88,
                "is_edited_manually": False,
            },
            {
                "tag": "solo",
                "model_name": "wd-v1-4",
                "source": "AI",
                "confidence_score": 0.92,
                "is_edited_manually": False,
            },
        ],
        caption="A girl holding flowers in a sunny field.",
        aesthetic_score=0.732,
        overall_score=780,
        score_type="Aesthetic",
    )
    widget.update_data(dummy)

    # 一度クリアして data_cleared 発火確認
    widget.clear_data()

    window.show()
    sys.exit(app.exec())

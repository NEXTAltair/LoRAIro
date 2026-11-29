"""ステージング集合内タグの集計表示・絞り込み・行内アクションウィジェット（Issue #947）。

Epic #942 の左ペイン StagingTagPanel。
StagingTagAggregationService を消費してタグ×件数を一覧表示し、
絞り込み・ソート・行内アクションを提供する。
配線は後続 #949 が行うため、本ウィジェットはシグナル emit まで担当する。

依存: StagingTagAggregationService（Issue #945、ADR 0080 S0）
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from genai_tag_db_tools.utils.cleanup_str import TagCleaner
from loguru import logger
from PySide6.QtCore import Qt, Signal, Slot
from PySide6.QtWidgets import (
    QComboBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)
from sqlalchemy.exc import SQLAlchemyError

from lorairo.gui import theme
from lorairo.gui.widgets.batch_tag_add_widget import split_tag_input
from lorairo.gui.widgets.tag_suggestion import TagSuggestionWidget
from lorairo.services.staging_tag_aggregation import StagingTagAggregationService, TagCount
from lorairo.services.tag_suggestion_service import TagSuggestionService
from lorairo.utils.language_keys import (
    canonical_language_key,
    dedupe_languages_by_family,
    language_alias_keys,
    translation_for_language,
)

if TYPE_CHECKING:
    from genai_tag_db_tools.db.repository import MergedTagReader

# ------------------------------------------------------------------
# ソートモード定数
# ------------------------------------------------------------------
_SORT_COUNT = 0
_SORT_NAME = 1
_SORT_MANUAL_ONLY = 2

_SORT_LABELS: list[str] = ["件数順", "名前順", "手動のみ"]

# 翻訳表示の原文 (英語) を表す言語キー。TagPanelWidget と同じく english を先頭に置く。
_ORIGINAL_LANGUAGE = "english"

# DB 一括操作 (タグ追加 / reject) の適用先 (値, 表示ラベル) (#1685)。
# 既定は従来の reject(DB) と同じ全ステージング。
DB_SCOPE_SELECTED = "selected"
DB_SCOPE_FILTERED = "filtered"
DB_SCOPE_ALL = "all"
_DB_SCOPE_CHOICES: list[tuple[str, str]] = [
    (DB_SCOPE_ALL, "全ステージング"),
    (DB_SCOPE_FILTERED, "絞り込み結果"),
    (DB_SCOPE_SELECTED, "選択中の画像"),
]


def _language_label(language: str) -> str:
    """言語コンボの表示ラベルを返す (日本語 / 原文は分かりやすい名前にする)。"""
    canonical = canonical_language_key(language)
    if canonical == "en":
        return "原文 (en)"
    if canonical == "ja":
        return "日本語 (ja)"
    return language


class StagingTagPanel(QWidget):
    """ステージング集合内タグの集計表示・絞り込み・行内アクションウィジェット。

    StagingTagAggregationService が返す TagCount リストをもとに、
    タグ×件数バー・ソート切替・インクリメンタル検索・行内アクションを提供する。
    ロジックは service に委譲し、ウィジェット自体は薄く保つ。

    2層色分け (ADR 0080):
        - 橙 (ACCENT 系) : 出力一時オーバーレイ操作 (overlay_*)
        - 青 (INFO 系) : DB 永続操作 (db_reject_everywhere_requested)

    Signals:
        filter_tag_changed: タグ行クリックで str を、リセットで None を emit。
        overlay_exclude_requested: ⊘ 出力除外ボタンクリックでタグ文字列を emit（橙）。
        overlay_replace_requested: ⇄ 置換確定でタグペア (from_tag, to_tag) を emit（橙）。
        db_reject_everywhere_requested: ✎ reject(DB) ボタンクリックでタグ文字列を emit（青）。
            適用先は ``db_target_scope()`` が返すスコープ (#1685)。
        db_add_tags_requested: 一括タグ追加で (正規化済みタグ list, スコープ str) を emit（青）。
    """

    # 公開シグナル契約（#949 が配線）
    filter_tag_changed = Signal(object)  # str | None
    overlay_exclude_requested = Signal(str)
    overlay_replace_requested = Signal(str, str)
    db_reject_everywhere_requested = Signal(str)
    db_add_tags_requested = Signal(list, str)  # (tags, scope)

    def __init__(
        self,
        service: StagingTagAggregationService | None = None,
        parent: QWidget | None = None,
    ) -> None:
        """StagingTagPanel を初期化する。

        Args:
            service: タグ集計サービス。画像 ID リストからタグ件数を集計する。
                None の場合は集計を行わず空表示で動作する (db_manager 不在時の縮退)。
            parent: 親ウィジェット。
        """
        super().__init__(parent)
        self._service = service

        # ステージング集合（load_tags で更新）
        self._image_ids: list[int] = []
        # 集計結果の全件（フィルタ前）
        self._all_tags: list[TagCount] = []
        # 現在表示中のタグ（フィルタ・ソート後）
        self._displayed_tags: list[TagCount] = []
        # 現在アクティブな絞り込みタグ
        self._active_filter_tag: str | None = None
        # 翻訳表示 (#1685): tag DB リーダー・タグ文字列→tag_id・tag_id→{言語: 翻訳}。
        self._reader: MergedTagReader | None = None
        self._tag_ids: dict[str, int] = {}
        self._tag_ids_stale = True
        self._translations: dict[int, dict[str, str]] = {}

        self._setup_ui()
        self._connect_signals()
        self._update_action_bar_visibility()

    # ------------------------------------------------------------------
    # UI construction
    # ------------------------------------------------------------------

    def _setup_ui(self) -> None:
        """UI コンポーネントを構築する。"""
        root = QVBoxLayout(self)
        root.setContentsMargins(8, 8, 8, 8)
        root.setSpacing(6)

        # ヘッダ: パネル名 + リセットボタン
        header = QHBoxLayout()
        header.setSpacing(6)
        title_label = QLabel("タグ集計")
        title_label.setStyleSheet(
            f"font-size: {theme.FONT_SIZE_H2}px; font-weight: {theme.FONT_WEIGHT_SEMIBOLD};"
            f" color: {theme.INK};"
        )
        header.addWidget(title_label, 1)

        # 翻訳表示の言語切替 (#1685、TagPanelWidget と同じく原文 english を先頭に置く)。
        self._language_combo = QComboBox()
        self._language_combo.setObjectName("tagLanguageCombo")
        self._language_combo.addItem(_language_label(_ORIGINAL_LANGUAGE), _ORIGINAL_LANGUAGE)
        self._language_combo.setEnabled(False)
        self._language_combo.setToolTip("タグの表示言語を切り替える（タグ DB の準備後に選べます）")
        self._language_combo.setStyleSheet(
            f"QComboBox {{ border: 1px solid {theme.LINE}; border-radius: {theme.RADIUS}px;"
            f" padding: 2px 6px; background: {theme.CARD}; color: {theme.INK};"
            f" font-size: {theme.FONT_SIZE_SMALL}px; }}"
        )
        header.addWidget(self._language_combo)

        self._reset_btn = QPushButton("全 N 枚に戻す")
        self._reset_btn.setObjectName("resetFilterBtn")
        self._reset_btn.setToolTip("タグ絞り込みを解除して全ステージング画像を表示する")
        self._reset_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._reset_btn.setStyleSheet(
            f"QPushButton {{ background: {theme.PAPER_SHADE}; color: {theme.INK_SOFT};"
            f" border: 1px solid {theme.LINE}; border-radius: {theme.RADIUS}px;"
            f" padding: 3px 10px; font-size: {theme.FONT_SIZE_SMALL}px; }}"
            f" QPushButton:hover {{ background: {theme.LINE}; color: {theme.INK}; }}"
        )
        header.addWidget(self._reset_btn)
        root.addLayout(header)
        root.addWidget(self._build_batch_area())

        # 検索 + ソート行
        ctrl_row = QHBoxLayout()
        ctrl_row.setSpacing(6)

        self._search_edit = QLineEdit()
        self._search_edit.setObjectName("tagSearchEdit")
        self._search_edit.setPlaceholderText("タグ名で絞り込み…")
        self._search_edit.setClearButtonEnabled(True)
        self._search_edit.setStyleSheet(
            f"QLineEdit {{ border: 1px solid {theme.LINE}; border-radius: {theme.RADIUS}px;"
            f" padding: 4px 6px; background: {theme.CARD}; color: {theme.INK};"
            f" font-size: {theme.FONT_SIZE_SMALL}px; }}"
            f" QLineEdit:focus {{ border-color: {theme.ACCENT}; }}"
        )
        ctrl_row.addWidget(self._search_edit, 1)

        self._sort_combo = QComboBox()
        self._sort_combo.setObjectName("sortCombo")
        for label in _SORT_LABELS:
            self._sort_combo.addItem(label)
        self._sort_combo.setCurrentIndex(_SORT_COUNT)
        self._sort_combo.setToolTip("ソート順を切り替える")
        self._sort_combo.setStyleSheet(
            f"QComboBox {{ border: 1px solid {theme.LINE}; border-radius: {theme.RADIUS}px;"
            f" padding: 3px 6px; background: {theme.CARD}; color: {theme.INK};"
            f" font-size: {theme.FONT_SIZE_SMALL}px; }}"
        )
        ctrl_row.addWidget(self._sort_combo)
        root.addLayout(ctrl_row)

        # サマリラベル
        self._summary_label = QLabel("")
        self._summary_label.setObjectName("summaryLabel")
        self._summary_label.setStyleSheet(f"color: {theme.INK_MUTED}; font-size: {theme.FONT_SIZE_META}px;")
        root.addWidget(self._summary_label)

        # タグリスト
        self._list_widget = QListWidget()
        self._list_widget.setObjectName("tagListWidget")
        self._list_widget.setSelectionMode(QListWidget.SelectionMode.SingleSelection)
        self._list_widget.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self._list_widget.setStyleSheet(
            f"QListWidget {{ border: 1px solid {theme.LINE}; border-radius: {theme.RADIUS}px;"
            f" background: {theme.CARD}; font-size: {theme.FONT_SIZE_SMALL}px; }}"
            f" QListWidget::item {{ padding: 4px 6px; border-bottom: 1px solid {theme.LINE}; }}"
            f" QListWidget::item:selected {{ background: {theme.ACCENT_SOFT};"
            f" color: {theme.ACCENT_HOVER}; }}"
            f" QListWidget::item:hover {{ background: {theme.PAPER_SHADE}; }}"
        )
        root.addWidget(self._list_widget, 1)

        # 行内アクションバー（選択行あり時のみ表示）
        self._action_bar = QWidget()
        self._action_bar.setObjectName("actionBar")
        action_layout = QVBoxLayout(self._action_bar)
        action_layout.setContentsMargins(0, 4, 0, 0)
        action_layout.setSpacing(4)

        # アクション対象タグ表示
        self._action_tag_label = QLabel("")
        self._action_tag_label.setObjectName("actionTagLabel")
        self._action_tag_label.setStyleSheet(
            f"font-size: {theme.FONT_SIZE_SMALL}px; font-weight: {theme.FONT_WEIGHT_MEDIUM};"
            f" color: {theme.INK};"
        )
        action_layout.addWidget(self._action_tag_label)

        # ボタン行（⊘ 出力除外 / ✎ reject(DB)）
        btn_row = QHBoxLayout()
        btn_row.setSpacing(4)

        # ⊘ 出力除外（橙 = 出力一時オーバーレイ）
        self._exclude_btn = QPushButton("⊘ 出力除外")
        self._exclude_btn.setObjectName("excludeBtn")
        self._exclude_btn.setToolTip("選択タグをこのエクスポートから除外する（一時オーバーレイ）")
        self._exclude_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._exclude_btn.setStyleSheet(
            f"QPushButton {{ background: {theme.ACCENT_SOFT}; color: {theme.ACCENT_HOVER};"
            f" border: 1px solid {theme.ACCENT_BORDER}; border-radius: {theme.RADIUS}px;"
            f" padding: 4px 8px; font-size: {theme.FONT_SIZE_SMALL}px; }}"
            f" QPushButton:hover {{ background: {theme.ACCENT}; color: {theme.TEXT_ON_ACCENT}; }}"
        )
        btn_row.addWidget(self._exclude_btn)

        # ✎ reject(DB)（青 = DB 永続）
        self._db_reject_btn = QPushButton("✎ reject(DB)")
        self._db_reject_btn.setObjectName("dbRejectBtn")
        self._db_reject_btn.setToolTip(
            "選択タグを「DB 一括操作の適用先」の画像で DB 永続 reject する（取り消し不可）"
        )
        self._db_reject_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._db_reject_btn.setStyleSheet(
            f"QPushButton {{ background: {theme.INFO_SOFT}; color: {theme.INFO};"
            f" border: 1px solid {theme.INFO_BORDER}; border-radius: {theme.RADIUS}px;"
            f" padding: 4px 8px; font-size: {theme.FONT_SIZE_SMALL}px; }}"
            f" QPushButton:hover {{ background: {theme.INFO}; color: {theme.TEXT_ON_ACCENT}; }}"
        )
        btn_row.addWidget(self._db_reject_btn)
        btn_row.addStretch(1)
        action_layout.addLayout(btn_row)

        # ⇄ 置換行（from→to 入力）
        replace_row = QHBoxLayout()
        replace_row.setSpacing(4)
        replace_label = QLabel("⇄ 置換:")
        replace_label.setStyleSheet(f"color: {theme.INK_SOFT}; font-size: {theme.FONT_SIZE_SMALL}px;")
        replace_row.addWidget(replace_label)

        self._replace_to_edit = QLineEdit()
        self._replace_to_edit.setObjectName("replaceToEdit")
        self._replace_to_edit.setPlaceholderText("新しいタグ名を入力…")
        self._replace_to_edit.setStyleSheet(
            f"QLineEdit {{ border: 1px solid {theme.LINE}; border-radius: {theme.RADIUS}px;"
            f" padding: 3px 6px; background: {theme.CARD}; color: {theme.INK};"
            f" font-size: {theme.FONT_SIZE_SMALL}px; }}"
            f" QLineEdit:focus {{ border-color: {theme.ACCENT}; }}"
        )
        replace_row.addWidget(self._replace_to_edit, 1)
        # 置換先タグの補完 (共通部品、Issue #1439)
        self._replace_to_suggestion = TagSuggestionWidget(self)
        self._replace_to_suggestion.attach_line_edit(
            self._replace_to_edit, multi_tag=False, connect_text_edited=True
        )

        self._replace_btn = QPushButton("置換")
        self._replace_btn.setObjectName("replaceBtn")
        self._replace_btn.setToolTip("選択タグを入力したタグに置換する（一時オーバーレイ）")
        self._replace_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._replace_btn.setStyleSheet(
            f"QPushButton {{ background: {theme.ACCENT_SOFT}; color: {theme.ACCENT_HOVER};"
            f" border: 1px solid {theme.ACCENT_BORDER}; border-radius: {theme.RADIUS}px;"
            f" padding: 3px 10px; font-size: {theme.FONT_SIZE_SMALL}px; }}"
            f" QPushButton:hover {{ background: {theme.ACCENT}; color: {theme.TEXT_ON_ACCENT}; }}"
        )
        replace_row.addWidget(self._replace_btn)
        action_layout.addLayout(replace_row)

        root.addWidget(self._action_bar)

    def _build_batch_area(self) -> QWidget:
        """DB 一括操作 (タグ追加) と適用先スコープの領域を構築する (#1685、青=DB 永続)。"""
        area = QWidget()
        area.setObjectName("batchTagArea")
        area.setStyleSheet(
            f"QWidget#batchTagArea {{ background: {theme.INFO_SOFT};"
            f" border: 1px solid {theme.INFO_BORDER}; border-radius: {theme.RADIUS}px; }}"
        )
        layout = QVBoxLayout(area)
        layout.setContentsMargins(6, 6, 6, 6)
        layout.setSpacing(4)

        scope_row = QHBoxLayout()
        scope_row.setSpacing(6)
        scope_label = QLabel("DB 一括操作の適用先")
        scope_label.setStyleSheet(
            f"color: {theme.INFO}; font-size: {theme.FONT_SIZE_SMALL}px;"
            f" font-weight: {theme.FONT_WEIGHT_SEMIBOLD};"
        )
        scope_row.addWidget(scope_label, 1)
        self._db_scope_combo = QComboBox()
        self._db_scope_combo.setObjectName("dbScopeCombo")
        for value, label in _DB_SCOPE_CHOICES:
            self._db_scope_combo.addItem(label, value)
        self._db_scope_combo.setToolTip("一括タグ追加と reject(DB) を適用する画像の範囲")
        scope_row.addWidget(self._db_scope_combo)
        layout.addLayout(scope_row)

        add_row = QHBoxLayout()
        add_row.setSpacing(4)
        self._batch_tag_edit = QLineEdit()
        self._batch_tag_edit.setObjectName("batchTagEdit")
        self._batch_tag_edit.setPlaceholderText("一括追加するタグ（カンマ区切り・日本語入力で候補）…")
        self._batch_tag_edit.setStyleSheet(
            f"QLineEdit {{ border: 1px solid {theme.INFO_BORDER}; border-radius: {theme.RADIUS}px;"
            f" padding: 3px 6px; background: {theme.CARD}; color: {theme.INK};"
            f" font-size: {theme.FONT_SIZE_SMALL}px; }}"
        )
        add_row.addWidget(self._batch_tag_edit, 1)
        # 日本語入力からの翻訳補完 (共通部品 TagSuggestionWidget、カンマ区切り複数タグ)。
        self._batch_tag_suggestion = TagSuggestionWidget(self)
        self._batch_tag_suggestion.attach_line_edit(
            self._batch_tag_edit, multi_tag=True, connect_text_edited=True
        )

        self._batch_add_btn = QPushButton("一括追加(DB)")
        self._batch_add_btn.setObjectName("batchAddTagBtn")
        self._batch_add_btn.setToolTip("入力したタグを適用先の画像へ DB 保存で追加する")
        self._batch_add_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._batch_add_btn.setStyleSheet(
            f"QPushButton {{ background: {theme.INFO_SOFT}; color: {theme.INFO};"
            f" border: 1px solid {theme.INFO_BORDER}; border-radius: {theme.RADIUS}px;"
            f" padding: 3px 8px; font-size: {theme.FONT_SIZE_SMALL}px; }}"
            f" QPushButton:hover {{ background: {theme.INFO}; color: {theme.TEXT_ON_ACCENT}; }}"
        )
        add_row.addWidget(self._batch_add_btn)
        layout.addLayout(add_row)
        return area

    def _connect_signals(self) -> None:
        """内部シグナルを接続する。"""
        self._search_edit.textChanged.connect(self._on_search_changed)
        self._sort_combo.currentIndexChanged.connect(self._on_sort_changed)
        self._list_widget.currentItemChanged.connect(self._on_item_selection_changed)
        # 選択解除（clearSelection / 空白クリック）でもアクションバーを更新する。
        # currentItemChanged は選択解除では発火しないことがあるため両方を繋ぐ。
        self._list_widget.itemSelectionChanged.connect(self._on_item_selection_changed)
        self._list_widget.itemClicked.connect(self._on_item_clicked)
        self._reset_btn.clicked.connect(self._on_reset_clicked)
        self._exclude_btn.clicked.connect(self._on_exclude_clicked)
        self._db_reject_btn.clicked.connect(self._on_db_reject_clicked)
        self._replace_btn.clicked.connect(self._on_replace_clicked)
        self._batch_add_btn.clicked.connect(self._on_batch_add_clicked)
        self._batch_tag_edit.returnPressed.connect(self._on_batch_add_clicked)
        self._language_combo.currentIndexChanged.connect(self._on_language_changed)

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def set_tag_suggestion_service(self, service: TagSuggestionService | None) -> None:
        """置換先タグ入力欄の補完候補ソースを設定する (Issue #1439)。

        Args:
            service: タグ候補を返す TagSuggestionService。None で補完を無効化する。
        """
        self._replace_to_suggestion.set_tag_suggestion_service(service)
        self._batch_tag_suggestion.set_tag_suggestion_service(service)

    def set_merged_reader(self, reader: MergedTagReader | None) -> None:
        """翻訳表示に使う tag DB リーダーを設定し、言語コンボを作り直す (#1685)。

        選択中の言語は候補に残っていれば維持する。None で原文表示だけに戻す。

        Args:
            reader: 翻訳と言語一覧を引く MergedTagReader。
        """
        self._reader = reader
        self._translations.clear()
        current = self.current_language()
        languages: list[str] = []
        if reader is not None:
            try:
                languages = list(reader.get_tag_languages())
            except (SQLAlchemyError, RuntimeError, ValueError) as e:
                logger.warning(f"タグ言語一覧の取得に失敗 (原文表示で継続): {e}")
        self._language_combo.blockSignals(True)
        self._language_combo.clear()
        self._language_combo.addItem(_language_label(_ORIGINAL_LANGUAGE), _ORIGINAL_LANGUAGE)
        for language in dedupe_languages_by_family(languages):
            if canonical_language_key(language) != "en":
                self._language_combo.addItem(_language_label(language), language)
        index = self._language_combo.findData(current)
        self._language_combo.setCurrentIndex(index if index >= 0 else 0)
        self._language_combo.blockSignals(False)
        self._language_combo.setEnabled(reader is not None and self._language_combo.count() > 1)
        self._refresh_list()

    def current_language(self) -> str:
        """翻訳表示に使っている言語キーを返す (原文表示なら ``english``)。"""
        data = self._language_combo.currentData()
        return str(data) if data else _ORIGINAL_LANGUAGE

    def set_current_language(self, language: str) -> bool:
        """翻訳表示の言語を切り替える。候補に無い言語なら何もしない。

        Args:
            language: 言語キー (例: ``"ja"``)。エイリアス (``japanese``) も同じ族として扱う。

        Returns:
            切り替えられたら True。
        """
        for index in range(self._language_combo.count()):
            data = str(self._language_combo.itemData(index))
            if data in language_alias_keys(language) or data == language:
                self._language_combo.setCurrentIndex(index)
                return True
        return False

    def db_target_scope(self) -> str:
        """DB 一括操作 (タグ追加 / reject) の適用先スコープを返す (#1685)。

        Returns:
            ``"all"`` (全ステージング) / ``"filtered"`` (絞り込み結果) / ``"selected"`` (選択中の画像)。
        """
        return str(self._db_scope_combo.currentData())

    def set_db_target_scope(self, scope: str) -> None:
        """DB 一括操作の適用先スコープを設定する。未知の値は無視する。

        Args:
            scope: ``"all"`` / ``"filtered"`` / ``"selected"``。
        """
        index = self._db_scope_combo.findData(scope)
        if index >= 0:
            self._db_scope_combo.setCurrentIndex(index)

    def set_db_scope_counts(self, all_count: int, filtered_count: int, selected_count: int) -> None:
        """適用先コンボの件数表示を更新する (選択値は維持する)。

        Args:
            all_count: 全ステージング画像数。
            filtered_count: 絞り込み結果の画像数。
            selected_count: 選択中の画像数。
        """
        counts = {
            DB_SCOPE_ALL: all_count,
            DB_SCOPE_FILTERED: filtered_count,
            DB_SCOPE_SELECTED: selected_count,
        }
        for index, (value, label) in enumerate(_DB_SCOPE_CHOICES):
            self._db_scope_combo.setItemText(index, f"{label} ({counts[value]} 枚)")

    def load_tags(self, image_ids: list[int]) -> None:
        """ステージング集合の画像 ID を設定してタグ集計を更新する。

        StagingTagAggregationService に委譲してタグ件数を集計し、
        リストを再描画する。

        Args:
            image_ids: ステージング中の画像 ID リスト。
        """
        self._image_ids = list(image_ids)
        self._tag_ids_stale = True
        if self._service is None:
            self._all_tags = []
            logger.debug("StagingTagPanel.load_tags: 集計サービス未設定のため空表示")
        else:
            self._all_tags = self._service.aggregate(self._image_ids)
            logger.debug(f"StagingTagPanel.load_tags: images={len(image_ids)}, tags={len(self._all_tags)}")
        # アクティブフィルタをリセットして再描画。
        # 既にタグ絞り込み中だった場合は filter_tag_changed(None) を emit して、
        # 接続先サムネペインが古いタグで絞り込まれたまま取り残されるのを防ぐ。
        had_active_filter = self._active_filter_tag is not None
        self._active_filter_tag = None
        self._reset_btn.setText(f"全 {len(self._image_ids)} 枚に戻す")
        self._refresh_list()
        if had_active_filter:
            logger.debug("StagingTagPanel: load_tags がアクティブフィルタを解除 → filter_tag_changed(None)")
            self.filter_tag_changed.emit(None)

    def get_image_ids(self) -> list[int]:
        """現在のステージング画像 ID リストを返す。

        Returns:
            ステージング中の画像 ID のコピー。
        """
        return list(self._image_ids)

    def get_displayed_tags(self) -> list[TagCount]:
        """現在表示中の TagCount リストを返す（フィルタ・ソート後）。

        Returns:
            表示中の TagCount リストのコピー。
        """
        return list(self._displayed_tags)

    # ------------------------------------------------------------------
    # Internal: filtering / sorting / rendering
    # ------------------------------------------------------------------

    def _apply_filter_and_sort(self, tags: list[TagCount]) -> list[TagCount]:
        """タグリストを検索文字列とソートモードで絞り込み・並べ替える。

        Args:
            tags: フィルタ前の TagCount リスト。

        Returns:
            フィルタ・ソート済みの TagCount リスト。
        """
        query = self._search_edit.text().strip().lower()
        sort_mode = self._sort_combo.currentIndex()

        # ソートモードが「手動のみ」なら手動タグだけ先に絞る
        if sort_mode == _SORT_MANUAL_ONLY:
            tags = [t for t in tags if t.manual]

        # テキスト検索（部分一致）。翻訳表示中は翻訳文字列にも一致させる (#1685)。
        if query:
            tags = [
                t
                for t in tags
                if query in t.tag.lower() or query in (self.translated_label(t.tag) or "").lower()
            ]

        # ソート
        if sort_mode == _SORT_NAME:
            tags = sorted(tags, key=lambda t: t.tag)
        elif sort_mode == _SORT_MANUAL_ONLY:
            # 手動のみ: 件数降順・同数はタグ名昇順（aggregate() 済みのソートを維持）
            pass
        else:
            # 件数降順（aggregate() 既にソート済みだが明示的に）
            tags = sorted(tags, key=lambda t: (-t.count, t.tag))

        return tags

    def translated_label(self, tag: str) -> str | None:
        """現在の表示言語でのタグの翻訳を返す。原文表示・翻訳なしなら None。

        Args:
            tag: タグ文字列 (DB の値)。

        Returns:
            翻訳文字列。無ければ None。
        """
        language = self.current_language()
        if language == _ORIGINAL_LANGUAGE:
            return None
        tag_id = self._tag_ids.get(tag)
        if tag_id is None:
            return None
        return translation_for_language(self._translations.get(tag_id, {}), language)

    def _ensure_translations(self) -> None:
        """表示言語が原文以外のとき、表示対象タグの翻訳を tag DB から取得する (#1685)。

        ステージング集合が変わったら tag_id 対応を取り直し、未取得の tag_id だけを一括取得する。
        取得に失敗しても原文表示で継続する (翻訳は付加情報)。
        """
        if self._reader is None or self._service is None or self.current_language() == _ORIGINAL_LANGUAGE:
            return
        try:
            if self._tag_ids_stale:
                tag_ids = self._service.tag_ids_by_tag(self._image_ids)
                self._tag_ids = dict(tag_ids) if isinstance(tag_ids, dict) else {}
                self._tag_ids_stale = False
            missing = sorted({tid for tid in self._tag_ids.values() if tid not in self._translations})
            if not missing:
                return
            fetched = self._fetch_translations(self._reader, missing)
        except (SQLAlchemyError, RuntimeError, ValueError) as e:
            logger.warning(f"タグ翻訳の取得に失敗 (原文表示で継続): {e}")
            return
        self._translations.update(fetched)
        logger.debug(f"StagingTagPanel: タグ翻訳を取得 tag_ids={len(missing)}")

    @staticmethod
    def _fetch_translations(reader: MergedTagReader, tag_ids: list[int]) -> dict[int, dict[str, str]]:
        """tag_id ごとの ``{言語: 翻訳}`` を取得する (主訳を優先、TagMetadataWorker と同じ規則)。

        Args:
            reader: tag DB リーダー。
            tag_ids: 取得対象の tag_id。

        Returns:
            ``{tag_id: {language: translation}}``。翻訳の無い tag_id も空 dict で含める。
        """
        fetched: dict[int, dict[str, str]] = {tid: {} for tid in tag_ids}
        for tag_id, rows in reader.get_translations_batch(tag_ids).items():
            for row in rows:
                if row.language and row.translation:
                    fetched.setdefault(tag_id, {})[row.language] = row.translation
        # ユーザーが選んだ主訳を、当該言語の全エイリアスキーへ上書きする (#1084)。
        for tag_id, prefs in reader.get_preferred_translations_batch(tag_ids).items():
            bucket = fetched.setdefault(tag_id, {})
            for language, translation in prefs.items():
                if translation:
                    for key in language_alias_keys(language):
                        bucket[key] = translation
        return fetched

    def _refresh_list(self) -> None:
        """タグリストを再描画する。"""
        self._ensure_translations()
        self._displayed_tags = self._apply_filter_and_sort(list(self._all_tags))

        # リスト更新前に選択変更シグナルが飛ばないよう一時ブロック
        self._list_widget.blockSignals(True)
        self._list_widget.clear()
        self._list_widget.blockSignals(False)

        max_count = max((t.count for t in self._displayed_tags), default=1)

        for tag_count in self._displayed_tags:
            item = QListWidgetItem()
            # データとして TagCount を保持
            item.setData(Qt.ItemDataRole.UserRole, tag_count)
            # 表示テキスト: [✎] tag_name (N)
            manual_mark = " ✎" if tag_count.manual else ""
            translated = self.translated_label(tag_count.tag)
            name = f"{translated} ({tag_count.tag})" if translated else tag_count.tag
            display = f"{name}{manual_mark}  ({tag_count.count})"
            item.setText(display)
            # 件数バーをツールチップで表示
            bar_ratio = tag_count.count / max_count if max_count > 0 else 0
            bar_chars = round(bar_ratio * 20)
            bar_str = "█" * bar_chars + "░" * (20 - bar_chars)
            translation_line = f"翻訳: {translated}\n" if translated else ""
            item.setToolTip(
                f"{tag_count.tag}\n{translation_line}件数: {tag_count.count}\n"
                f"割合: {bar_str}\n"
                f"{'手動タグ ✎' if tag_count.manual else 'AI タグ'}"
            )
            self._list_widget.addItem(item)

        # サマリ更新
        shown = len(self._displayed_tags)
        total = len(self._all_tags)
        filter_note = f" (絞り込み中: {shown})" if shown < total else ""
        self._summary_label.setText(f"{total} タグ{filter_note} / {len(self._image_ids)} 枚")

        self._update_action_bar_visibility()

    # ------------------------------------------------------------------
    # Internal: action bar
    # ------------------------------------------------------------------

    def _selected_item(self) -> QListWidgetItem | None:
        """実際に選択状態にある行を返す。選択がなければ None。

        currentItem() は clearSelection() や空白部のクリックで選択が外れても
        古い行を指し続けるため、選択状態の判定には selectedItems() を使う。

        Returns:
            選択中のリストアイテム。選択なしなら None。
        """
        items = self._list_widget.selectedItems()
        return items[0] if items else None

    def _update_action_bar_visibility(self) -> None:
        """選択行があるときだけアクションバーを表示する。"""
        current = self._selected_item()
        self._action_bar.setVisible(current is not None)
        if current is not None:
            tag_count: TagCount = current.data(Qt.ItemDataRole.UserRole)
            translated = self.translated_label(tag_count.tag)
            target = f"{tag_count.tag}（{translated}）" if translated else tag_count.tag
            self._action_tag_label.setText(f"操作対象: {target}")
            # 置換入力をクリア（新しい選択ごとにリセット）
            self._replace_to_edit.clear()

    def _get_selected_tag(self) -> str | None:
        """選択中のタグ文字列を返す。選択なしなら None。

        Returns:
            選択中のタグ文字列。選択なしなら None。
        """
        current = self._selected_item()
        if current is None:
            return None
        tag_count: TagCount = current.data(Qt.ItemDataRole.UserRole)
        return tag_count.tag

    # ------------------------------------------------------------------
    # Slots: internal handlers
    # ------------------------------------------------------------------

    @Slot(str)
    def _on_search_changed(self, _text: str) -> None:
        """検索テキスト変更でリストを再フィルタする。"""
        self._refresh_list()

    @Slot(int)
    def _on_sort_changed(self, _index: int) -> None:
        """ソート切替でリストを再ソートする。"""
        self._refresh_list()

    @Slot(int)
    def _on_language_changed(self, _index: int) -> None:
        """表示言語の切替でタグ一覧を翻訳付きで再描画する (#1685)。"""
        logger.debug(f"StagingTagPanel: 表示言語を切替 language={self.current_language()!r}")
        self._refresh_list()

    @Slot()
    def _on_batch_add_clicked(self) -> None:
        """一括タグ追加: 入力をカンマで分割・正規化し db_add_tags_requested を emit する (#1685)。

        正規化は検索・アノテーションタブの一括追加 (``split_tag_input``) と同じ規則に揃える。
        有効なタグが無ければ何もしない。送信後は入力欄をクリアする。
        """
        tags = split_tag_input(self._batch_tag_edit.text())
        if not tags:
            logger.debug("StagingTagPanel: 一括追加の入力が空のため送らない")
            return
        scope = self.db_target_scope()
        logger.debug(f"StagingTagPanel: db_add_tags_requested emit tags={tags}, scope={scope!r}")
        self.db_add_tags_requested.emit(tags, scope)
        self._batch_tag_edit.clear()

    @Slot()
    def _on_item_selection_changed(self) -> None:
        """行選択変更でアクションバーを更新する。"""
        self._update_action_bar_visibility()

    @Slot(object)
    def _on_item_clicked(self, item: QListWidgetItem) -> None:
        """タグ行クリックで filter_tag_changed を emit する。

        Args:
            item: クリックされたリストアイテム。
        """
        tag_count: TagCount = item.data(Qt.ItemDataRole.UserRole)
        self._active_filter_tag = tag_count.tag
        logger.debug(f"StagingTagPanel: filter_tag_changed emit tag={tag_count.tag!r}")
        self.filter_tag_changed.emit(tag_count.tag)

    @Slot()
    def _on_reset_clicked(self) -> None:
        """「全 N 枚に戻す」ボタンで filter_tag_changed(None) を emit する。"""
        self._active_filter_tag = None
        # setCurrentRow(-1) で current item と selection を両方クリアする
        self._list_widget.setCurrentRow(-1)
        self._update_action_bar_visibility()
        logger.debug("StagingTagPanel: filter_tag_changed emit None (reset)")
        self.filter_tag_changed.emit(None)

    @Slot()
    def _on_exclude_clicked(self) -> None:
        """⊘ 出力除外ボタンで overlay_exclude_requested を emit する（橙=出力一時）。"""
        tag = self._get_selected_tag()
        if tag is None:
            return
        logger.debug(f"StagingTagPanel: overlay_exclude_requested emit tag={tag!r}")
        self.overlay_exclude_requested.emit(tag)

    @Slot()
    def _on_db_reject_clicked(self) -> None:
        """✎ reject(DB) ボタンで db_reject_everywhere_requested を emit する（青=DB永続）。"""
        tag = self._get_selected_tag()
        if tag is None:
            return
        logger.debug(f"StagingTagPanel: db_reject_everywhere_requested emit tag={tag!r}")
        self.db_reject_everywhere_requested.emit(tag)

    @Slot()
    def _on_replace_clicked(self) -> None:
        """⇄ 置換ボタンで overlay_replace_requested を emit する（橙=出力一時）。

        to_tag が空、または from_tag と同じ場合は何もしない。
        """
        from_tag = self._get_selected_tag()
        if from_tag is None:
            return
        # 置換先を正規化する（アンダースコア除去・空白整形）。apply_overlay は to_tag を
        # convert 前タグとして扱い、DatasetExportService がカンマ連結するため、
        # 未正規化テキストやカンマ混入は余分なタグ・不正出力の原因になる。
        to_tag = TagCleaner.clean_format(self._replace_to_edit.text()).strip()
        if not to_tag:
            logger.debug("StagingTagPanel: 置換先タグが空のため overlay_replace_requested を送らない")
            return
        if "," in to_tag:
            logger.debug(f"StagingTagPanel: 置換先にカンマが含まれるため送らない: {to_tag!r}")
            return
        # 正規化後の form が選択タグと等価なら no-op（emit する from_tag は per-image タグと
        # 突き合わせるため生値のまま、比較だけ正規化して underscore 差を吸収する）。
        if from_tag == to_tag or TagCleaner.clean_format(from_tag).strip() == to_tag:
            logger.debug("StagingTagPanel: from_tag == to_tag のため overlay_replace_requested を送らない")
            return
        logger.debug(f"StagingTagPanel: overlay_replace_requested emit from={from_tag!r}, to={to_tag!r}")
        self.overlay_replace_requested.emit(from_tag, to_tag)

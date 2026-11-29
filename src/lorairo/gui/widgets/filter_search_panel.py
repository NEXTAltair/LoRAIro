# src/lorairo/gui/widgets/filter_search_panel.py
"""FilterSearchPanel: 統合検索・フィルタパネル (mediator)。

ADR 0036 に基づき、以下の sub-component を composition で保持する mediator:

- `PipelineStateMachine` (Qt-free): 6 状態の遷移ロジック
- `TagSuggestionWidget`: タグオートコンプリート + 非同期タスク
- `CountEstimateWidget`: 件数見積もり + 非同期タスク
- `FavoriteFilterPanel`: お気に入りフィルタの保存・読込・削除
- `SearchFacetsSidebar`: 手動編集・レビュー・エラー・使用モデル・登録日ヒストグラムのファセット

画面の並び (Issue #1681) は ``FilterSearchPanel.ui`` の 1 か所で決まる:

1. キーワード・タグ (常設、折りたたまない) とお気に入り
2. 効いている条件の一覧 (× で個別に外す)
3. 折りたためるまとまり (画像の状態 / レーティングとスコア / 解像度 / 登録日 / データセット /
   使用モデル / 生成メタデータ)
4. 該当件数・クリア・検索実行 (スクロール位置によらず常に見える)

コードで作る部品は、.ui の名前付きの置き場 (``*Host``) に入れるだけで並びを変えない。
条件は「検索実行」を押すか、キーワード欄で Enter を押したときだけ検索に反映する。

Signal/Slot 流通ルール (ADR 0036 §3):
- Sub-widget 同士の直接接続禁止
- Sub-widget → Parent はコールバック / シグナル経由
- Parent (mediator) が他 sub-widget や Service を呼ぶ
"""

from dataclasses import dataclass, replace
from datetime import date, datetime
from functools import partial
from typing import TYPE_CHECKING, Any, cast

from PySide6.QtCore import QPoint, QRect, QSize, Qt, QTimer, Signal, Slot
from PySide6.QtGui import QCloseEvent
from PySide6.QtWidgets import (
    QButtonGroup,
    QComboBox,
    QHBoxLayout,
    QLabel,
    QLayout,
    QLayoutItem,
    QProgressBar,
    QPushButton,
    QToolButton,
    QWidget,
)

from ...domain.registration_date_range import (
    PRESET_ALL,
    PRESET_CUSTOM,
    PRESET_LAST_7_DAYS,
    PRESET_LAST_30_DAYS,
    PRESET_TODAY,
    PRESET_YESTERDAY,
    LocalDayRange,
    coerce_saved_day,
    local_today,
    match_preset,
    preset_day_range,
    to_utc_bounds,
)
from ...gui.designer.FilterSearchPanel_ui import Ui_FilterSearchPanel
from ...gui.services.operation_events import OperationOutcome, OperationType, WorkerOperationEvent
from ...services import search_condition_summary as summary
from ...services.search_condition_summary import describe_search_conditions
from ...services.search_models import SearchConditions
from ...utils.log import logger
from .. import theme
from ..workers.manager import WorkerManager
from ..workers.search_facets_worker import SearchFacetsResult, SearchFacetsWorker
from .count_estimate import CountEstimateWidget
from .custom_range_slider import CustomRangeSlider
from .ds_no_scroll_combo_box import install_no_scroll_wheel_guard
from .ds_removable_chip import RemovableChip
from .ds_segmented_control import DsSegmentedControl
from .favorite_filter import FavoriteFilterPanel
from .pipeline_state import PipelineState, PipelineStateMachine
from .search_facets_sidebar import SearchFacetsSidebar
from .tag_suggestion import TagSuggestionWidget

__all__ = ["FilterSearchPanel"]

if TYPE_CHECKING:
    from collections.abc import Callable

    from ...database.filter_criteria import ImageFilterCriteria
    from ...database.repository.dataset import VersionSummary
    from ...services.tag_suggestion_service import TagSuggestionService
    from ..services.search_filter_service import SearchFilterService
    from ..services.worker_service import WorkerService


# レーティング chip の選択肢 (filter_value, 表示ラベル)。番兵 UNRATED は手動・AI とも「未設定」と
# 表示し、その行のレーティングが無い画像だけを選ぶ (Issue #811 / #1681)。
_RATING_OPTIONS: list[tuple[str, str]] = [
    ("PG", "PG"),
    ("PG-13", "PG-13"),
    ("R", "R"),
    ("X", "X"),
    ("XXX", "XXX"),
    ("UNRATED", summary.RATING_VALUE_LABELS["UNRATED"]),
]
_RATING_COMBINE_OPTIONS: list[tuple[str, str]] = [("and", "両方に一致"), ("or", "どちらかに一致")]

# 登録日のクイック選択 (単一選択チップ, ADR 0100)。「すべて」= 登録日フィルタなし。
_DATE_PRESET_OPTIONS: list[tuple[str, str]] = [
    (PRESET_ALL, "すべて"),
    (PRESET_TODAY, "今日"),
    (PRESET_YESTERDAY, "昨日"),
    (PRESET_LAST_7_DAYS, "7日"),
    (PRESET_LAST_30_DAYS, "30日"),
    (PRESET_CUSTOM, "カスタム"),
]

# 最低解像度 (Issue #1681)。データは None (指定なし) / int (px) / _CUSTOM_MIN_RESOLUTION (任意指定)。
_CUSTOM_MIN_RESOLUTION = "custom"
_MIN_RESOLUTION_PRESETS: list[int] = [512, 768, 1024, 1536]
_MIN_RESOLUTION_SIDE_OPTIONS: list[tuple[str, str]] = list(summary.MIN_RESOLUTION_SIDE_LABELS.items())

_GENERATION_STATUS_OPTIONS: list[tuple[str | None, str]] = [
    (None, "全て"),
    ("none", "生成メタデータなし (none)"),
    ("parsed", "解析済み (parsed)"),
    ("partial", "部分解析 (partial)"),
    ("unsupported", "未対応形式 (unsupported)"),
    ("failed", "解析失敗 (failed)"),
]
_GENERATION_TOOL_OPTIONS: list[tuple[str | None, str]] = [
    (None, "全て"),
    ("a1111", "A1111 / SD WebUI"),
    ("comfyui", "ComfyUI"),
    ("unknown", "不明 (unknown)"),
]
# 保存済みお気に入りに残る旧表記 → 現行の値 (Issue #1483 / #1567)
_GENERATION_VALUE_ALIASES: dict[str, str] = {"no_metadata": "none", "sd_webui": "a1111"}

# 「効いている条件」のチップ本文の最大表示幅 (px)。超える部分は省略し、全文はツールチップに出す。
_ACTIVE_CHIP_TEXT_MAX_WIDTH = 200

# 「効いている条件」の key → 属するまとまり (Issue #1681)。まとまりの見出しの件数に使う。
_SECTION_KEYS: dict[str, frozenset[str]] = {
    "image_state": frozenset(
        {
            summary.KEY_ONLY_UNTAGGED,
            summary.KEY_ONLY_UNCAPTIONED,
            summary.KEY_EXCLUDE_DUPLICATES,
            summary.KEY_MANUAL_EDIT,
            summary.KEY_REVIEWED,
            summary.KEY_REVIEW_WARNINGS,
            summary.KEY_ERROR_STATE,
        }
    ),
    "rating_score": frozenset(
        {summary.KEY_MANUAL_RATING, summary.KEY_AI_RATING, summary.KEY_RATING_COMBINE, summary.KEY_SCORE}
    ),
    "resolution": frozenset({summary.KEY_MIN_RESOLUTION}),
    "date": frozenset({summary.KEY_DATE}),
    "dataset": frozenset({summary.KEY_DATASET, summary.KEY_DATASET_VERSION}),
    "model": frozenset({summary.KEY_MODEL}),
    "generation": frozenset(
        {
            summary.KEY_GENERATION_STATUS,
            summary.KEY_GENERATION_TOOL,
            summary.KEY_GENERATION_MODEL,
            summary.KEY_GENERATION_LORA,
            summary.KEY_GENERATION_PROMPT,
        }
    ),
}


def _rating_chip_qss(active: bool) -> str:
    """レーティング chip トグル 1 個分の QSS を返す (DS chip 文法、borders-not-shadows)。

    active = accent-soft 塗り + accent border + accent-hover 文字。inactive = card 地 +
    line border + ink-soft 文字 (hover で line-strong 強調)。ハードコード hex/px は使わず
    theme token のみを参照する (Issue #782 token / #811)。

    Args:
        active: chip が選択状態か。

    Returns:
        QPushButton 用の QSS 文字列。
    """
    if active:
        return (
            f"QPushButton {{ background-color: {theme.ACCENT_SOFT}; color: {theme.ACCENT_HOVER};"
            f" border: {theme.BORDER_WIDTH}px solid {theme.ACCENT_BORDER};"
            f" border-radius: {theme.RADIUS_CHIP}px; padding: 2px 10px;"
            f" font-size: {theme.FONT_SIZE_SMALL}px; font-weight: {theme.FONT_WEIGHT_SEMIBOLD}; }}"
        )
    return (
        f"QPushButton {{ background-color: {theme.CARD}; color: {theme.INK_SOFT};"
        f" border: {theme.BORDER_WIDTH}px solid {theme.LINE}; border-radius: {theme.RADIUS_CHIP}px;"
        f" padding: 2px 10px; font-size: {theme.FONT_SIZE_SMALL}px;"
        f" font-weight: {theme.FONT_WEIGHT_MEDIUM}; }}"
        f" QPushButton:hover {{ border-color: {theme.LINE_STRONG}; color: {theme.INK}; }}"
    )


class RatingChipToggleRow(QWidget):
    """レーティング値などを選択する chip トグルボタン行 (Issue #811)。

    checkable な flat ``QPushButton`` を ``QButtonGroup`` で束ねる。``exclusive=False``
    でマルチセレクト (レーティング選択集合 = OR)、``exclusive=True`` で単一選択
    として使う。選択変更時に :data:`changed` を emit する。
    """

    changed = Signal()

    def __init__(
        self,
        options: list[tuple[str, str]],
        *,
        exclusive: bool,
        default: str | None = None,
        parent: QWidget | None = None,
    ) -> None:
        """chip 行を構築する。

        Args:
            options: (filter_value, 表示ラベル) のリスト。
            exclusive: 単一選択にするか (True) マルチセレクトにするか (False)。
            default: 初期選択する filter_value (主に exclusive トグル用)。
            parent: 親 widget。
        """
        super().__init__(parent)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(4)

        self._group = QButtonGroup(self)
        self._group.setExclusive(exclusive)
        self._buttons: dict[str, QPushButton] = {}
        for value, label in options:
            button = QPushButton(label, self)
            button.setCheckable(True)
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            checked = value == default
            button.setChecked(checked)
            button.setStyleSheet(_rating_chip_qss(checked))
            button.toggled.connect(self._make_toggle_handler(button))
            self._group.addButton(button)
            self._buttons[value] = button
            layout.addWidget(button)
        layout.addStretch()

    def _make_toggle_handler(self, button: QPushButton) -> "Callable[[bool], None]":
        """chip の checked 状態に応じて QSS を更新し changed を emit するハンドラを返す。"""

        def handler(checked: bool) -> None:
            button.setStyleSheet(_rating_chip_qss(checked))
            self.changed.emit()

        return handler

    def selected_values(self) -> list[str]:
        """選択中の filter_value を選択順 (定義順) で返す。"""
        return [value for value, button in self._buttons.items() if button.isChecked()]

    def value(self) -> str | None:
        """単一選択トグルの現在値を返す (未選択時 None)。"""
        selected = self.selected_values()
        return selected[0] if selected else None

    def set_value(self, value: str) -> None:
        """指定 value を選択状態にする (排他グループでは他を自動解除)。"""
        button = self._buttons.get(value)
        if button is not None:
            button.setChecked(True)

    def clear(self) -> None:
        """全 chip を未選択にする (非排他グループ用)。"""
        for button in self._buttons.values():
            button.setChecked(False)


class _FlowLayout(QLayout):
    """子を左から右へ並べ、幅が足りなければ折り返すレイアウト (Qt の Flow Layout Example と同じ形)。

    「効いている条件」のチップを並べるのに使う。高さは幅から決まる (heightForWidth)。
    """

    def __init__(self, parent: QWidget | None = None, spacing: int = 4) -> None:
        super().__init__(parent)
        self._items: list[QLayoutItem] = []
        self._spacing = spacing
        self.setContentsMargins(0, 0, 0, 0)

    def addItem(self, item: QLayoutItem) -> None:
        self._items.append(item)

    def count(self) -> int:
        return len(self._items)

    def itemAt(self, index: int) -> QLayoutItem | None:
        return self._items[index] if 0 <= index < len(self._items) else None

    def takeAt(self, index: int) -> QLayoutItem | None:
        return self._items.pop(index) if 0 <= index < len(self._items) else None

    def expandingDirections(self) -> Qt.Orientation:
        return Qt.Orientation(0)

    def hasHeightForWidth(self) -> bool:
        return True

    def heightForWidth(self, width: int) -> int:
        return self._do_layout(QRect(0, 0, width, 0), apply=False)

    def setGeometry(self, rect: QRect) -> None:
        super().setGeometry(rect)
        self._do_layout(rect, apply=True)

    def sizeHint(self) -> QSize:
        return self.minimumSize()

    def minimumSize(self) -> QSize:
        size = QSize()
        for item in self._items:
            size = size.expandedTo(item.minimumSize())
        return size

    def _do_layout(self, rect: QRect, *, apply: bool) -> int:
        """子を折り返し配置し、必要な高さを返す。"""
        x, y, line_height = rect.x(), rect.y(), 0
        for item in self._items:
            hint = item.sizeHint()
            next_x = x + hint.width() + self._spacing
            if next_x - self._spacing > rect.right() + 1 and line_height > 0:
                x = rect.x()
                y += line_height + self._spacing
                next_x = x + hint.width() + self._spacing
                line_height = 0
            if apply:
                item.setGeometry(QRect(QPoint(x, y), hint))
            x = next_x
            line_height = max(line_height, hint.height())
        return y + line_height - rect.y()


@dataclass(frozen=True)
class _FilterSection:
    """折りたためるまとまり 1 つ (見出しのトグルと中身)。"""

    key: str
    title: str
    toggle: QToolButton
    body: QWidget


class FilterSearchPanel(QWidget):
    """統合検索・フィルターパネル (mediator)。

    キーワード・タグ検索と、折りたためる絞り込み条件のまとまりを持つ。
    Sub-component (Tag/Count/Favorite/Pipeline/Facets) を composition で保持する。
    """

    # お気に入りフィルター保存スキーマの版数 (#1060)。
    # 3 (Issue #1681): 最低解像度とデータセット / 版を追加し、解像度の固定サイズ・アスペクト比・
    # 「未設定を含める」を廃止した。2 以前の保存はこれらの新しい条件なしとして読む。
    # 旧形式 (version キー無し) は _migrate_legacy_conditions で変換する。
    CONDITIONS_SCHEMA_VERSION = 3

    # シグナル
    filter_cleared = Signal()
    search_requested = Signal(dict)  # search_conditions
    search_cancel_requested = Signal()
    # ファセット取得 worker (背景スレッド) から GUI スレッドへ結果を渡す内部 Signal (#1438)。
    _facets_loaded = Signal(int, object)  # generation, SearchFacetsResult | None

    # 大量検索結果の警告閾値 (#1064)
    LARGE_RESULT_WARNING_THRESHOLD = 10000

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)

        # === 依存注入される Service ===
        self.search_filter_service: SearchFilterService | None = None
        self.worker_service: WorkerService | None = None

        # === Sub-component の生成 (ADR 0036 §2) ===
        self._pipeline = PipelineStateMachine()
        self._pipeline.register_listener(self._on_pipeline_state_changed)

        self._tag_suggestion = TagSuggestionWidget(self)
        self._count_estimate = CountEstimateWidget(self)
        self._favorite_filter = FavoriteFilterPanel(self)
        self._search_facets_sidebar = SearchFacetsSidebar(self)

        # 現在の SearchWorker の ID
        self._current_search_worker_id: str | None = None
        self._search_in_progress: bool = False

        # ファセット (最近使ったモデル / 作成日ヒストグラム / データセットの版) の背景取得 (#1438)
        self._facets_manager: WorkerManager | None = None
        self._facets_generation = 0
        self._facets_loaded.connect(self._on_facets_loaded)

        # データセットの版 (確定済み) の一覧 (Issue #1681)
        self._dataset_versions: list[VersionSummary] = []
        # 版の一覧は背景で取得する。取得前にお気に入りなどで復元したデータセット / 版は、
        # 「存在しない」と捨てずに名前のまま保留し、一覧が届いたときに確かめる (PR #1690 Codex P2)。
        self._dataset_versions_loaded = False
        self._pending_dataset: tuple[str, str | None] | None = None
        # 最後に実行した検索の条件 (検索に渡す全条件)。未反映の変更の判定に使う。
        self._applied_conditions: dict[str, Any] | None = None
        # 「効いている条件」の表示中の内容 (同じなら作り直さない)
        self._shown_condition_labels: list[summary.ConditionLabel] = []

        # === UI 設定 ===
        self.ui = Ui_FilterSearchPanel()
        self.ui.setupUi(self)
        self._setup_custom_widgets()
        self._sections = self._setup_sections()
        self._removal_actions = self._build_removal_actions()
        self._setup_sub_components()
        self.connect_signals()
        self._refresh_condition_state()

        logger.debug("FilterSearchPanel initialized")

    # ============================================================
    # ===  UI セットアップ
    # ============================================================

    @staticmethod
    def _put_in_host(host: QWidget, widget: QWidget) -> None:
        """.ui の置き場 (``*Host``) に部品を入れる。並びは .ui が決める。"""
        layout = host.layout()
        if layout is not None:
            layout.addWidget(widget)

    def _setup_custom_widgets(self) -> None:
        """コードで作る部品を .ui の置き場へ入れ、選択肢と見た目を設定する。"""
        ui = self.ui
        ui.frameKeyword.setStyleSheet(
            f"QFrame#frameKeyword {{ background: {theme.CARD}; border-bottom: 1px solid {theme.LINE}; }}"
        )
        ui.frameActiveConditions.setStyleSheet(
            f"QFrame#frameActiveConditions {{ background: {theme.PAPER_SHADE};"
            f" border-bottom: 1px solid {theme.LINE}; }}"
        )
        ui.frameFooter.setStyleSheet(
            f"QFrame#frameFooter {{ background: {theme.CARD}; border-top: 1px solid {theme.LINE}; }}"
        )
        hint_qss = f"color: {theme.INK_MUTED}; font-size: {theme.FONT_SIZE_SMALL}px;"
        for hint in (
            ui.labelActiveConditionsTitle,
            ui.labelNoActiveConditions,
            ui.labelRatingHint,
            ui.labelResolutionHint,
            ui.labelDatasetHint,
        ):
            hint.setStyleSheet(hint_qss)
        ui.labelPendingChanges.setStyleSheet(f"color: {theme.WARN}; font-size: {theme.FONT_SIZE_SMALL}px;")
        # スクロール領域の外の枠は、中身の最小幅をパネルへ伝えない (伝わるとウィンドウを押し広げる)。
        # 中身が収まらない幅では、はみ出した分を切り詰める (PR #1690)
        for frame in (ui.frameKeyword, ui.frameActiveConditions, ui.frameFooter):
            frame.setMinimumWidth(1)

        # キーワード欄の下: お気に入り
        self._put_in_host(ui.favoriteFilterHost, self._favorite_filter)

        # 効いている条件: チップを折り返して並べる
        self._active_conditions_container = QWidget(ui.activeConditionsHost)
        self._active_conditions_layout = _FlowLayout(self._active_conditions_container)
        self._put_in_host(ui.activeConditionsHost, self._active_conditions_container)

        # 画像の状態: 手動編集 / レビュー / 要確認 / エラー (ファセット)
        self._put_in_host(ui.imageStateFacetsHost, self._search_facets_sidebar.status_section)

        # レーティング (Issue #811 chip / #1681 呼び名を「未設定」に統一) とスコア
        self._rating_chips = RatingChipToggleRow(_RATING_OPTIONS, exclusive=False)
        self._ai_rating_chips = RatingChipToggleRow(_RATING_OPTIONS, exclusive=False)
        # AND/OR 結合トグルは排他 (単一選択) のため DS 公式部品 DsSegmentedControl (#1105)
        self._rating_combine_toggle = DsSegmentedControl(_RATING_COMBINE_OPTIONS, value="and", size="small")
        self._put_in_host(ui.manualRatingHost, self._rating_chips)
        self._put_in_host(ui.aiRatingHost, self._ai_rating_chips)
        self._put_in_host(ui.ratingCombineHost, self._rating_combine_toggle)
        # スコア範囲スライダー (内部値 0-1000、表示 0.00-10.00)
        self.score_range_slider = CustomRangeSlider(min_value=0, max_value=1000)
        self.score_range_slider.set_score_mode()
        self._put_in_host(ui.scoreRangeHost, self.score_range_slider)

        # 解像度: 短辺 / 長辺 の最低サイズ (Issue #1681)
        self._min_resolution_side_control = DsSegmentedControl(
            _MIN_RESOLUTION_SIDE_OPTIONS, value="short", size="small"
        )
        self._put_in_host(ui.minResolutionSideHost, self._min_resolution_side_control)
        ui.comboMinResolution.addItem("指定なし", None)
        for px in _MIN_RESOLUTION_PRESETS:
            ui.comboMinResolution.addItem(f"{px}px 以上", px)
        ui.comboMinResolution.addItem("任意…", _CUSTOM_MIN_RESOLUTION)
        self._set_custom_min_resolution_visible(False)

        # 登録日 (ADR 0100): 状態は「有効か」と「スライダーの暦日範囲」の 2 つだけ。
        # クイック選択チップとヒストグラムはスライダーの値を書き換えるだけで、独自の範囲を持たない。
        self._date_preset_control = DsSegmentedControl(_DATE_PRESET_OPTIONS, value=PRESET_ALL, size="small")
        self._put_in_host(ui.datePresetHost, self._date_preset_control)
        self.date_range_slider = CustomRangeSlider()
        self.date_range_slider.set_date_range()
        self._put_in_host(ui.dateRangeSliderHost, self.date_range_slider)
        self._put_in_host(ui.dateHistogramHost, self._search_facets_sidebar.date_section)
        self._date_filter_enabled = False
        self._applying_date_state = False

        # データセット / 版 (Issue #1681)
        ui.comboDataset.addItem("指定なし", None)
        ui.comboDatasetVersion.addItem("すべての版", None)
        ui.comboDatasetVersion.setEnabled(False)

        # 使用モデル (ファセット)
        self._put_in_host(ui.modelFacetsHost, self._search_facets_sidebar.model_section)
        # ファセットの区画はすべて各まとまりへ移したので、サイドバー本体は表示しない
        self._search_facets_sidebar.hide()

        # 生成メタデータ (Issue #1483)
        for value, label in _GENERATION_STATUS_OPTIONS:
            ui.comboGenerationStatus.addItem(label, value)
        for value, label in _GENERATION_TOOL_OPTIONS:
            ui.comboGenerationTool.addItem(label, value)

        # フッター: 該当件数と進捗
        self._put_in_host(ui.countEstimateHost, self._count_estimate)
        self.progress_bar = QProgressBar()
        self.progress_bar.setVisible(False)
        self.progress_bar.setMaximum(100)
        self._status_label = QLabel()
        self._status_label.setStyleSheet(f"color: {theme.ERR}; font-size: {theme.FONT_SIZE_SMALL}px;")
        self._status_label.setWordWrap(True)
        self._status_label.setVisible(False)
        self._put_in_host(ui.progressHost, self.progress_bar)
        self._put_in_host(ui.progressHost, self._status_label)

        # QButtonGroup (論理演算子)
        self.logic_button_group = QButtonGroup(self)
        self.logic_button_group.addButton(ui.radioAnd)
        self.logic_button_group.addButton(ui.radioOr)

        # Issue #1567: スクロール中の意図しない値変更を防ぐホイールガード
        for combo in (
            ui.comboMinResolution,
            ui.spinMinResolution,
            ui.comboDataset,
            ui.comboDatasetVersion,
            ui.comboGenerationStatus,
            ui.comboGenerationTool,
        ):
            install_no_scroll_wheel_guard(combo)

    def _setup_sections(self) -> list[_FilterSection]:
        """折りたためるまとまりを .ui のトグルと中身から作る (並びは .ui のとおり)。"""
        ui = self.ui
        sections = [
            _FilterSection("image_state", "画像の状態", ui.toggleImageState, ui.bodyImageState),
            _FilterSection(
                "rating_score", "レーティングとスコア", ui.toggleRatingScore, ui.bodyRatingScore
            ),
            _FilterSection("resolution", "解像度", ui.toggleResolution, ui.bodyResolution),
            _FilterSection("date", "登録日", ui.toggleDate, ui.bodyDate),
            _FilterSection("dataset", "データセット", ui.toggleDataset, ui.bodyDataset),
            _FilterSection("model", "使用モデル", ui.toggleModel, ui.bodyModel),
            _FilterSection("generation", "生成メタデータ", ui.toggleGeneration, ui.bodyGeneration),
        ]
        toggle_qss = (
            f"QToolButton {{ border: none; text-align: left; padding: 4px 2px;"
            f" font-size: {theme.FONT_SIZE_SMALL}px; font-weight: {theme.FONT_WEIGHT_BOLD};"
            f" color: {theme.INK}; }}"
            f" QToolButton:hover {{ color: {theme.ACCENT_HOVER}; }}"
        )
        for section in sections:
            section.toggle.setStyleSheet(toggle_qss)
            section.toggle.toggled.connect(partial(self._on_section_toggled, section))
            self._apply_section_expanded(section, section.toggle.isChecked())
        return sections

    def _on_section_toggled(self, section: _FilterSection, expanded: bool) -> None:
        self._apply_section_expanded(section, expanded)

    @staticmethod
    def _apply_section_expanded(section: _FilterSection, expanded: bool) -> None:
        section.body.setVisible(expanded)
        section.toggle.setArrowType(Qt.ArrowType.DownArrow if expanded else Qt.ArrowType.RightArrow)

    def set_section_expanded(self, key: str, expanded: bool) -> None:
        """まとまり 1 つを開く / 閉じる。

        Args:
            key: まとまりの key (``image_state`` / ``rating_score`` / ``resolution`` / ``date`` /
                ``dataset`` / ``model`` / ``generation``)。
            expanded: 開くなら True。
        """
        for section in self._sections:
            if section.key == key:
                section.toggle.setChecked(expanded)
                self._apply_section_expanded(section, expanded)

    def is_section_expanded(self, key: str) -> bool:
        """まとまりが開いているかを返す。未知の key は False。"""
        return any(section.key == key and section.toggle.isChecked() for section in self._sections)

    def _build_removal_actions(self) -> "dict[str, Callable[[], None]]":
        """「効いている条件」の key → その条件をパネルから外す操作 (Issue #1681)。"""
        ui = self.ui
        facets = self._search_facets_sidebar
        return {
            summary.KEY_ONLY_UNTAGGED: partial(ui.checkboxOnlyUntagged.setChecked, False),
            summary.KEY_ONLY_UNCAPTIONED: partial(ui.checkboxOnlyUncaptioned.setChecked, False),
            summary.KEY_EXCLUDE_DUPLICATES: partial(ui.checkboxExcludeDuplicates.setChecked, False),
            summary.KEY_MANUAL_EDIT: partial(facets.reset_facet, "manual_edit_filter"),
            summary.KEY_REVIEWED: partial(facets.reset_facet, "reviewed_at_filter"),
            summary.KEY_REVIEW_WARNINGS: partial(facets.reset_facet, "annotation_review_warnings_only"),
            summary.KEY_ERROR_STATE: partial(facets.reset_facet, "error_state_filter"),
            summary.KEY_MODEL: partial(facets.reset_facet, "model_filter"),
            summary.KEY_MANUAL_RATING: self._rating_chips.clear,
            summary.KEY_AI_RATING: self._ai_rating_chips.clear,
            summary.KEY_RATING_COMBINE: partial(self._rating_combine_toggle.set_value, "and"),
            summary.KEY_SCORE: partial(self._reset_range_slider, self.score_range_slider),
            summary.KEY_MIN_RESOLUTION: partial(ui.comboMinResolution.setCurrentIndex, 0),
            summary.KEY_DATE: self._clear_date_filter,
            summary.KEY_DATASET: self._clear_dataset_condition,
            summary.KEY_DATASET_VERSION: self._clear_dataset_version_condition,
            summary.KEY_GENERATION_STATUS: partial(ui.comboGenerationStatus.setCurrentIndex, 0),
            summary.KEY_GENERATION_TOOL: partial(ui.comboGenerationTool.setCurrentIndex, 0),
            summary.KEY_GENERATION_MODEL: ui.lineEditGenerationModel.clear,
            summary.KEY_GENERATION_LORA: ui.lineEditGenerationLora.clear,
            summary.KEY_GENERATION_PROMPT: ui.lineEditGenerationPrompt.clear,
        }

    def _setup_sub_components(self) -> None:
        """Sub-component の依存と連携を設定する。"""
        # TagSuggestionWidget: lineEditSearch に attach し、enabled 判定を渡す
        self._tag_suggestion.attach_line_edit(
            self.ui.lineEditSearch,
            is_enabled_provider=lambda: self.ui.checkboxTags.isChecked(),
        )

        # CountEstimateWidget: 条件構築コールバックを渡す
        self._count_estimate.set_conditions_builder(
            lambda: self._build_search_conditions_from_ui(show_status=False),
        )

        # FavoriteFilterPanel: 条件 getter / applier を渡す
        self._favorite_filter.set_conditions_getter(self.get_current_conditions)
        self._favorite_filter.set_conditions_applier(self.apply_conditions)

    def connect_signals(self) -> None:
        """UI コンポーネントにシグナルを接続する。

        検索に反映するのは「検索実行」とキーワード欄 (および生成メタデータの入力欄) の Enter だけ。
        それ以外の値の変化は、件数の見積もりと「効いている条件」の表示だけを更新する (Issue #1681)。
        """
        ui = self.ui
        # 検索の実行
        ui.lineEditSearch.returnPressed.connect(self._on_search_requested)
        ui.lineEditGenerationModel.returnPressed.connect(self._on_search_requested)
        ui.lineEditGenerationLora.returnPressed.connect(self._on_search_requested)
        ui.lineEditGenerationPrompt.returnPressed.connect(self._on_search_requested)
        ui.buttonApply.clicked.connect(self._on_apply_clicked)
        ui.buttonClear.clicked.connect(self._on_clear_clicked)

        # キーワード
        ui.lineEditSearch.textEdited.connect(self._tag_suggestion.on_search_text_edited)
        ui.checkboxTags.toggled.connect(self._on_search_type_changed)
        ui.checkboxCaption.toggled.connect(self._on_search_type_changed)

        # 解像度・登録日・データセット
        ui.comboMinResolution.currentIndexChanged.connect(self._on_min_resolution_preset_changed)
        self._date_preset_control.value_changed.connect(self._on_date_preset_selected)
        self.date_range_slider.valueChanged.connect(self._on_date_range_changed)
        self._search_facets_sidebar.date_range_selected.connect(self._on_histogram_range_selected)
        ui.comboDataset.currentIndexChanged.connect(self._on_dataset_changed)

        # 値の変化 → 件数の見積もりと「効いている条件」の更新
        # _condition_kwargs() が読む入力は、すべてここ (または _set_date_filter_state /
        # _on_min_resolution_preset_changed / _on_dataset_changed) を通って未反映の表示まで届く。
        for signal in (
            ui.lineEditSearch.textChanged,
            ui.checkboxTags.toggled,
            ui.checkboxCaption.toggled,
            ui.radioAnd.toggled,
            ui.radioOr.toggled,
            ui.checkboxOnlyUntagged.toggled,
            ui.checkboxOnlyUncaptioned.toggled,
            ui.checkboxExcludeDuplicates.toggled,
            self._rating_chips.changed,
            self._ai_rating_chips.changed,
            self._rating_combine_toggle.value_changed,
            self.score_range_slider.valueChanged,
            self._min_resolution_side_control.value_changed,
            ui.spinMinResolution.valueChanged,
            ui.comboDatasetVersion.currentIndexChanged,
            ui.comboGenerationStatus.currentIndexChanged,
            ui.comboGenerationTool.currentIndexChanged,
            ui.lineEditGenerationModel.textChanged,
            ui.lineEditGenerationLora.textChanged,
            ui.lineEditGenerationPrompt.textChanged,
            self._search_facets_sidebar.facets_changed,
        ):
            signal.connect(self._on_filter_value_changed)

    # ============================================================
    # ===  依存注入 setter (外部 API)
    # ============================================================

    def set_search_filter_service(self, service: "SearchFilterService") -> None:
        """SearchFilterService を設定する。"""
        if service is None:
            raise ValueError("SearchFilterService cannot be None")

        if not hasattr(service, "create_search_conditions"):
            raise TypeError(f"Invalid SearchFilterService: missing required methods. Got: {type(service)}")

        if self.search_filter_service is not None:
            logger.warning(
                f"SearchFilterService置き換え: "
                f"old={type(self.search_filter_service)} -> new={type(service)}",
            )

        self.search_filter_service = service
        self._count_estimate.set_search_filter_service(service)
        logger.info(f"SearchFilterService set for FilterSearchPanel: {type(service)}")

        # TagSuggestionService を SearchFilterService 経由で初期化。tag DB が未準備なら補完なしで
        # 始め、準備完了後に refresh_tag_suggestion_reader() で後から有効化する (#1438)。
        self.refresh_tag_suggestion_reader()

        # モデルリスト・ヒストグラム・データセットの版は背景で取得する (GUI スレッドで DB を叩かない, #1438)
        self.refresh_search_facets()

    def refresh_tag_suggestion_reader(self) -> None:
        """準備済みの MergedTagReader からタグ補完を (再) 構成する。

        reader が未準備 (tag DB 初期化中 / 失敗) の場合は補完を無効にする。初期化は起動しない。
        """
        service = self.search_filter_service
        merged_reader = self._resolve_tag_suggestion_reader(service) if service is not None else None
        if merged_reader is not None:
            from ...services.tag_suggestion_service import TagSuggestionService

            self.set_tag_suggestion_service(TagSuggestionService(merged_reader))
        else:
            logger.debug("MergedTagReader not available: tag autocomplete disabled")
            self.set_tag_suggestion_service(None)

    def refresh_search_facets(self) -> None:
        """検索ファセット (モデル / ヒストグラム / データセットの版) を背景 worker で取得して反映する。

        取り込みや版の作成の完了後にも呼び、選択肢を読み直す (Issue #1681)。
        """
        service = self.search_filter_service
        if service is None:
            return
        if self._facets_manager is None:
            self._facets_manager = WorkerManager(self)
            self._facets_manager.worker_finished.connect(self._on_facets_worker_finished)
            self._facets_manager.worker_error.connect(self._on_facets_worker_error)
        self._facets_generation += 1
        generation = self._facets_generation
        worker_id = f"search_facets_{generation}"
        worker = SearchFacetsWorker(service)
        self._facets_manager.start_worker(worker_id, worker)

    def _on_facets_worker_finished(self, worker_id: str, result: object) -> None:
        if not worker_id.startswith("search_facets_"):
            return
        try:
            generation = int(worker_id.removeprefix("search_facets_"))
        except ValueError:
            return
        self._facets_loaded.emit(generation, result)

    def _on_facets_worker_error(self, worker_id: str, message: str) -> None:
        if not worker_id.startswith("search_facets_"):
            return
        try:
            generation = int(worker_id.removeprefix("search_facets_"))
        except ValueError:
            return
        self._on_facets_error(generation, str(message))

    def _on_facets_error(self, generation: int, message: str) -> None:
        logger.warning(f"検索ファセットの取得に失敗 (ファセットなしで継続): {message}")
        self._facets_loaded.emit(generation, None)

    @Slot(int, object)
    def _on_facets_loaded(self, generation: int, result: object) -> None:
        """取得済みファセットを反映する (古い世代の結果は捨てる)。"""
        if generation != self._facets_generation or not isinstance(result, SearchFacetsResult):
            return
        if result.model_ids is not None:
            self._search_facets_sidebar.update_models(result.model_ids)
        if result.histogram_bins is not None:
            self._search_facets_sidebar.update_histogram(result.histogram_bins)
        if isinstance(result.dataset_versions, list):
            self.set_dataset_versions(result.dataset_versions)

    @staticmethod
    def _resolve_tag_suggestion_reader(service: "SearchFilterService") -> Any:
        """SearchFilterService からタグ補完用 MergedTagReader を取得する。

        現行の DB manager は external tag DB を AnnotationRepository が所有する。
        旧テスト/旧経路との互換性のため、最後に repository.merged_reader も参照する。
        """
        db_manager = getattr(service, "db_manager", None)
        if db_manager is None:
            return None

        db_manager_attrs = getattr(db_manager, "__dict__", {})
        annotation_repo = db_manager_attrs.get("annotation_repo")
        # 初期化を起動しない peek を使う。tag DB の初期化 (HF Hub 確認) は背景 warm-up が担い、
        # GUI スレッドでブロックしない (#1438)。
        peek_merged_reader = getattr(annotation_repo, "peek_merged_reader", None)
        if callable(peek_merged_reader):
            try:
                merged_reader = peek_merged_reader()
            except Exception as e:
                logger.warning(f"MergedTagReader 取得に失敗: {e}")
            else:
                if merged_reader is not None:
                    return merged_reader

        repository = db_manager_attrs.get("repository")
        return getattr(repository, "merged_reader", None)

    def set_tag_suggestion_service(self, service: "TagSuggestionService | None") -> None:
        """TagSuggestionService を設定する (None でタグ補完を無効にする)。"""
        self._tag_suggestion.set_tag_suggestion_service(service)

    def set_worker_service(self, service: "WorkerService") -> None:
        """WorkerService を設定する。"""
        self.worker_service = service

        if self.worker_service:
            self.worker_service.operation_event.connect(self._on_worker_operation_event)
            self.worker_service.worker_batch_progress.connect(self._on_worker_batch_progress)

        logger.debug("WorkerService set for FilterSearchPanel")

    def set_favorite_filters_service(self, service: Any) -> None:
        """お気に入りフィルターの保存先 (FavoriteFiltersService) を設定する。"""
        self._favorite_filter.set_favorite_filters_service(service)

    # ============================================================
    # ===  closeEvent
    # ============================================================

    def closeEvent(self, event: QCloseEvent) -> None:
        """ウィジェット破棄時のクリーンアップ。"""
        self.shutdown()
        super().closeEvent(event)

    def shutdown(self) -> None:
        """ファセット取得 worker 等を止める。親ウィンドウ閉鎖時は closeEvent が届かないため公開する。"""
        self._tag_suggestion.cleanup()
        self._count_estimate.cleanup()
        self._facets_generation += 1  # 以降に届く結果は捨てる
        if self._facets_manager is not None:
            self._facets_manager.cancel_all_workers()

    # ============================================================
    # ===  Worker / Pipeline event handlers
    # ============================================================

    def _on_worker_operation_event(self, event: WorkerOperationEvent) -> None:
        """検索 operation event から検索パネル状態を更新する。"""
        if event.operation_type is not OperationType.SEARCH or not event.is_current:
            return

        if event.outcome is OperationOutcome.SUCCEEDED:
            self._on_search_finished(event.result)
        elif event.outcome in {
            OperationOutcome.FAILED,
            OperationOutcome.TERMINATED,
            OperationOutcome.UNRESPONSIVE,
        }:
            self._on_search_error(event.error or f"検索処理が終了しました: {event.outcome.value}")
        elif event.outcome is OperationOutcome.CANCELED:
            self._on_search_canceled(event.worker_id)

    def _on_search_finished(self, result: Any) -> None:
        """検索完了イベント処理。"""
        logger.debug("検索完了イベント受信")

        try:
            if hasattr(result, "total_count") and hasattr(result, "image_metadata"):
                count = result.total_count

                if count > 0:
                    self._pipeline.transition_to(PipelineState.LOADING_THUMBNAILS)
                else:
                    self._pipeline.transition_to(PipelineState.DISPLAYING)

                self.update_search_preview(count)
                logger.info(f"検索結果: {count}件")
            else:
                logger.error(f"無効な検索結果: {result}")
                self._pipeline.transition_to(PipelineState.ERROR)
        except Exception as e:
            logger.opt(exception=True).error(f"検索完了処理エラー: {e}")
            self._pipeline.transition_to(PipelineState.ERROR)
        finally:
            self._current_search_worker_id = None

    def _on_search_error(self, error: str) -> None:
        """検索エラーイベント処理。"""
        logger.error(f"検索エラー: {error}")
        self._current_search_worker_id = None
        self.set_error_state(error)

    def _on_search_canceled(self, worker_id: str) -> None:
        """検索キャンセルイベント処理。"""
        logger.info(f"検索キャンセル: {worker_id}")
        self._current_search_worker_id = None
        self._pipeline.transition_to(PipelineState.CANCELED)

    def _on_worker_batch_progress(self, worker_id: str, current: int, total: int, filename: str) -> None:
        """ワーカーのバッチ進捗処理 (動的進捗計算)。"""
        try:
            if worker_id == self._current_search_worker_id:
                if total > 0:
                    search_progress = current / total
                    overall_progress = search_progress * 0.3  # 30%まで
                    self.update_pipeline_progress(f"検索中... ({current}/{total})", overall_progress, 0.3)
                    logger.debug(f"Search batch progress: {current}/{total} -> {overall_progress:.1%}")
            elif (
                self.worker_service is not None
                and hasattr(self.worker_service, "current_thumbnail_worker_id")
                and worker_id == self.worker_service.current_thumbnail_worker_id
            ):
                if total > 0:
                    thumbnail_progress = current / total
                    overall_progress = 0.3 + (thumbnail_progress * 0.7)
                    self.update_pipeline_progress(
                        f"サムネイル読み込み中... ({current}/{total}) {filename}",
                        overall_progress,
                        1.0,
                    )
                    logger.debug(f"Thumbnail batch progress: {current}/{total} -> {overall_progress:.1%}")
        except Exception as e:
            logger.error(f"バッチ進捗処理エラー: {e}")

    # ============================================================
    # ===  Pipeline state listener + UI update
    # ============================================================

    def _on_pipeline_state_changed(self, old_state: PipelineState, new_state: PipelineState) -> None:
        """PipelineStateMachine の state 変更通知ハンドラ。"""
        del old_state  # signature 一致のため受け取るが未使用 (logger 出力は machine 側)
        self._update_ui_for_state(new_state)

    def set_search_in_progress(self, in_progress: bool) -> None:
        """検索実行中状態を設定し、検索ボタンのテキストを切り替える (#1549)。"""
        self._search_in_progress = bool(in_progress)
        self.ui.buttonApply.setText("中止" if self._search_in_progress else "検索実行")

    def set_error_state(self, message: str = "") -> None:
        """パイプラインをエラー状態へ遷移させ、エラー理由を表示する (#1549)。"""
        self._pipeline.set_error_state(message)

    def _update_ui_for_state(self, state: PipelineState) -> None:
        """状態に応じた UI 更新。"""
        if state == PipelineState.IDLE:
            self.set_search_in_progress(False)
            self.progress_bar.setVisible(False)
            self._hide_status_message()
        elif state == PipelineState.SEARCHING:
            self.set_search_in_progress(True)
            self.progress_bar.setVisible(True)
            self.progress_bar.setValue(10)
            self._hide_status_message()
        elif state == PipelineState.LOADING_THUMBNAILS:
            self.set_search_in_progress(True)
            self.progress_bar.setValue(30)
        elif state == PipelineState.DISPLAYING:
            self.set_search_in_progress(False)
            self.progress_bar.setValue(100)
        elif state in (PipelineState.ERROR, PipelineState.CANCELED):
            self.set_search_in_progress(False)
            self.progress_bar.setVisible(False)
            message = self._pipeline.state_messages.get(state, "")
            if message:
                self._show_status_message(message)

    def _show_status_message(self, message: str, auto_hide_ms: int = 0) -> None:
        """ステータスラベルにメッセージを表示する。"""
        self._status_label.setText(message)
        self._status_label.setVisible(True)
        if auto_hide_ms > 0:
            QTimer.singleShot(auto_hide_ms, self._hide_status_message)

    def _hide_status_message(self) -> None:
        """ステータスラベルを非表示にする。"""
        self._status_label.setVisible(False)
        self._status_label.clear()

    def hide_progress_after_completion(self) -> None:
        """パイプライン完全完了後にプログレスバーを非表示にする。"""
        if (
            self._current_search_worker_id is not None
            or self._pipeline.current_state == PipelineState.SEARCHING
        ):
            logger.debug("Skipping progress hide while search phase is active")
            return
        logger.debug("Progress hiding (pipeline completion; statusbar 通知に集約済み)")
        self.set_search_in_progress(False)
        if self._pipeline.current_state == PipelineState.LOADING_THUMBNAILS:
            self._pipeline.transition_to(PipelineState.DISPLAYING)
        self.progress_bar.setVisible(False)

    # ============================================================
    # ===  Event handlers (filter UI)
    # ============================================================

    def _set_date_filter_state(
        self, enabled: bool, day_range: LocalDayRange | None = None, preset: str | None = None
    ) -> None:
        """登録日フィルタの状態を書き換える唯一の入口 (ADR 0100)。

        状態は「有効か」と「スライダーの暦日範囲」だけ。チップの表示・スライダーの表示/非表示・
        ヒストグラムの強調はすべてこの 2 つから決める。

        Args:
            enabled: 登録日フィルタを有効にするか。
            day_range: スライダーに設定する暦日範囲。None はスライダーの値を変えない。
            preset: チップに表示するプリセット。None はスライダーの範囲から導出する。
        """
        if day_range is not None:
            self._applying_date_state = True
            try:
                self.date_range_slider.set_day_range(day_range)
            finally:
                self._applying_date_state = False
        self._date_filter_enabled = enabled
        current = self.date_range_slider.get_day_range()
        if not enabled:
            chip = PRESET_ALL
        elif preset is not None:
            chip = preset
        else:
            chip = match_preset(current, local_today())
        self._date_preset_control.set_value(chip)
        # スライダーはカスタム選択時だけ表示する (#1440 A1)
        self.ui.frameDateRange.setVisible(chip == PRESET_CUSTOM)
        self._search_facets_sidebar.set_histogram_selection(current if enabled else None)
        self._on_filter_value_changed()

    def _clear_date_filter(self) -> None:
        """登録日フィルタを外し、スライダーを全範囲へ戻す。"""
        self._set_date_filter_state(False, self.date_range_slider.full_day_range())

    def _on_date_preset_selected(self, preset: str) -> None:
        """クイック選択チップのクリック: スライダーの値を書き換える。"""
        if preset == PRESET_ALL:
            self._set_date_filter_state(False)
        elif preset == PRESET_CUSTOM:
            self._set_date_filter_state(True, preset=PRESET_CUSTOM)
        else:
            self._set_date_filter_state(True, preset_day_range(preset, local_today()), preset)

    def _on_date_range_changed(self, min_day: int, max_day: int) -> None:
        """スライダーを手で動かしたらカスタム扱いにする (#1440 C1)。"""
        if self._applying_date_state:
            return
        logger.debug(f"登録日の範囲変更 (序数): {min_day} - {max_day}")
        self._set_date_filter_state(True, preset=PRESET_CUSTOM)

    def _on_histogram_range_selected(self, start: object, end: object) -> None:
        """ヒストグラムのバー選択: そのビンの暦日範囲をスライダーへ書き込む。"""
        if not isinstance(start, date) or not isinstance(end, date):
            logger.warning(f"ヒストグラムの選択範囲が日付ではありません: {start!r} - {end!r}")
            return
        self._set_date_filter_state(True, LocalDayRange(min(start, end), max(start, end)), PRESET_CUSTOM)

    def _on_min_resolution_preset_changed(self, index: int) -> None:
        """最低解像度のプリセット変更: 「任意…」のときだけ px 入力欄を出す。"""
        del index
        self._set_custom_min_resolution_visible(
            self.ui.comboMinResolution.currentData() == _CUSTOM_MIN_RESOLUTION
        )
        self._on_filter_value_changed()

    def _set_custom_min_resolution_visible(self, visible: bool) -> None:
        self.ui.spinMinResolution.setVisible(visible)
        self.ui.labelMinResolutionCustom.setVisible(visible)

    def _on_dataset_changed(self, index: int) -> None:
        """データセットの選択変更: 版の選択肢をそのデータセットの確定済みの版で作り直す。"""
        del index
        self._pending_dataset = None
        self._rebuild_version_combo(self._selected_dataset_name(), None)
        self._on_filter_value_changed()

    def _on_filter_value_changed(self, *args: Any) -> None:
        """条件の値が変わった: 件数の見積もりと「効いている条件」を更新する (検索はしない)。"""
        del args
        self._count_estimate.schedule_update()
        self._refresh_condition_state()

    # ============================================================
    # ===  データセット / 版 (Issue #1681)
    # ============================================================

    def set_dataset_versions(self, versions: "list[VersionSummary]") -> None:
        """絞り込みに使える確定済みの版を設定し、データセット / 版の選択肢を作り直す。

        いまの選択は名前で保つ。選んでいたデータセットや版が一覧から消えた場合は「指定なし」に戻る。

        Args:
            versions: 確定済みの版の一覧 (作業中の版は呼び出し側で除く)。
        """
        self._dataset_versions = [v for v in versions if not v.is_working]
        self._dataset_versions_loaded = True
        pending = self._pending_dataset
        self._pending_dataset = None
        current_dataset = self._selected_dataset_name()
        current_version = self._selected_dataset_version_name()
        combo = self.ui.comboDataset
        combo.blockSignals(True)
        try:
            combo.clear()
            combo.addItem("指定なし", None)
            for name in sorted({v.dataset_name for v in self._dataset_versions}):
                combo.addItem(name, name)
            index = combo.findData(current_dataset) if current_dataset else 0
            combo.setCurrentIndex(max(index, 0))
        finally:
            combo.blockSignals(False)
        self._rebuild_version_combo(self._selected_dataset_name(), current_version)
        if pending is not None:
            # 一覧が届く前に復元したデータセット / 版を、ここで確かめて適用する
            self._restore_dataset(*pending)
        self._on_filter_value_changed()

    def _clear_dataset_condition(self) -> None:
        """データセット (と版) の条件を外す。保留中の復元も取り消す。"""
        self._pending_dataset = None
        self.ui.comboDataset.setCurrentIndex(0)

    def _clear_dataset_version_condition(self) -> None:
        """版の条件だけを外す (データセットは残す)。"""
        if self._pending_dataset is not None:
            self._pending_dataset = (self._pending_dataset[0], None)
            return
        self.ui.comboDatasetVersion.setCurrentIndex(0)

    def _rebuild_version_combo(self, dataset_name: str | None, keep_version: str | None) -> None:
        """版の選択肢を作り直す。keep_version が一覧にあれば選んだままにする。"""
        combo = self.ui.comboDatasetVersion
        combo.blockSignals(True)
        try:
            combo.clear()
            combo.addItem("すべての版", None)
            if dataset_name:
                for version in self._dataset_versions:
                    if version.dataset_name == dataset_name:
                        combo.addItem(
                            f"{version.version_name} ({version.image_count} 枚)", version.version_name
                        )
            index = combo.findData(keep_version) if keep_version else 0
            combo.setCurrentIndex(max(index, 0))
            combo.setEnabled(dataset_name is not None)
        finally:
            combo.blockSignals(False)

    def _selected_dataset_name(self) -> str | None:
        if self._pending_dataset is not None:
            return self._pending_dataset[0]
        data = self.ui.comboDataset.currentData()
        return data if isinstance(data, str) and data else None

    def _selected_dataset_version_name(self) -> str | None:
        if self._pending_dataset is not None:
            return self._pending_dataset[1]
        data = self.ui.comboDatasetVersion.currentData()
        return data if isinstance(data, str) and data else None

    # ============================================================
    # ===  Helpers: UI 値の取り出し
    # ============================================================

    def get_date_range_from_slider(self) -> tuple[datetime | None, datetime | None]:
        """登録日フィルタの検索境界を返す。無効なら (None, None)。

        境界は :func:`to_utc_bounds` が決める naive UTC の半開区間
        (開始日 00:00 以上、終了日の翌日 00:00 未満, ADR 0100)。
        """
        if not self._date_filter_enabled:
            return None, None
        return to_utc_bounds(self.date_range_slider.get_day_range())

    def _get_selected_search_types(self) -> list[str]:
        """選択された検索タイプのリストを取得。"""
        types: list[str] = []
        if self.ui.checkboxTags.isChecked():
            types.append("tags")
        if self.ui.checkboxCaption.isChecked():
            types.append("caption")
        return types

    def _get_primary_search_type(self) -> str:
        """SearchConditions.search_type に渡す主検索タイプを返す。"""
        types = self._get_selected_search_types()
        if "tags" in types:
            return "tags"
        if "caption" in types:
            return "caption"
        return "tags"

    def _get_score_filter_values(self) -> tuple[float | None, float | None]:
        """スコアスライダーからフィルター値を取得。"""
        score_min_internal, score_max_internal = self.score_range_slider.get_range()
        if score_min_internal == 0 and score_max_internal == 1000:
            return None, None
        return score_min_internal / 100.0, score_max_internal / 100.0

    def _get_min_resolution_value(self) -> int | None:
        """最低解像度 (px) を返す。指定なしは None。"""
        data = self.ui.comboMinResolution.currentData()
        if data == _CUSTOM_MIN_RESOLUTION:
            return int(self.ui.spinMinResolution.value())
        return data if isinstance(data, int) and data > 0 else None

    @staticmethod
    def _combo_value(combo: QComboBox) -> str | None:
        data = combo.currentData()
        return data.strip() if isinstance(data, str) and data.strip() else None

    def _on_search_type_changed(self) -> None:
        """検索タイプ変更時の処理 (チェックボックス対応)。"""
        self._update_search_input_state()

        selected_types = self._get_selected_search_types()
        if not selected_types:
            self.ui.lineEditSearch.setPlaceholderText("検索タイプを選択してください...")
        elif selected_types == ["caption"]:
            if self.ui.checkboxOnlyUncaptioned.isChecked():
                self.ui.lineEditSearch.setPlaceholderText("未キャプション画像検索中(キャプション入力無効)")
            else:
                self.ui.lineEditSearch.setPlaceholderText("キャプション検索キーワードを入力...")
        elif selected_types == ["tags"] and self.ui.checkboxOnlyUntagged.isChecked():
            self.ui.lineEditSearch.setPlaceholderText("未タグ画像検索中(タグ入力無効)")
        else:
            self.ui.lineEditSearch.setPlaceholderText(
                "タグやキャプションを入力（カンマ区切り、-tag で除外）"
            )

        if not self.ui.checkboxTags.isChecked():
            self._tag_suggestion._clear_tag_suggestions()

    def _update_search_input_state(self) -> None:
        """検索入力フィールドの有効/無効状態を更新。"""
        disabled = (self.ui.checkboxTags.isChecked() and self.ui.checkboxOnlyUntagged.isChecked()) or (
            self.ui.checkboxCaption.isChecked() and self.ui.checkboxOnlyUncaptioned.isChecked()
        )
        self.ui.lineEditSearch.setEnabled(not disabled)

    # ============================================================
    # ===  検索条件構築 + 検索実行
    # ============================================================

    def validate_inputs(self) -> bool:
        """現在の検索・フィルター入力が有効か検証する (#1548)。"""
        search_text = self.ui.lineEditSearch.text().strip()
        if search_text and not (self.ui.checkboxTags.isChecked() or self.ui.checkboxCaption.isChecked()):
            return False
        if search_text and not self.ui.checkboxTags.isChecked():
            keywords, excluded_keywords = (
                self.search_filter_service.parse_search_input(search_text)
                if self.search_filter_service is not None
                else (
                    [
                        t.strip()
                        for t in search_text.split(",")
                        if t.strip() and not t.strip().startswith("-")
                    ],
                    [
                        t.strip()[1:]
                        for t in search_text.split(",")
                        if t.strip().startswith("-") and t.strip()[1:]
                    ],
                )
            )
            if excluded_keywords and not keywords:
                return False
        return True

    def _condition_kwargs(self) -> dict[str, Any]:
        """キーワード以外の検索条件を、SearchConditions の引数として返す。

        「効いている条件」の一覧と検索の両方がここから条件を作る (同じ値を 2 か所で読まない)。
        """
        facets = self._search_facets_sidebar.get_facet_values()
        date_range_start, date_range_end = self.get_date_range_from_slider()
        score_min, score_max = self._get_score_filter_values()
        dataset_name = self._selected_dataset_name()
        return {
            "search_type": self._get_primary_search_type(),
            # #1093: タグ / キャプションを独立した検索対象として渡す。両方 ON は OR 結合。
            "search_tags": self.ui.checkboxTags.isChecked(),
            "search_caption": self.ui.checkboxCaption.isChecked(),
            "tag_logic": "and" if self.ui.radioAnd.isChecked() else "or",
            "min_resolution": self._get_min_resolution_value(),
            "min_resolution_side": self._min_resolution_side_control.value() or "short",
            "date_filter_enabled": self._date_filter_enabled,
            "date_range_start": date_range_start,
            "date_range_end": date_range_end,
            "only_untagged": self.ui.checkboxOnlyUntagged.isChecked(),
            "only_uncaptioned": self.ui.checkboxOnlyUncaptioned.isChecked(),
            "exclude_duplicates": self.ui.checkboxExcludeDuplicates.isChecked(),
            "rating_filter": self._rating_chips.selected_values(),
            "ai_rating_filter": self._ai_rating_chips.selected_values(),
            "rating_combine": self._rating_combine_toggle.value() or "and",
            "score_min": score_min,
            "score_max": score_max,
            "manual_edit_filter": cast(bool | None, facets.get("manual_edit_filter")),
            "reviewed_at_filter": cast(str | None, facets.get("reviewed_at_filter")),
            "error_state_filter": cast(str | None, facets.get("error_state_filter")),
            "model_filter": cast(list[str] | None, facets.get("model_filter")),
            "annotation_review_warnings_only": bool(facets.get("annotation_review_warnings_only")),
            "generation_status": self._combo_value(self.ui.comboGenerationStatus),
            "generation_tool": self._combo_value(self.ui.comboGenerationTool),
            "generation_model": self.ui.lineEditGenerationModel.text().strip() or None,
            "generation_lora": self.ui.lineEditGenerationLora.text().strip() or None,
            "generation_prompt": self.ui.lineEditGenerationPrompt.text().strip() or None,
            "dataset_name": dataset_name,
            "dataset_version_name": self._selected_dataset_version_name() if dataset_name else None,
        }

    def _build_search_conditions_from_ui(self, *, show_status: bool = True) -> "SearchConditions | None":
        """UI 入力から SearchConditions を構築する。検証失敗時は None を返す。"""
        if self.search_filter_service is None:
            return None
        search_text = self.ui.lineEditSearch.text().strip()
        keywords, excluded_keywords = (
            self.search_filter_service.parse_search_input(search_text) if search_text else ([], [])
        )

        # #1122 Codex P2: キーワードがあるのに検索対象 (タグ/キャプション) が未選択だと、
        # 明示的な False が search_type フォールバックを上書きし全件返却してしまう。拒否して明示する。
        if (keywords or excluded_keywords) and not (
            self.ui.checkboxTags.isChecked() or self.ui.checkboxCaption.isChecked()
        ):
            logger.debug("検索対象 (タグ/キャプション) 未選択でキーワードあり: 検索をスキップ")
            if show_status:
                self._show_status_message(
                    "検索対象 (タグ / キャプション) を選択してください", auto_hide_ms=3000
                )
            return None

        # #1549 Codex P2: 除外キーワードはタグ検索有効時のみ FilterCriteria.excluded_tags へ反映される。
        # タグ検索無効かつ除外キーワードのみの場合は無条件検索になるため拒否する。
        if excluded_keywords and not keywords and not self.ui.checkboxTags.isChecked():
            logger.debug("タグ検索無効で除外キーワードのみ指定: 検索をスキップ")
            if show_status:
                self._show_status_message(
                    "除外キーワード検索にはタグ検索対象を選択してください", auto_hide_ms=3000
                )
            return None

        return self.search_filter_service.create_search_conditions(
            keywords=keywords,
            excluded_keywords=excluded_keywords,
            **self._condition_kwargs(),
        )

    def _on_search_requested(self) -> None:
        """検索要求処理: WorkerService 経由で非同期実行 (フォールバック: 同期)。"""
        if not self.search_filter_service:
            logger.error("SearchFilterService not set: search aborted")
            return

        if not self.worker_service:
            logger.warning("WorkerService not set, falling back to synchronous search")
            self._execute_synchronous_search()
            return

        # 既存検索の置換は start_search 側が SEARCH_REPLACED で破棄する。
        # ここで cancel_search を呼ぶと USER_REQUESTED 扱いになり誤キャンセルログ +
        # 二重キャンセルの WARNING が出るため、pipeline 状態のリセットのみ行う。
        if (
            self._current_search_worker_id
            or self._pipeline.current_state == PipelineState.LOADING_THUMBNAILS
        ):
            self._pipeline.transition_to(PipelineState.IDLE)

        try:
            conditions = self._build_search_conditions_from_ui()
            if conditions is None:
                return

            self._pipeline.transition_to(PipelineState.SEARCHING)

            worker_id = self.worker_service.start_search(conditions)
            if worker_id:
                self._current_search_worker_id = worker_id
                self._mark_conditions_applied()
                logger.debug(f"非同期検索開始: {worker_id}")
                self.search_requested.emit({"conditions": conditions, "worker_id": worker_id})
            else:
                logger.error("WorkerService.start_search failed")
                self._pipeline.transition_to(PipelineState.ERROR)

        except AttributeError as e:
            logger.opt(exception=True).error(f"UI AttributeError: {e}")
            self._pipeline.transition_to(PipelineState.ERROR)
        except ValueError as e:
            logger.error(f"検索入力値エラー: {e}")
            self._pipeline.transition_to(PipelineState.ERROR)
        except Exception as e:
            logger.opt(exception=True).error(f"検索実行エラー: {e}")
            self._pipeline.transition_to(PipelineState.ERROR)

    def _execute_synchronous_search(self) -> None:
        """同期検索実行 (WorkerService が利用できない場合のフォールバック)。"""
        if self.search_filter_service is None:
            logger.error("SearchFilterService not set: synchronous search aborted")
            return
        logger.warning("フォールバック: 同期検索を実行")

        try:
            conditions = self._build_search_conditions_from_ui()
            if conditions is None:
                return

            if conditions.annotation_review_warnings_only:
                # Freshness reads source files and annotations, which must stay
                # on the asynchronous search/count workers.
                self._show_status_message("要確認フィルターには非同期検索が必要です")
                return

            results, count = self.search_filter_service.criteria_processor.execute_search_with_filters(
                conditions
            )

            self.update_search_preview(count)
            self._mark_conditions_applied()

            result_data = {"results": results, "count": count, "conditions": conditions}
            self.search_requested.emit(result_data)
            logger.info(f"同期検索完了: {count}件")
        except Exception as e:
            logger.opt(exception=True).error(f"同期検索実行エラー: {e}")

    def _on_clear_requested(self) -> None:
        """クリア要求処理: フィルター入力をリセットし、一覧表示も更新する (#1548)。"""
        self._clear_all_inputs()
        self.filter_cleared.emit()
        logger.info("フィルター・検索をクリア")
        if self.search_filter_service is not None:
            self._on_search_requested()

    def clear_all_filters(self) -> None:
        """全検索・フィルター条件をクリアして検索一覧を更新する (#1548)。"""
        self._on_clear_requested()

    # ============================================================
    # ===  効いている条件 / 未反映の変更 (Issue #1681)
    # ============================================================

    def active_condition_labels(self) -> list[summary.ConditionLabel]:
        """パネルにいま入っている条件のうち、キーワード以外で既定値から変わっているものを返す。"""
        conditions = SearchConditions(**self._condition_kwargs())
        return [
            item for item in describe_search_conditions(conditions) if item.key not in summary.KEYWORD_KEYS
        ]

    def remove_condition(self, key: str) -> None:
        """「効いている条件」の 1 件をパネルから外す。検索はやり直さない。

        Args:
            key: 外す条件の key (``search_condition_summary.KEY_*``)。未知の key は無視する。
        """
        action = self._removal_actions.get(key)
        if action is None:
            logger.warning(f"外し方が定義されていない条件です: {key}")
            return
        action()
        self._on_filter_value_changed()

    def has_pending_changes(self) -> bool:
        """パネルの条件が、最後に実行した検索の条件と違うか。まだ検索していなければ False。"""
        return self._applied_conditions is not None and self._search_snapshot() != self._applied_conditions

    def _search_snapshot(self) -> dict[str, Any]:
        """検索に渡す全条件 (キーワード欄の文字列 + :meth:`_condition_kwargs`) を返す。

        お気に入りの保存形式はファセット (手動編集・レビュー・エラー・使用モデル) を含まないため、
        未反映の変更の判定には使わない。
        """
        return {"search_text": self.ui.lineEditSearch.text(), **self._condition_kwargs()}

    def _mark_conditions_applied(self) -> None:
        """いまのパネルの条件を「最後に実行した検索の条件」として記録する。"""
        self._applied_conditions = self._search_snapshot()
        self._refresh_condition_state()

    def _refresh_condition_state(self) -> None:
        """「効いている条件」の一覧・まとまりの見出し・未反映の表示を、いまの条件に合わせる。"""
        labels = self.active_condition_labels()
        if labels != self._shown_condition_labels:
            self._rebuild_active_condition_chips(labels)
            self._shown_condition_labels = labels
            self._update_section_titles(labels)
        self.ui.labelPendingChanges.setVisible(self.has_pending_changes())

    def _rebuild_active_condition_chips(self, labels: list[summary.ConditionLabel]) -> None:
        layout = self._active_conditions_layout
        while layout.count():
            item = layout.takeAt(0)
            widget = item.widget() if item is not None else None
            if widget is not None:
                widget.hide()
                widget.deleteLater()
        for condition in labels:
            # 長い条件 (生成プロンプト・複数モデル等) でチップの最小幅がパネル外へ伝わり、
            # ウィンドウを押し広げないよう本文を省略表示する。全文はツールチップに出す (PR #1690)
            chip = RemovableChip(
                condition.label,
                remove_tooltip="この条件を外す",
                max_text_width=_ACTIVE_CHIP_TEXT_MAX_WIDTH,
                parent=self._active_conditions_container,
            )
            chip.setProperty("conditionKey", condition.key)
            chip.removed.connect(partial(self.remove_condition, condition.key))
            layout.addWidget(chip)
        self.ui.labelNoActiveConditions.setVisible(not labels)
        self._active_conditions_container.setVisible(bool(labels))
        layout.invalidate()
        self._active_conditions_container.updateGeometry()

    def _update_section_titles(self, labels: list[summary.ConditionLabel]) -> None:
        """まとまりの見出しに効いている条件の数を出し、条件が効いているまとまりを開く。"""
        keys = [item.key for item in labels]
        for section in self._sections:
            count = sum(1 for key in keys if key in _SECTION_KEYS[section.key])
            section.toggle.setText(f"{section.title} ({count})" if count else section.title)
            if count and not section.toggle.isChecked():
                self.set_section_expanded(section.key, True)

    # ============================================================
    # ===  UI 状態の更新 (お気に入り)
    # ============================================================

    def _update_ui_from_conditions(self, conditions: dict[str, Any]) -> None:
        """条件辞書から UI の検索条件を復元する (#1060)。

        現行スキーマ (``get_current_conditions`` と対、version キー付き) を全項目
        復元する。version 2 以前の保存は、最低解像度とデータセット / 版を「条件なし」として読み、
        廃止した固定解像度・アスペクト比・未設定を含める・NSFW の値は無視する (Issue #1681)。
        version キーの無い旧形式は :meth:`_migrate_legacy_conditions` で変換してから適用する。
        """
        if "version" not in conditions:
            conditions = self._migrate_legacy_conditions(conditions)
            if not conditions:
                logger.warning("お気に入り条件が空か旧形式のため復元できませんでした")
                return

        self.ui.lineEditSearch.setText(str(conditions.get("search_text", "")))
        self.ui.checkboxTags.setChecked(bool(conditions.get("search_tags", True)))
        self.ui.checkboxCaption.setChecked(bool(conditions.get("search_caption", False)))
        use_and = conditions.get("tag_logic", "and") != "or"
        self.ui.radioAnd.setChecked(use_and)
        self.ui.radioOr.setChecked(not use_and)

        self._restore_min_resolution(
            conditions.get("min_resolution"), conditions.get("min_resolution_side")
        )

        # 登録日: 保存されたスライダーの値 (暦日) から復元する (ADR 0100)。保存条件に無い・
        # 解釈できない場合は全範囲へ戻し、残留した旧スライダー値で絞り込みが効き続けるのを防ぐ
        saved_range = self._coerce_saved_day_range(conditions.get("date_range"))
        self._set_date_filter_state(
            bool(conditions.get("date_filter_enabled", False)),
            saved_range or self.date_range_slider.full_day_range(),
        )

        self.ui.checkboxOnlyUntagged.setChecked(bool(conditions.get("only_untagged", False)))
        self.ui.checkboxOnlyUncaptioned.setChecked(bool(conditions.get("only_uncaptioned", False)))
        self.ui.checkboxExcludeDuplicates.setChecked(bool(conditions.get("exclude_duplicates", False)))
        self._search_facets_sidebar.set_review_warnings_only(
            bool(conditions.get("annotation_review_warnings_only", False))
        )

        # レーティング chip (#811) とスコア範囲も復元対象に含める
        self._rating_chips.clear()
        for value in conditions.get("rating_filter") or []:
            self._rating_chips.set_value(str(value))
        self._ai_rating_chips.clear()
        for value in conditions.get("ai_rating_filter") or []:
            self._ai_rating_chips.set_value(str(value))
        self._rating_combine_toggle.set_value(str(conditions.get("rating_combine", "and")))

        score_range = conditions.get("score_range")
        if isinstance(score_range, list | tuple) and len(score_range) == 2:
            self.score_range_slider.slider.setValue((int(score_range[0]), int(score_range[1])))
        else:
            self._reset_range_slider(self.score_range_slider)

        # 生成メタデータフィルター復元 (Issue #1483)
        self._select_combo_data(self.ui.comboGenerationStatus, conditions.get("generation_status"))
        self._select_combo_data(self.ui.comboGenerationTool, conditions.get("generation_tool"))
        self.ui.lineEditGenerationModel.setText(str(conditions.get("generation_model") or ""))
        self.ui.lineEditGenerationLora.setText(str(conditions.get("generation_lora") or ""))
        self.ui.lineEditGenerationPrompt.setText(str(conditions.get("generation_prompt") or ""))

        self._restore_dataset(conditions.get("dataset_name"), conditions.get("dataset_version_name"))

        # 復元した条件で件数見積もりと「効いている条件」を更新する
        self._on_filter_value_changed()

    def _restore_min_resolution(self, value: Any, side: Any) -> None:
        """保存された最低解像度を復元する。プリセットに無い値は「任意…」で復元する。"""
        self._min_resolution_side_control.set_value("long" if side == "long" else "short")
        combo = self.ui.comboMinResolution
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            combo.setCurrentIndex(0)
            return
        index = combo.findData(value)
        if index >= 0:
            combo.setCurrentIndex(index)
            return
        self.ui.spinMinResolution.setValue(value)
        combo.setCurrentIndex(combo.findData(_CUSTOM_MIN_RESOLUTION))

    def _restore_dataset(self, dataset_name: Any, version_name: Any) -> None:
        """保存されたデータセット / 版を名前で復元する。見つからない条件は外して通知する。

        版の一覧がまだ届いていない間は「見つからない」と判断できないため、名前のまま保留し、
        :meth:`set_dataset_versions` で確かめる。保留中も検索条件には名前のまま入る。
        """
        self._pending_dataset = None
        self.ui.comboDataset.setCurrentIndex(0)
        if not dataset_name:
            return
        if not self._dataset_versions_loaded:
            self._pending_dataset = (str(dataset_name), str(version_name) if version_name else None)
            return
        index = self.ui.comboDataset.findData(str(dataset_name))
        if index < 0:
            self._show_status_message(
                f"データセット「{dataset_name}」が見つからないため、データセットの条件を外しました",
                auto_hide_ms=8000,
            )
            return
        self.ui.comboDataset.setCurrentIndex(index)
        if not version_name:
            return
        version_index = self.ui.comboDatasetVersion.findData(str(version_name))
        if version_index < 0:
            self._show_status_message(
                f"版「{version_name}」が見つからないため、版の条件を外しました", auto_hide_ms=8000
            )
            return
        self.ui.comboDatasetVersion.setCurrentIndex(version_index)

    @staticmethod
    def _select_combo_data(combo: QComboBox, value: Any) -> None:
        """保存値 (内部値・旧表記・表示ラベル) に一致する選択肢を選ぶ。無ければ先頭 (全て)。"""
        text = str(value or "").strip()
        if not text:
            combo.setCurrentIndex(0)
            return
        normalized = _GENERATION_VALUE_ALIASES.get(text.lower(), text.lower())
        for i in range(combo.count()):
            data = combo.itemData(i)
            if combo.itemText(i) == text or (isinstance(data, str) and data.lower() == normalized):
                combo.setCurrentIndex(i)
                return
        combo.setCurrentIndex(0)

    @staticmethod
    def _coerce_saved_day_range(value: Any) -> LocalDayRange | None:
        """保存フィルタの date_range ([開始日, 終了日]) を暦日範囲に戻す。

        現行形式は ISO 日付文字列、旧形式 (スライダーが秒単位だった頃) は epoch 秒。
        """
        if not isinstance(value, list | tuple) or len(value) != 2:
            return None
        start, end = coerce_saved_day(value[0]), coerce_saved_day(value[1])
        if start is None or end is None:
            return None
        return LocalDayRange(min(start, end), max(start, end))

    @staticmethod
    def _reset_range_slider(slider_widget: CustomRangeSlider) -> None:
        """レンジスライダーを全範囲 (フィルタ無し相当) に戻す。"""
        slider_widget.slider.setValue((slider_widget.slider.minimum(), slider_widget.slider.maximum()))

    @staticmethod
    def _migrate_legacy_conditions(conditions: dict[str, Any]) -> dict[str, Any]:
        """version キーの無い旧形式のお気に入り条件を現行スキーマへ写像する (#1060)。

        旧 ``get_current_conditions`` は「最後に実行した検索」の
        search_type/keywords/excluded_keywords 系キーで保存していた。
        取り込めるキーだけ best-effort で変換し、空なら空辞書を返す。廃止した固定解像度・
        アスペクト比・未設定を含めるの値は取り込まない (Issue #1681)。
        """
        if not conditions:
            return {}
        migrated: dict[str, Any] = {"version": FilterSearchPanel.CONDITIONS_SCHEMA_VERSION}
        FilterSearchPanel._migrate_legacy_search_fields(conditions, migrated)
        for legacy_key, new_key in (
            ("tag_logic", "tag_logic"),
            ("date_filter_enabled", "date_filter_enabled"),
            ("only_untagged", "only_untagged"),
            ("only_uncaptioned", "only_uncaptioned"),
            ("exclude_duplicates", "exclude_duplicates"),
            ("annotation_review_warnings_only", "annotation_review_warnings_only"),
        ):
            if conditions.get(legacy_key) is not None:
                migrated[new_key] = conditions[legacy_key]
        if "tag_logic" not in migrated and conditions.get("use_and") is not None:
            migrated["tag_logic"] = "and" if conditions["use_and"] else "or"
        # 旧形式の日付境界を date_range へ変換する (Codex P2)。変換できない場合は
        # date_range を落とし、有効フラグだけ引き継ぐ (誤った日付での検索を防ぐ)。
        start_ts = FilterSearchPanel._coerce_timestamp(conditions.get("date_range_start"))
        end_ts = FilterSearchPanel._coerce_timestamp(conditions.get("date_range_end"))
        if start_ts is not None and end_ts is not None:
            migrated["date_range"] = [start_ts, end_ts]
        return migrated

    @staticmethod
    def _migrate_legacy_search_fields(conditions: dict[str, Any], migrated: dict[str, Any]) -> None:
        """旧形式の検索テキスト/検索種別キーを migrated へ写像する (#1060)。

        旧 (keywords/excluded_keywords/search_type) と旧々
        (tags/caption — 旧 _update_ui_from_conditions が読んでいた形) の両方を
        best-effort で取り込む (Codex P2)。
        """
        keywords = [str(k) for k in conditions.get("keywords") or []]
        excluded = [f"-{k}" for k in conditions.get("excluded_keywords") or []]
        if keywords or excluded:
            # 除外キーワードは parse_search_input の "-tag" 構文へ戻す
            migrated["search_text"] = ", ".join(keywords + excluded)
        search_type = conditions.get("search_type")
        if search_type:
            migrated["search_tags"] = search_type == "tags"
            migrated["search_caption"] = search_type == "caption"
        if "search_text" in migrated:
            return
        legacy_tags = conditions.get("tags")
        legacy_caption = conditions.get("caption")
        if legacy_tags:
            migrated["search_text"] = ", ".join(str(tag) for tag in legacy_tags)
            migrated["search_tags"] = True
        elif legacy_caption:
            migrated["search_text"] = str(legacy_caption)
            migrated["search_tags"] = False
            migrated["search_caption"] = True

    @staticmethod
    def _coerce_timestamp(value: Any) -> int | None:
        """旧形式の日付境界値 (epoch 秒 / ISO 文字列 / datetime) を epoch 秒へ変換する。"""
        if isinstance(value, bool) or value is None:
            return None
        if isinstance(value, int | float):
            return int(value)
        if isinstance(value, datetime):
            return int(value.timestamp())
        if isinstance(value, str):
            try:
                return int(datetime.fromisoformat(value).timestamp())
            except ValueError:
                return None
        return None

    def _clear_all_inputs(self) -> None:
        """全入力をクリアする。"""
        self._count_estimate.reset()
        self.ui.lineEditSearch.clear()
        self.ui.checkboxTags.setChecked(True)
        self.ui.checkboxCaption.setChecked(False)
        self.ui.radioAnd.setChecked(True)

        self.ui.comboMinResolution.setCurrentIndex(0)
        self._min_resolution_side_control.set_value("short")

        self._clear_date_filter()

        self.ui.checkboxOnlyUntagged.setChecked(False)
        self.ui.checkboxOnlyUncaptioned.setChecked(False)
        self.ui.checkboxExcludeDuplicates.setChecked(False)
        self._search_facets_sidebar.blockSignals(True)
        try:
            self._search_facets_sidebar.clear_all()
        finally:
            self._search_facets_sidebar.blockSignals(False)

        # レーティング chip を全解除し、組合せトグルを既定 (AND) に戻す (Issue #811)
        self._rating_chips.clear()
        self._ai_rating_chips.clear()
        self._rating_combine_toggle.set_value("and")
        self._reset_range_slider(self.score_range_slider)

        self._clear_dataset_condition()

        # 生成メタデータフィルターをリセット (Issue #1483)
        self.ui.comboGenerationStatus.setCurrentIndex(0)
        self.ui.comboGenerationTool.setCurrentIndex(0)
        self.ui.lineEditGenerationModel.clear()
        self.ui.lineEditGenerationLora.clear()
        self.ui.lineEditGenerationPrompt.clear()
        self._refresh_condition_state()

    # ============================================================
    # ===  Public API (外部から呼ばれるもの)
    # ============================================================

    def set_search_text(self, text: str, search_type: str = "tags") -> None:
        """検索テキストを設定する。"""
        self.ui.lineEditSearch.setText(text)
        if search_type == "tags":
            self.ui.checkboxTags.setChecked(True)
            self.ui.checkboxCaption.setChecked(False)
        else:
            self.ui.checkboxCaption.setChecked(True)
            self.ui.checkboxTags.setChecked(False)

    def build_cross_project_query(self) -> "tuple[Callable[[], ImageFilterCriteria], str] | None":
        """他のプロジェクトを検索するための、現在の入力の条件を返す (Issue #1661)。

        データセット / 版はプロジェクトごとのものなので、他のプロジェクトの検索には渡さない (Issue #1681)。

        Returns:
            (呼ぶと ``ImageFilterCriteria`` を返す callable, 条件の表示文) の組。入力が不正、
            または検索サービスが未設定なら None。callable はタグ DB を引くため worker で呼ぶ。
        """
        service = self.search_filter_service
        if service is None:
            return None
        conditions = self._build_search_conditions_from_ui()
        if conditions is None:
            return None
        conditions = replace(conditions, dataset_name=None, dataset_version_name=None)
        return service.build_filter_criteria_factory(conditions), service.create_search_preview(conditions)

    def get_current_conditions(self) -> dict[str, Any]:
        """UI の現在状態をお気に入り保存用の辞書に直列化する (#1060)。

        「最後に実行した検索の条件」ではなく UI の今の入力を保存する
        (未検索でも保存でき、検索後に UI を変えた場合も現状が保存される)。
        値は JSON セーフな型のみ (FavoriteFiltersService が JSON 永続化するため)。
        データセット / 版は名前で保存する (ID はプロジェクト統合で付け直されるため, Issue #1681)。
        :meth:`_update_ui_from_conditions` と往復一致するスキーマを保つこと。
        """
        day_range = self.date_range_slider.get_day_range()
        score_min, score_max = self.score_range_slider.get_range()
        dataset_name = self._selected_dataset_name()
        return {
            "version": self.CONDITIONS_SCHEMA_VERSION,
            "search_text": self.ui.lineEditSearch.text(),
            "search_tags": self.ui.checkboxTags.isChecked(),
            "search_caption": self.ui.checkboxCaption.isChecked(),
            "tag_logic": "and" if self.ui.radioAnd.isChecked() else "or",
            "min_resolution": self._get_min_resolution_value(),
            "min_resolution_side": self._min_resolution_side_control.value() or "short",
            "date_filter_enabled": self._date_filter_enabled,
            # スライダーの暦日 (ISO 日付)。保存フィルタはこの値だけから登録日を復元する (ADR 0100)
            "date_range": [day_range.start.isoformat(), day_range.end.isoformat()],
            "only_untagged": self.ui.checkboxOnlyUntagged.isChecked(),
            "only_uncaptioned": self.ui.checkboxOnlyUncaptioned.isChecked(),
            "exclude_duplicates": self.ui.checkboxExcludeDuplicates.isChecked(),
            "annotation_review_warnings_only": bool(
                self._search_facets_sidebar.get_facet_values().get("annotation_review_warnings_only")
            ),
            "rating_filter": self._rating_chips.selected_values(),
            "ai_rating_filter": self._ai_rating_chips.selected_values(),
            "rating_combine": self._rating_combine_toggle.value() or "and",
            "score_range": [score_min, score_max],
            "generation_status": self._combo_value(self.ui.comboGenerationStatus),
            "generation_tool": self._combo_value(self.ui.comboGenerationTool),
            "generation_model": self.ui.lineEditGenerationModel.text().strip() or None,
            "generation_lora": self.ui.lineEditGenerationLora.text().strip() or None,
            "generation_prompt": self.ui.lineEditGenerationPrompt.text().strip() or None,
            "dataset_name": dataset_name,
            "dataset_version_name": self._selected_dataset_version_name() if dataset_name else None,
        }

    def apply_conditions(self, conditions: dict[str, Any]) -> None:
        """保存済みの条件をパネルへ入れる (検索はしない)。"""
        self._update_ui_from_conditions(conditions)

    def update_search_preview(self, result_count: int) -> None:
        """検索結果件数に応じた警告表示を更新する (#1064)。

        閾値 (10,000件) を超えた場合、件数表示の下のステータスラベルに
        「条件を絞ってください」警告を表示する。閾値以下なら警告を消す。
        """
        if result_count > self.LARGE_RESULT_WARNING_THRESHOLD:
            logger.info(f"Large search result warning displayed: {result_count} items")
            self._show_status_message(
                f"検索結果が {result_count:,} 件と大量です。条件を絞り込んでください",
                auto_hide_ms=8000,
            )
        else:
            self._hide_status_message()
        logger.debug(f"検索結果プレビュー更新: {result_count}件")

    def _on_apply_clicked(self) -> None:
        """適用ボタンクリック処理: 検索実行中は中止を要求する (#1549)。"""
        if self._search_in_progress:
            self.search_cancel_requested.emit()
            if self.worker_service is not None:
                if self._current_search_worker_id and hasattr(self.worker_service, "cancel_search"):
                    self.worker_service.cancel_search(self._current_search_worker_id)
                if hasattr(self.worker_service, "cancel_all_search_and_thumbnail_workers"):
                    self.worker_service.cancel_all_search_and_thumbnail_workers()
            self._pipeline.transition_to(PipelineState.CANCELED)
            return
        self._on_search_requested()

    def _on_clear_clicked(self) -> None:
        """クリアボタンクリック処理。"""
        self._on_clear_requested()

    def update_pipeline_progress(self, message: str, current_progress: float, end_progress: float) -> None:
        """Pipeline 進捗表示の更新 (statusbar 通知へ移行済みのため無効化)。"""
        del end_progress
        logger.trace(
            f"Progress update delegated to statusbar: {message} ({current_progress * 100:.1f}%)",
        )

        if self.progress_bar.isVisible():
            self.progress_bar.setVisible(False)
            logger.debug("Inline progress bar hidden - statusbar 通知を使用")

    def handle_pipeline_error(self, phase: str, error_info: dict[str, Any]) -> None:
        """Pipeline エラー処理。"""
        try:
            error_message = str(error_info.get("message", "") or "")
            self.set_error_state(error_message)
            logger.error(f"Pipeline {phase} error: {error_message or 'Unknown error'}")
        except Exception as e:
            logger.error(f"Failed to handle pipeline error: {e}")

    def clear_pipeline_results(self) -> None:
        """Pipeline 結果のクリア (キャンセル・エラー時用)。"""
        try:
            self._current_search_worker_id = None
            self._pipeline.clear_results()
            self.filter_cleared.emit()
            logger.info("Pipeline results cleared")
        except Exception as e:
            logger.error(f"Failed to clear pipeline results: {e}")

    def notify_thumbnail_loading_started(self) -> None:
        """サムネイル読み込み開始通知 (MainWindow から呼び出し)。"""
        if self._pipeline.notify_thumbnail_loading_started():
            logger.info("Thumbnail loading phase started")

    def notify_thumbnail_loading_completed(self, thumbnail_count: int = 0) -> None:
        """サムネイル読み込み完了通知 (MainWindow から呼び出し)。"""
        if (
            self._current_search_worker_id is not None
            or self._pipeline.current_state == PipelineState.SEARCHING
        ):
            logger.debug("Ignoring stale thumbnail completion while search is in progress")
            return
        if self._pipeline.notify_thumbnail_loading_completed():
            logger.info(f"Thumbnail loading completed: {thumbnail_count} thumbnails")
        self.set_search_in_progress(False)

    def notify_thumbnail_loading_error(self, error: str) -> None:
        """サムネイル読み込みエラー通知 (MainWindow から呼び出し)。"""
        logger.error(f"Thumbnail loading error: {error}")
        self.set_error_state(error)

    def get_current_pipeline_state(self) -> PipelineState:
        """現在のパイプライン状態を取得する。"""
        return self._pipeline.current_state

    def is_pipeline_active(self) -> bool:
        """パイプラインがアクティブ状態かどうか。"""
        return self._pipeline.is_active()

    def force_pipeline_reset(self) -> None:
        """強制的にパイプライン状態をリセットする (緊急時用)。"""
        self._pipeline.force_reset()

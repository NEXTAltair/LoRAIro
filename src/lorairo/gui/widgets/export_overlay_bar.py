"""エクスポート前タグ編集パネルの下部 ExportOverlayBar ウィジェット（Issue #948）。

Epic #942 の下部バー。「出力時に先頭へ付ける語」の語彙補完・overlay chip 一覧・適用先スコープ・
出力プレビュー (必要時に開くダイアログ、#1685)・エクスポート操作を 1 行で提供する。配線は後続 #949 が行うため、
本ウィジェットはシグナル emit と公開メソッドまで担当する。

2層色分け (ADR 0080):
    出力オーバーレイ層（橙/一時）のみを扱う。DB 編集層（青/永続）は左ペイン
    StagingTagPanel (#947) の責務。

依存:
    - apply_overlay / ExportTagOverlay（#944、ADR 0080 S1a）: ライブプレビュー生成。
    - TriggerVocabService（#946、S1c）: 「出力時に先頭へ付ける語」の語彙補完。未注入なら in-memory スタブ。
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from functools import partial
from typing import TYPE_CHECKING, Any, Protocol

from loguru import logger
from PySide6.QtCore import Qt, Signal, Slot
from PySide6.QtGui import QAction
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMenu,
    QPlainTextEdit,
    QProgressBar,
    QScrollArea,
    QSizePolicy,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from lorairo.domain.quality_tag import ScoreLabelSource, prepend_quality_tag, resolve_quality_tag
from lorairo.domain.tag_source import TagSource
from lorairo.gui import theme
from lorairo.gui.widgets.ds_button import DsButton
from lorairo.gui.widgets.ds_removable_chip import RemovableChip
from lorairo.gui.widgets.ds_segmented_control import DsSegmentedControl
from lorairo.services.export_overlay import ExportTagOverlay, apply_overlay
from lorairo.services.trigger_vocab import VocabEntry

from .changed_since_filter_widget import ChangedSinceFilterWidget

if TYPE_CHECKING:
    from genai_tag_db_tools.db.repository import MergedTagReader

# エクスポート解像度の選択肢（image.py の target_resolutions と一致）。
_RESOLUTION_CHOICES: list[int] = [512, 768, 1024, 1536]
# 出力形式の (値, 表示ラベル)。値は既存 DatasetExportWorker の export_format に一致させる
# （txt_separate / txt_merged / txt_candidates / json）。実書き出しは #949 / DatasetExportWorker が担う。
_FORMAT_CHOICES: list[tuple[str, str]] = [
    ("txt_separate", "TXT（タグ分離）"),
    ("txt_merged", "TXT（キャプション統合）"),
    ("txt_candidates", "TXT（タグ候補とキャプション候補）"),
    ("json", "JSON"),
]


class _VocabLike(Protocol):
    """TriggerVocabService の構造的インターフェイス（テスト用スタブ差し替え用）。"""

    def search(self, prefix: str) -> list[VocabEntry]: ...
    def register(self, word: str) -> None: ...


class _InMemoryTriggerVocab:
    """TriggerVocabService 未注入時のフォールバック in-memory 語彙。

    DB を持たず、本セッション中に register した trigger だけを補完候補にする。
    S1c (#946) 未配線でも ExportOverlayBar が単体で動作するための最小実装。
    """

    def __init__(self) -> None:
        self._words: list[str] = []

    def search(self, prefix: str) -> list[VocabEntry]:
        q = prefix.strip().lower()
        return [VocabEntry(word=w, freq=0) for w in self._words if q in w.lower()]

    def register(self, word: str) -> None:
        literal = word.strip()
        if literal and literal not in self._words:
            self._words.append(literal)


class ExportOverlayBar(QWidget):
    """先頭へ付ける語の補完・overlay 一覧・スコープ・ライブプレビュー・エクスポートの下部バー。

    overlay（出力時に先頭へ付ける語の追加 / 出力除外 / 置換）を保持し、変更のたびに ``overlay_changed``
    を ExportTagOverlay で emit する。選択画像の DB タグへ ``apply_overlay`` を適用した
    最終 .txt 行を等幅プレビューに表示する（overlay 変更・選択変更で即更新）。
    プレビューは常設せず「プレビュー」ボタンで開くダイアログに置く (#1685)。

    Signals:
        overlay_changed: overlay 変更で現在の ExportTagOverlay を emit。
        scope_changed: 適用先スコープ切替で "all" | "filtered" を emit。
        validate_requested: 検証ボタンで emit（実検証は #949 連携）。
        export_requested: エクスポートボタンで emit（実書き出しは #949 連携）。
    """

    # 公開シグナル契約（#949 が配線）
    overlay_changed = Signal(object)  # ExportTagOverlay
    scope_changed = Signal(str)  # "all" | "filtered"
    validate_requested = Signal()
    export_requested = Signal()
    cancel_requested = Signal()
    tag_sources_changed = Signal()  # 含めるタグの出所の選択が変わった (ADR 0118)

    def __init__(
        self,
        vocab: _VocabLike | None = None,
        reader: MergedTagReader | None = None,
        tag_format: str = "danbooru",
        parent: QWidget | None = None,
    ) -> None:
        """ExportOverlayBar を初期化する。

        Args:
            vocab: trigger 語彙サービス。None なら in-memory スタブを使う。
            reader: apply_overlay の convert に用いる MergedTagReader。None で convert スキップ。
            tag_format: convert の target format 名（プレビュー用）。
            parent: 親ウィジェット。
        """
        super().__init__(parent)
        self._vocab: _VocabLike = vocab if vocab is not None else _InMemoryTriggerVocab()
        self._reader = reader
        self._tag_format = tag_format

        # overlay の作業状態（変更のたびに ExportTagOverlay を再構築して emit する）。
        self._triggers: list[str] = []  # add（順序保持）
        self._excludes: list[str] = []  # exclude（順序保持の集合）
        self._replaces: dict[str, str] = {}  # replace X→Y

        self._scope = "all"  # "all" | "filtered"
        self._all_count = 0
        self._filtered_count = 0

        self._selected_image_id: int | None = None
        self._selected_db_tags: list[str] = []
        self._selected_score_labels: list[dict[str, Any]] = []

        # 含めるタグの出所 (ADR 0118)。選択肢が揃うまでは空 (= 絞り込まない)。
        self._source_actions: dict[int, QAction] = {}

        self._setup_ui()
        self._refresh_chips()
        self._refresh_preview()

    # ------------------------------------------------------------------
    # Public API（#949 が配線）
    # ------------------------------------------------------------------

    def set_reader(self, reader: MergedTagReader | None) -> None:
        """convert 用の MergedTagReader を後から差し替える (起動時 tag DB 背景準備の完了後, #1438)。

        Args:
            reader: 準備できた MergedTagReader。None で convert スキップのまま。
        """
        self._reader = reader
        # 準備中に表示した未 convert のプレビューを、実エクスポートと同じ変換結果へ更新する
        # (#1438 Codex P2)。
        self._refresh_preview()

    def current_overlay(self) -> ExportTagOverlay:
        """現在の overlay 作業状態から ExportTagOverlay を構築して返す。"""
        return ExportTagOverlay(
            add=list(self._triggers),
            exclude=set(self._excludes),
            replace=dict(self._replaces),
        )

    def set_selected_score_labels(self, score_labels: list[dict[str, Any]]) -> None:
        """選択画像の score_labels を設定し、出力プレビューへ反映する (ADR 0119)。"""
        self._selected_score_labels = list(score_labels)
        self._refresh_preview()

    def set_selected_image(self, image_id: int | None, db_tags: list[str]) -> None:
        """ライブプレビュー対象の画像と DB タグ（reject 除外済み）を設定する。

        Args:
            image_id: 選択画像の DB ID。None でプレビューを空にする。
            db_tags: 選択画像の採用タグ（convert 前・soft-reject 除外済み）。
        """
        self._selected_image_id = image_id
        self._selected_db_tags = list(db_tags)
        if image_id is None:
            self._selected_score_labels = []
        self._refresh_preview()

    def add_overlay_exclude(self, tag: str) -> None:
        """出力除外 overlay を追加する（左ペイン StagingTagPanel からの要求受け）。

        Args:
            tag: 除外するタグ。空文字・重複は無視。
        """
        normalized = tag.strip()
        if not normalized or normalized in self._excludes:
            return
        self._excludes.append(normalized)
        self._on_overlay_mutated()

    def add_overlay_replace(self, frm: str, to: str) -> None:
        """置換 overlay を追加する（左ペイン StagingTagPanel からの要求受け）。

        Args:
            frm: 置換元タグ。
            to: 置換先タグ。frm が空、または frm == to は無視。
        """
        src = frm.strip()
        dst = to.strip()
        if not src or not dst or src == dst:
            return
        self._replaces[src] = dst
        self._on_overlay_mutated()

    def set_scope_counts(self, all_count: int, filtered_count: int) -> None:
        """スコープセグメントの件数表示を更新する（#949 が件数を供給）。

        Args:
            all_count: 全ステージング画像数。
            filtered_count: 絞り込み中の画像数。
        """
        self._all_count = all_count
        self._filtered_count = filtered_count
        # 現在の選択 (value) を維持したままラベルを作り替える (set_options は value_changed を emit しない)
        self._scope_control.set_options(self._scope_options(), value=self._scope)
        self._update_scope_badge()

    def selected_resolution(self) -> int:
        """選択中のエクスポート解像度を返す。"""
        return int(self._resolution_combo.currentText())

    def set_available_resolutions(self, resolutions: list[int]) -> None:
        """解像度の選択肢を、対象画像に実在する解像度で置き換える (#1106)。

        ``resolutions`` が空 (対象未確定 / 実在解像度なし) のときは既定の
        ``_RESOLUTION_CHOICES`` を提示し、UI の成立性を保つ。現在の選択値が
        新しい選択肢に残っていれば選択を維持する。

        Args:
            resolutions: 対象画像に実在する解像度の一覧。
        """
        choices = sorted({int(res) for res in resolutions if res > 0}) or list(_RESOLUTION_CHOICES)
        previous = self._resolution_combo.currentText()
        self._resolution_combo.blockSignals(True)
        self._resolution_combo.clear()
        for res in choices:
            self._resolution_combo.addItem(str(res))
        restored = self._resolution_combo.findText(previous)
        if restored >= 0:
            self._resolution_combo.setCurrentIndex(restored)
        self._resolution_combo.blockSignals(False)

    def selected_format(self) -> str:
        """選択中の出力形式値（"txt_separate" | "txt_merged" | "txt_candidates" | "json"）を返す。

        既存 DatasetExportWorker の export_format に渡せる canonical 値を返す
        （表示ラベルではなく itemData の値）。
        """
        return str(self._format_combo.currentData())

    def set_tag_sources(self, sources: list[TagSource]) -> None:
        """含めるタグの出所の選択肢を、対象画像にある出所で置き換える (ADR 0118)。

        直前に外した出所はそのまま外した状態を保つ。新しく現れた出所は含める側で始める。
        選択ボタンは、出所が 2 つ以上あるか、外した出所が残っているときに出す
        (出所が 1 つに減っても、外した出所の除外を黙って解除しない)。

        Args:
            sources: 対象画像にあるタグの出所。
        """
        unchecked = {
            model_id for model_id, action in self._source_actions.items() if not action.isChecked()
        }
        menu = self._source_menu
        menu.clear()
        self._source_actions = {}
        for source in sources:
            action = menu.addAction(f"{source.name}  ({source.tag_count} タグ / {source.image_count} 枚)")
            action.setCheckable(True)
            action.setChecked(source.model_id not in unchecked)
            action.toggled.connect(self._on_source_toggled)
            self._source_actions[source.model_id] = action
        any_unchecked = any(not action.isChecked() for action in self._source_actions.values())
        self._source_btn.setVisible(len(sources) >= 2 or any_unchecked)
        self._update_source_button_text()
        self.tag_sources_changed.emit()

    def selected_tag_model_ids(self) -> frozenset[int] | None:
        """含めるタグの出所 (``tags.model_id``) を返す。

        すべての出所を含める (または選択肢が無い) ときは None を返し、
        出所による絞り込みをしない従来の挙動になる。1 つも選ばれていないときは空集合を返す。
        出所が 1 つしか残っていなくても、外してあれば除外として扱う。
        """
        if not self._source_actions:
            return None
        checked = frozenset(
            model_id for model_id, action in self._source_actions.items() if action.isChecked()
        )
        if len(checked) == len(self._source_actions):
            return None
        return checked

    def set_score_label_sources(self, sources: list[ScoreLabelSource]) -> None:
        """品質タグの選択肢を対象画像にある ``score_labels`` 保有モデルで置き換える (ADR 0119)。

        再設定後も現在選択中のモデルが候補に残っていれば選択を保ち、
        消えていれば「付けない」(None) に戻す。

        Args:
            sources: 対象画像に ``score_labels`` を持つモデルの集計結果。
        """
        previous = self.selected_quality_tag_model()
        self._quality_tag_combo.blockSignals(True)
        self._quality_tag_combo.clear()
        self._quality_tag_combo.addItem("付けない", None)
        for source in sources:
            self._quality_tag_combo.addItem(
                f"{source.model_name} ({source.image_count}枚)",
                source.model_name,
            )
        restored = self._quality_tag_combo.findData(previous) if previous is not None else 0
        self._quality_tag_combo.setCurrentIndex(restored if restored >= 0 else 0)
        self._quality_tag_combo.blockSignals(False)
        self._refresh_preview()

    def selected_quality_tag_model(self) -> str | None:
        """選択中の品質タグモデル名 (``models.name``) を返す。「付けない」なら None。"""
        data = self._quality_tag_combo.currentData()
        return str(data) if data else None

    def changed_since_enabled(self) -> bool:
        """changed-since フィルタが有効かを返す。"""
        return self._changed_since_filter.is_enabled()

    def changed_since(self) -> datetime:
        """changed-since フィルタの cutoff 日時を返す。"""
        return self._changed_since_filter.since()

    def set_exporting(self, exporting: bool, status_text: str = "") -> None:
        """エクスポート実行中状態を UI (ボタン有効/無効・進捗バー・キャンセルボタン) に反映する (#1561)。"""
        self._export_btn.setEnabled(not exporting)
        self._validate_btn.setEnabled(not exporting)
        self._cancel_btn.setVisible(exporting)
        self._cancel_btn.setEnabled(exporting)
        self._progress_bar.setVisible(exporting)
        if exporting:
            self._progress_bar.setValue(0)
        self._status_label.setText(status_text)
        self._status_label.setVisible(bool(status_text))

    def set_export_progress(self, percent: int, message: str) -> None:
        """エクスポートの進捗率とステータスメッセージを更新する (#1561)。"""
        self._progress_bar.setValue(max(0, min(100, percent)))
        self._progress_bar.setVisible(True)
        self._status_label.setText(message)
        self._status_label.setVisible(bool(message))

    # ------------------------------------------------------------------
    # UI construction
    # ------------------------------------------------------------------

    def _setup_ui(self) -> None:
        """UI コンポーネントを 1 行に構築する (#1685)。

        常設のライブプレビュー領域は廃止し、縦幅をタグ・キャプション編集へ譲る。
        プレビューは「プレビュー」ボタンで必要なときだけ開く (``_preview_dialog``)。
        """
        root = QHBoxLayout(self)
        root.setContentsMargins(8, 4, 8, 4)
        root.setSpacing(6)

        root.addLayout(self._build_trigger_row())
        root.addWidget(self._build_chip_area(), 1)
        root.addLayout(self._build_scope_row())
        root.addWidget(self._build_changed_since_filter())
        root.addLayout(self._build_export_row())
        self._build_preview()

    def _build_trigger_row(self) -> QHBoxLayout:
        """「出力時に先頭へ付ける語」の入力 + 補完 + 追加ボタンの行を構築する。"""
        row = QHBoxLayout()
        row.setSpacing(6)

        label = QLabel("出力時に先頭へ付ける語")
        label.setStyleSheet(f"color: {theme.INK_SOFT}; font-size: {theme.FONT_SIZE_SMALL}px;")
        row.addWidget(label)

        self._trigger_edit = QLineEdit()
        self._trigger_edit.setObjectName("triggerEdit")
        self._trigger_edit.setPlaceholderText("出力時に先頭へ付ける語を入力（漢字可）…")
        self._trigger_edit.setStyleSheet(
            f"QLineEdit {{ border: 1px solid {theme.LINE}; border-radius: {theme.RADIUS}px;"
            f" padding: 4px 6px; background: {theme.CARD}; color: {theme.INK};"
            f" font-size: {theme.FONT_SIZE_SMALL}px; }}"
            f" QLineEdit:focus {{ border-color: {theme.ACCENT}; }}"
        )
        self._trigger_edit.textChanged.connect(self._on_trigger_text_changed)
        self._trigger_edit.returnPressed.connect(self._on_trigger_commit)
        self._trigger_edit.setMinimumWidth(120)
        row.addWidget(self._trigger_edit)

        # 補完候補ドロップダウン（textChanged で更新、選択で入力欄へ反映）。
        self._suggest_combo = QComboBox()
        self._suggest_combo.setObjectName("triggerSuggest")
        self._suggest_combo.setMinimumWidth(100)
        self._suggest_combo.setToolTip("登録済みの「先頭へ付ける語」の補完候補")
        self._suggest_combo.activated.connect(self._on_suggest_activated)
        row.addWidget(self._suggest_combo)

        self._add_trigger_btn = DsButton("追加", kind="primary", size="small")
        self._add_trigger_btn.setObjectName("addTriggerBtn")
        self._add_trigger_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._add_trigger_btn.clicked.connect(self._on_trigger_commit)
        row.addWidget(self._add_trigger_btn)

        return row

    def _build_chip_area(self) -> QWidget:
        """overlay chip（trigger/exclude/replace）を横 1 列に並べる領域を構築する (#1685)。

        1 行バーに収めるため、溢れた chip は横スクロールで見せる。
        """
        self._chip_container = QWidget()
        self._chip_container.setObjectName("overlayChipArea")
        self._chip_layout = QHBoxLayout(self._chip_container)
        self._chip_layout.setContentsMargins(0, 0, 0, 0)
        self._chip_layout.setSpacing(4)
        self._chip_layout.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)

        self._chip_scroll = QScrollArea()
        self._chip_scroll.setObjectName("overlayChipScroll")
        self._chip_scroll.setWidget(self._chip_container)
        self._chip_scroll.setWidgetResizable(True)
        self._chip_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._chip_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._chip_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self._chip_scroll.setMinimumWidth(60)
        self._chip_scroll.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        return self._chip_scroll

    def _build_scope_row(self) -> QHBoxLayout:
        """適用先スコープのセグメント（全 / 絞込）を構築する。"""
        row = QHBoxLayout()
        row.setSpacing(6)

        self._scope_badge = QLabel()
        self._scope_badge.setObjectName("overlayScopeBadge")
        self._scope_badge.setStyleSheet(f"color: {theme.INK_SOFT}; font-size: {theme.FONT_SIZE_SMALL}px;")
        self._scope_label = self._scope_badge
        # 1 行バーでは幅を取るため非表示にし、同じ文言をセグメントの tooltip で示す (#1685)。
        self._scope_badge.setVisible(False)
        row.addWidget(self._scope_badge)

        # DS SegmentedControl へ統一 (#1105)。ラベルは "全 N 枚" / "絞込 M / N 枚" 形式を維持するため
        # count バッジではなく整形済みラベルを使い、件数更新時は set_options で作り替える。
        self._scope_control = DsSegmentedControl(self._scope_options(), value=self._scope)
        self._scope_control.setObjectName("scopeControl")
        self._scope_control.value_changed.connect(self._on_scope_clicked)
        row.addWidget(self._scope_control)
        self._update_scope_badge()
        return row

    def _scope_options(self) -> list[tuple[str, str]]:
        """スコープセグメントの (value, ラベル) を現在の件数から生成する。"""
        return [
            ("all", f"全 {self._all_count} 枚"),
            ("filtered", f"絞込 {self._filtered_count} / {self._all_count} 枚"),
        ]

    def _update_scope_badge(self) -> None:
        """現在のスコープと件数に応じて適用先ラベルを更新する (#1562)。"""
        if self._scope == "filtered":
            text = f"オーバーレイ適用先: 絞込 {self._filtered_count} / {self._all_count} 枚"
        else:
            text = f"オーバーレイ適用先: 全 {self._all_count} 枚"
        self._scope_badge.setText(text)
        if hasattr(self, "_scope_control"):
            self._scope_control.setToolTip(text)

    def _build_preview(self) -> QDialog:
        """出力プレビュー (等幅) を、必要なときだけ開く非モーダルダイアログとして構築する (#1685)。

        常設はしないが、overlay 変更・選択変更のたびに内容は更新し続けるので、
        開いている間はライブプレビューとして使える。
        """
        self._preview_dialog = QDialog(self)
        self._preview_dialog.setObjectName("overlayPreviewDialog")
        self._preview_dialog.setWindowTitle("出力プレビュー（選択中の画像）")
        self._preview_dialog.setModal(False)
        self._preview_dialog.resize(560, 160)
        layout = QVBoxLayout(self._preview_dialog)
        layout.setContentsMargins(8, 8, 8, 8)
        self._preview = QPlainTextEdit(self._preview_dialog)
        self._preview.setObjectName("overlayPreview")
        self._preview.setReadOnly(True)
        self._preview.setStyleSheet(
            f"QPlainTextEdit {{ background: {theme.TERMINAL}; color: {theme.TERMINAL_FG};"
            f" border: 1px solid {theme.LINE}; border-radius: {theme.RADIUS}px;"
            f" font-family: {theme.FONT_MONO_CSS}; font-size: {theme.FONT_SIZE_META}px;"
            f" padding: 4px 6px; }}"
        )
        layout.addWidget(self._preview)
        return self._preview_dialog

    @Slot()
    def open_preview(self) -> None:
        """出力プレビューのダイアログを開く (既に開いていれば前面に出す)。"""
        self._refresh_preview()
        self._preview_dialog.show()
        self._preview_dialog.raise_()
        self._preview_dialog.activateWindow()

    def _build_changed_since_filter(self) -> QWidget:
        """changed-since フィルタ行を構築する。"""
        self._changed_since_filter = ChangedSinceFilterWidget()
        return self._changed_since_filter

    def _build_export_row(self) -> QHBoxLayout:
        """解像度/形式選択 + 検証/エクスポートボタンの行を構築する。"""
        row = QHBoxLayout()
        row.setSpacing(6)

        res_label = QLabel("解像度")
        res_label.setStyleSheet(f"color: {theme.INK_SOFT}; font-size: {theme.FONT_SIZE_SMALL}px;")
        row.addWidget(res_label)
        self._resolution_combo = QComboBox()
        self._resolution_combo.setObjectName("resolutionCombo")
        for res in _RESOLUTION_CHOICES:
            self._resolution_combo.addItem(str(res))
        row.addWidget(self._resolution_combo)

        fmt_label = QLabel("形式")
        fmt_label.setStyleSheet(f"color: {theme.INK_SOFT}; font-size: {theme.FONT_SIZE_SMALL}px;")
        row.addWidget(fmt_label)
        self._format_combo = QComboBox()
        self._format_combo.setObjectName("formatCombo")
        for value, label in _FORMAT_CHOICES:
            self._format_combo.addItem(label, value)
        self._format_combo.currentIndexChanged.connect(self._on_preview_option_changed)
        row.addWidget(self._format_combo)

        quality_label = QLabel("品質タグ")
        quality_label.setStyleSheet(f"color: {theme.INK_SOFT}; font-size: {theme.FONT_SIZE_SMALL}px;")
        row.addWidget(quality_label)
        self._quality_tag_combo = QComboBox()
        self._quality_tag_combo.setObjectName("qualityTagCombo")
        self._quality_tag_combo.setToolTip(
            "選んだモデルの品質タグをタグ列の先頭 (トリガー語より前) に書き出します。"
            "kohya の keep_tokens でトリガー語を固定している場合は値を 1 増やしてください。"
        )
        self._quality_tag_combo.addItem("付けない", None)
        self._quality_tag_combo.currentIndexChanged.connect(self._on_preview_option_changed)
        row.addWidget(self._quality_tag_combo)

        # 含めるタグの出所 (ADR 0118)。選択肢が 2 つ以上あるときだけ表示する。
        self._source_menu = QMenu(self)
        self._source_btn = QToolButton()
        self._source_btn.setObjectName("tagSourceBtn")
        self._source_btn.setToolTip("エクスポートに含めるタグの出所 (取り込み・手動・タガーなど) を選ぶ")
        self._source_btn.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self._source_btn.setMenu(self._source_menu)
        self._source_btn.setVisible(False)
        row.addWidget(self._source_btn)
        self._update_source_button_text()

        self._status_label = QLabel("")
        self._status_label.setObjectName("exportStatusLabel")
        self._status_label.setStyleSheet(f"color: {theme.INK_SOFT}; font-size: {theme.FONT_SIZE_SMALL}px;")
        self._status_label.setVisible(False)
        row.addWidget(self._status_label)

        self._progress_bar = QProgressBar()
        self._progress_bar.setObjectName("exportProgressBar")
        self._progress_bar.setRange(0, 100)
        self._progress_bar.setValue(0)
        self._progress_bar.setFixedWidth(140)
        self._progress_bar.setVisible(False)
        row.addWidget(self._progress_bar)

        self._cancel_btn = DsButton("キャンセル", kind="secondary", size="small")
        self._cancel_btn.setObjectName("cancelExportBtn")
        self._cancel_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._cancel_btn.setVisible(False)
        self._cancel_btn.clicked.connect(self.cancel_requested.emit)
        row.addWidget(self._cancel_btn)

        self._preview_btn = DsButton("プレビュー", kind="secondary", size="small")
        self._preview_btn.setObjectName("previewBtn")
        self._preview_btn.setToolTip("選択中の画像の出力タグ行をプレビューで開く")
        self._preview_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._preview_btn.clicked.connect(self.open_preview)
        row.addWidget(self._preview_btn)

        self._validate_btn = DsButton("検証", kind="secondary", size="small")
        self._validate_btn.setObjectName("validateBtn")
        self._validate_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._validate_btn.clicked.connect(self.validate_requested.emit)
        row.addWidget(self._validate_btn)

        self._export_btn = DsButton("エクスポート", kind="primary", size="small")
        self._export_btn.setObjectName("exportBtn")
        self._export_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._export_btn.clicked.connect(self.export_requested.emit)
        row.addWidget(self._export_btn)

        return row

    def _update_source_button_text(self) -> None:
        """出所選択ボタンの表示を現在の選択数に合わせる。"""
        total = len(self._source_actions)
        checked = sum(1 for action in self._source_actions.values() if action.isChecked())
        label = "すべて" if checked == total else f"{checked}/{total}"
        self._source_btn.setText(f"タグの出所: {label}")

    @Slot(bool)
    def _on_source_toggled(self, _checked: bool) -> None:
        """出所の選択が変わったらボタン表示を更新して通知する。"""
        self._update_source_button_text()
        self.tag_sources_changed.emit()

    # ------------------------------------------------------------------
    # Slots: trigger 入力
    # ------------------------------------------------------------------

    @Slot(str)
    def _on_trigger_text_changed(self, text: str) -> None:
        """入力に応じて補完候補ドロップダウンを更新する。"""
        self._suggest_combo.clear()
        prefix = text.strip()
        if not prefix:
            return
        for entry in self._vocab.search(prefix):
            self._suggest_combo.addItem(entry.word)

    @Slot(int)
    def _on_suggest_activated(self, index: int) -> None:
        """補完候補を選んだら入力欄へ反映する。"""
        if index < 0:
            return
        self._trigger_edit.setText(self._suggest_combo.itemText(index))

    @Slot()
    def _on_trigger_commit(self) -> None:
        """入力中の trigger を overlay に追加し、語彙へ登録する (#1562)。

        カンマ区切りの入力は "," で分割して前後空白を除去し、空でないトークンを
        順番に trigger chip として追加する。
        """
        raw = self._trigger_edit.text().strip()
        if not raw:
            return
        tokens = [token.strip() for token in raw.split(",") if token.strip()]
        if not tokens:
            return
        mutated = False
        for word in tokens:
            if word not in self._triggers:
                self._triggers.append(word)
                self._vocab.register(word)
                mutated = True
        if mutated:
            self._on_overlay_mutated()
        self._trigger_edit.clear()
        self._suggest_combo.clear()

    _on_add_trigger_clicked = _on_trigger_commit

    # ------------------------------------------------------------------
    # Slots: scope
    # ------------------------------------------------------------------

    def _on_scope_clicked(self, scope: str) -> None:
        """スコープセグメント切替で scope_changed を emit しプレビューを更新する。"""
        if scope == self._scope:
            return
        self._scope = scope
        self._update_scope_badge()
        logger.debug(f"ExportOverlayBar: scope_changed emit {scope!r}")
        self.scope_changed.emit(scope)
        self._refresh_preview()

    # ------------------------------------------------------------------
    # overlay 変更の共通処理
    # ------------------------------------------------------------------

    def _on_overlay_mutated(self) -> None:
        """overlay 変更時に chip / プレビューを更新し overlay_changed を emit する。"""
        self._refresh_chips()
        self._refresh_preview()
        logger.debug(
            f"ExportOverlayBar: overlay_changed emit "
            f"triggers={len(self._triggers)} excludes={len(self._excludes)} replaces={len(self._replaces)}"
        )
        self.overlay_changed.emit(self.current_overlay())

    def _remove_trigger(self, word: str) -> None:
        if word in self._triggers:
            self._triggers.remove(word)
            self._on_overlay_mutated()

    def _remove_exclude(self, tag: str) -> None:
        if tag in self._excludes:
            self._excludes.remove(tag)
            self._on_overlay_mutated()

    def _remove_replace(self, frm: str) -> None:
        if frm in self._replaces:
            del self._replaces[frm]
            self._on_overlay_mutated()

    # ------------------------------------------------------------------
    # chip 描画
    # ------------------------------------------------------------------

    def _refresh_chips(self) -> None:
        """overlay 作業状態から chip を再描画する。"""
        # 既存 chip を全削除
        while self._chip_layout.count():
            item = self._chip_layout.takeAt(0)
            widget = item.widget() if item is not None else None
            if widget is not None:
                widget.setParent(None)
                widget.deleteLater()

        for trigger in self._triggers:
            self._chip_layout.addWidget(
                self._make_chip(f"⊕ {trigger}", partial(self._remove_trigger, trigger))
            )
        for tag in self._excludes:
            self._chip_layout.addWidget(self._make_chip(f"⊘ {tag}", partial(self._remove_exclude, tag)))
        for frm, to in self._replaces.items():
            self._chip_layout.addWidget(
                self._make_chip(f"⇄ {frm}→{to}", partial(self._remove_replace, frm))
            )

    def _make_chip(self, text: str, on_remove: Callable[[], None]) -> QWidget:
        """× で削除可能な overlay chip（橙系）を生成する。

        DS 共通部品 RemovableChip へ統一 (#1105、既存と同一の accent-soft 地 + ✕ 削除)。
        """
        chip = RemovableChip(text)
        chip.removed.connect(on_remove)
        return chip

    # ------------------------------------------------------------------
    # ライブプレビュー
    # ------------------------------------------------------------------

    @Slot(int)
    def _on_preview_option_changed(self, _index: int) -> None:
        """出力形式や品質タグの変更に応じて出力プレビューを更新する。"""
        self._refresh_preview()

    def _refresh_preview(self) -> None:
        """選択画像の DB タグへ overlay と品質タグを適用した最終行を表示する。"""
        if self._selected_image_id is None:
            self._preview.setPlainText("")
            return

        result = apply_overlay(
            self._selected_db_tags,
            self.current_overlay(),
            self._reader,
            self._tag_format,
        )
        if self.selected_format() != "json":
            model_name = self.selected_quality_tag_model()
            quality_tag = (
                resolve_quality_tag(self._selected_score_labels, model_name) if model_name else None
            )
            result = prepend_quality_tag(result, quality_tag)
        self._preview.setPlainText(", ".join(result))

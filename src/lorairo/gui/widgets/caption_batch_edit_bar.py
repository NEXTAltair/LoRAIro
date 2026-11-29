"""複数画像のキャプション一括編集バー (Issue #1685)。

エクスポートタブ中央ペインの開閉式バー。モード (先頭 / 末尾追記・置換・未設定への設定)、
入力文字列、適用先 (選択中 / 絞り込み結果 / 全ステージング) を受け取り ``apply_requested``
を emit する。DB への書き込みは配線先 (ExportTabWidget) が行う。
"""

from __future__ import annotations

from loguru import logger
from PySide6.QtCore import Qt, Signal, Slot
from PySide6.QtWidgets import (
    QComboBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from lorairo.gui import theme
from lorairo.gui.widgets.staging_tag_panel import (
    DB_SCOPE_ALL,
    DB_SCOPE_FILTERED,
    DB_SCOPE_SELECTED,
)
from lorairo.services.caption_batch_edit import CAPTION_EDIT_MODES

# キャプション一括編集の適用先 (値, 表示ラベル)。既定は選択中の画像。
_CAPTION_SCOPE_CHOICES: list[tuple[str, str]] = [
    (DB_SCOPE_SELECTED, "選択中の画像"),
    (DB_SCOPE_FILTERED, "絞り込み結果"),
    (DB_SCOPE_ALL, "全ステージング"),
]


class CaptionBatchEditBar(QWidget):
    """キャプション一括編集の入力バー。

    Signals:
        apply_requested: 一括適用で (mode, text, find, scope) を emit。
            mode は ``CaptionEditMode`` の値、find は置換モードの置換前文字列 (他モードは空)。
    """

    apply_requested = Signal(str, str, str, str)  # mode, text, find, scope

    def __init__(self, parent: QWidget | None = None) -> None:
        """CaptionBatchEditBar を初期化する。

        Args:
            parent: 親ウィジェット。
        """
        super().__init__(parent)
        self._setup_ui()
        self._on_mode_changed(self._mode_combo.currentIndex())

    def _setup_ui(self) -> None:
        """UI を構築する。"""
        self.setObjectName("captionBatchEditBar")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setStyleSheet(
            f"QWidget#captionBatchEditBar {{ background: {theme.OK_SOFT};"
            f" border: 1px solid {theme.OK_BORDER}; border-radius: {theme.RADIUS}px; }}"
        )
        root = QVBoxLayout(self)
        root.setContentsMargins(8, 6, 8, 6)
        root.setSpacing(4)

        head = QHBoxLayout()
        head.setSpacing(6)
        title = QLabel("キャプション一括編集（DB 保存）")
        title.setStyleSheet(
            f"color: {theme.OK}; font-size: {theme.FONT_SIZE_SMALL}px;"
            f" font-weight: {theme.FONT_WEIGHT_SEMIBOLD};"
        )
        head.addWidget(title, 1)
        self._scope_combo = QComboBox()
        self._scope_combo.setObjectName("captionScopeCombo")
        for value, label in _CAPTION_SCOPE_CHOICES:
            self._scope_combo.addItem(label, value)
        self._scope_combo.setToolTip("キャプションを一括編集する画像の範囲")
        head.addWidget(self._scope_combo)
        self._mode_combo = QComboBox()
        self._mode_combo.setObjectName("captionModeCombo")
        for value, label in CAPTION_EDIT_MODES:
            self._mode_combo.addItem(label, value)
        head.addWidget(self._mode_combo)
        root.addLayout(head)

        row = QHBoxLayout()
        row.setSpacing(4)
        self._find_edit = QLineEdit()
        self._find_edit.setObjectName("captionFindEdit")
        self._find_edit.setPlaceholderText("置換前の文字列…")
        row.addWidget(self._find_edit, 1)
        self._text_edit = QLineEdit()
        self._text_edit.setObjectName("captionTextEdit")
        row.addWidget(self._text_edit, 2)
        self._apply_btn = QPushButton("一括適用")
        self._apply_btn.setObjectName("captionApplyBtn")
        self._apply_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        row.addWidget(self._apply_btn)
        root.addLayout(row)

        self._mode_combo.currentIndexChanged.connect(self._on_mode_changed)
        self._apply_btn.clicked.connect(self._on_apply_clicked)
        self._text_edit.returnPressed.connect(self._on_apply_clicked)

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def mode(self) -> str:
        """選択中の編集モード値を返す。"""
        return str(self._mode_combo.currentData())

    def set_mode(self, mode: str) -> None:
        """編集モードを設定する。未知の値は無視する。"""
        index = self._mode_combo.findData(mode)
        if index >= 0:
            self._mode_combo.setCurrentIndex(index)

    def scope(self) -> str:
        """選択中の適用先スコープ値を返す。"""
        return str(self._scope_combo.currentData())

    def set_scope(self, scope: str) -> None:
        """適用先スコープを設定する。未知の値は無視する。"""
        index = self._scope_combo.findData(scope)
        if index >= 0:
            self._scope_combo.setCurrentIndex(index)

    def set_inputs(self, text: str, find: str = "") -> None:
        """入力欄を設定する (テスト・外部入力用)。"""
        self._text_edit.setText(text)
        self._find_edit.setText(find)

    def set_scope_counts(self, all_count: int, filtered_count: int, selected_count: int) -> None:
        """適用先コンボの件数表示を更新する (選択値は維持する)。"""
        counts = {
            DB_SCOPE_ALL: all_count,
            DB_SCOPE_FILTERED: filtered_count,
            DB_SCOPE_SELECTED: selected_count,
        }
        for index, (value, label) in enumerate(_CAPTION_SCOPE_CHOICES):
            self._scope_combo.setItemText(index, f"{label} ({counts[value]} 枚)")

    # ------------------------------------------------------------------
    # Slots
    # ------------------------------------------------------------------

    @Slot(int)
    def _on_mode_changed(self, _index: int) -> None:
        """モードに応じて置換前入力の表示とプレースホルダを切り替える。"""
        is_replace = self.mode() == "replace"
        self._find_edit.setVisible(is_replace)
        self._text_edit.setPlaceholderText(
            "置換後の文字列（空なら削除）…" if is_replace else "追記・設定するキャプション文…"
        )

    @Slot()
    def _on_apply_clicked(self) -> None:
        """入力を検証して apply_requested を emit する。

        置換モードは置換前文字列が必須 (置換後は空で削除)。他モードは入力文字列が必須。
        置換の置換前/置換後は空白も意味を持つ (例: ``_`` → 半角スペース) ため trim しない。
        前後の空白を除くのは先頭/末尾追記と未設定への設定だけ (#1685 Codex P2)。
        """
        mode = self.mode()
        if mode == "replace":
            text = self._text_edit.text()
            find = self._find_edit.text()
            if not find:
                logger.debug("CaptionBatchEditBar: 置換前の文字列が空のため送らない")
                return
        else:
            text = self._text_edit.text().strip()
            find = ""
            if not text:
                logger.debug("CaptionBatchEditBar: 入力が空のため送らない")
                return
        logger.debug(f"CaptionBatchEditBar: apply_requested emit mode={mode!r}, scope={self.scope()!r}")
        self.apply_requested.emit(mode, text, find, self.scope())

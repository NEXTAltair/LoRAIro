"""選択中画像のキャプションをその場で編集・新規追加するウィジェット (Issue #1685)。

エクスポートタブの右ペイン (SelectedImageDetailsWidget) に差し込み、編集ダイアログを
開かずにエクスポート用キャプションを直接書き換える。表示するのはエクスポートで書き出される
1 行 (``resolve_export_caption``) で、キャプションが無い画像では新規追加になる。
保存処理そのものは親 (SelectedImageDetailsWidget) が既存の書き込みサービスで行う。
"""

from __future__ import annotations

from typing import Any

from loguru import logger
from PySide6.QtCore import Qt, Signal, Slot
from PySide6.QtWidgets import (
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from lorairo.gui import theme
from lorairo.services.caption_batch_edit import resolve_export_caption


class InlineCaptionEditor(QWidget):
    """エクスポート用キャプションの直接編集欄。

    同じ画像のデータが再読込されても、未保存の編集中テキストは保持する (タグ編集などで
    再描画されたときに入力が消えないようにする)。別画像へ切り替えたときは破棄する。

    Signals:
        save_requested: 保存ボタンで (image_id, 新しいキャプション) を emit。
    """

    save_requested = Signal(int, str)

    def __init__(self, parent: QWidget | None = None) -> None:
        """InlineCaptionEditor を初期化する。

        Args:
            parent: 親ウィジェット。
        """
        super().__init__(parent)
        self._image_id: int | None = None
        self._captions: list[dict[str, Any]] = []
        self._saved_text = ""
        self._setup_ui()
        self._update_state()

    def _setup_ui(self) -> None:
        """UI を構築する。"""
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 4)
        root.setSpacing(4)

        header = QHBoxLayout()
        header.setSpacing(6)
        self._title_label = QLabel("キャプション（直接編集）")
        self._title_label.setObjectName("inlineCaptionTitle")
        self._title_label.setStyleSheet(
            f"font-size: {theme.FONT_SIZE_SMALL}px; font-weight: {theme.FONT_WEIGHT_SEMIBOLD};"
            f" color: {theme.INK};"
        )
        header.addWidget(self._title_label, 1)

        self._status_label = QLabel("")
        self._status_label.setObjectName("inlineCaptionStatus")
        self._status_label.setStyleSheet(f"color: {theme.INK_MUTED}; font-size: {theme.FONT_SIZE_META}px;")
        header.addWidget(self._status_label)

        self._revert_btn = QPushButton("元に戻す")
        self._revert_btn.setObjectName("inlineCaptionRevertBtn")
        self._revert_btn.setToolTip("保存していない編集を破棄する")
        self._revert_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        header.addWidget(self._revert_btn)

        self._save_btn = QPushButton("保存")
        self._save_btn.setObjectName("inlineCaptionSaveBtn")
        self._save_btn.setToolTip(
            "キャプションを DB に保存する（エクスポートに使う 1 行を書き換え / 新規追加）"
        )
        self._save_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        header.addWidget(self._save_btn)
        root.addLayout(header)

        self._editor = QPlainTextEdit()
        self._editor.setObjectName("inlineCaptionEdit")
        self._editor.setPlaceholderText("キャプション未設定。入力して保存すると新規追加します…")
        self._editor.setMinimumHeight(64)
        self._editor.setStyleSheet(
            f"QPlainTextEdit {{ border: 1px solid {theme.LINE}; border-radius: {theme.RADIUS}px;"
            f" padding: 4px 6px; background: {theme.CARD}; color: {theme.INK};"
            f" font-size: {theme.FONT_SIZE_SMALL}px; }}"
            f" QPlainTextEdit:focus {{ border-color: {theme.ACCENT}; }}"
        )
        root.addWidget(self._editor)

        self._editor.textChanged.connect(self._update_state)
        self._save_btn.clicked.connect(self._on_save_clicked)
        self._revert_btn.clicked.connect(self._on_revert_clicked)

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def set_image(self, image_id: int | None, captions: list[dict[str, Any]]) -> None:
        """表示対象の画像とキャプション行を設定する。

        同じ画像で未保存の編集がある場合は入力を保持し、保存済みの基準だけ更新する。

        Args:
            image_id: 画像 ID。None で空表示 (編集不可)。
            captions: 画像のキャプション行 (リポジトリ形式)。
        """
        keep_draft = image_id is not None and image_id == self._image_id and self.is_dirty()
        self._image_id = image_id
        self._captions = [dict(row) for row in captions]
        row = resolve_export_caption(self._captions)
        self._saved_text = str(row.get("caption", "")) if row is not None else ""
        if not keep_draft:
            self._editor.blockSignals(True)
            self._editor.setPlainText(self._saved_text)
            self._editor.blockSignals(False)
        self._update_state()

    def image_id(self) -> int | None:
        """表示中の画像 ID を返す。"""
        return self._image_id

    def captions(self) -> list[dict[str, Any]]:
        """表示中の画像のキャプション行 (コピー) を返す。"""
        return [dict(row) for row in self._captions]

    def text(self) -> str:
        """編集欄の現在の文字列を返す (前後の空白は除く)。"""
        return self._editor.toPlainText().strip()

    def set_text(self, text: str) -> None:
        """編集欄の文字列を設定する (テスト・外部入力用)。"""
        self._editor.setPlainText(text)

    def mark_saved(self, text: str) -> None:
        """保存に成功した内容を保存済みの基準にする (再読込を待たずに状態表示を更新する)。

        Args:
            text: 保存したキャプション。
        """
        self._saved_text = text.strip()
        self._update_state()

    def is_dirty(self) -> bool:
        """保存済みの内容から変更されているかを返す。"""
        return self.text() != self._saved_text.strip()

    # ------------------------------------------------------------------
    # Internal
    # ------------------------------------------------------------------

    @Slot()
    def _update_state(self) -> None:
        """編集状態に応じてボタンと状態表示を更新する。"""
        has_image = self._image_id is not None
        dirty = has_image and self.is_dirty()
        self._editor.setEnabled(has_image)
        self._save_btn.setEnabled(dirty and bool(self.text()))
        self._revert_btn.setEnabled(dirty)
        if not has_image:
            status = ""
        elif dirty:
            status = "未保存"
        elif not self._saved_text:
            status = "未設定"
        else:
            status = "保存済み"
        self._status_label.setText(status)

    @Slot()
    def _on_save_clicked(self) -> None:
        """保存ボタンで save_requested を emit する。空文字・未変更は送らない。"""
        if self._image_id is None or not self.text() or not self.is_dirty():
            return
        logger.debug(f"InlineCaptionEditor: save_requested emit image_id={self._image_id}")
        self.save_requested.emit(self._image_id, self.text())

    @Slot()
    def _on_revert_clicked(self) -> None:
        """未保存の編集を破棄して保存済みの内容へ戻す。"""
        self._editor.setPlainText(self._saved_text)

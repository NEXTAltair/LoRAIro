"""tag_db に無いタグのうち、user DB へ登録するものを選ぶダイアログ (Issue #1705)。

Kohya データセットのタグ (`KOHYA_DATASET`) の tag_id を再照会するときに開く。既存タグの
tag_id は選択に関係なく紐付け、未登録タグはチェックしたものだけを user DB へ登録する。
チェックしなかったタグは tag_id 無しのまま残る。
"""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from ...database.repository.dataset import TagIdBackfillResult


class UnregisteredTagsDialog(QDialog):
    """再照会の見込みを示し、user DB へ登録する未登録タグを選ばせる。"""

    def __init__(self, preview: TagIdBackfillResult, parent: QWidget | None = None) -> None:
        """ダイアログを組み立てる。

        Args:
            preview: dry-run の再照会結果 (登録予定は空のもの)。
            parent: 親ウィジェット。
        """
        super().__init__(parent)
        self.setWindowTitle("タグ ID の再照会")
        root = QVBoxLayout(self)

        summary = QLabel(
            f"tag_id が空の Kohya データセット タグ: {preview.rows} 行 ({preview.tags} 種類)\n"
            f"タグ DB の既存タグで埋まる行: {preview.rows_filled} 行\n"
            f"タグ DB に無いタグ: {len(preview.unregistered_tags)} 種類\n\n"
            "タグ DB に無いタグは、チェックしたものだけをユーザータグ DB へ登録して紐付けます。\n"
            "チェックしなかったタグは tag_id 無しのまま残ります (表記は変わりません)。",
            self,
        )
        summary.setObjectName("unregisteredTagsSummary")
        summary.setWordWrap(True)
        root.addWidget(summary)

        self.tag_list = QListWidget(self)
        self.tag_list.setObjectName("unregisteredTagsList")
        for tag in preview.unregistered_tags:
            item = QListWidgetItem(tag)
            item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            item.setCheckState(Qt.CheckState.Unchecked)
            self.tag_list.addItem(item)
        root.addWidget(self.tag_list, 1)

        selection_buttons = QHBoxLayout()
        select_all = QPushButton("すべて選択", self)
        select_all.clicked.connect(lambda: self._set_all(Qt.CheckState.Checked))
        clear_all = QPushButton("選択解除", self)
        clear_all.clicked.connect(lambda: self._set_all(Qt.CheckState.Unchecked))
        selection_buttons.addWidget(select_all)
        selection_buttons.addWidget(clear_all)
        selection_buttons.addStretch(1)
        root.addLayout(selection_buttons)
        if not preview.unregistered_tags:
            self.tag_list.setVisible(False)
            select_all.setVisible(False)
            clear_all.setVisible(False)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel, self
        )
        ok_button = buttons.button(QDialogButtonBox.StandardButton.Ok)
        ok_button.setText("再照会する")
        ok_button.setObjectName("unregisteredTagsApplyButton")
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        root.addWidget(buttons)

    def _set_all(self, state: Qt.CheckState) -> None:
        for row in range(self.tag_list.count()):
            self.tag_list.item(row).setCheckState(state)

    def selected_tags(self) -> list[str]:
        """user DB へ登録するとチェックしたタグを返す。"""
        return [
            item.text()
            for row in range(self.tag_list.count())
            if (item := self.tag_list.item(row)).checkState() == Qt.CheckState.Checked
        ]

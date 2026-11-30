"""作業版のフォルダの繰り返し回数・トリガーワードを編集するダイアログ (Issue #1699)。

DB には触れず、編集後の値を返すだけにする。保存は呼び出し側 (`KohyaVersionPanel`) が
worker 経由で行う。
"""

from __future__ import annotations

from PySide6.QtWidgets import (
    QAbstractItemView,
    QDialog,
    QDialogButtonBox,
    QHeaderView,
    QLabel,
    QLineEdit,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ...database.repository.dataset import FolderSnapshot
from ..workers.kohya_version_workers import FolderSettingsChange

_HEADERS = ["フォルダ", "繰り返し回数", "トリガーワード"]
_MAX_REPEATS = 9999


class KohyaFolderEditDialog(QDialog):
    """作業版のフォルダごとの繰り返し回数・トリガーワードを編集する。"""

    def __init__(self, folders: list[FolderSnapshot], parent: QWidget | None = None) -> None:
        """ダイアログを初期化する。

        Args:
            folders: 編集する作業版のフォルダ。
            parent: 親ウィジェット。
        """
        super().__init__(parent)
        self.setWindowTitle("フォルダを編集")
        self._folders = list(folders)
        self._repeat_spins: list[QSpinBox] = []
        self._trigger_edits: list[QLineEdit] = []

        layout = QVBoxLayout(self)
        note = QLabel(
            "トリガーワードを変えると、フォルダ内の学習テキスト (.txt) の先頭も付け替えます。"
            "繰り返し回数を変えると、フォルダ名の先頭の数字も変わります。"
        )
        note.setWordWrap(True)
        layout.addWidget(note)

        self.table = QTableWidget(len(self._folders), len(_HEADERS), self)
        self.table.setObjectName("kohyaFolderEditTable")
        self.table.setHorizontalHeaderLabels(_HEADERS)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        self.table.horizontalHeader().setStretchLastSection(True)
        for row, folder in enumerate(self._folders):
            self.table.setItem(row, 0, QTableWidgetItem(folder.dir_name))
            spin = QSpinBox(self.table)
            spin.setRange(1, max(_MAX_REPEATS, folder.num_repeats))
            spin.setValue(folder.num_repeats)
            self.table.setCellWidget(row, 1, spin)
            self._repeat_spins.append(spin)
            edit = QLineEdit(folder.trigger_word or "", self.table)
            edit.setPlaceholderText("未設定")
            self.table.setCellWidget(row, 2, edit)
            self._trigger_edits.append(edit)
        layout.addWidget(self.table, 1)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel, self
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        self.button_box = buttons
        layout.addWidget(buttons)
        self.resize(560, 320)

    def set_values(self, row: int, num_repeats: int, trigger_word: str) -> None:
        """行の値を設定する (テスト・呼び出し側の初期値上書き用)。

        Args:
            row: 行番号。
            num_repeats: 繰り返し回数。
            trigger_word: トリガーワード。
        """
        self._repeat_spins[row].setValue(num_repeats)
        self._trigger_edits[row].setText(trigger_word)

    def changes(self) -> list[FolderSettingsChange]:
        """値が変わったフォルダだけを返す。トリガーワードの空文字は未設定 (`None`) とする。"""
        result: list[FolderSettingsChange] = []
        for folder, spin, edit in zip(self._folders, self._repeat_spins, self._trigger_edits, strict=True):
            trigger = edit.text().strip() or None
            if spin.value() == folder.num_repeats and trigger == (folder.trigger_word or None):
                continue
            result.append(FolderSettingsChange(folder.id, spin.value(), trigger))
        return result

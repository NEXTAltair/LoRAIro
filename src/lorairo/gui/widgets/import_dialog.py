"""取り込みダイアログ (#1680)。

最初に作業 (画像とテキスト / 学習に使ったデータセット) を選び、選んだ側の欄だけを表示する。
フォルダ欄は 2 つの作業で共通。作業を切り替えても、それぞれのページに入れた値は残る。
"""

from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

from PySide6.QtCore import Slot
from PySide6.QtGui import QCloseEvent
from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from ...services.folder_common_tags import ImageSubfolder
from .ds_segmented_control import DsSegmentedControl
from .import_kohya_page import FolderScanEntry, KohyaImportPage, ParentVersionEntry
from .import_pair_page import PairImportPage
from .import_requests import ImportRequest

MODE_PAIR = "pair"
MODE_KOHYA = "kohya"
_MODE_OPTIONS = [(MODE_PAIR, "画像とテキスト"), (MODE_KOHYA, "学習に使ったデータセット")]


class _ModeControl(DsSegmentedControl):
    """作業の切り替え。プログラムから選んだときも value_changed を出す。"""

    def set_value(self, value: str) -> None:
        """選択を切り替え、変わったら value_changed を出す。

        Args:
            value: 選ぶ作業。
        """
        changed = value != self.value()
        super().set_value(value)
        if changed and self.value() == value:
            self.value_changed.emit(value)


class ImportDialog(QDialog):
    """画像とテキスト、または学習に使ったデータセットを取り込むモーダルダイアログ。"""

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        parent_versions_by_dataset: Mapping[str, Sequence[ParentVersionEntry]] | None = None,
        subfolder_scanner: Callable[[Path], Sequence[ImageSubfolder]] | None = None,
        folder_scanner: Callable[[Path], Sequence[FolderScanEntry]] | None = None,
    ) -> None:
        """ダイアログを初期化する。

        Args:
            parent: 親ウィジェット。
            parent_versions_by_dataset: データセット名 → 親の版の候補 `(version_id, version_name)`。
            subfolder_scanner: サブフォルダの走査関数 (テストでの差し替え用)。
            folder_scanner: Kohya フォルダの走査関数 (テストでの差し替え用)。
        """
        super().__init__(parent)
        self.setWindowTitle("取り込み")
        self.setMinimumWidth(720)
        self.setModal(True)

        layout = QVBoxLayout(self)

        self.mode_control: DsSegmentedControl = _ModeControl(_MODE_OPTIONS, value=MODE_PAIR)
        self.mode_control.value_changed.connect(self._on_mode_changed)
        layout.addWidget(self.mode_control)

        layout.addWidget(QLabel("フォルダ"))
        dir_row = QHBoxLayout()
        self.directory_edit = QLineEdit()
        self.directory_edit.setPlaceholderText("取り込むフォルダを選択")
        self.directory_edit.textChanged.connect(self._on_directory_text_changed)
        # 走査はキー入力ごとでなく、入力確定時と参照ボタン選択時に行う (#1546)
        self.directory_edit.editingFinished.connect(self._scan_current_page)
        self.browse_button = QPushButton("参照...")
        self.browse_button.setToolTip("取り込むフォルダを選択")
        self.browse_button.clicked.connect(self._browse_directory)
        dir_row.addWidget(self.directory_edit)
        dir_row.addWidget(self.browse_button)
        layout.addLayout(dir_row)

        self.pair_page = PairImportPage(subfolder_scanner=subfolder_scanner)
        self.kohya_page = KohyaImportPage(
            parent_versions_by_dataset=parent_versions_by_dataset, folder_scanner=folder_scanner
        )
        self._stack = QStackedWidget()
        self._stack.addWidget(self.pair_page)
        self._stack.addWidget(self.kohya_page)
        layout.addWidget(self._stack, 1)
        self.pair_page.state_changed.connect(self._update_state)
        self.kohya_page.state_changed.connect(self._update_state)

        self.summary_label = QLabel("")
        self.summary_label.setWordWrap(True)
        layout.addWidget(self.summary_label)

        self.button_box = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        self.button_box.button(QDialogButtonBox.StandardButton.Ok).setText("取り込む")
        self.button_box.accepted.connect(self.accept)
        self.button_box.rejected.connect(self.reject)
        layout.addWidget(self.button_box)

        self._update_state()

    # --- 入力 ---

    def _current_directory(self) -> Path | None:
        text = self.directory_edit.text().strip()
        return Path(text) if text else None

    def _current_page(self) -> PairImportPage | KohyaImportPage:
        return self.kohya_page if self.mode_control.value() == MODE_KOHYA else self.pair_page

    @Slot(str)
    def _on_directory_text_changed(self, _text: str) -> None:
        """フォルダ欄の変更を両ページへ伝える (走査はしない)。"""
        directory = self._current_directory()
        self.pair_page.note_directory(directory)
        self.kohya_page.note_directory(directory)
        self._update_state()

    @Slot()
    def _scan_current_page(self) -> None:
        """表示中のページに、いまのフォルダの走査を頼む。"""
        self._current_page().set_directory(self._current_directory())
        self._update_state()

    def _browse_directory(self) -> None:
        """フォルダ選択ダイアログを開き、選んだフォルダを走査する。"""
        directory = QFileDialog.getExistingDirectory(
            self, "取り込むフォルダを選択してください", "", QFileDialog.Option.ShowDirsOnly
        )
        if directory:
            self.directory_edit.setText(directory)
            self._scan_current_page()

    @Slot(str)
    def _on_mode_changed(self, _value: str) -> None:
        """作業を切り替え、そのページの走査がいまのフォルダに対して済んでいなければ始める。"""
        self._stack.setCurrentWidget(self._current_page())
        if self._current_directory() is not None:
            self._scan_current_page()
        self._update_state()

    @Slot()
    def _update_state(self) -> None:
        """確定ボタンと要約を更新する。"""
        page = self._current_page()
        ok_button = self.button_box.button(QDialogButtonBox.StandardButton.Ok)
        ok_button.setEnabled(self._current_directory() is not None and page.is_ready())
        self.summary_label.setText(page.summary_text())

    # --- 終了 ---

    def _shutdown_pages(self) -> None:
        self.pair_page.shutdown()
        self.kohya_page.shutdown()

    def accept(self) -> None:
        """取り込むで閉じるときに走査を止める。"""
        self._shutdown_pages()
        super().accept()

    def reject(self) -> None:
        """キャンセルで閉じるときに走査を止める。"""
        self._shutdown_pages()
        super().reject()

    def closeEvent(self, event: QCloseEvent) -> None:
        """ウィンドウを閉じるときに走査を止める。"""
        self._shutdown_pages()
        super().closeEvent(event)

    # --- 結果 ---

    def request(self) -> ImportRequest | None:
        """いまの入力から取り込み要求を作る。

        Returns:
            取り込み要求。フォルダ未入力なら None。
        """
        directory = self._current_directory()
        if directory is None:
            return None
        return self._current_page().build_request(directory)

    @classmethod
    def get_request(
        cls,
        parent: QWidget | None = None,
        *,
        parent_versions_by_dataset: Mapping[str, Sequence[ParentVersionEntry]] | None = None,
    ) -> ImportRequest | None:
        """ダイアログを表示し、取り込むで閉じたら取り込み要求を返す。

        Args:
            parent: 親ウィジェット。
            parent_versions_by_dataset: データセットごとの親の版の候補。

        Returns:
            取り込み要求。キャンセル時は None。
        """
        dialog = cls(parent, parent_versions_by_dataset=parent_versions_by_dataset)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            return dialog.request()
        return None

"""取り込みダイアログの「画像とテキスト」ページ (#1680)。

全画像に付けるタグの欄を常に表示し、画像を直接含むサブフォルダがあれば、サブフォルダごとに
追加で付けるタグの表を出す (Issue #1409)。タグは入力した表記のまま手動タグとして付く。
"""

from collections.abc import Callable, Sequence
from pathlib import Path

from PySide6.QtCore import Qt, Signal, Slot
from PySide6.QtWidgets import (
    QAbstractItemView,
    QHeaderView,
    QLabel,
    QLineEdit,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ...services.folder_common_tags import ImageSubfolder, list_image_subfolders, parse_common_tags
from .folder_scan_runner import FolderScanRunner
from .import_requests import PairImportRequest

SubfolderScanner = Callable[[Path], Sequence[ImageSubfolder]]

# サブフォルダ表の列
_FOLDER_COLUMN = 0
_COUNT_COLUMN = 1
_TAGS_COLUMN = 2
_HEADERS = ("サブフォルダ", "画像数", "追加するタグ")

SCANNING_TEXT = "フォルダをスキャン中..."
_ALL_TAGS_HINT = (
    "例: キャラ名、1girl。カンマ区切り。フォルダ直下の画像にも、サブフォルダの画像にも付きます。"
)


def _subfolders_of(result: object) -> tuple[ImageSubfolder, ...]:
    """走査結果から ImageSubfolder だけを取り出す。"""
    if not isinstance(result, list | tuple):
        return ()
    return tuple(entry for entry in result if isinstance(entry, ImageSubfolder))


class PairImportPage(QWidget):
    """「画像とテキスト」の取り込みページ。

    Signals:
        state_changed: 走査の開始・完了などで、確定ボタンや要約の更新が要るときに出す。
    """

    state_changed = Signal()

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        subfolder_scanner: SubfolderScanner | None = None,
    ) -> None:
        """ページを初期化する。

        Args:
            parent: 親ウィジェット。
            subfolder_scanner: サブフォルダの走査関数 (テストでの差し替え用)。
                None なら ``list_image_subfolders`` を使う。
        """
        super().__init__(parent)
        # 入力欄のフォルダ (走査済みとは限らない)
        self._directory: Path | None = None
        # サブフォルダ表を作った時点のフォルダ (同じなら作り直さず入力を保つ)
        self._scanned_directory: Path | None = None
        self._error_text = ""

        def scan(directory: Path, check: Callable[[], None]) -> object:
            if subfolder_scanner is not None:
                return list(subfolder_scanner(directory))
            return list_image_subfolders(directory, cancel_check=check)

        self._runner = FolderScanRunner(scan, "subfolder_scan", self)
        self._runner.scan_finished.connect(self._on_scan_finished)
        self._runner.scan_failed.connect(self._on_scan_failed)
        self._setup_ui()
        self._update_view()

    def _setup_ui(self) -> None:
        """UI を構築する。"""
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)

        layout.addWidget(QLabel("全画像に付けるタグ"))
        self.all_tags_edit = QLineEdit()
        self.all_tags_edit.setPlaceholderText("例: キャラ名, 1girl")
        layout.addWidget(self.all_tags_edit)
        hint = QLabel(_ALL_TAGS_HINT)
        hint.setWordWrap(True)
        layout.addWidget(hint)

        # サブフォルダごとの追加タグ (サブフォルダが無ければ隠す)
        self.folder_section = QWidget()
        section_layout = QVBoxLayout(self.folder_section)
        section_layout.setContentsMargins(0, 0, 0, 0)
        section_layout.addWidget(QLabel("サブフォルダごとに追加で付けるタグ (任意)"))
        self.folder_table = QTableWidget(0, len(_HEADERS))
        self.folder_table.setHorizontalHeaderLabels(list(_HEADERS))
        self.folder_table.verticalHeader().setVisible(False)
        self.folder_table.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self.folder_table.setEditTriggers(
            QAbstractItemView.EditTrigger.DoubleClicked
            | QAbstractItemView.EditTrigger.SelectedClicked
            | QAbstractItemView.EditTrigger.EditKeyPressed
            | QAbstractItemView.EditTrigger.AnyKeyPressed
        )
        header = self.folder_table.horizontalHeader()
        header.setSectionResizeMode(_FOLDER_COLUMN, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(_COUNT_COLUMN, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(_TAGS_COLUMN, QHeaderView.ResizeMode.Stretch)
        section_layout.addWidget(self.folder_table)
        layout.addWidget(self.folder_section)

        # 走査の失敗表示
        self.scan_error_label = QLabel("")
        self.scan_error_label.setWordWrap(True)
        layout.addWidget(self.scan_error_label)
        layout.addStretch(1)

    # --- フォルダ ---

    def note_directory(self, directory: Path | None) -> None:
        """入力欄のフォルダを記録する (走査は始めない)。

        別のフォルダを走査中なら、その結果は捨てる。

        Args:
            directory: 入力欄のフォルダ。空なら None。
        """
        self._directory = directory
        scanning = self._runner.scanning_directory
        if scanning is not None and scanning != directory:
            self._runner.invalidate()
        self._update_view()
        self.state_changed.emit()

    def set_directory(self, directory: Path | None) -> None:
        """フォルダを記録し、変わっていれば走査をやり直す。

        Args:
            directory: 取り込むフォルダ。空なら None。
        """
        self.note_directory(directory)
        if directory is None:
            return
        if self._runner.scanning_directory == directory:
            return
        if not self._runner.is_scanning and directory == self._scanned_directory:
            return
        self._scanned_directory = None
        self._error_text = ""
        self.folder_table.setRowCount(0)
        self._runner.start(directory)
        self._update_view()
        self.state_changed.emit()

    def is_scanning(self) -> bool:
        """サブフォルダの走査が進行中か。"""
        return self._runner.is_scanning

    def is_ready(self) -> bool:
        """確定できるか。ペア側は走査中でも確定できる (全画像タグだけが渡る)。"""
        return True

    @Slot(object, object)
    def _on_scan_finished(self, directory: object, result: object) -> None:
        """走査結果でサブフォルダ表を作る。"""
        if not isinstance(directory, Path):
            return
        self._scanned_directory = directory
        self._error_text = ""
        self._populate_folder_table(_subfolders_of(result))
        self._update_view()
        self.state_changed.emit()

    @Slot(object, str)
    def _on_scan_failed(self, directory: object, message: str) -> None:
        """走査の失敗を表示する。"""
        self._scanned_directory = directory if isinstance(directory, Path) else None
        self._error_text = message
        self.folder_table.setRowCount(0)
        self._update_view()
        self.state_changed.emit()

    def _populate_folder_table(self, subfolders: Sequence[ImageSubfolder]) -> None:
        """サブフォルダ表を作る。"""
        self.folder_table.setRowCount(len(subfolders))
        read_only = Qt.ItemFlag.ItemIsEnabled
        for row, subfolder in enumerate(subfolders):
            folder_item = QTableWidgetItem(subfolder.relative_path.as_posix())
            folder_item.setFlags(read_only)
            count_item = QTableWidgetItem(str(subfolder.image_count))
            count_item.setFlags(read_only)
            count_item.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            self.folder_table.setItem(row, _FOLDER_COLUMN, folder_item)
            self.folder_table.setItem(row, _COUNT_COLUMN, count_item)
            self.folder_table.setItem(row, _TAGS_COLUMN, QTableWidgetItem(""))

    def _update_view(self) -> None:
        """サブフォルダ表と失敗表示の出し分けを更新する。"""
        self.folder_section.setVisible(self.folder_table.rowCount() > 0)
        self.scan_error_label.setText(self._error_text)
        self.scan_error_label.setVisible(bool(self._error_text))

    # --- 結果 ---

    def _cell_text(self, row: int, column: int) -> str:
        item = self.folder_table.item(row, column)
        return item.text() if item is not None else ""

    def _collect_folder_tags(self) -> dict[Path, tuple[str, ...]]:
        """タグを入れたサブフォルダだけを集める。"""
        folder_tags: dict[Path, tuple[str, ...]] = {}
        for row in range(self.folder_table.rowCount()):
            tags = parse_common_tags(self._cell_text(row, _TAGS_COLUMN))
            if tags:
                folder_tags[Path(self._cell_text(row, _FOLDER_COLUMN))] = tags
        return folder_tags

    def build_request(self, directory: Path) -> PairImportRequest:
        """入力から取り込み要求を作る。

        サブフォルダ表が directory を走査したものでなければ (入力欄だけ書き換えて確定した場合)、
        サブフォルダごとのタグは渡さない。

        Args:
            directory: 取り込むフォルダ。

        Returns:
            取り込み要求。
        """
        folder_tags = (
            self._collect_folder_tags()
            if directory == self._scanned_directory and not self._runner.is_scanning
            else {}
        )
        return PairImportRequest(
            directory=directory,
            all_image_tags=parse_common_tags(self.all_tags_edit.text()),
            folder_tags=folder_tags,
        )

    def summary_text(self) -> str:
        """ダイアログ下部に出す要約を返す。"""
        if self._runner.is_scanning:
            return SCANNING_TEXT
        if self._error_text:
            return self._error_text
        if self._directory is not None and self._directory == self._scanned_directory:
            # 走査はサブフォルダの画像だけを数えるので、直下を含む合計枚数は出さない
            return "取り込みます。"
        return ""

    def shutdown(self) -> None:
        """走査を止める。"""
        self._runner.shutdown()

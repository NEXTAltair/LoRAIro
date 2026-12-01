"""取り込みダイアログの「学習に使ったデータセット」ページ (#1680)。

`<数字>_<名前>` フォルダごとに取捨・繰り返し回数・フォルダのトリガーワードを確認して確定する。
フォルダのトリガーワード候補は横に表示するだけで、採用ボタンを押したときだけ入力欄に入る
(Issue #1452、ADR 0098)。設定 JSON は任意で、版に学習設定として保存する (Issue #1453)。
"""

from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

from PySide6.QtCore import Qt, Signal, Slot
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QListWidget,
    QPushButton,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ...services.dataset_import_service import FolderOverride, FolderScanSummary, summarize_folder
from ...services.kohya_scanner import scan_kohya_directory
from .. import theme
from .ds_no_scroll_combo_box import DsNoScrollComboBox, DsNoScrollSpinBox
from .folder_scan_runner import FolderScanRunner
from .import_pair_page import SCANNING_TEXT
from .import_requests import KohyaImportRequest

FolderScanEntry = tuple[str, int, FolderScanSummary]
"""(フォルダ名, 繰り返し回数, 走査の要約)。"""
ParentVersionEntry = tuple[int, str]
"""(version_id, version_name)。"""
FolderScanner = Callable[[Path], Sequence[FolderScanEntry]]

# フォルダ表の列
INCLUDE_COLUMN = 0
FOLDER_COLUMN = 1
REPEATS_COLUMN = 2
IMAGES_COLUMN = 3
NO_TEXT_COLUMN = 4
TRIGGER_COLUMN = 5
CANDIDATE_COLUMN = 6
ADOPT_COLUMN = 7
_HEADERS = (
    "取り込む",
    "フォルダ",
    "繰り返し",
    "画像数",
    "テキスト無し",
    "フォルダのトリガーワード",
    "候補",
    "",
)
_MAX_REPEATS = 9999
_NO_PARENT_VERSION_LABEL = "なし (親の版を指定しない)"


def scan_kohya_folders(directory: Path, check: Callable[[], None]) -> list[FolderScanEntry]:
    """フォルダを Kohya 形式として走査し、フォルダごとの要約を返す。

    Args:
        directory: `<数字>_<名前>` フォルダを含むフォルダ。
        check: キャンセルされていたら例外を出す関数。

    Returns:
        フォルダごとの (フォルダ名, 繰り返し回数, 要約)。フォルダでなければ空。
    """
    if not directory.is_dir():
        return []

    def cancel_check() -> bool:
        # キャンセル時は check() が例外を出して走査ごと止める
        check()
        return False

    entries: list[FolderScanEntry] = []
    for folder in scan_kohya_directory(directory, cancel_check=cancel_check):
        check()
        entries.append((folder.dir_name, folder.num_repeats, summarize_folder(folder)))
    return entries


def _entries_of(result: object) -> tuple[FolderScanEntry, ...]:
    """走査結果から (フォルダ名, 繰り返し回数, 要約) だけを取り出す。"""
    if not isinstance(result, list | tuple):
        return ()
    entries: list[FolderScanEntry] = []
    for entry in result:
        if (
            isinstance(entry, tuple)
            and len(entry) == 3
            and isinstance(entry[0], str)
            and isinstance(entry[1], int)
            and isinstance(entry[2], FolderScanSummary)
        ):
            entries.append((entry[0], entry[1], entry[2]))
    return tuple(entries)


class KohyaImportPage(QWidget):
    """「学習に使ったデータセット」の取り込みページ。

    Signals:
        state_changed: 入力や走査の状態が変わり、確定ボタンや要約の更新が要るときに出す。
    """

    state_changed = Signal()

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        parent_versions_by_dataset: Mapping[str, Sequence[ParentVersionEntry]] | None = None,
        folder_scanner: FolderScanner | None = None,
    ) -> None:
        """ページを初期化する。

        Args:
            parent: 親ウィジェット。
            parent_versions_by_dataset: データセット名 → 親の版の候補。ページは DB に触れず、
                外から渡された一覧を表示する。
            folder_scanner: フォルダの走査関数 (テストでの差し替え用)。None なら既定の走査を使う。
        """
        super().__init__(parent)
        self._parent_versions_by_dataset: dict[str, tuple[ParentVersionEntry, ...]] = {
            str(name): tuple((int(vid), str(vname)) for vid, vname in versions)
            for name, versions in (parent_versions_by_dataset or {}).items()
        }
        # フォルダ名から自動入力した直近のデータセット名 (手入力を上書きしないため)
        self._auto_dataset_name = ""
        self._directory: Path | None = None
        # フォルダ表を作った時点のフォルダ (同じなら作り直さず入力を保つ)
        self._scanned_directory: Path | None = None
        self._error_text = ""
        self._combo_dataset_name: str | None = None

        def scan(directory: Path, check: Callable[[], None]) -> object:
            if folder_scanner is not None:
                return list(folder_scanner(directory))
            return scan_kohya_folders(directory, check)

        self._runner = FolderScanRunner(scan, "kohya_folder_scan", self)
        self._runner.scan_finished.connect(self._on_scan_finished)
        self._runner.scan_failed.connect(self._on_scan_failed)
        self._setup_ui()
        self._refresh_parent_version_combo()
        self._update_view()

    def _setup_ui(self) -> None:
        """UI を構築する。"""
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)

        form = QFormLayout()
        self.dataset_name_edit = QLineEdit()
        self.dataset_name_edit.textChanged.connect(self._on_dataset_name_changed)
        self.version_name_edit = QLineEdit()
        self.version_name_edit.setPlaceholderText("空なら設定 JSON の output_name かフォルダ名から決定")
        self.parent_version_combo: QComboBox = DsNoScrollComboBox()
        form.addRow("データセット名", self.dataset_name_edit)
        form.addRow("版名", self.version_name_edit)
        form.addRow("親の版", self.parent_version_combo)
        layout.addLayout(form)

        folder_label = QLabel(
            "取り込むフォルダ (フォルダのトリガーワード候補は確定値ではありません。採用を押すと入力欄に入ります)"
        )
        folder_label.setWordWrap(True)
        layout.addWidget(folder_label)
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
        for column in range(len(_HEADERS)):
            header.setSectionResizeMode(column, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(TRIGGER_COLUMN, QHeaderView.ResizeMode.Stretch)
        self.folder_table.itemChanged.connect(self._on_table_item_changed)
        layout.addWidget(self.folder_table)

        self.unset_trigger_label = QLabel("")
        # 取り込み後に直す導線 (#1699)
        self.unset_trigger_label.setToolTip(
            "取り込み後も、データセットタブで「作業版を作る」→「フォルダを編集…」から直せます"
        )
        self.unset_trigger_label.setStyleSheet(
            f"background: {theme.WARN_SOFT}; color: {theme.WARN}; border: 1px solid {theme.WARN_BORDER};"
            " border-radius: 4px; padding: 2px 6px;"
        )
        layout.addWidget(self.unset_trigger_label)

        layout.addWidget(QLabel("Kohya 設定 JSON (任意。版に学習設定として保存します)"))
        self.config_list = QListWidget()
        self.config_list.setSelectionMode(QListWidget.SelectionMode.ExtendedSelection)
        self.config_list.setMaximumHeight(80)
        self.config_list.itemSelectionChanged.connect(self._update_view)
        layout.addWidget(self.config_list)
        config_buttons = QHBoxLayout()
        self.add_config_button = QPushButton("追加...")
        self.add_config_button.setToolTip("Kohya 設定 JSON ファイルを追加")
        self.add_config_button.clicked.connect(self._add_configs)
        self.remove_config_button = QPushButton("削除")
        self.remove_config_button.setToolTip("選択中の設定 JSON を一覧から削除")
        self.remove_config_button.clicked.connect(self._remove_selected_configs)
        config_buttons.addWidget(self.add_config_button)
        config_buttons.addWidget(self.remove_config_button)
        config_buttons.addStretch()
        layout.addLayout(config_buttons)

    # --- フォルダ ---

    def note_directory(self, directory: Path | None) -> None:
        """入力欄のフォルダを記録する (走査は始めない)。

        データセット名を手で変えていなければフォルダ名を入れる。別のフォルダを走査中なら、
        その結果は捨てる。

        Args:
            directory: 入力欄のフォルダ。空なら None。
        """
        self._directory = directory
        current_name = self.dataset_name_edit.text()
        if current_name in ("", self._auto_dataset_name):
            self._auto_dataset_name = directory.name if directory is not None else ""
            self.dataset_name_edit.setText(self._auto_dataset_name)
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
        self._clear_table()
        self._runner.start(directory)
        self._update_view()
        self.state_changed.emit()

    def is_scanning(self) -> bool:
        """フォルダの走査が進行中か。"""
        return self._runner.is_scanning

    def _table_is_current(self) -> bool:
        """フォルダ表が、入力欄のフォルダを走査し終えたものか。"""
        return (
            not self._runner.is_scanning
            and self._directory is not None
            and self._directory == self._scanned_directory
        )

    @Slot(object, object)
    def _on_scan_finished(self, directory: object, result: object) -> None:
        """走査結果でフォルダ表を作る。"""
        if not isinstance(directory, Path):
            return
        self._scanned_directory = directory
        self._error_text = ""
        entries = _entries_of(result)
        self.folder_table.blockSignals(True)
        try:
            self.folder_table.setRowCount(0)
            self.folder_table.setRowCount(len(entries))
            for row, (dir_name, num_repeats, summary) in enumerate(entries):
                self._fill_row(row, dir_name, num_repeats, summary)
        finally:
            self.folder_table.blockSignals(False)
        self._update_view()
        self.state_changed.emit()

    @Slot(object, str)
    def _on_scan_failed(self, directory: object, message: str) -> None:
        """走査の失敗を表示する。"""
        self._scanned_directory = directory if isinstance(directory, Path) else None
        self._error_text = message
        self._clear_table()
        self._update_view()
        self.state_changed.emit()

    def _clear_table(self) -> None:
        self.folder_table.blockSignals(True)
        try:
            self.folder_table.setRowCount(0)
        finally:
            self.folder_table.blockSignals(False)

    def _fill_row(self, row: int, dir_name: str, num_repeats: int, summary: FolderScanSummary) -> None:
        """フォルダ表の 1 行を作る。"""
        read_only = Qt.ItemFlag.ItemIsEnabled
        include_item = QTableWidgetItem("")
        include_item.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsUserCheckable)
        include_item.setCheckState(Qt.CheckState.Checked)
        self.folder_table.setItem(row, INCLUDE_COLUMN, include_item)

        folder_item = QTableWidgetItem(dir_name)
        folder_item.setFlags(read_only)
        self.folder_table.setItem(row, FOLDER_COLUMN, folder_item)

        repeats = DsNoScrollSpinBox()
        repeats.setRange(1, _MAX_REPEATS)
        repeats.setValue(max(1, min(num_repeats, _MAX_REPEATS)))
        self.folder_table.setCellWidget(row, REPEATS_COLUMN, repeats)

        for column, value in (
            (IMAGES_COLUMN, summary.image_count),
            (NO_TEXT_COLUMN, summary.images_without_text),
        ):
            count_item = QTableWidgetItem(str(value))
            count_item.setFlags(read_only)
            count_item.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            self.folder_table.setItem(row, column, count_item)

        # トリガーワードは空で始める (候補を初期値にしない)
        self.folder_table.setItem(row, TRIGGER_COLUMN, QTableWidgetItem(""))

        candidate = summary.trigger_candidate
        candidate_text = f"{candidate} ({summary.trigger_match_rate:.0%})" if candidate else "-"
        candidate_item = QTableWidgetItem(candidate_text)
        candidate_item.setFlags(read_only)
        candidate_item.setData(Qt.ItemDataRole.UserRole, candidate)
        self.folder_table.setItem(row, CANDIDATE_COLUMN, candidate_item)

        adopt = QPushButton("採用")
        adopt.setToolTip("フォルダのトリガーワード候補を入力欄に採用")
        adopt.setEnabled(candidate is not None)
        if candidate is not None:
            adopt.clicked.connect(lambda _checked=False, r=row: self.adopt_trigger(r))
        self.folder_table.setCellWidget(row, ADOPT_COLUMN, adopt)

    def adopt_trigger(self, row: int, word: str | None = None) -> None:
        """トリガーワードを、その行の入力欄に入れる。

        Args:
            row: フォルダ表の行。
            word: 入れる語。None ならその行の候補を入れる (候補が無ければ何もしない)。
        """
        if word is None:
            candidate_item = self.folder_table.item(row, CANDIDATE_COLUMN)
            data = candidate_item.data(Qt.ItemDataRole.UserRole) if candidate_item is not None else None
            if not isinstance(data, str):
                return
            word = data
        item = self.folder_table.item(row, TRIGGER_COLUMN)
        if item is not None:
            item.setText(word)

    def folder_row(self, dir_name: str) -> int | None:
        """フォルダ表で dir_name の行番号を返す。無ければ None。

        Args:
            dir_name: フォルダ名 (`10_name` 形式)。
        """
        for row in range(self.folder_table.rowCount()):
            item = self.folder_table.item(row, FOLDER_COLUMN)
            if item is not None and item.text() == dir_name:
                return row
        return None

    def _repeats_spin(self, row: int) -> QSpinBox | None:
        widget = self.folder_table.cellWidget(row, REPEATS_COLUMN)
        return widget if isinstance(widget, QSpinBox) else None

    def _is_included(self, row: int) -> bool:
        item = self.folder_table.item(row, INCLUDE_COLUMN)
        return item is not None and item.checkState() == Qt.CheckState.Checked

    def _collect_folder_overrides(self) -> tuple[FolderOverride, ...]:
        """フォルダ表の値を確定値として集める。"""
        overrides: list[FolderOverride] = []
        for row in range(self.folder_table.rowCount()):
            folder_item = self.folder_table.item(row, FOLDER_COLUMN)
            trigger_item = self.folder_table.item(row, TRIGGER_COLUMN)
            spin = self._repeats_spin(row)
            if folder_item is None or self.folder_table.item(row, INCLUDE_COLUMN) is None or spin is None:
                continue
            trigger = trigger_item.text().strip() if trigger_item is not None else ""
            overrides.append(
                FolderOverride(
                    dir_name=folder_item.text(),
                    include=self._is_included(row),
                    num_repeats=spin.value(),
                    trigger_word=trigger or None,
                )
            )
        return tuple(overrides)

    def unset_trigger_count(self) -> int:
        """取り込む行のうち、トリガーワードが空の行の数を返す。"""
        count = 0
        for row in range(self.folder_table.rowCount()):
            trigger_item = self.folder_table.item(row, TRIGGER_COLUMN)
            if self._is_included(row) and (trigger_item is None or not trigger_item.text().strip()):
                count += 1
        return count

    def _on_table_item_changed(self, _item: QTableWidgetItem) -> None:
        self._update_view()
        self.state_changed.emit()

    # --- 親の版 ---

    def _on_dataset_name_changed(self, _text: str) -> None:
        self._refresh_parent_version_combo()
        self.state_changed.emit()

    def _refresh_parent_version_combo(self) -> None:
        """データセット名に対応する親の版の候補でコンボボックスを作り直す。

        データセット名が変わらなければ作り直さず、選択を保つ。
        """
        dataset_name = self.dataset_name_edit.text().strip()
        if dataset_name == self._combo_dataset_name:
            return
        self._combo_dataset_name = dataset_name
        versions = self._parent_versions_by_dataset.get(dataset_name, ())
        self.parent_version_combo.blockSignals(True)
        try:
            self.parent_version_combo.clear()
            self.parent_version_combo.addItem(_NO_PARENT_VERSION_LABEL, None)
            for version_id, version_name in versions:
                label = f"{version_name} (#{version_id})" if version_name else f"#{version_id}"
                self.parent_version_combo.addItem(label, version_id)
            self.parent_version_combo.setCurrentIndex(0)
        finally:
            self.parent_version_combo.blockSignals(False)

    def selected_parent_version_id(self) -> int | None:
        """選択中の親の版 ID を返す (「なし」なら None)。"""
        data = self.parent_version_combo.currentData()
        return data if isinstance(data, int) else None

    # --- 設定 JSON ---

    def _add_configs(self) -> None:
        """設定 JSON の選択ダイアログを開き、一覧へ追加する。"""
        files, _ = QFileDialog.getOpenFileNames(self, "設定 JSON を選択", "", "JSON (*.json)")
        for file in files:
            self.add_config_file(Path(file))

    def add_config_file(self, path: Path) -> None:
        """設定 JSON を一覧へ追加する (重複は無視)。

        Args:
            path: 追加する設定 JSON のパス。
        """
        text = str(path)
        existing = {self.config_list.item(i).text() for i in range(self.config_list.count())}
        if text not in existing:
            self.config_list.addItem(text)

    def _remove_selected_configs(self) -> None:
        """一覧で選択中の設定 JSON を取り除く。"""
        for item in self.config_list.selectedItems():
            self.config_list.takeItem(self.config_list.row(item))

    # --- 状態 ---

    def _update_view(self) -> None:
        """未設定表示と削除ボタンを更新する。"""
        unset = self.unset_trigger_count() if self._table_is_current() else 0
        self.unset_trigger_label.setText(f"フォルダのトリガーワード未設定: {unset} フォルダ")
        self.unset_trigger_label.setVisible(unset > 0)
        self.remove_config_button.setEnabled(len(self.config_list.selectedItems()) > 0)

    def is_ready(self) -> bool:
        """確定できるか (名前あり、走査済み、取り込むフォルダが 1 つ以上)。"""
        if not self.dataset_name_edit.text().strip() or not self._table_is_current():
            return False
        return any(override.include for override in self._collect_folder_overrides())

    def summary_text(self) -> str:
        """ダイアログ下部に出す要約 (取り込むフォルダ数・学習テキストの無い画像数) を返す。"""
        if self._runner.is_scanning:
            return SCANNING_TEXT
        if not self._table_is_current():
            return "フォルダを確定するとフォルダを一覧します"
        if self._error_text:
            return self._error_text
        overrides = self._collect_folder_overrides()
        if not overrides:
            return (
                "取り込める <数字>_<名前> フォルダがありません "
                "(学習プロジェクト全体でなく、画像フォルダの親を選んでください)"
            )
        included = sum(1 for override in overrides if override.include)
        without_text = 0
        for row in range(self.folder_table.rowCount()):
            count_item = self.folder_table.item(row, NO_TEXT_COLUMN)
            if self._is_included(row) and count_item is not None:
                without_text += int(count_item.text())
        text = f"{included} / {len(overrides)} フォルダを取り込みます"
        if without_text:
            text += f"。学習テキストの無い画像 {without_text} 枚もそのまま取り込みます"
        return text

    def build_request(self, directory: Path) -> KohyaImportRequest:
        """入力から取り込み要求を作る。

        フォルダ表が directory を走査したものでなければ (入力欄だけ書き換えて確定した場合)、
        フォルダごとの確定値は渡さない。

        Args:
            directory: 取り込むフォルダ。

        Returns:
            取り込み要求。
        """
        current = not self._runner.is_scanning and directory == self._scanned_directory
        return KohyaImportRequest(
            directory=directory,
            dataset_name=self.dataset_name_edit.text().strip() or directory.name,
            version_name=self.version_name_edit.text().strip(),
            config_files=tuple(
                Path(self.config_list.item(i).text()) for i in range(self.config_list.count())
            ),
            folder_overrides=self._collect_folder_overrides() if current else None,
            parent_version_id=self.selected_parent_version_id(),
        )

    def shutdown(self) -> None:
        """走査を止める。"""
        self._runner.shutdown()

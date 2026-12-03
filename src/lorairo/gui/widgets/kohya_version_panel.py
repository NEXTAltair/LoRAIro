"""データセットの版の一覧・詳細・版操作・Kohya-ss 形式での書き出しを行うパネル (Issue #1456, #1683)。

確定済みの版は書き換えない (ADR 0098 §3)。フォルダの繰り返し回数・フォルダのトリガーワードを直すときは
「作業版を作る」で確定済みの版から作業版を作り、「フォルダを編集…」で直してから確定する (#1699)。

メインの「データセット」タブ (`DatasetTabWidget`) に埋め込む。旧 `KohyaVersionExportDialog`
(エクスポートタブから開くモーダルダイアログ) の中身をそのまま QWidget へ移したもの。
版の一覧・版の詳細の取得、版操作、書き出しは worker スレッドで行い、GUI をブロックしない
(`kohya_version_workers`)。worker の終端は `WorkerManager.worker_terminal` を GUI スレッドで
受ける (#1676)。書き出しは CLI の `lorairo-cli dataset export` と同じ `KohyaDatasetExportService` を使う。
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import replace
from functools import partial
from pathlib import Path
from typing import Any

from PySide6.QtCore import Qt, Signal, Slot
from PySide6.QtGui import QCloseEvent
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QDialog,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ...database.repository.dataset import (
    DatasetRepository,
    FolderSnapshot,
    TagCopyResult,
    TagIdBackfillResult,
    TagRevokeResult,
    TrainingConfigSnapshot,
    VersionSummary,
)
from ...services.kohya_dataset_export_service import KohyaExportResult
from ...utils.log import logger
from ..message_box import show_information, show_warning
from ..workers.base import LoRAIroWorkerBase
from ..workers.kohya_version_workers import (
    FolderSettingsChange,
    KohyaFolderSettingsWorker,
    KohyaTagIdBackfillWorker,
    KohyaVersionCommitWorker,
    KohyaVersionCopyTagsWorker,
    KohyaVersionDetail,
    KohyaVersionDetailWorker,
    KohyaVersionDiscardWorker,
    KohyaVersionExportWorker,
    KohyaVersionListWorker,
    KohyaVersionRevokeTagsWorker,
    KohyaWorkingVersionCreateWorker,
)
from ..workers.manager import WorkerManager
from ..workers.terminal import CancelReason, WorkerOutcome, WorkerTerminalEvent
from .kohya_folder_edit_dialog import KohyaFolderEditDialog
from .unregistered_tags_dialog import UnregisteredTagsDialog

_VERSION_HEADERS = ["データセット", "版", "版 ID", "親の版", "フォルダ", "画像", "作成日", "状態"]
_FOLDER_HEADERS = ["フォルダ", "繰り返し回数", "画像", "フォルダのトリガーワード"]


def _unmapped_keys(config: TrainingConfigSnapshot) -> list[str]:
    """学習設定の未変換のキーを返す (読めない値は空とみなす)。"""
    try:
        loaded = json.loads(config.unmapped_json)
    except json.JSONDecodeError:
        return []
    return sorted(str(key) for key in loaded) if isinstance(loaded, dict) else []


class KohyaVersionPanel(QWidget):
    """データセットの版の一覧・詳細・版操作と、選んだ版の Kohya-ss 形式での書き出し。

    Signals:
        tags_mutated: タグの反映・取り消しで DB のタグ行が変化した。
        busy_changed (bool): 版操作・書き出しの実行中かどうかが変わった。
    """

    # タグの反映・取り消しで DB のタグ行が変化したときに親タブへ通知する
    tags_mutated = Signal()
    busy_changed = Signal(bool)

    def __init__(self, repository: DatasetRepository, parent: QWidget | None = None) -> None:
        """パネルを初期化し、版の一覧の取得を始める。

        Args:
            repository: データセット Repository。
            parent: 親ウィジェット。
        """
        super().__init__(parent)
        self._repository = repository
        self._worker_manager = WorkerManager(self)
        # worker_id → (成功時の処理, 失敗時の処理名)。終端は GUI スレッドで受ける (#1676)
        self._worker_routes: dict[str, tuple[Callable[[object], None], str]] = {}
        self._worker_manager.worker_terminal.connect(self._on_worker_terminal)
        self._versions: list[VersionSummary] = []
        self._detail: KohyaVersionDetail | None = None
        self._detail_generation = 0
        self._list_generation = 0
        self._exporting = False
        self._pending_copy_scope: tuple[int, list[str] | None] | None = None
        self._pending_revoke_scope: tuple[int | None, list[str] | None] | None = None
        # 一覧の読み直しで同じ版を選び直したときに戻す、利用者の選択 (版 ID, 学習設定 ID, 対象フォルダ)
        self._pending_detail_restore: tuple[int, object, object] | None = None
        # 作業版を作った後の読み直しで選ぶ版 ID (#1699)
        self._select_after_reload: int | None = None
        # 読み直した詳細の状態表示に添える、直前の操作の結果 (#1699)
        self._pending_notice: str | None = None

        self._build_ui()
        self.load_versions()

    # --- UI ---

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        splitter = QSplitter(Qt.Orientation.Vertical)

        self.version_table = QTableWidget(0, len(_VERSION_HEADERS))
        self.version_table.setObjectName("kohyaVersionTable")
        self.version_table.setHorizontalHeaderLabels(_VERSION_HEADERS)
        self.version_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.version_table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.version_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.version_table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        self.version_table.itemSelectionChanged.connect(self._on_version_selection_changed)
        splitter.addWidget(self.version_table)

        self.folder_table = QTableWidget(0, len(_FOLDER_HEADERS))
        self.folder_table.setObjectName("kohyaFolderTable")
        self.folder_table.setHorizontalHeaderLabels(_FOLDER_HEADERS)
        self.folder_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.folder_table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        splitter.addWidget(self.folder_table)
        root.addWidget(splitter, 1)

        form = QFormLayout()
        self.tag_folder_combo = QComboBox()
        self.tag_folder_combo.setObjectName("kohyaTagFolderCombo")
        self.tag_folder_combo.addItem("全フォルダ", None)
        self.tag_folder_combo.setEnabled(False)
        form.addRow("対象フォルダ", self.tag_folder_combo)

        self.config_combo = QComboBox()
        self.config_combo.setObjectName("kohyaConfigCombo")
        self.config_combo.currentIndexChanged.connect(self._update_unmapped_warning)
        form.addRow("学習設定", self.config_combo)

        output_row = QHBoxLayout()
        self.output_dir_edit = QLineEdit()
        self.output_dir_edit.setObjectName("kohyaOutputDirEdit")
        self.output_dir_edit.setPlaceholderText("存在しないか空のディレクトリ")
        self.output_dir_edit.textChanged.connect(self._update_export_enabled)
        browse_button = QPushButton("参照…")
        browse_button.setObjectName("kohyaBrowseButton")
        browse_button.setToolTip("書き出し先ディレクトリを選択")
        browse_button.clicked.connect(self._browse_output_dir)
        self.browse_button = browse_button
        output_row.addWidget(self.output_dir_edit, 1)
        output_row.addWidget(browse_button)
        form.addRow("書き出し先", output_row)
        root.addLayout(form)

        self.unmapped_label = QLabel()
        self.unmapped_label.setObjectName("kohyaUnmappedLabel")
        self.unmapped_label.setWordWrap(True)
        self.unmapped_label.setVisible(False)
        root.addWidget(self.unmapped_label)

        self.status_label = QLabel()
        self.status_label.setObjectName("kohyaStatusLabel")
        root.addWidget(self.status_label)

        buttons = QHBoxLayout()
        self.copy_tags_button = QPushButton("学習テキストをタグへ写す")
        self.copy_tags_button.setObjectName("kohyaCopyTagsButton")
        self.copy_tags_button.setToolTip("選択中の版の学習テキストをライブラリの KOHYA_DATASET タグへ反映")
        self.copy_tags_button.setEnabled(False)
        self.copy_tags_button.clicked.connect(self._on_copy_tags_clicked)
        self.revoke_tags_button = QPushButton("プロジェクト全体の写したタグを取り消す")
        self.revoke_tags_button.setObjectName("kohyaRevokeTagsButton")
        self.revoke_tags_button.setToolTip(
            "版が未選択のため、プロジェクト全体の Kohya データセット タグを取り消す"
        )
        self.revoke_tags_button.clicked.connect(self._on_revoke_tags_clicked)
        self.resolve_tag_ids_button = QPushButton("タグ ID を再照会")
        self.resolve_tag_ids_button.setObjectName("kohyaResolveTagIdsButton")
        self.resolve_tag_ids_button.setToolTip(
            "tag_id が空の Kohya データセット タグをタグ DB で照会し直し、"
            "未登録タグは選んだものだけ登録する"
        )
        self.resolve_tag_ids_button.clicked.connect(self._on_resolve_tag_ids_clicked)
        self.create_working_button = QPushButton("作業版を作る")
        self.create_working_button.setObjectName("kohyaCreateWorkingButton")
        self.create_working_button.setToolTip(
            "選択中の確定済みの版をコピーして、フォルダの繰り返し回数・フォルダのトリガーワードなどを直せる作業版を作る"
        )
        self.create_working_button.setEnabled(False)
        self.create_working_button.clicked.connect(self._on_create_working_clicked)
        self.edit_folders_button = QPushButton("フォルダを編集…")
        self.edit_folders_button.setObjectName("kohyaEditFoldersButton")
        self.edit_folders_button.setToolTip(
            "作業版のフォルダの繰り返し回数・フォルダのトリガーワードを編集する"
        )
        self.edit_folders_button.setEnabled(False)
        self.edit_folders_button.clicked.connect(self._on_edit_folders_clicked)
        self.commit_working_button = QPushButton("作業版を確定")
        self.commit_working_button.setObjectName("kohyaCommitWorkingButton")
        self.commit_working_button.setToolTip("作業版を確定して新しい版として保存する")
        self.commit_working_button.setEnabled(False)
        self.commit_working_button.clicked.connect(self._on_commit_working_clicked)
        self.discard_working_button = QPushButton("作業版を破棄")
        self.discard_working_button.setObjectName("kohyaDiscardWorkingButton")
        self.discard_working_button.setToolTip("作業版を破棄して確定済みの版に戻す")
        self.discard_working_button.setEnabled(False)
        self.discard_working_button.clicked.connect(self._on_discard_working_clicked)
        buttons.addWidget(self.copy_tags_button)
        buttons.addWidget(self.revoke_tags_button)
        buttons.addWidget(self.resolve_tag_ids_button)
        buttons.addWidget(self.create_working_button)
        buttons.addWidget(self.edit_folders_button)
        buttons.addWidget(self.commit_working_button)
        buttons.addWidget(self.discard_working_button)
        buttons.addStretch(1)
        self.export_button = QPushButton("書き出す")
        self.export_button.setObjectName("kohyaExportButton")
        self.export_button.setToolTip("選択中の版を Kohya-ss 形式で指定ディレクトリへ書き出す")
        self.export_button.setEnabled(False)
        self.export_button.clicked.connect(self._on_export_clicked)
        buttons.addWidget(self.export_button)
        root.addLayout(buttons)

    # --- 版の一覧 ---

    @property
    def is_busy(self) -> bool:
        """版操作・書き出しの実行中か (実行中は他の版操作を受け付けない)。"""
        return self._exporting

    @Slot()
    def load_versions(self) -> None:
        """版の一覧を背景で取得する。

        版操作・書き出しの実行中は読み直さない (実行中の処理が選択中の版を前提にしているため)。
        読み直した後も、同じ版 ID が残っていれば選択を保つ。
        """
        if self._exporting:
            return
        self._list_generation += 1
        generation = self._list_generation
        self.status_label.setText("版の一覧を読み込み中...")
        worker = KohyaVersionListWorker(self._repository)
        self._start_worker(
            f"kohya_version_list_{generation}",
            worker,
            partial(self._on_versions_loaded, generation),
            "list",
        )

    def _on_versions_loaded(self, generation: int, versions: object) -> None:
        # 後から始めた読み直しがあれば、古い結果は捨てる
        if generation != self._list_generation:
            return
        previous = self.selected_version()
        previous_id = previous.version_id if previous is not None else None
        if self._select_after_reload is not None:
            # 作業版を作った直後は、作った作業版を選ぶ (#1699)
            previous_id = self._select_after_reload
            self._select_after_reload = None
        self._versions = (
            [v for v in versions if isinstance(v, VersionSummary)] if isinstance(versions, list) else []
        )
        self.version_table.blockSignals(True)
        self.version_table.clearSelection()
        self.version_table.setRowCount(len(self._versions))
        for row, version in enumerate(self._versions):
            created = version.created_at.strftime("%Y-%m-%d %H:%M") if version.created_at else "-"
            status_text = "編集中" if getattr(version, "is_working", False) else "確定済"
            values = [
                version.dataset_name,
                version.version_name,
                str(version.version_id),
                str(version.parent_version_id) if version.parent_version_id is not None else "-",
                str(version.folder_count),
                str(version.image_count),
                created,
                status_text,
            ]
            for column, value in enumerate(values):
                self.version_table.setItem(row, column, QTableWidgetItem(value))
        self.version_table.blockSignals(False)
        self.status_label.setText(
            f"{len(self._versions)} 件の版" if self._versions else "取り込んだデータセットの版がありません"
        )
        reselect_row = next(
            (row for row, v in enumerate(self._versions) if v.version_id == previous_id), None
        )
        if reselect_row is not None and previous_id is not None:
            # 選択を保つ (詳細は読み直す)。読み直しで学習設定と対象フォルダの選択が消えないよう、
            # 今の選択を控えておき、詳細が届いたら選択肢に残っていれば戻す (書き出し先は消えない)
            self._pending_detail_restore = (
                previous_id,
                self.config_combo.currentData(),
                self.tag_folder_combo.currentData(),
            )
            self.version_table.selectRow(reselect_row)
        elif previous_id is not None:
            # 選択していた版が無くなった
            self._on_version_selection_changed()
        else:
            self._update_export_enabled()

    def selected_version(self) -> VersionSummary | None:
        """選択中の版を返す。"""
        rows = self.version_table.selectionModel().selectedRows()
        if not rows:
            return None
        row = rows[0].row()
        return self._versions[row] if 0 <= row < len(self._versions) else None

    # --- 版の詳細 ---

    @Slot()
    def _on_version_selection_changed(self) -> None:
        version = self.selected_version()
        restore = self._pending_detail_restore
        if restore is not None and (version is None or version.version_id != restore[0]):
            # 利用者が別の版を選んだ: 前の版の選択は戻さない
            self._pending_detail_restore = None
        self._detail = None
        self.folder_table.setRowCount(0)
        self.config_combo.clear()
        self.tag_folder_combo.clear()
        self.tag_folder_combo.addItem("全フォルダ", None)
        self.tag_folder_combo.setEnabled(False)
        self._update_export_enabled()
        if version is None:
            return
        self._detail_generation += 1
        generation = self._detail_generation
        self.status_label.setText(f"版 {version.version_id} を読み込み中...")
        worker = KohyaVersionDetailWorker(self._repository, version.version_id, version.dataset_id)
        self._start_worker(
            f"kohya_version_detail_{generation}",
            worker,
            partial(self._on_detail_loaded, generation),
            "detail",
        )

    def _on_detail_loaded(self, generation: int, detail: object) -> None:
        # 選択を切り替えた後に届いた古い結果は捨てる
        if generation != self._detail_generation or not isinstance(detail, KohyaVersionDetail):
            return
        self._detail = detail
        folders = detail.snapshot.folders
        self.folder_table.setRowCount(len(folders))
        for row, folder in enumerate(folders):
            values = [
                folder.dir_name,
                str(folder.num_repeats),
                str(len(folder.images)),
                folder.trigger_word or "-",
            ]
            for column, value in enumerate(values):
                self.folder_table.setItem(row, column, QTableWidgetItem(value))

        self.tag_folder_combo.blockSignals(True)
        self.tag_folder_combo.clear()
        self.tag_folder_combo.addItem("全フォルダ", None)
        for folder in folders:
            self.tag_folder_combo.addItem(folder.dir_name, folder.dir_name)
        self.tag_folder_combo.setEnabled(not self._exporting)
        self.tag_folder_combo.blockSignals(False)

        self.config_combo.blockSignals(True)
        self.config_combo.clear()
        self.config_combo.addItem("学習設定を書き出さない", None)
        for config in detail.training_configs:
            label = f"#{config.id} {config.source_file_name}"
            if config.version_id == detail.version_id:
                label += " (この版)"
            self.config_combo.addItem(label, config.id)
        self._restore_detail_choice(detail.version_id)
        self.config_combo.blockSignals(False)
        self._update_unmapped_warning()
        selected = self.selected_version()
        is_working = bool(
            getattr(detail.snapshot, "is_working", False)
            or (selected is not None and getattr(selected, "is_working", False))
        )
        state_label = "編集中" if is_working else "確定済"
        status = (
            f"{detail.snapshot.dataset_name} / {detail.snapshot.version_name} ({state_label}): "
            f"{len(folders)} フォルダ、学習設定 {len(detail.training_configs)} 件"
        )
        notice, self._pending_notice = self._pending_notice, None
        self.status_label.setText(f"{notice} — {status}" if notice else status)
        self._update_export_enabled()

    def _restore_detail_choice(self, version_id: int) -> None:
        """一覧の読み直しで同じ版を選び直したとき、学習設定と対象フォルダの選択を戻す。

        選んでいた選択肢が詳細に残っていなければ既定 (書き出さない / 全フォルダ) のままにする。

        Args:
            version_id: 届いた詳細の版 ID。
        """
        restore = self._pending_detail_restore
        self._pending_detail_restore = None
        if restore is None or restore[0] != version_id:
            return
        _, config_id, folder_name = restore
        for combo, value in ((self.config_combo, config_id), (self.tag_folder_combo, folder_name)):
            index = combo.findData(value) if value is not None else -1
            if index >= 0:
                combo.setCurrentIndex(index)

    def _selected_tag_dir_names(self) -> list[str] | None:
        folder_name = self.tag_folder_combo.currentData()
        return [str(folder_name)] if isinstance(folder_name, str) and folder_name else None

    def _selected_config(self) -> TrainingConfigSnapshot | None:
        config_id = self.config_combo.currentData()
        if self._detail is None or config_id is None:
            return None
        return next((c for c in self._detail.training_configs if c.id == config_id), None)

    @Slot()
    def _update_unmapped_warning(self) -> None:
        config = self._selected_config()
        keys = _unmapped_keys(config) if config is not None else []
        self.unmapped_label.setVisible(bool(keys))
        if keys:
            self.unmapped_label.setText(
                f"⚠ 未変換のキーが {len(keys)} 件あり、training_config.toml には入りません: "
                + ", ".join(keys)
            )

    # --- 書き出し / タグ反映・取り消し ---

    @Slot()
    def _browse_output_dir(self) -> None:
        directory = QFileDialog.getExistingDirectory(self, "書き出し先を選択")
        if directory:
            self.output_dir_edit.setText(directory)

    @Slot()
    def _update_export_enabled(self) -> None:
        selected = self.selected_version()
        has_selection = selected is not None
        is_working = bool(
            (selected is not None and getattr(selected, "is_working", False))
            or (self._detail is not None and getattr(self._detail.snapshot, "is_working", False))
        )
        self.export_button.setEnabled(
            not self._exporting and self._detail is not None and bool(self.output_dir_edit.text().strip())
        )
        self.copy_tags_button.setEnabled(not self._exporting and self._detail is not None)
        if has_selection:
            self.revoke_tags_button.setText("選択した版の写したタグを取り消す")
            self.revoke_tags_button.setToolTip(
                "選択中の版（および対象フォルダ）で写した Kohya データセット タグを取り消す"
            )
        else:
            self.revoke_tags_button.setText("プロジェクト全体の写したタグを取り消す")
            self.revoke_tags_button.setToolTip(
                "版が未選択のため、プロジェクト全体の Kohya データセット タグを取り消す"
            )
        self.revoke_tags_button.setEnabled(
            not self._exporting and (self._detail is not None or not has_selection)
        )
        self.resolve_tag_ids_button.setEnabled(not self._exporting)
        has_working_in_dataset = selected is not None and any(
            getattr(v, "is_working", False) for v in self._versions if v.dataset_id == selected.dataset_id
        )
        self.create_working_button.setEnabled(
            not self._exporting
            and self._detail is not None
            and not is_working
            and not has_working_in_dataset
        )
        self.edit_folders_button.setEnabled(not self._exporting and self._detail is not None and is_working)
        self.commit_working_button.setEnabled(not self._exporting and is_working)
        self.discard_working_button.setEnabled(not self._exporting and is_working)
        self.tag_folder_combo.setEnabled(not self._exporting and self._detail is not None)

    @Slot()
    def _on_commit_working_clicked(self) -> None:
        version = self.selected_version()
        if version is None or not getattr(version, "is_working", False) or self._exporting:
            return
        version_id = version.version_id
        version_name = version.version_name
        self._start_busy(f"作業版 {version_name} を確定中...")
        worker = KohyaVersionCommitWorker(self._repository, version_id)
        self._start_worker(
            f"kohya_commit_working_{version_id}",
            worker,
            partial(self._on_commit_working_finished, version_id, version_name),
            "commit_working",
        )

    def _on_commit_working_finished(self, version_id: int, version_name: str, _result: object) -> None:
        self._end_export()
        for row, ver in enumerate(self._versions):
            if ver.version_id == version_id:
                self._versions[row] = replace(ver, is_working=False)
                self.version_table.setItem(row, 7, QTableWidgetItem("確定済"))
                break
        if (
            self._detail is not None
            and self._detail.version_id == version_id
            and hasattr(self._detail, "snapshot")
        ):
            try:
                self._detail = replace(
                    self._detail,
                    snapshot=replace(self._detail.snapshot, is_working=False),
                )
            except Exception:
                pass
        self.status_label.setText(f"作業版 {version_name} を確定しました (確定済)")
        self._update_export_enabled()

    @Slot()
    def _on_create_working_clicked(self) -> None:
        """選択中の確定済みの版から作業版を作る (#1699)。"""
        version = self.selected_version()
        if version is None or getattr(version, "is_working", False) or self._exporting:
            return
        self._start_busy(f"版 {version.version_name} から作業版を作成中...")
        worker = KohyaWorkingVersionCreateWorker(self._repository, version.dataset_id, version.version_id)
        self._start_worker(
            f"kohya_create_working_{version.version_id}",
            worker,
            partial(self._on_create_working_finished, version.version_name),
            "create_working",
        )

    def _on_create_working_finished(self, base_version_name: str, result: object) -> None:
        self._end_export()
        if isinstance(result, int):
            self._select_after_reload = result
        self._pending_notice = f"版 {base_version_name} から作業版を作りました。「フォルダを編集…」で直してから確定してください"
        self.load_versions()

    @Slot()
    def _on_edit_folders_clicked(self) -> None:
        """作業版のフォルダの繰り返し回数・フォルダのトリガーワードを編集して保存する (#1699)。"""
        detail = self._detail
        if detail is None or self._exporting or not self.edit_folders_button.isEnabled():
            return
        changes = self._ask_folder_changes(detail.snapshot.folders)
        if changes is None:
            return
        if not changes:
            self.status_label.setText("フォルダの設定は変わっていません")
            return
        self._start_busy(f"フォルダ {len(changes)} 件の設定を保存中...")
        worker = KohyaFolderSettingsWorker(self._repository, changes)
        self._start_worker(
            f"kohya_folder_settings_{detail.version_id}",
            worker,
            self._on_folder_settings_saved,
            "folder_settings",
        )

    def _ask_folder_changes(self, folders: list[FolderSnapshot]) -> list[FolderSettingsChange] | None:
        """編集ダイアログを開き、変わったフォルダの値を返す。キャンセルなら None。

        Args:
            folders: 作業版のフォルダ。
        """
        dialog = KohyaFolderEditDialog(folders, self)
        try:
            if dialog.exec() != QDialog.DialogCode.Accepted:
                return None
            return dialog.changes()
        finally:
            dialog.deleteLater()

    def _on_folder_settings_saved(self, result: object) -> None:
        self._end_export()
        count = result if isinstance(result, int) else 0
        # フォルダ名が変わることがあるので、一覧と詳細を読み直す (選択は保たれる)
        self._pending_notice = (
            f"フォルダ {count} 件の設定を保存しました。作業版を確定すると新しい版になります"
        )
        self.load_versions()

    @Slot()
    def _on_discard_working_clicked(self) -> None:
        version = self.selected_version()
        if version is None or not getattr(version, "is_working", False) or self._exporting:
            return
        reply = QMessageBox.question(
            self,
            "作業版を破棄",
            f"作業版「{version.version_name}」を破棄しますか?\nこの操作は取り消せません。",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            self.status_label.setText("作業版の破棄をキャンセルしました")
            return
        version_id = version.version_id
        version_name = version.version_name
        self._start_busy(f"作業版 {version_name} を破棄中...")
        worker = KohyaVersionDiscardWorker(self._repository, version_id)
        self._start_worker(
            f"kohya_discard_working_{version_id}",
            worker,
            partial(self._on_discard_working_finished, version_id, version_name),
            "discard_working",
        )

    def _on_discard_working_finished(self, version_id: int, version_name: str, _result: object) -> None:
        self._end_export()
        for row, ver in enumerate(self._versions):
            if ver.version_id == version_id:
                self._versions.pop(row)
                self.version_table.removeRow(row)
                break
        if self._detail is not None and self._detail.version_id == version_id:
            self._detail = None
            self.folder_table.setRowCount(0)
        self.status_label.setText(f"作業版 {version_name} を破棄しました")
        self._update_export_enabled()

    def _start_busy(self, status_text: str) -> None:
        self._exporting = True
        self._update_export_enabled()
        self.status_label.setText(status_text)
        self.busy_changed.emit(True)

    def _end_export(self) -> None:
        was_busy = self._exporting
        self._exporting = False
        self._update_export_enabled()
        if was_busy:
            self.busy_changed.emit(False)

    @Slot()
    def _on_copy_tags_clicked(self) -> None:
        version = self.selected_version()
        if version is None or self._detail is None or self._exporting:
            return
        dir_names = self._selected_tag_dir_names()
        self._pending_copy_scope = (version.version_id, dir_names)
        self._start_busy(f"版 {version.version_id} のタグ反映件数を確認中...")
        worker = KohyaVersionCopyTagsWorker(
            self._repository,
            version.version_id,
            dir_names=dir_names,
            dry_run=True,
        )
        self._start_worker(
            f"kohya_copy_tags_preview_{version.version_id}",
            worker,
            self._on_copy_tags_previewed,
            "copy_tags",
        )

    def _on_copy_tags_previewed(self, result: object) -> None:
        self._end_export()
        scope = self._pending_copy_scope
        self._pending_copy_scope = None
        if not isinstance(result, TagCopyResult) or scope is None:
            return
        version_id, dir_names = scope
        scope_label = dir_names[0] if dir_names else "全フォルダ"
        reply = QMessageBox.question(
            self,
            "学習テキストをタグへ写す",
            f"版の学習テキストをライブラリのタグ (Kohya データセット) へ写します。\n\n"
            f"対象フォルダ: {scope_label} ({result.folders} フォルダ)\n"
            f"対象画像数: {result.images}\n"
            f"追加予定タグ数: {result.tags_added}\n"
            f"既存スキップ数: {result.tags_skipped}\n"
            f"手動タグがあるため追加しない数: {result.tags_skipped_manual}\n"
            f"却下済みのため追加しない数: {result.tags_skipped_rejected}\n\n"
            f"実行しますか?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            self.status_label.setText("学習テキストのタグ反映をキャンセルしました")
            return

        self._start_busy(f"版 {version_id} の学習テキストをタグへ反映中...")
        worker = KohyaVersionCopyTagsWorker(
            self._repository,
            version_id,
            dir_names=dir_names,
            dry_run=False,
        )
        self._start_worker(
            f"kohya_copy_tags_apply_{version_id}", worker, self._on_copy_tags_finished, "copy_tags"
        )

    def _on_copy_tags_finished(self, result: object) -> None:
        self._end_export()
        if not isinstance(result, TagCopyResult):
            return
        self.status_label.setText(
            f"タグ反映完了: 追加 {result.tags_added} 件 (スキップ {result.tags_skipped} 件)"
        )
        lines = [
            f"フォルダ数: {result.folders}",
            f"画像数: {result.images}",
            f"追加タグ数: {result.tags_added}",
            f"スキップ数: {result.tags_skipped}",
            f"手動タグがあるため追加しなかった数: {result.tags_skipped_manual}",
            f"却下済みのため追加しなかった数: {result.tags_skipped_rejected}",
            f"タグ DB の既存タグに紐付いたタグ数: {result.tags_with_tag_id}",
        ]
        if result.unregistered_tags:
            lines.append(
                f"タグ DB に無いタグ: {len(result.unregistered_tags)} 種類 "
                "(「タグ ID を再照会」で選んで登録できます)"
            )
        logger.info(
            f"学習テキストのタグ反映完了: folders={result.folders}, images={result.images}, "
            f"added={result.tags_added}, skipped={result.tags_skipped}"
        )
        if result.tags_added > 0:
            self.tags_mutated.emit()
        show_information(self, "学習テキストのタグ反映完了", "\n".join(lines))

    @Slot()
    def _on_revoke_tags_clicked(self) -> None:
        if self._exporting:
            return
        if self._detail is not None:
            version_id: int | None = self._detail.version_id
            dir_names = self._selected_tag_dir_names()
        elif self.selected_version() is None:
            version_id = None
            dir_names = None
        else:
            return
        self._pending_revoke_scope = (version_id, dir_names)
        self._start_busy("取り消し対象のタグ件数を確認中...")
        worker = KohyaVersionRevokeTagsWorker(
            self._repository,
            version_id=version_id,
            dir_names=dir_names,
            dry_run=True,
        )
        self._start_worker(
            f"kohya_revoke_tags_preview_{version_id or 'all'}",
            worker,
            self._on_revoke_tags_previewed,
            "revoke_tags",
        )

    def _on_revoke_tags_previewed(self, result: object) -> None:
        self._end_export()
        scope = self._pending_revoke_scope
        self._pending_revoke_scope = None
        if not isinstance(result, TagRevokeResult) or scope is None:
            return
        version_id, dir_names = scope
        if version_id is not None:
            scope_label = dir_names[0] if dir_names else "全フォルダ"
            scope_line = (
                f"対象範囲: 選択した版 (版 {version_id} / {scope_label}、{result.folders} フォルダ)"
            )
            confirm_line = "選択した版の写したタグを取り消しますか?"
        else:
            scope_line = "対象範囲: プロジェクト全体 (版未選択のためプロジェクト全体の Kohya データセット タグを削除)"
            confirm_line = "プロジェクト全体の写したタグを取り消しますか?"
        reply = QMessageBox.question(
            self,
            "写したタグを取り消す",
            f"Kohya データセットのタグ行だけを削除します (手動・AI タグは残ります)。\n\n"
            f"{scope_line}\n"
            f"対象画像数: {result.images}\n"
            f"削除予定タグ数: {result.tags_removed}\n\n"
            f"{confirm_line}",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            self.status_label.setText("タグの取り消しをキャンセルしました")
            return

        self._start_busy("Kohya データセット タグを取り消し中...")
        worker = KohyaVersionRevokeTagsWorker(
            self._repository,
            version_id=version_id,
            dir_names=dir_names,
            dry_run=False,
        )
        self._start_worker(
            f"kohya_revoke_tags_apply_{version_id or 'all'}",
            worker,
            self._on_revoke_tags_finished,
            "revoke_tags",
        )

    def _on_revoke_tags_finished(self, result: object) -> None:
        self._end_export()
        if not isinstance(result, TagRevokeResult):
            return
        self.status_label.setText(f"タグ取り消し完了: 削除 {result.tags_removed} 件")
        lines = [
            f"フォルダ数: {result.folders}",
            f"対象画像数: {result.images}",
            f"削除タグ数: {result.tags_removed}",
        ]
        logger.info(
            f"KOHYA_DATASET タグ取り消し完了: folders={result.folders}, images={result.images}, "
            f"removed={result.tags_removed}"
        )
        if result.tags_removed > 0:
            self.tags_mutated.emit()
        show_information(self, "写したタグの取り消し完了", "\n".join(lines))

    @Slot()
    def _on_resolve_tag_ids_clicked(self) -> None:
        if self._exporting:
            return
        self._start_busy("tag_id が空のタグを照会中...")
        worker = KohyaTagIdBackfillWorker(self._repository, dry_run=True)
        self._start_worker(
            "kohya_tag_id_backfill_preview", worker, self._on_resolve_tag_ids_previewed, "resolve_tag_ids"
        )

    def _choose_tags_to_register(self, preview: TagIdBackfillResult) -> list[str] | None:
        """未登録タグから登録するものを選ばせる。キャンセルなら None。"""
        dialog = UnregisteredTagsDialog(preview, self)
        if dialog.exec() != UnregisteredTagsDialog.DialogCode.Accepted:
            return None
        return dialog.selected_tags()

    def _on_resolve_tag_ids_previewed(self, result: object) -> None:
        self._end_export()
        if not isinstance(result, TagIdBackfillResult):
            return
        if not result.available:
            self.status_label.setText("タグ DB を利用できないため、タグ ID を照会できません")
            show_warning(self, "タグ ID の再照会", "タグ DB を利用できないため、タグ ID を照会できません。")
            return
        if result.rows == 0:
            self.status_label.setText("tag_id が空の Kohya データセット タグはありません")
            show_information(
                self, "タグ ID の再照会", "tag_id が空の Kohya データセット タグはありません。"
            )
            return
        selected = self._choose_tags_to_register(result)
        if selected is None:
            self.status_label.setText("タグ ID の再照会をキャンセルしました")
            return
        self._start_busy("タグ ID を再照会中...")
        worker = KohyaTagIdBackfillWorker(self._repository, register_tags=selected, dry_run=False)
        self._start_worker(
            "kohya_tag_id_backfill_apply", worker, self._on_resolve_tag_ids_finished, "resolve_tag_ids"
        )

    def _on_resolve_tag_ids_finished(self, result: object) -> None:
        self._end_export()
        if not isinstance(result, TagIdBackfillResult):
            return
        if not result.available:
            # 見込みの照会後にタグ DB を使えなくなった場合は何も書いていない
            self.status_label.setText("タグ DB を利用できないため、タグ ID を照会できませんでした")
            show_warning(
                self, "タグ ID の再照会", "タグ DB を利用できないため、タグ ID を照会できませんでした。"
            )
            return
        self.status_label.setText(f"タグ ID の再照会完了: {result.rows_filled} 行に紐付け")
        lines = [
            f"対象の行: {result.rows}",
            f"tag_id を紐付けた行: {result.rows_filled}",
            f"ユーザータグ DB へ登録したタグ: {len(result.registered_tags)} 種類",
            f"tag_id 無しのまま残したタグ: {len(result.unregistered_tags)} 種類",
        ]
        logger.info(
            f"KOHYA_DATASET の tag_id 再照会完了: rows={result.rows}, filled={result.rows_filled}, "
            f"registered={len(result.registered_tags)}, unregistered={len(result.unregistered_tags)}"
        )
        if result.rows_filled > 0:
            self.tags_mutated.emit()
        show_information(self, "タグ ID の再照会完了", "\n".join(lines))

    @Slot()
    def _on_export_clicked(self) -> None:
        version = self.selected_version()
        if version is None or self._detail is None:
            return
        output_dir = Path(self.output_dir_edit.text().strip())
        if output_dir.exists() and (not output_dir.is_dir() or any(output_dir.iterdir())):
            show_warning(
                self, "Kohya 版の書き出し", f"書き出し先が空のディレクトリではありません:\n{output_dir}"
            )
            return
        config = self._selected_config()
        keys = _unmapped_keys(config) if config is not None else []
        if keys:
            reply = QMessageBox.question(
                self,
                "未変換のキー",
                f"選んだ学習設定には未変換のキーが {len(keys)} 件あり、書き出す TOML には入りません。\n"
                f"{', '.join(keys)}\n\nこのまま書き出しますか?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if reply != QMessageBox.StandardButton.Yes:
                return

        self._start_busy(f"版 {version.version_id} を書き出し中...")
        worker = KohyaVersionExportWorker(
            self._repository, version.version_id, output_dir, config.id if config is not None else None
        )
        self._start_worker(
            f"kohya_version_export_{version.version_id}", worker, self._on_export_finished, "export"
        )

    def _on_export_finished(self, result: object) -> None:
        self._end_export()
        if not isinstance(result, KohyaExportResult):
            return
        self.status_label.setText(f"書き出し完了: {result.output_dir}")
        lines = [
            f"書き出し先: {result.output_dir}",
            f"フォルダ数: {result.folder_count}",
            f"画像数: {result.image_count}",
            f"学習テキスト数: {result.text_count}",
            f"dataset_config: {result.dataset_config_path}",
        ]
        if result.training_config_path is not None:
            lines.append(f"training_config: {result.training_config_path}")
        logger.info(
            f"Kohya 版の書き出し完了: folders={result.folder_count}, images={result.image_count}, "
            f"texts={result.text_count}"
        )
        show_information(self, "Kohya 版の書き出し完了", "\n".join(lines))

    # --- worker の終端 ---

    def _start_worker(
        self,
        worker_id: str,
        worker: LoRAIroWorkerBase[Any],
        on_success: Callable[[object], None],
        task: str,
    ) -> None:
        """worker を開始し、終端を `WorkerManager.worker_terminal` で受ける (#1676)。

        worker の signal へ lambda を直接つなぐと worker スレッドで実行され、GIL と
        signalSlotLock の ABBA デッドロックを起こし得る (#1492 / #1497)。WorkerManager が
        GUI スレッドで発行する終端 signal だけを受け、結果を GUI スレッドで ``on_success`` へ渡す。
        worker の Python QObject も WorkerManager が thread 終了後に GUI スレッドで破棄する。

        Args:
            worker_id: worker の ID。
            worker: 開始する worker。
            on_success: 成功時に結果を渡す処理 (GUI スレッドで呼ばれる)。
            task: 失敗時に ``_on_task_failed`` へ渡す処理名。
        """
        self._worker_routes[worker_id] = (on_success, task)
        if not self._worker_manager.start_worker(worker_id, worker):
            self._worker_routes.pop(worker_id, None)
            self._on_task_failed(task, f"処理を開始できませんでした ({worker_id} が実行中です)")

    @Slot(object)
    def _on_worker_terminal(self, event: object) -> None:
        """worker の終端 (GUI スレッド) を、開始時に決めた受け口へ振り分ける。"""
        if not isinstance(event, WorkerTerminalEvent):
            return
        route = self._worker_routes.pop(event.worker_id, None)
        if route is None:
            return
        on_success, task = route
        if event.outcome is WorkerOutcome.SUCCEEDED:
            on_success(event.result)
        elif event.outcome is WorkerOutcome.FAILED:
            self._on_task_failed(task, event.error or "")
        else:
            # 終了時の取り消し等。結果は使わない
            self._end_export()

    def _on_task_failed(self, task: str, message: str) -> None:
        if task == "export":
            self._end_export()
            self.status_label.setText("書き出しに失敗しました")
            show_warning(self, "Kohya 版の書き出しエラー", message)
            return
        if task == "copy_tags":
            self._end_export()
            self.status_label.setText("タグ反映に失敗しました")
            show_warning(self, "学習テキストのタグ反映エラー", message)
            return
        if task == "revoke_tags":
            self._end_export()
            self.status_label.setText("タグの取り消しに失敗しました")
            show_warning(self, "写したタグの取り消しエラー", message)
            return
        if task == "resolve_tag_ids":
            self._end_export()
            self.status_label.setText("タグ ID の再照会に失敗しました")
            show_warning(self, "タグ ID の再照会エラー", message)
            return
        if task == "commit_working":
            self._end_export()
            self.status_label.setText("作業版の確定に失敗しました")
            show_warning(self, "作業版の確定エラー", message)
            return
        if task == "create_working":
            self._end_export()
            self.status_label.setText("作業版を作れませんでした")
            show_warning(self, "作業版の作成エラー", message)
            return
        if task == "folder_settings":
            self._end_export()
            # 途中のフォルダまで保存されていることがあるので、今の状態を読み直す
            self.load_versions()
            self.status_label.setText("フォルダの設定を保存できませんでした")
            show_warning(self, "フォルダの設定の保存エラー", message)
            return
        if task == "discard_working":
            self._end_export()
            self.status_label.setText("作業版の破棄に失敗しました")
            show_warning(self, "作業版の破棄エラー", message)
            return
        self.status_label.setText("読み込みに失敗しました")
        show_warning(self, "Kohya 版の読み込みエラー", message)

    # --- 終了 ---

    def shutdown(self) -> None:
        """実行中の worker を止める (メインウィンドウを閉じるときに呼ぶ)。"""
        self._worker_routes.clear()
        self._worker_manager.cancel_all_workers(reason=CancelReason.SHUTDOWN, total_grace_ms=1000)

    def closeEvent(self, event: QCloseEvent) -> None:
        """単独で閉じられたときも実行中の worker を止める (旧ダイアログの閉じる処理と同じ)。

        タブに埋め込んだときは親ウィンドウを閉じても発火しないため、MainWindow は
        ``DatasetTabWidget.shutdown`` を明示的に呼ぶ。
        """
        self.shutdown()
        super().closeEvent(event)

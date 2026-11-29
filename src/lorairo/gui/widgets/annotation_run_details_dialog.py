"""ステータスバー「内訳」から開くパネル (#1682)。

今回のアノテーション実行のモデル別状態 (待機中 / 実行中 / 完了 / 失敗)、エラー詳細
(画像・モデル・内容)、失敗画像の「やり直し」1 クリック導線、エラー一覧への導線、
Batch API ジョブの確認・取り込み (旧ジョブタブ = ``BatchJobsPanel``) を 1 つの
モードレスダイアログにまとめる。

lib が例外でなく ``result.error`` で返した失敗 (L1, ADR 0033) は error_records に保存され
ないため、エラー一覧ダイアログには出ない。その診断情報 (メッセージ・メモリ不足の分類・
整合性違反) は旧完了サマリーと同じくここのエラー詳細表で見せる。
旧完了サマリーダイアログ (6 タブモーダル) の代わりに、終了後もここで今回の結果を見直せる。
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING

from PySide6.QtCore import Signal, Slot
from PySide6.QtGui import QColor, QShowEvent
from PySide6.QtWidgets import (
    QAbstractItemView,
    QDialog,
    QDialogButtonBox,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from lorairo.services.annotation_execution_policy import is_memory_error_code
from lorairo.services.annotation_progress import AnnotationProgress, ModelRunStatus

from .. import theme

if TYPE_CHECKING:
    from ..workers.annotation_worker import AnnotationExecutionResult, ModelErrorDetail
    from .batch_jobs_panel import BatchJobsPanel

# エラー詳細表に並べる最大行数 (旧完了サマリーと同じ上限)。超過分は件数だけ示す
_MAX_ERROR_ROWS = 50
# 内部整合性違反 (選択外の model_id が結果に混入) の error_type
_ERROR_TYPE_INTEGRITY = "integrity_violation"
# 失敗モデル行のツールチップに載せるエラー文の最大件数
_MAX_TOOLTIP_ERRORS = 3

_STATUS_COLORS: dict[ModelRunStatus, str] = {
    ModelRunStatus.WAITING: theme.INK_MUTED,
    ModelRunStatus.RUNNING: theme.INFO,
    ModelRunStatus.COMPLETED: theme.OK,
    ModelRunStatus.FAILED: theme.ERR,
}


def error_message_text(error: ModelErrorDetail) -> str:
    """エラー詳細の表示文。メモリ不足と整合性違反は分類名を前置して区別する (ADR 0109)。

    Args:
        error: worker が集めたモデルエラー。

    Returns:
        表示用のエラー文。
    """
    if error.error_type == _ERROR_TYPE_INTEGRITY:
        return f"整合性違反: {error.error_message}"
    if is_memory_error_code(error.error_code):
        return f"メモリ不足: {error.error_message}"
    return error.error_message


def collect_failed_image_paths(result: AnnotationExecutionResult) -> list[str]:
    """実行結果から「やり直し」対象の画像 (パスまたは image_id 文字列) を重複なく集める。

    モデルエラーの画像と保存に失敗した画像を対象にする。旧完了サマリーダイアログの
    「失敗分を再ステージング」と同じ規則 (#1557) を引き継ぐ。

    Args:
        result: ``AnnotationWorker.execute()`` の実行結果。

    Returns:
        元画像パス (無ければ image_id の文字列、それも無ければ表示名) のリスト。
    """
    candidates: list[str] = [
        err.raw_image_path or (str(err.image_id) if err.image_id is not None else err.image_path)
        for err in result.model_errors
        if err.raw_image_path or err.image_id is not None or err.image_path
    ]
    candidates.extend(str(path) for path in result.failed_save_paths if path)
    db_save_failed = len(result.results) - result.db_save_success - result.db_save_skip > 0
    if not candidates and db_save_failed:
        # 保存失敗の画像を特定できない場合は、今回の対象画像をすべてやり直し対象にする
        candidates.extend(summary.file_name for summary in result.image_summaries if summary.file_name)
        if not candidates:
            candidates.extend(name for name in result.phash_to_filename.values() if name)
    return list(dict.fromkeys(candidates))


class AnnotationRunDetailsDialog(QDialog):
    """「内訳」パネル: 今回の実行のモデル別状態・やり直し・Batch API ジョブ。

    Signals:
        retry_failed_requested: 「失敗分をやり直す」押下 (失敗画像のパス / ID 文字列のリスト)。
        open_errors_requested: 「エラー一覧を開く」押下。
    """

    retry_failed_requested = Signal(list)
    open_errors_requested = Signal()

    def __init__(
        self,
        *,
        batch_jobs_panel: BatchJobsPanel | None = None,
        parent: QWidget | None = None,
    ) -> None:
        """パネルを初期化する。

        Args:
            batch_jobs_panel: Batch API ジョブ・同期ジョブ実行履歴のパネル。縮退起動で
                生成できなかった場合は None (その旨を表示する)。
            parent: 親ウィジェット (MainWindow)。
        """
        super().__init__(parent)
        self.setObjectName("annotationRunDetailsDialog")
        self.setWindowTitle("実行の内訳・Batch API ジョブ")
        self.setModal(False)
        self.resize(920, 720)
        self._failed_image_paths: list[str] = []
        self._model_errors: list[ModelErrorDetail] = []
        self._progress: AnnotationProgress | None = None
        self._batch_jobs_panel = batch_jobs_panel

        layout = QVBoxLayout(self)
        layout.addWidget(self._build_run_group())
        layout.addWidget(self._build_batch_group(batch_jobs_panel), 1)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close, self)
        buttons.rejected.connect(self.close)
        layout.addWidget(buttons)
        self._render_progress(None)

    # -- 構築 ----------------------------------------------------------------

    def _build_run_group(self) -> QGroupBox:
        group = QGroupBox("今回の実行", self)
        group_layout = QVBoxLayout(group)
        self.label_run_title = QLabel(group)
        self.label_run_title.setObjectName("labelRunTitle")
        self.label_run_status = QLabel(group)
        self.label_run_status.setObjectName("labelRunStatus")
        self.label_run_status.setWordWrap(True)
        group_layout.addWidget(self.label_run_title)
        group_layout.addWidget(self.label_run_status)

        self.table_models = QTableWidget(0, 2, group)
        self.table_models.setObjectName("tableRunModels")
        self.table_models.setHorizontalHeaderLabels(["モデル", "状態"])
        self.table_models.verticalHeader().setVisible(False)
        self.table_models.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table_models.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        header = self.table_models.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        self.table_models.setMaximumHeight(200)
        group_layout.addWidget(self.table_models)

        self.label_errors = QLabel(group)
        self.label_errors.setObjectName("labelRunErrors")
        self.table_errors = QTableWidget(0, 3, group)
        self.table_errors.setObjectName("tableRunErrors")
        self.table_errors.setHorizontalHeaderLabels(["画像", "モデル", "エラー内容"])
        self.table_errors.verticalHeader().setVisible(False)
        self.table_errors.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table_errors.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        error_header = self.table_errors.horizontalHeader()
        error_header.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        error_header.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        error_header.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        self.table_errors.setMaximumHeight(200)
        self.label_errors_overflow = QLabel(group)
        self.label_errors_overflow.setObjectName("labelRunErrorsOverflow")
        group_layout.addWidget(self.label_errors)
        group_layout.addWidget(self.table_errors)
        group_layout.addWidget(self.label_errors_overflow)
        self._render_errors()

        self.label_notes = QLabel(group)
        self.label_notes.setObjectName("labelRunNotes")
        self.label_notes.setWordWrap(True)
        self.label_notes.setVisible(False)
        group_layout.addWidget(self.label_notes)

        actions = QHBoxLayout()
        self.button_retry_failed = QPushButton(group)
        self.button_retry_failed.setObjectName("buttonRetryFailed")
        self.button_retry_failed.setToolTip(
            "失敗した画像をステージングへ戻し、同じモデル選択でアノテーションを再実行します"
        )
        self.button_retry_failed.clicked.connect(self._on_retry_clicked)
        self.button_open_errors = QPushButton("エラー一覧を開く", group)
        self.button_open_errors.setObjectName("buttonOpenErrorList")
        self.button_open_errors.clicked.connect(self.open_errors_requested)
        actions.addWidget(self.button_retry_failed)
        actions.addStretch(1)
        actions.addWidget(self.button_open_errors)
        group_layout.addLayout(actions)
        self._update_retry_button()
        return group

    def _build_batch_group(self, batch_jobs_panel: BatchJobsPanel | None) -> QGroupBox:
        group = QGroupBox("Batch API ジョブ・同期ジョブ", self)
        group_layout = QVBoxLayout(group)
        if batch_jobs_panel is None:
            label = QLabel(
                "Batch API ジョブの一覧を初期化できませんでした。アプリを再起動してください。", group
            )
            label.setWordWrap(True)
            group_layout.addWidget(label)
        else:
            batch_jobs_panel.setParent(group)
            group_layout.addWidget(batch_jobs_panel)
        return group

    # -- 公開 API ------------------------------------------------------------

    @property
    def batch_jobs_panel(self) -> BatchJobsPanel | None:
        """内包する Batch API ジョブパネル。"""
        return self._batch_jobs_panel

    @property
    def failed_image_paths(self) -> list[str]:
        """「やり直し」対象の画像 (パス / ID 文字列)。"""
        return list(self._failed_image_paths)

    @Slot(str, object)
    def set_progress(self, _worker_id: str, progress: AnnotationProgress) -> None:
        """今回の実行の進捗 (モデル別状態) を表示する。

        Args:
            _worker_id: 進捗を送った worker の ID (表示には使わない)。
            progress: 進捗スナップショット。
        """
        self._render_progress(progress)

    @property
    def model_errors(self) -> list[ModelErrorDetail]:
        """表示中のエラー詳細 (今回の実行のモデルエラー)。"""
        return list(self._model_errors)

    def start_new_run(self) -> None:
        """新しい実行が始まったら、前回の失敗画像・エラー詳細・補足を消す。"""
        self.set_run_result([], [])

    def set_run_result(
        self,
        failed_image_paths: list[str],
        notes: list[str],
        model_errors: Sequence[ModelErrorDetail] = (),
    ) -> None:
        """終了した実行の失敗画像・エラー詳細・実行状況の補足を設定する。

        Args:
            failed_image_paths: 「やり直し」対象の画像 (パス / ID 文字列)。
            notes: CPU 実行・メモリ不足による見送りなどの補足 (ADR 0109)。
            model_errors: 今回の実行のモデルエラー。L1 (``result.error``) は DB に残らない
                ため、メッセージ・エラーコードをここで保持して表示する。
        """
        self._failed_image_paths = list(failed_image_paths)
        self._model_errors = list(model_errors)
        self.label_notes.setText("\n".join(notes))
        self.label_notes.setVisible(bool(notes))
        self._update_retry_button()
        self._render_errors()
        self._render_progress(self._progress)

    def refresh(self) -> None:
        """Batch API ジョブ一覧を再読込する。"""
        if self._batch_jobs_panel is not None:
            self._batch_jobs_panel.refresh()

    def showEvent(self, event: QShowEvent) -> None:
        """表示のたびに Batch API ジョブ一覧を最新へ更新する。"""
        self.refresh()
        super().showEvent(event)

    # -- 内部 ----------------------------------------------------------------

    def _render_progress(self, progress: AnnotationProgress | None) -> None:
        self._progress = progress
        if progress is None:
            self.label_run_title.setText("このセッションではまだアノテーションを実行していません")
            self.label_run_status.setText("")
            self.table_models.setRowCount(0)
            return
        self.label_run_title.setText(
            f"対象 {progress.total_images} 枚・{progress.total_models} モデル    経過 {progress.elapsed_text()}"
        )
        self.label_run_status.setText(progress.status_line())
        states = progress.model_states
        self.table_models.setRowCount(len(states))
        for row, state in enumerate(states):
            name_item = QTableWidgetItem(f"{row + 1}. {state.display_name}")
            name_item.setToolTip(state.model_id)
            status_item = QTableWidgetItem(state.status_text())
            status_item.setForeground(QColor(_STATUS_COLORS[state.status]))
            tooltip = self._model_error_tooltip(state.model_id)
            if tooltip:
                status_item.setToolTip(tooltip)
            self.table_models.setItem(row, 0, name_item)
            self.table_models.setItem(row, 1, status_item)

    def _model_error_tooltip(self, model_id: str) -> str:
        """失敗モデル行のツールチップ (そのモデルのエラー文を先頭数件) を作る。"""
        messages = list(
            dict.fromkeys(error_message_text(e) for e in self._model_errors if e.model_name == model_id)
        )
        if not messages:
            return ""
        lines = messages[:_MAX_TOOLTIP_ERRORS]
        if len(messages) > _MAX_TOOLTIP_ERRORS:
            lines.append(f"他 {len(messages) - _MAX_TOOLTIP_ERRORS} 種類のエラー")
        return "\n".join(lines)

    def _render_errors(self) -> None:
        """エラー詳細表 (画像・モデル・内容) を描画する。エラーが無ければ隠す。"""
        errors = self._model_errors
        shown = errors[:_MAX_ERROR_ROWS]
        self.table_errors.setRowCount(len(shown))
        for row, error in enumerate(shown):
            image_item = QTableWidgetItem(error.image_path)
            if error.raw_image_path:
                image_item.setToolTip(error.raw_image_path)
            message_item = QTableWidgetItem(error_message_text(error))
            message_item.setToolTip(error.error_message)
            self.table_errors.setItem(row, 0, image_item)
            self.table_errors.setItem(row, 1, QTableWidgetItem(error.model_name))
            self.table_errors.setItem(row, 2, message_item)
        self.label_errors.setText(f"エラー詳細 ({len(errors)} 件)")
        overflow = len(errors) - len(shown)
        self.label_errors_overflow.setText(f"他 {overflow} 件のエラー" if overflow > 0 else "")
        for widget in (self.label_errors, self.table_errors):
            widget.setVisible(bool(errors))
        self.label_errors_overflow.setVisible(overflow > 0)

    def _update_retry_button(self) -> None:
        count = len(self._failed_image_paths)
        self.button_retry_failed.setText(f"↻ 失敗分をやり直す ({count} 枚)")
        self.button_retry_failed.setEnabled(count > 0)

    @Slot()
    def _on_retry_clicked(self) -> None:
        if self._failed_image_paths:
            self.retry_failed_requested.emit(list(self._failed_image_paths))

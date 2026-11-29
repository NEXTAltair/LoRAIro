"""ステータスバー常設のアノテーション実行 1 行表示 (#1682)。

実行中は ``アノテーション実行中: モデル 3 / 5`` と確定進捗バー 1 本・「中止」・「内訳」を出し、
終わったらモーダルを出さず同じ 1 行を ``完了: 5 / 5 モデル`` などの完了表示へ更新する。
今回の実行のモデル別状態・失敗分のやり直し・Batch API ジョブは「内訳」から開くパネルで扱う。
"""

from PySide6.QtCore import Signal, Slot
from PySide6.QtWidgets import QHBoxLayout, QPushButton, QWidget

from lorairo.services.annotation_progress import AnnotationPhase, AnnotationProgress

from .annotation_progress_widget import AnnotationProgressWidget


class AnnotationRunStatusWidget(QWidget):
    """アノテーション実行の状態 1 行と「中止」「内訳」ボタンを持つステータスバー部品。

    Signals:
        cancel_requested: 「中止」押下 (worker_id)。
        details_requested: 「内訳」押下。
        progress_changed: 表示中の進捗が変わったとき (worker_id, AnnotationProgress)。
    """

    cancel_requested = Signal(str)
    details_requested = Signal()
    progress_changed = Signal(str, object)

    def __init__(self, parent: QWidget | None = None) -> None:
        """部品を初期化する。

        「内訳」ボタンは起動直後から常に表示する。Batch API 投入だけを行った場合や、
        再起動後に既存の Batch API ジョブを取り込む場合も、ジョブ一覧へ到達できるようにする
        (#1682 Codex P1)。進捗の 1 行と「中止」は、最初の進捗を受け取るまで隠しておく。

        Args:
            parent: 親ウィジェット。
        """
        super().__init__(parent)
        self._worker_id: str | None = None
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)
        self.progress_widget = AnnotationProgressWidget(self)
        self.cancel_button = QPushButton("中止", self)
        self.cancel_button.setObjectName("buttonCancelAnnotationRun")
        self.cancel_button.clicked.connect(self._on_cancel_clicked)
        self.details_button = QPushButton("内訳", self)
        self.details_button.setObjectName("buttonAnnotationRunDetails")
        self.details_button.setToolTip("今回の実行のモデル別状態・失敗分のやり直し・Batch API ジョブ")
        self.details_button.clicked.connect(self.details_requested)
        layout.addWidget(self.progress_widget, 1)
        layout.addWidget(self.cancel_button)
        layout.addWidget(self.details_button)
        self.progress_widget.setVisible(False)
        self.cancel_button.setVisible(False)

    @property
    def worker_id(self) -> str | None:
        """表示中のアノテーション worker の ID。"""
        return self._worker_id

    @property
    def progress(self) -> AnnotationProgress | None:
        """表示中の進捗スナップショット。"""
        return self.progress_widget.progress

    def set_progress(self, worker_id: str, progress: AnnotationProgress) -> None:
        """表示する進捗を更新する。終端後も 1 行は完了表示として残す。

        Args:
            worker_id: 進捗を送ってきた worker の ID。
            progress: 進捗スナップショット。
        """
        self._worker_id = worker_id
        self.progress_widget.set_progress(progress)
        terminal = progress.phase.is_terminal
        # 中止は実行中だけ押せる。停止待ち (CANCELING) では二重要求を防ぐため無効にする。
        self.cancel_button.setVisible(not terminal)
        self.cancel_button.setEnabled(not terminal and progress.phase is not AnnotationPhase.CANCELING)
        self.progress_widget.setVisible(True)
        self.progress_changed.emit(worker_id, progress)

    def stop(self) -> None:
        """終了処理で経過タイマーを止める。"""
        self.progress_widget.stop()

    @Slot()
    def _on_cancel_clicked(self) -> None:
        if self._worker_id is not None:
            self.cancel_button.setEnabled(False)
            self.cancel_requested.emit(self._worker_id)

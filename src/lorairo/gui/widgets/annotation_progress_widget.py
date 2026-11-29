"""アノテーション進捗の 1 行表示部品 (#1682)。

lib は 1 モデルぶんの全画像をまとめて処理するため、途中経過 (処理済み枚数) は取れない。
本部品は確定できる「終わったモデルの数」だけを確定進捗バー 1 本で示し、不明な枚数単位の
不定バーは出さない。経過時間は UI タイマーだけで更新する。
"""

from PySide6.QtCore import Qt, QTimer, Slot
from PySide6.QtWidgets import QHBoxLayout, QLabel, QProgressBar, QSizePolicy, QWidget

from lorairo.services.annotation_progress import AnnotationPhase, AnnotationProgress

_BAR_WIDTH = 140


class AnnotationProgressWidget(QWidget):
    """``モデル 3 / 5`` 形式の状態文言・確定進捗バー・経過時間を 1 行に並べる部品。

    Attributes:
        phase_label: 状態の 1 行文言 (``AnnotationProgress.status_line()``)。
        progress_bar: 終わったモデル数 / 全モデル数の確定進捗バー。
        context_label: 対象件数と経過時間。
        detail_label: 待機理由など実行中の補足 (``note``)。無ければ非表示。
    """

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._progress: AnnotationProgress | None = None
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)
        self.phase_label = QLabel(self)
        self.phase_label.setObjectName("annotationStatusLine")
        self.progress_bar = QProgressBar(self)
        self.progress_bar.setObjectName("annotationModelProgressBar")
        self.progress_bar.setTextVisible(False)
        self.progress_bar.setFixedHeight(12)
        self.progress_bar.setFixedWidth(_BAR_WIDTH)
        self.context_label = QLabel(self)
        self.detail_label = QLabel(self)
        self.detail_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.detail_label.setTextFormat(Qt.TextFormat.PlainText)
        for widget in (self.phase_label, self.progress_bar, self.context_label, self.detail_label):
            layout.addWidget(widget)
        self._elapsed_timer = QTimer(self)
        self._elapsed_timer.setInterval(1000)
        self._elapsed_timer.timeout.connect(self._update_elapsed)

    @property
    def progress(self) -> AnnotationProgress | None:
        """最後に表示した進捗スナップショット。"""
        return self._progress

    @Slot(object)
    def set_progress(self, progress: AnnotationProgress) -> None:
        """進捗スナップショットを 1 行へ反映する。

        Args:
            progress: worker が確定境界で送るスナップショット。
        """
        self._progress = progress
        self.phase_label.setText(progress.status_line())
        self.detail_label.setText(progress.note if not progress.phase.is_terminal else "")
        self.detail_label.setVisible(bool(self.detail_label.text()))
        self.setToolTip(progress.detail_text())
        total = max(progress.total_models, 1)
        self.progress_bar.setRange(0, total)
        if progress.phase is AnnotationPhase.COMPLETED:
            self.progress_bar.setValue(total)
        else:
            self.progress_bar.setValue(min(progress.finished_models, total))
        self._update_elapsed()
        if progress.phase.is_terminal:
            self._elapsed_timer.stop()
        else:
            self._elapsed_timer.start()

    def stop(self) -> None:
        """表示を外す前に経過タイマーを止める。"""
        self._elapsed_timer.stop()

    @Slot()
    def _update_elapsed(self) -> None:
        if self._progress is not None:
            self.context_label.setText(self._progress.context_text())

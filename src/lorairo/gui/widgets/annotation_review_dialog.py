"""アノテーション点検 (Clef) の補助ダイアログ (#1682、旧結果タブ #870)。

#1682 で結果タブ (`ResultsWidget` の accept / 取消) をメインタブから廃止し、同居していた
アノテーション点検 (`AnnotationReviewBatchWidget`) を本ダイアログへ移した。エクスポートタブの
「アノテーション点検…」ボタンから開き、ステージング集合を対象に点検・保存を行う。
ステージング集合は `StagingStateManager` を DI 購読する (ADR 0074)。
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from PySide6.QtCore import Signal, Slot
from PySide6.QtGui import QShowEvent
from PySide6.QtWidgets import QDialog, QDialogButtonBox, QVBoxLayout, QWidget

from ...database.db_manager import ImageDatabaseManager
from ...services.tag_suggestion_service import TagSuggestionService
from ...utils.log import logger
from ..state.staging_state import StagingStateManager
from .annotation_review_batch_widget import AnnotationReviewBatchWidget

if TYPE_CHECKING:
    from ...services.annotation_review_service import AnnotationReviewService
    from ...services.annotation_review_store import AnnotationReviewStore
    from ..workers.manager import WorkerManager


class AnnotationReviewDialog(QDialog):
    """ステージング集合のアノテーション点検 (Clef) を行うモードレスダイアログ。

    Signals:
        manual_review_requested: 点検結果から画像の手動編集を開く (image_id)。
        review_target_selection_requested: 対象を選び直すため検索タブへ移る。
        review_target_list_requested: 対象一覧 (アノテーションタブ) を開く。
        running_status_changed: 点検の実行状況文言 (ステータスバー表示用)。
        review_result_saved: 点検結果を保存した画像 (image_id)。
    """

    manual_review_requested = Signal(int)
    review_target_selection_requested = Signal()
    review_target_list_requested = Signal()
    running_status_changed = Signal(str)
    review_result_saved = Signal(int)

    def __init__(
        self,
        *,
        db_manager: ImageDatabaseManager | None,
        staging_state_manager: StagingStateManager | None,
        parent: QWidget | None = None,
    ) -> None:
        """ダイアログを初期化する。

        Args:
            db_manager: タグ補完ソース (tagdb reader) の取得に使う。
            staging_state_manager: 点検対象 (ステージング集合) の SSoT。
            parent: 親ウィジェット (MainWindow)。
        """
        super().__init__(parent)
        self.setObjectName("annotationReviewDialog")
        self.setWindowTitle("アノテーション点検")
        self.setModal(False)
        self.resize(900, 640)
        self._db_manager = db_manager
        self._staging_state_manager = staging_state_manager
        self._last_cohort_ids: list[int] = []
        self._last_cohort_names: dict[int, str] = {}

        self._annotation_review_widget = AnnotationReviewBatchWidget(self)
        self._annotation_review_widget.manual_review_requested.connect(self.manual_review_requested)
        self._annotation_review_widget.target_selection_requested.connect(
            self.review_target_selection_requested
        )
        self._annotation_review_widget.target_list_requested.connect(self.review_target_list_requested)
        self._annotation_review_widget.running_status_changed.connect(self.running_status_changed)
        self._annotation_review_widget.review_result_saved.connect(self.review_result_saved)
        self._annotation_review_widget.set_tag_suggestion_service(self._resolve_tag_suggestion_service())
        if staging_state_manager is not None:
            staging_state_manager.staged_images_changed.connect(self._on_review_scope_changed)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close, self)
        buttons.rejected.connect(self.close)
        layout = QVBoxLayout(self)
        layout.addWidget(self._annotation_review_widget, 1)
        layout.addWidget(buttons)

    @property
    def annotation_review_widget(self) -> AnnotationReviewBatchWidget:
        """ステージ済み画像のアノテーションチェックと保存結果を表示する。"""
        return self._annotation_review_widget

    def set_annotation_review_services(
        self,
        service: AnnotationReviewService,
        store: AnnotationReviewStore,
        worker_manager: WorkerManager | None = None,
    ) -> None:
        """点検サービスを注入する。履歴の読込は表示時 (refresh) まで遅らせる。"""
        # MainWindow 構築中にスレッドを起こさないよう、表示中のときだけ履歴を読む。
        self._annotation_review_widget.set_services(
            service, store, worker_manager, load_history=self.isVisible()
        )
        self._update_review_scope()

    def _resolve_tag_suggestion_service(self) -> TagSuggestionService | None:
        """関連タグ入力の補完候補ソースを db_manager の tagdb reader から構築する (#1439)。

        Returns:
            MergedTagReader を引けた場合は TagSuggestionService、引けなければ None
            (関連タグ入力は補完なしで動作する)。
        """
        if self._db_manager is None:
            return None
        try:
            # 初期化は起動しない (#1438)。未準備なら補完なしで始め、on_tag_db_ready() で後付けする。
            merged_reader = self._db_manager.annotation_repo.peek_merged_reader()
        except (AttributeError, RuntimeError) as e:
            logger.warning(f"MergedTagReader 取得に失敗 (タグ補完なしで継続): {e}")
            return None
        return TagSuggestionService(merged_reader) if merged_reader is not None else None

    def on_tag_db_ready(self) -> None:
        """背景で tag DB の準備が終わった後に、関連タグ入力の補完を有効化する (#1438)。"""
        self._annotation_review_widget.set_tag_suggestion_service(self._resolve_tag_suggestion_service())

    def set_annotation_review_unavailable_reason(self, reason: str) -> None:
        """点検を使えない理由を表示する。"""
        self._annotation_review_widget.set_unavailable_reason(reason)

    def _update_review_scope(self) -> None:
        ids = (
            list(self._staging_state_manager.get_staged_items())
            if self._staging_state_manager is not None
            else []
        )
        self._on_review_scope_changed(ids)

    @Slot(list)
    def _on_review_scope_changed(self, image_ids: list[int]) -> None:
        items = self._staging_state_manager.get_staged_items() if self._staging_state_manager else {}
        if image_ids:
            self._last_cohort_ids = list(image_ids)
            if items:
                self._last_cohort_names = {image_id: item[0] for image_id, item in items.items()}
        target_ids = list(image_ids) if image_ids else list(self._last_cohort_ids)
        target_names = (
            {image_id: item[0] for image_id, item in items.items()}
            if items
            else dict(self._last_cohort_names)
        )
        self._annotation_review_widget.set_image_names(target_names)
        self._annotation_review_widget.set_image_ids(target_ids)

    def refresh(self) -> None:
        """点検対象 (ステージング集合) と保存済み結果を再読込する。"""
        self._update_review_scope()
        self._annotation_review_widget.refresh()

    def shutdown(self) -> None:
        """点検 worker を停止する (MainWindow 終了時に呼ぶ)。"""
        self._annotation_review_widget.shutdown()

    def showEvent(self, event: QShowEvent) -> None:
        """表示のたびに対象と保存済み結果を最新へ更新する。"""
        self.refresh()
        super().showEvent(event)

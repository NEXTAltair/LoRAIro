"""Provider Batch job monitoring widget.

ADR 0076 §3: 作成入口 (ステージング + モデルピッカー + Submit) を Annotate の dispatch
射影へ移し、本 widget は **純粋な監視台帳** に徹する。

- 上: 同期ジョブ台帳 (SyncJobLedgerWidget、ADR 0066、runtime 挿入)
- 下: Provider Batch 追跡カード台帳 (Issue #1103 — カード再設計)

Issue #1103: フラットな 5 列テーブル + 生テキスト詳細 + 右クリック復旧メニューを廃止し、
ジョブ 1 件 = 1 追跡カード (``ProviderBatchJobCard``) に置き換えた。アクションは必ず
カード footer に帰属し (右クリック隠蔽なし)、詳細フィールドはカード展開
(progressive disclosure) へ移した。デザイン SSoT は claude.ai/design「LoRAIro-01」の
``Jobs Tab - Provider Batch Redesign.html``。

残す操作は lifecycle / 事故復旧系に限る (ADR 0076 §1): 進行中カード =「状態を確認」/
「キャンセル」、完了・未回収カード =「結果を取得」(fetch → import 自動連鎖)。
作成入口 (Submit フォーム・モデルピッカー・ステージング) は持たない。
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from typing import Any

from PySide6.QtCore import QObject, Qt, QThread, Signal, Slot
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSplitter,
    QVBoxLayout,
    QWidget,
)

from lorairo.gui import theme
from lorairo.gui.widgets.provider_batch_job_card import ProviderBatchJobCard
from lorairo.gui.widgets.sync_job_ledger_widget import SyncJobLedgerWidget
from lorairo.gui.workers.provider_batch_import_worker import (
    ProviderBatchCollectOutcome,
    ProviderBatchImportWorker,
)
from lorairo.services.job_ledger_service import JobLedgerService
from lorairo.services.provider_batch_service import ProviderBatchError
from lorairo.utils.log import logger

from ..message_box import show_critical, show_warning

_COMPLETED_STATUS = "completed"
_IMPORTED_STATUS = "imported"
_ACTIVE_BATCH_STATUSES = {
    "SUBMITTED",
    "VALIDATING",
    "IN_PROGRESS",
    "FINALIZING",
    "RUNNING",
    "CANCELING",
}

# 実行中の結果回収 (QThread, worker) を GC から守る module-level 保持 (#1158)。
# 受け手 (本 widget = QObject) は worker (専用 QThread) と別スレッドなので queued 接続で
# slot はメインスレッド実行。ここで保持しないと worker/thread が即 GC されクラッシュする。
# widget インスタンスの _collect_runners とは別に module-level でも持つのは、アプリ終了時に
# import が停止 timeout で走り続けたまま widget が破棄されても、実行中スレッドと worker を
# 生かし続けるため (#1159 Codex P2 2巡目: timeout で参照を落とすと実行中スレッドが解放済み
# オブジェクトに触ってクラッシュする)。thread.finished で初めて解放する。
_ACTIVE_COLLECT_RUNNERS: set[tuple[QThread, ProviderBatchImportWorker]] = set()
_ACTIVE_CANCEL_RUNNERS: set[tuple[QThread, ProviderBatchCancelWorker]] = set()

# shutdown() が実行中 worker の停止を待つ上限 (ms)。ネットワーク停滞での無限ハングを避ける。
# timeout してもスレッド参照は落とさず (module 保持) 完了時の finished で解放する (#1159 P2)。
_COLLECT_SHUTDOWN_WAIT_MS = 5000

# 一括操作 (「すべて状態確認」「完了分を一括取込」) で同時に走らせる回収 worker の上限 (#1735)。
# 回収は refresh/fetch の network 待ちと import の DB 書き込みから成る。SQLite の書き込みは
# 1 本ずつしか進まないため、worker を増やしても書き込みは直列化されロック待ちとスレッドが
# 積み上がるだけ (#1735 では 94 本同時起動で GUI が約 15 分停滞)。2 本なら一方の network 待ちと
# もう一方の DB 書き込みが重なり、書き込みの競合相手は常に高々 1 本に収まる。
_BULK_MAX_CONCURRENT_COLLECTS = 2

# 一括終了時の失敗一覧ダイアログに列挙する最大件数 (#1735)。超過分は件数のみ示し、
# 全件は WARNING ログ (ジョブごと) に残る。
_BULK_FAILURE_DIALOG_MAX_LINES = 20


@dataclass
class _BulkCollectRun:
    """一括操作 1 回ぶんの待ち行列と集計 (#1735)。

    Attributes:
        label: ログ・表示用の操作名 (「状態確認」/「取込」)。
        total: 対象ジョブ数。
        pending: まだ worker を起動していないジョブ ID の待ち行列。
        in_flight: 本一括操作が起動し、結果待ちのジョブ ID。
        succeeded: 結果を取り込んだ (collected) ジョブ数。
        unchanged: 状態確認のみ・保存済み・単発操作と重複などで取込が無かったジョブ数。
        failures: 失敗したジョブの (job_id, 理由, 想定外例外か)。
        incomplete: 取込は実行したがスキップ・エラーが残ったジョブの (job_id, 件数の要約)。
            成功に数えるが、回収が必要なことを終了時の一覧で示す。
        aborted: shutdown で打ち切られた。終了時に UI へ反映しない。
    """

    label: str
    total: int
    pending: deque[int]
    in_flight: set[int] = field(default_factory=set)
    succeeded: int = 0
    unchanged: int = 0
    failures: list[tuple[int, str, bool]] = field(default_factory=list)
    incomplete: list[tuple[int, str]] = field(default_factory=list)
    aborted: bool = False

    @property
    def done(self) -> int:
        """結果が確定したジョブ数。"""
        return self.succeeded + self.unchanged + len(self.failures)


class ProviderBatchCancelWorker(QObject):
    """1 ジョブの cancel を GUI スレッド外で実行する worker (#1546)。"""

    succeeded = Signal(int, object)  # (job_id, canceled_job)
    failed = Signal(int, object)  # (job_id, 例外)
    finished = Signal()

    def __init__(self, workflow_service: Any, job_id: int) -> None:
        super().__init__()
        self._workflow_service = workflow_service
        self._job_id = job_id

    @Slot()
    def run(self) -> None:
        """cancel を実行し、完了を succeeded で通知する。"""
        job_id = self._job_id
        try:
            result = self._workflow_service.cancel(job_id)
            self.succeeded.emit(job_id, result)
        except Exception as e:
            self.failed.emit(job_id, e)
        finally:
            self.finished.emit()


class ProviderBatchJobWidget(QWidget):
    """Provider Batch job 監視台帳 widget (ADR 0076 §3 — 監視専用)."""

    sync_job_cancel_requested = Signal(str)  # ADR 0066 §4: 同期ジョブ行のキャンセル (job_id)
    open_results_requested = Signal()  # #1560: 取込完了後に Results タブへ遷移要求

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("providerBatchJobWidget")

        self._workflow_service: Any = None
        self._repository: Any = None
        self._jobs: list[Any] = []
        self._cards: dict[int, ProviderBatchJobCard] = {}
        self._expanded_job_ids: set[int] = set()
        # 結果回収 (refresh→fetch→import) を実行中のジョブ (#1158)。
        # worker 化に伴い連打・二重回収を防ぐ再入ガードに使う。
        self._collecting_job_ids: set[int] = set()
        # 実行中の (QThread, worker) を job_id ごとに保持し GC を防ぐ (#1158)。
        # worker への Python 参照が切れると実行中に GC され「QThread: Destroyed while
        # thread is still running」でクラッシュする。thread 終了時に pop する。
        self._collect_runners: dict[int, tuple[QThread, ProviderBatchImportWorker]] = {}
        # キャンセル要求を非同期実行中のジョブ (#1546)。
        self._canceling_job_ids: set[int] = set()
        self._cancel_runners: dict[int, tuple[QThread, ProviderBatchCancelWorker]] = {}
        # 実行中の一括操作 (#1735)。None のとき一括操作は走っていない。
        self._bulk_run: _BulkCollectRun | None = None

        root = QVBoxLayout(self)
        root.setContentsMargins(8, 8, 8, 8)
        root.setSpacing(8)

        self.splitterRight = QSplitter(Qt.Orientation.Vertical)
        self.splitterRight.setChildrenCollapsible(False)
        root.addWidget(self.splitterRight, 1)

        # ADR 0066: 統一 Jobs lifecycle ビュー — 同期ジョブ台帳セクション (拡張方式)
        self._job_ledger: JobLedgerService | None = None
        self._sync_jobs_widget = SyncJobLedgerWidget(parent=self.splitterRight)
        self.splitterRight.insertWidget(0, self._sync_jobs_widget)
        self._sync_jobs_widget.cancel_requested.connect(self.sync_job_cancel_requested)

        self.batchBandWidget = self._build_batch_band()
        self.splitterRight.addWidget(self.batchBandWidget)

        self.labelStatus = QLabel("Ready")
        self.labelStatus.setObjectName("labelProviderBatchStatus")
        root.addWidget(self.labelStatus)

    # -- Provider Batch バンドの構築 (Issue #1103) ------------------------------

    def _build_batch_band(self) -> QWidget:
        """PROVIDER BATCH バンド (帯見出し + エラーバナー + カードリスト + 導線ヒント) を組む。"""
        band = QWidget()
        band.setObjectName("providerBatchBand")
        layout = QVBoxLayout(band)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)

        layout.addWidget(self._build_band_header())

        self._error_banner = self._build_error_banner()
        self._error_banner.setVisible(False)
        layout.addWidget(self._error_banner)

        self._card_container = QWidget()
        self._card_layout = QVBoxLayout(self._card_container)
        self._card_layout.setContentsMargins(0, 0, 0, 0)
        self._card_layout.setSpacing(12)

        self.emptyStateWidget = self._build_empty_state()
        self._card_layout.addWidget(self.emptyStateWidget)
        self._card_layout.addStretch(1)

        self._scroll_area = QScrollArea()
        self._scroll_area.setWidgetResizable(True)
        self._scroll_area.setFrameShape(QFrame.Shape.NoFrame)
        self._scroll_area.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._scroll_area.setWidget(self._card_container)
        layout.addWidget(self._scroll_area, 1)

        # 監視専用の明示 (ADR 0076 §3 / Phase 4c): 作成導線は Annotate タブ
        self.labelMonitorOnlyHint = QLabel(
            "ここは監視専用台帳 — 新規バッチの作成はアノテーションタブの「▶ Batch API 実行」から (ADR 0076 §3)"
        )
        self.labelMonitorOnlyHint.setObjectName("labelProviderBatchMonitorOnlyHint")
        self.labelMonitorOnlyHint.setWordWrap(True)
        self.labelMonitorOnlyHint.setStyleSheet(
            f"QLabel {{ color: {theme.INK_MUTED}; font-size: 10px; font-family: {theme.FONT_MONO_CSS}; }}"
        )
        layout.addWidget(self.labelMonitorOnlyHint)
        return band

    def _build_band_header(self) -> QWidget:
        header = QWidget()
        layout = QHBoxLayout(header)
        layout.setContentsMargins(0, 0, 0, 5)
        layout.setSpacing(8)
        header.setStyleSheet(f"border-bottom: 1px solid {theme.LINE_STRONG};")

        title = QLabel("PROVIDER BATCH")
        title.setObjectName("labelBandTitle")
        title.setStyleSheet(
            f"QLabel {{ color: {theme.INK_SOFT}; font-weight: 700; letter-spacing: 2px;"
            f" font-size: {theme.FONT_SIZE_SMALL}px; font-family: {theme.FONT_MONO_CSS};"
            f" border: none; }}"
        )
        layout.addWidget(title)

        subtitle = QLabel("非同期バッチ — provider 側で進行中のジョブ (監視専用)")
        subtitle.setStyleSheet(
            f"QLabel {{ color: {theme.INK_MUTED}; font-size: {theme.FONT_SIZE_SMALL}px; border: none; }}"
        )
        layout.addWidget(subtitle)

        self.labelJobCount = QLabel("· 0")
        self.labelJobCount.setStyleSheet(
            f"QLabel {{ color: {theme.INK_SOFT}; font-size: {theme.FONT_SIZE_SMALL}px;"
            f" font-family: {theme.FONT_MONO_CSS}; border: none; }}"
        )
        layout.addWidget(self.labelJobCount)

        self.labelUncollectedBadge = QLabel("")
        self.labelUncollectedBadge.setObjectName("labelUncollectedBatchBadge")
        self.labelUncollectedBadge.setStyleSheet(theme.chip_qss("accent"))
        self.labelUncollectedBadge.setVisible(False)
        self.labelSummary = self.labelUncollectedBadge
        layout.addWidget(self.labelUncollectedBadge)

        layout.addStretch(1)

        self.pushButtonRefreshAllStatuses = QPushButton("すべて状態確認")
        self.pushButtonRefreshAllStatuses.setObjectName("pushButtonRefreshAllStatuses")
        self.pushButtonRefreshAllStatuses.setToolTip("進行中ジョブの状態を一括でプロバイダーへ照会します")
        self.pushButtonRefreshAllStatuses.clicked.connect(self.refresh_all_active_jobs)
        layout.addWidget(self.pushButtonRefreshAllStatuses)

        self.pushButtonImportAllCompleted = QPushButton("完了分を一括取込")
        self.pushButtonImportAllCompleted.setObjectName("pushButtonImportAllCompleted")
        self.pushButtonImportAllCompleted.setToolTip(
            "プロバイダー側で完了済みの未反映ジョブを一括でDBへ取り込みます"
        )
        self.pushButtonImportAllCompleted.clicked.connect(self.import_all_completed_jobs)
        layout.addWidget(self.pushButtonImportAllCompleted)

        src = QLabel("provider_batch_jobs · DB 永続 · 作成は Annotate から (ADR 0076)")
        src.setStyleSheet(
            f"QLabel {{ color: {theme.INK_MUTED}; font-size: 10px;"
            f" font-family: {theme.FONT_MONO_CSS}; border: none; }}"
        )
        layout.addWidget(src)
        return header

    def _build_empty_state(self) -> QWidget:
        """0 件 empty state (テーブルの空白では表現しない)。"""
        empty = QFrame()
        empty.setObjectName("providerBatchEmptyState")
        empty.setStyleSheet(
            f"QFrame#providerBatchEmptyState {{ border: 1px dashed {theme.LINE_STRONG};"
            f" border-radius: {theme.RADIUS}px; background-color: {theme.PAPER}; }}"
        )
        layout = QVBoxLayout(empty)
        layout.setContentsMargins(20, 28, 20, 28)
        layout.setSpacing(3)
        title = QLabel("進行中の非同期バッチはありません")
        title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        title.setStyleSheet(f"QLabel {{ color: {theme.INK_SOFT}; font-weight: 600; border: none; }}")
        sub = QLabel("アノテーションタブで「▶ Batch API 実行」すると、ここに追跡カードが並びます")
        sub.setAlignment(Qt.AlignmentFlag.AlignCenter)
        sub.setStyleSheet(
            f"QLabel {{ color: {theme.INK_MUTED}; font-size: {theme.FONT_SIZE_SMALL}px;"
            f" font-family: {theme.FONT_MONO_CSS}; border: none; }}"
        )
        layout.addWidget(title)
        layout.addWidget(sub)
        return empty

    def _build_error_banner(self) -> QWidget:
        """状態確認失敗バナー (台帳は保持 · カードは最終既知状態のまま)。"""
        banner = QFrame()
        banner.setObjectName("providerBatchErrorBanner")
        banner.setStyleSheet(
            f"QFrame#providerBatchErrorBanner {{ background-color: {theme.ERR_SOFT};"
            f" border: 1px solid {theme.ERR_BORDER}; border-radius: {theme.RADIUS}px; }}"
        )
        layout = QHBoxLayout(banner)
        layout.setContentsMargins(14, 10, 14, 10)
        layout.setSpacing(12)
        title = QLabel("状態を確認できませんでした")
        title.setStyleSheet(f"QLabel {{ color: {theme.ERR}; font-weight: 600; border: none; }}")
        layout.addWidget(title)
        self._error_banner_detail = QLabel("")
        self._error_banner_detail.setStyleSheet(
            f"QLabel {{ color: {theme.INK_SOFT}; font-size: {theme.FONT_SIZE_SMALL}px;"
            f" font-family: {theme.FONT_MONO_CSS}; border: none; }}"
        )
        layout.addWidget(self._error_banner_detail)
        layout.addStretch(1)
        retry = QPushButton("↻ 再試行")
        retry.setObjectName("buttonProviderBatchRetry")
        retry.clicked.connect(self.refresh_jobs)
        layout.addWidget(retry)
        return banner

    # -- 依存注入 ---------------------------------------------------------------

    def set_dependencies(self, workflow_service: Any, repository: Any) -> None:
        """Inject services used by the monitoring widget.

        ADR 0076 §3: 作成入口を撤去したため model_source / model_repository は不要。
        監視・lifecycle / 復旧操作に必要な workflow_service と repository のみ受ける。

        Args:
            workflow_service: refresh / cancel / fetch / import を提供する workflow service。
            repository: ジョブ・項目の一覧 / 詳細を提供する provider_batch_repo。
        """
        self._workflow_service = workflow_service
        self._repository = repository
        self.refresh_jobs()

    def get_sync_jobs_widget(self) -> SyncJobLedgerWidget:
        """同期ジョブ台帳セクション widget を返す。"""
        return self._sync_jobs_widget

    def set_job_ledger(self, job_ledger: JobLedgerService) -> None:
        """同期ジョブ台帳 (ADR 0066) を注入し、初期表示を行う。

        Args:
            job_ledger: WorkerService が所有する in-memory 台帳。
        """
        self._job_ledger = job_ledger
        self.refresh_sync_jobs()

    @Slot()
    def refresh_sync_jobs(self) -> None:
        """同期ジョブ台帳セクション (サマリ帯・ステージ進捗・履歴) を再描画する。"""
        if self._job_ledger is None:
            return
        self._sync_jobs_widget.set_summary(self._job_ledger.summary())
        self._sync_jobs_widget.set_entries(self._job_ledger.list_entries())

    # -- カード台帳の再描画 -------------------------------------------------------

    def cards(self) -> dict[int, ProviderBatchJobCard]:
        """job_id → 追跡カードの対応を返す (テスト・タブ内配線用)。"""
        return dict(self._cards)

    @Slot()
    def refresh_jobs(self, update_label: bool = True) -> None:
        """ジョブ一覧を再取得し追跡カード台帳を再構築する。"""
        if self._repository is None:
            return
        try:
            jobs = self._repository.list_provider_batch_jobs(limit=100, offset=0)
        except Exception as e:
            # 台帳は保持 (最終既知状態のカードを残す)、バナーで stale を明示
            logger.warning(f"バッチAPI job list failed: {e}")
            self._error_banner_detail.setText(f"{e} — 最終既知状態を表示しています")
            self._error_banner.setVisible(True)
            self.labelStatus.setText("バッチAPIジョブを取得できません")
            return
        self._error_banner.setVisible(False)
        self._rebuild_cards(jobs)
        self.labelJobCount.setText(f"· {len(jobs)}")
        if update_label:
            self.labelStatus.setText(f"バッチAPIジョブ {len(jobs)} 件を読み込みました")

    def _rebuild_cards(self, jobs: list[Any]) -> None:
        self._jobs = list(jobs)
        for card in self._cards.values():
            self._card_layout.removeWidget(card)
            card.deleteLater()
        self._cards.clear()

        for index, job in enumerate(jobs):
            card = ProviderBatchJobCard(job, parent=self._card_container)
            card.check_requested.connect(self.check_job_status)
            card.cancel_requested.connect(self.cancel_job)
            card.expand_toggled.connect(self._on_card_expand_toggled)
            # empty state の後・stretch の前に挿入
            self._card_layout.insertWidget(index + 1, card)
            self._cards[int(job.id)] = card
            if int(job.id) in self._expanded_job_ids:
                card.set_expanded(True)
                self._load_card_items(int(job.id))

        self.emptyStateWidget.setVisible(not self._cards)
        self._update_uncollected_badge(jobs)

    def _update_uncollected_badge(self, jobs: list[Any]) -> None:
        """未取込の完了ジョブ件数バッジを更新する (#1560)。"""
        target_jobs = self._current_jobs_snapshot() or jobs
        uncollected_count = sum(1 for job in target_jobs if self._is_uncollected_completed_job(job))
        if uncollected_count > 0:
            self.labelUncollectedBadge.setText(f"未取込の完了ジョブ: {uncollected_count}件")
            self.labelUncollectedBadge.setVisible(True)
        else:
            self.labelUncollectedBadge.setText("")
            self.labelUncollectedBadge.setVisible(False)

    def select_job(self, job_id: int) -> None:
        """指定ジョブのカードを可視位置へスクロールする。"""
        card = self._cards.get(job_id)
        if card is not None:
            self._scroll_area.ensureWidgetVisible(card)

    @Slot(int, bool)
    def _on_card_expand_toggled(self, job_id: int, expanded: bool) -> None:
        if expanded:
            self._expanded_job_ids.add(job_id)
            self._load_card_items(job_id)
        else:
            self._expanded_job_ids.discard(job_id)

    def _load_card_items(self, job_id: int) -> None:
        """展開されたカードの項目テーブルへ項目一覧を読み込む。"""
        card = self._cards.get(job_id)
        if card is None or self._repository is None:
            return
        try:
            items = self._repository.list_provider_batch_items(job_id, status=None)
        except Exception as e:
            logger.warning(f"バッチAPI item list failed (job {job_id}): {e}")
            return
        card.set_items(list(items))

    # -- lifecycle / 復旧操作 (カード footer 帰属) --------------------------------

    def _handle_action_error(self, action: str, error: Exception) -> None:
        # slot は except 節外で後から実行されるため sys.exc_info() は空。emit された例外
        # オブジェクトを exception= に直接渡して traceback を記録する (#1153 Codex P2)。
        logger.opt(exception=error).error(f"バッチAPI {action} failed: {error}")
        show_critical(self, "バッチAPI", str(error))
        self.labelStatus.setText(f"{action} に失敗しました")

    def _get_job(self, job_id: int) -> Any | None:
        if self._repository is None:
            return None
        return self._repository.get_provider_batch_job(job_id)

    @staticmethod
    def _job_status(job: Any) -> str:
        return str(getattr(job, "status", "") or "")

    @staticmethod
    def _job_imported(job: Any) -> bool:
        return ProviderBatchJobWidget._job_status(job).lower() == _IMPORTED_STATUS or (
            getattr(job, "imported_at", None) is not None
        )

    @classmethod
    def _is_active_job(cls, job: Any) -> bool:
        if cls._job_imported(job):
            return False
        status = cls._job_status(job).upper()
        provider_status = str(getattr(job, "provider_status", "") or "").upper()
        return status in _ACTIVE_BATCH_STATUSES or (
            not status and provider_status in _ACTIVE_BATCH_STATUSES
        )

    @classmethod
    def _is_uncollected_completed_job(cls, job: Any) -> bool:
        if cls._job_imported(job):
            return False
        return cls._job_status(job).lower() == _COMPLETED_STATUS

    @staticmethod
    def _append_unique_jobs(page: list[Any], all_jobs: list[Any], seen_ids: set[int]) -> int:
        added = 0
        for job in page:
            job_id = getattr(job, "id", None)
            if isinstance(job_id, int):
                if job_id in seen_ids:
                    continue
                seen_ids.add(job_id)
            all_jobs.append(job)
            added += 1
        return added

    def _current_jobs_snapshot(self) -> list[Any]:
        if self._repository is not None:
            all_jobs: list[Any] = []
            seen_ids: set[int] = set()
            offset = 0
            page_size = 100
            try:
                while offset <= 10000:
                    page = self._repository.list_provider_batch_jobs(limit=page_size, offset=offset)
                    if not isinstance(page, (list, tuple)) or not page:
                        break
                    added = self._append_unique_jobs(list(page), all_jobs, seen_ids)
                    if len(page) < page_size or added == 0:
                        break
                    offset += page_size
            except Exception:
                pass
            if all_jobs:
                return all_jobs
        return list(self._jobs) if self._jobs else []

    def _status_message_for_job(self, job_id: int, job: Any) -> str:
        status = self._job_status(job)
        provider_status = str(getattr(job, "provider_status", "") or status)
        if status in {"submitted", "validating"}:
            return f"バッチAPIジョブ {job_id} は検証中です ({provider_status})"
        if status in {"running", "canceling"}:
            return f"バッチAPIジョブ {job_id} は処理中です ({provider_status})"
        if status == "failed":
            return f"バッチAPIジョブ {job_id} は失敗しました ({provider_status})"
        if status == "expired":
            return f"バッチAPIジョブ {job_id} は期限切れです ({provider_status})"
        if status == "canceled":
            return f"バッチAPIジョブ {job_id} はキャンセル済みです ({provider_status})"
        if status == "unrecoverable":
            return f"バッチAPIジョブ {job_id} は結果ファイル削除済みのため回収できません"
        return f"バッチAPIジョブ {job_id} の状態を確認しました ({provider_status})"

    @staticmethod
    def _import_result_message(job_id: int, result: Any) -> str:
        imported_count = int(getattr(result, "imported_count", 0))
        skipped_count = int(getattr(result, "skipped_count", 0))
        error_count = int(getattr(result, "error_count", 0))
        total_count = int(getattr(result, "total_count", 0))
        if skipped_count or error_count:
            return (
                f"バッチAPIジョブ {job_id} の処理完了を確認し、DB保存を実行しました: "
                f"保存 {imported_count}/{total_count} 件, スキップ {skipped_count} 件, エラー {error_count} 件"
            )
        return f"バッチAPIジョブ {job_id} の処理完了を確認し、DB保存が完了しました: {imported_count}/{total_count} 件"

    @Slot(int)
    def check_job_status(self, job_id: int) -> None:
        """状態を確認する。完了していれば fetch → import まで自動連鎖する。

        進行中カードの「↻ 状態を確認」と完了・未回収カードの「↓ 結果を取得」は
        同じ経路 (refresh → completed なら fetch + import)。fetch 済みで import が
        失敗した事故復旧も、status が completed のまま残るため再実行で回収できる。

        #1158: refresh→fetch→import は network I/O + 画像ごと数百タグの DB 書き込みで
        重く、GUI スレッドで直列実行すると実機フリーズを起こす。専用 worker thread へ
        移し、GUI をブロックしない。同一ジョブの連打は ``_collecting_job_ids`` で弾く。
        """
        if self._workflow_service is None:
            return
        if job_id in self._collecting_job_ids:
            # 既に回収中: 連打・二重回収 (二重 import) を防ぐ (#1158)。
            return
        # 保存済み判定は 1 行読みなので GUI スレッドで即答し、worker 起動を省く。
        # transient な OperationalError / database is locked で初回読みが raise しても
        # 未処理例外にせず (皮肉にも #1158 が直したい経路)、最適化を諦めて worker 経路へ
        # 回す。永続的な失敗なら worker の refresh が改めて拾い failed で報告する (Codex P2)。
        try:
            current_job = self._get_job(job_id)
        except Exception as e:
            logger.opt(exception=True).warning(
                f"バッチAPI 保存済み判定の初回読みに失敗、worker 経路へ回します (job {job_id}): {e}"
            )
            current_job = None
        if current_job is not None and self._job_imported(current_job):
            self.labelStatus.setText(f"バッチAPIジョブ {job_id} は保存済みです")
            return
        self._start_collect_worker(job_id)

    @Slot(int)
    def refresh_job_status(self, job_id: int) -> None:
        """単一ジョブの状態確認を実行する (#1560)。"""
        self.check_job_status(job_id)

    @Slot(int)
    def import_job_results(self, job_id: int) -> None:
        """完了ジョブの結果取込を実行する (#1560)。"""
        self.check_job_status(job_id)

    @Slot()
    def refresh_all_active_jobs(self) -> None:
        """進行中ジョブの状態を一括でプロバイダーへ照会する (#1560)。"""
        active_job_ids = [int(job.id) for job in self._current_jobs_snapshot() if self._is_active_job(job)]
        if not active_job_ids:
            self.labelStatus.setText("進行中のジョブはありません")
            return
        self._start_bulk_run("状態確認", active_job_ids)

    @Slot()
    def import_all_completed_jobs(self) -> None:
        """完了済み・未取込ジョブの結果を一括でDBへ取り込む (#1560)。"""
        completed_job_ids = [
            int(job.id) for job in self._current_jobs_snapshot() if self._is_uncollected_completed_job(job)
        ]
        if not completed_job_ids:
            self.labelStatus.setText("未取込の完了ジョブはありません")
            return
        self._start_bulk_run("取込", completed_job_ids)

    # -- 一括操作の待ち行列 (#1735) -----------------------------------------------

    def _start_bulk_run(self, label: str, job_ids: list[int]) -> None:
        """一括操作を開始する。worker は ``_BULK_MAX_CONCURRENT_COLLECTS`` 本ずつ起動する。

        #1735: 以前はジョブ数ぶんの QThread を即時起動し、完了のたびにカード全再構築・
        結果タブ再読込・失敗モーダルを出していた。一括中はジョブごとの UI 更新を止め、
        進捗だけを labelStatus に出し、終了時にまとめて 1 回反映する。
        """
        if self._bulk_run is not None:
            self.labelStatus.setText("一括操作を実行中です。完了までお待ちください")
            return
        self._bulk_run = _BulkCollectRun(label=label, total=len(job_ids), pending=deque(job_ids))
        self._set_bulk_buttons_enabled(False)
        logger.info(
            f"バッチAPI 一括{label}開始: 対象 {len(job_ids)} 件 "
            f"(同時実行上限 {_BULK_MAX_CONCURRENT_COLLECTS})"
        )
        self._pump_bulk_queue()

    def _set_bulk_buttons_enabled(self, enabled: bool) -> None:
        self.pushButtonRefreshAllStatuses.setEnabled(enabled)
        self.pushButtonImportAllCompleted.setEnabled(enabled)

    def _pump_bulk_queue(self) -> None:
        """空き枠ぶんだけ待ち行列から worker を起動し、全件確定なら一括を締める。"""
        bulk = self._bulk_run
        if bulk is None:
            return
        while bulk.pending and len(bulk.in_flight) < _BULK_MAX_CONCURRENT_COLLECTS:
            job_id = bulk.pending.popleft()
            if job_id in self._collecting_job_ids:
                # 単発操作で既に回収中: 二重回収を避け、本一括では取込なしとして数える
                bulk.unchanged += 1
                continue
            bulk.in_flight.add(job_id)
            if bulk.label == "取込":
                self.import_job_results(job_id)
            else:
                self.refresh_job_status(job_id)
            if job_id not in self._collecting_job_ids:
                # 保存済みの即答パス等で worker が起動しなかった
                bulk.in_flight.discard(job_id)
                bulk.unchanged += 1
        if not bulk.pending and not bulk.in_flight:
            self._finish_bulk_run()
            return
        self.labelStatus.setText(
            f"一括{bulk.label}中… {bulk.done}/{bulk.total} 件完了 (失敗 {len(bulk.failures)} 件)"
        )

    @staticmethod
    def _capped_lines(lines: list[str]) -> str:
        shown = lines[:_BULK_FAILURE_DIALOG_MAX_LINES]
        rest = len(lines) - len(shown)
        if rest > 0:
            shown = [*shown, f"…ほか {rest} 件 (詳細はログを参照)"]
        return "\n".join(shown)

    def _bulk_owns(self, job_id: int) -> bool:
        return self._bulk_run is not None and job_id in self._bulk_run.in_flight

    def _record_bulk_result(self, job_id: int, *, collected: bool) -> None:
        bulk = self._bulk_run
        if bulk is None:
            return
        bulk.in_flight.discard(job_id)
        if collected:
            bulk.succeeded += 1
        else:
            bulk.unchanged += 1
        self._pump_bulk_queue()

    @staticmethod
    def _import_incomplete(result: Any) -> bool:
        return bool(int(getattr(result, "skipped_count", 0)) or int(getattr(result, "error_count", 0)))

    def _record_bulk_incomplete(self, job_id: int, result: Any) -> None:
        """スキップ・エラーが残った取込を終了時の一覧用に記録する (#1735 Codex P2)。"""
        if self._bulk_run is None:
            return
        summary = (
            f"保存 {int(getattr(result, 'imported_count', 0))}/{int(getattr(result, 'total_count', 0))} 件, "
            f"スキップ {int(getattr(result, 'skipped_count', 0))} 件, "
            f"エラー {int(getattr(result, 'error_count', 0))} 件"
        )
        self._bulk_run.incomplete.append((job_id, summary))

    def _record_bulk_failure(self, job_id: int, reason: str, *, unexpected: bool) -> None:
        bulk = self._bulk_run
        if bulk is None:
            return
        bulk.in_flight.discard(job_id)
        bulk.failures.append((job_id, reason, unexpected))
        self._pump_bulk_queue()

    def _finish_bulk_run(self) -> None:
        """一括終了: カード再構築・結果タブ反映・失敗一覧を 1 回だけ行う。"""
        bulk = self._bulk_run
        if bulk is None:
            return
        self._bulk_run = None
        logger.info(
            f"バッチAPI 一括{bulk.label}{'中断' if bulk.aborted else '完了'}: 対象 {bulk.total} 件, "
            f"成功 {bulk.succeeded} (うちスキップ・エラーあり {len(bulk.incomplete)}), "
            f"失敗 {len(bulk.failures)}, 変化なし {bulk.unchanged}"
        )
        if bulk.aborted:
            return
        self._set_bulk_buttons_enabled(True)
        self.refresh_jobs(update_label=False)
        self.labelStatus.setText(
            f"一括{bulk.label}完了: {bulk.done}/{bulk.total} 件 "
            f"(成功 {bulk.succeeded}, 失敗 {len(bulk.failures)}, 変化なし {bulk.unchanged})"
        )
        if bulk.succeeded:
            self._open_results_tab()
        if bulk.failures or bulk.incomplete:
            self._show_bulk_failures(bulk)

    def _show_bulk_failures(self, bulk: _BulkCollectRun) -> None:
        """失敗・不完全な取込のジョブ ID と理由を 1 つのダイアログで一覧表示する (#1735)。"""
        sections: list[str] = []
        if bulk.failures:
            lines = [f"job {job_id}: {reason}" for job_id, reason, _unexpected in bulk.failures]
            sections.append(
                f"一括{bulk.label}で {len(bulk.failures)} 件が失敗しました:\n" + self._capped_lines(lines)
            )
        if bulk.incomplete:
            lines = [f"job {job_id}: {summary}" for job_id, summary in bulk.incomplete]
            sections.append(
                f"{len(bulk.incomplete)} 件はスキップ・エラーが残っています:\n" + self._capped_lines(lines)
            )
        message = "\n\n".join(sections)
        if any(unexpected for _job_id, _reason, unexpected in bulk.failures):
            show_critical(self, "バッチAPI", message)
        else:
            show_warning(self, "バッチAPI", message)

    def _start_collect_worker(self, job_id: int) -> None:
        """結果回収 (refresh→fetch→import) を専用 QThread で実行する (#1158, ADR 0044)。

        worker → slot の connect は受け手 (本 widget = QObject、メインスレッド affinity)
        と worker (専用 QThread) が別スレッドのため queued 接続となり、slot はメイン
        スレッドで実行される。``_ACTIVE_COLLECT_RUNNERS`` で (thread, worker) を GC から
        守り、終了時に discard する (忘れると即 GC でクラッシュ)。
        """
        self._collecting_job_ids.add(job_id)
        self.labelStatus.setText(f"バッチAPIジョブ {job_id} の結果を取得中…")

        thread = QThread()
        worker = ProviderBatchImportWorker(self._workflow_service, job_id)
        worker.moveToThread(thread)
        runner = (thread, worker)
        _ACTIVE_COLLECT_RUNNERS.add(runner)
        self._collect_runners[job_id] = runner

        thread.started.connect(worker.run)
        worker.succeeded.connect(self._on_collect_succeeded)
        worker.failed.connect(self._on_collect_failed)
        worker.finished.connect(thread.quit)
        # worker.deleteLater は繋がない: Python 製 QObject を worker スレッドの deferred delete で
        # 破棄すると、~QObject が Qt の signal/slot プールミューテックスを保持したまま PySide の
        # override 解決で GIL を要求し、GIL を握って QObject::connect 中の GUI スレッドと ABBA
        # デッドロックする (無期限ハング)。worker は thread 終了後に GUI スレッドで参照解放
        # (_on_collect_thread_finished / thread.deleteLater) されたときに破棄される。
        thread.finished.connect(lambda: self._on_collect_thread_finished(job_id, runner))
        thread.finished.connect(thread.deleteLater)

        thread.start()

    def _on_collect_thread_finished(
        self, job_id: int, runner: tuple[QThread, ProviderBatchImportWorker]
    ) -> None:
        """worker thread 終了時に再入ガードと GC 保護を解除する (#1158)。

        Python コンテナ操作のみで C++ メソッドを呼ばないため、widget の C++ 部が先に
        破棄されていても安全 (アプリ終了 + shutdown timeout 後に thread が完走して本 slot が
        走るケース、#1159 Codex P2 2巡目)。
        """
        self._collecting_job_ids.discard(job_id)
        self._collect_runners.pop(job_id, None)
        _ACTIVE_COLLECT_RUNNERS.discard(runner)

    def shutdown(self) -> None:
        """実行中の結果回収 worker thread を停止して待つ (#1158 Codex P2)。

        親ウィンドウ閉鎖時、埋め込み widget の closeEvent は発火しないため MainWindow の
        closeEvent から明示的に呼ぶ (#931/#949 と同流儀)。実行中の QThread が widget より
        長生きして Qt teardown でクラッシュするのを防ぐ。import の DB 書き込みは
        commit_chunk 単位の atomic transaction なので、途中終了しても未コミット分は
        ロールバックされ半端保存にならない (#1158 ②)。

        wait は有界にし無限ハングを避けるが、**timeout しても参照は落とさない** (#1159 Codex
        P2 2巡目)。``thread.quit()`` は実行中の ``run()`` を中断しないため、5 秒超の遅い DL /
        大量 import では wait が False を返してもスレッドはまだ生きている。ここで参照を切ると
        実行中スレッドが解放済みオブジェクトに触ってクラッシュする。module-level
        ``_ACTIVE_COLLECT_RUNNERS`` が widget 破棄後も (thread, worker) を生かし、実際の
        ``thread.finished`` で :meth:`_on_collect_thread_finished` が解放する。
        """
        # 一括操作の待ち行列は破棄し、新規 worker を起動させない (#1735)。実行中ぶんの結果が
        # 後から届いても単発操作の経路 (ジョブごとのダイアログ) に落ちないよう集計は残す。
        if self._bulk_run is not None:
            self._bulk_run.pending.clear()
            self._bulk_run.aborted = True
        for job_id, runner in list(self._collect_runners.items()):
            thread, _worker = runner
            thread.quit()
            if thread.wait(_COLLECT_SHUTDOWN_WAIT_MS):
                # 正常終了した runner のみ参照解放 (finished slot 未発火の close 経路でも片付く)
                self._collecting_job_ids.discard(job_id)
                self._collect_runners.pop(job_id, None)
                _ACTIVE_COLLECT_RUNNERS.discard(runner)
            else:
                # timeout: run() は実行中。参照を保持し続け、完了時の finished で解放する。
                logger.warning(
                    f"結果回収 worker が時間内に停止しませんでした。完了まで参照を保持します (job {job_id})"
                )
        for job_id, cancel_runner in list(self._cancel_runners.items()):
            thread, _cancel_worker = cancel_runner
            thread.quit()
            if thread.wait(_COLLECT_SHUTDOWN_WAIT_MS):
                self._canceling_job_ids.discard(job_id)
                self._cancel_runners.pop(job_id, None)
                _ACTIVE_CANCEL_RUNNERS.discard(cancel_runner)
            else:
                logger.warning(
                    f"キャンセル worker が時間内に停止しませんでした。完了まで参照を保持します (job {job_id})"
                )

    @Slot(int, object)
    def _on_collect_succeeded(self, job_id: int, outcome: ProviderBatchCollectOutcome) -> None:
        """結果回収成功: 台帳を再描画しステータス文言を表示する (#1158, #1560)。"""
        if self._bulk_owns(job_id):
            # 一括中はジョブごとの再構築・タブ遷移をせず、終了時にまとめる (#1735)
            if outcome.kind == "collected" and self._import_incomplete(outcome.import_result):
                self._record_bulk_incomplete(job_id, outcome.import_result)
            self._record_bulk_result(job_id, collected=outcome.kind == "collected")
            return
        if outcome.kind == "imported":
            message = f"バッチAPIジョブ {job_id} は保存済みです"
        elif outcome.kind == "collected":
            message = self._import_result_message(job_id, outcome.import_result)
        else:
            message = self._status_message_for_job(job_id, outcome.job)
        self.refresh_jobs(update_label=False)
        self.select_job(job_id)
        self.labelStatus.setText(message)
        if outcome.kind == "collected":
            self._open_results_tab()

    def _open_results_tab(self) -> None:
        """取込完了後に Results タブへ遷移し再読込する (#1560)。"""
        self.open_results_requested.emit()
        window = self.window()
        tab_widget = getattr(window, "tabWidgetMainMode", None)
        tab_results = getattr(window, "tabResults", None)
        if tab_widget is not None and tab_results is not None:
            tab_widget.setCurrentWidget(tab_results)
        elif hasattr(window, "_switch_top_nav"):
            window._switch_top_nav("tabResults")
        results_tab = getattr(window, "results_tab", None) or tab_results
        refresh_fn = getattr(results_tab, "refresh", None)
        if callable(refresh_fn):
            refresh_fn()

    @Slot(int, object)
    def _on_collect_failed(self, job_id: int, error: Exception) -> None:
        """結果回収失敗: 業務エラーは WARNING、想定外は _handle_action_error (#1158)。"""
        if self._bulk_owns(job_id):
            # 一括中はモーダルを出さず、終了時に失敗一覧として 1 回だけ示す (#1735)
            if isinstance(error, ProviderBatchError):
                logger.warning(f"バッチAPI status check failed (job {job_id}): {error}")
            else:
                logger.opt(exception=error).error(f"バッチAPI refresh failed (job {job_id}): {error}")
            self._record_bulk_failure(
                job_id, str(error), unexpected=not isinstance(error, ProviderBatchError)
            )
            return
        if isinstance(error, ProviderBatchError):
            # #1150: 想定内の業務エラーでも事後診断できるよう WARNING で記録する
            # (従来はダイアログ + labelStatus のみでログ痕跡ゼロだった)。
            logger.warning(f"バッチAPI status check failed (job {job_id}): {error}")
            # #1739: 失敗で状態が変わる (結果ファイル削除済み → 回収不能) ため台帳を再描画する
            self.refresh_jobs(update_label=False)
            show_warning(self, "バッチAPI", str(error))
            self.labelStatus.setText(str(error))
        else:
            self._handle_action_error("refresh", error)

    @Slot(int)
    def cancel_job(self, job_id: int) -> None:
        """確認ダイアログ後にジョブのキャンセルを非同期要求する (#1546)。"""
        if self._workflow_service is None:
            return
        if job_id in self._canceling_job_ids:
            return
        reply = QMessageBox.question(
            self,
            "バッチジョブのキャンセル確認",
            f"バッチAPIジョブ {job_id} をキャンセルしますか?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return
        self._start_cancel_worker(job_id)

    def _start_cancel_worker(self, job_id: int) -> None:
        """キャンセル要求を専用 QThread で実行する (#1546, ADR 0044)。"""
        self._canceling_job_ids.add(job_id)
        self.labelStatus.setText(f"バッチAPIジョブ {job_id} をキャンセル中…")
        card = self._cards.get(job_id)
        if card is not None and card.cancel_button is not None:
            card.cancel_button.setEnabled(False)

        thread = QThread()
        worker = ProviderBatchCancelWorker(self._workflow_service, job_id)
        worker.moveToThread(thread)
        runner = (thread, worker)
        _ACTIVE_CANCEL_RUNNERS.add(runner)
        self._cancel_runners[job_id] = runner

        thread.started.connect(worker.run)
        worker.succeeded.connect(self._on_cancel_succeeded)
        worker.failed.connect(self._on_cancel_failed)
        worker.finished.connect(thread.quit)
        thread.finished.connect(lambda: self._on_cancel_thread_finished(job_id, runner))
        thread.finished.connect(thread.deleteLater)

        thread.start()

    def _on_cancel_thread_finished(
        self, job_id: int, runner: tuple[QThread, ProviderBatchCancelWorker]
    ) -> None:
        """cancel worker thread 終了時に再入ガードと GC 保護を解除する (#1546)。"""
        self._canceling_job_ids.discard(job_id)
        self._cancel_runners.pop(job_id, None)
        _ACTIVE_CANCEL_RUNNERS.discard(runner)

    @Slot(int, object)
    def _on_cancel_succeeded(self, job_id: int, _job: object) -> None:
        """キャンセル要求成功: 台帳を再描画しステータス文言を表示する (#1546)。"""
        self.refresh_jobs(update_label=False)
        self.select_job(job_id)
        self.labelStatus.setText(f"バッチAPIジョブ {job_id} のキャンセルを要求しました")

    @Slot(int, object)
    def _on_cancel_failed(self, job_id: int, error: Exception) -> None:
        """キャンセル要求失敗: 業務エラーは WARNING、想定外は _handle_action_error (#1546)。"""
        card = self._cards.get(job_id)
        if card is not None and card.cancel_button is not None:
            card.cancel_button.setEnabled(True)
        if isinstance(error, ProviderBatchError):
            logger.warning(f"バッチAPI cancel failed (job {job_id}): {error}")
            show_warning(self, "バッチAPI", str(error))
            self.labelStatus.setText(str(error))
        else:
            self._handle_action_error("cancel", error)

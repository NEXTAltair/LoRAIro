"""MainWindow タブ統合テスト

Phase 2.5で導入されたトップレベルタブ機能の統合テスト。
MainWindow初期化、タブ切り替え、ウィジェット統合を検証。
"""

import gc
from unittest.mock import Mock

import pytest
import shiboken6
from PySide6.QtCore import QCoreApplication, QEvent, QObject
from PySide6.QtWidgets import QTabWidget, QWidget

from lorairo.gui.widgets.errors_triage_widget import ErrorsTriageWidget
from lorairo.gui.window.main_window import MainWindow


@pytest.fixture
def main_window_with_tabs(qapp, monkeypatch):
    """タブ統合済みMainWindowフィクスチャ"""
    # QMessageBox.criticalをモック（初期化エラーダイアログ抑制）
    monkeypatch.setattr("PySide6.QtWidgets.QMessageBox.critical", lambda *args: None)
    # コピー可能ダイアログのヘルパー (message_box) 経由の critical も抑止する (#1160)。
    monkeypatch.setattr("lorairo.gui.message_box.build_message_box", lambda *a, **k: Mock())

    window = _create_main_window()
    yield window
    _dispose_main_window(window)


def _create_main_window() -> MainWindow:
    """前のテストが残した Qt オブジェクトをメインスレッドで回収してから MainWindow を作る。

    親を持たない WorkerManager / 状態マネージャ / QTimer などは、MainWindow を破棄しても
    循環参照に残り、次に GC を走らせたスレッドで C++ デストラクタが実行される。
    MainWindow は構築中に SearchFacetsWorker を起動するため、その worker スレッド上で
    回収されると、GIL を握って Qt オブジェクトを生成中のメインスレッドと
    GIL × signalSlotLock のデッドロックになる (#1657)。worker を起動する前に回収しきる。
    fixture の teardown 中は pytest が fixture の値を参照しているため、回収はここで行う。
    """
    gc.collect()
    return MainWindow()


def _dispose_main_window(window: MainWindow) -> None:
    window.close()
    # close() だけでは C++ 側の MainWindow がモジュール終端の gc まで残り、テストごとに
    # 約 15 MB ずつ RSS が積み上がる。メインスレッドでその場で破棄する。
    window.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def _live_qobjects_in_cyclic_garbage() -> list[str]:
    """循環ゴミのうち、C++ 実体が生きている QObject の型名を返す (回収はしない)。"""
    gc.set_debug(gc.DEBUG_SAVEALL)
    try:
        gc.collect()
        return sorted(
            type(obj).__name__ for obj in gc.garbage if isinstance(obj, QObject) and shiboken6.isValid(obj)
        )
    finally:
        gc.set_debug(0)
        gc.garbage.clear()


def test_previous_window_qobjects_are_collected_before_next_window(qapp, monkeypatch):
    """次の MainWindow を作る時点で、前の MainWindow の Qt オブジェクトが循環ゴミに残らない (#1657)"""
    monkeypatch.setattr("PySide6.QtWidgets.QMessageBox.critical", lambda *args: None)
    monkeypatch.setattr("lorairo.gui.message_box.build_message_box", lambda *a, **k: Mock())
    previous = _create_main_window()
    _dispose_main_window(previous)
    del previous

    current = _create_main_window()
    try:
        assert _live_qobjects_in_cyclic_garbage() == []
    finally:
        _dispose_main_window(current)


def test_project_switch_collects_previous_window_qobjects_on_gui_thread(qapp, monkeypatch):
    """プロジェクト切替で作り直した後、旧 MainWindow の Qt オブジェクトが循環ゴミに残らない (#1677)

    旧ウィンドウの親を持たない WorkerManager / 状態マネージャなどが循環ゴミに残ると、
    次に GC を走らせた worker スレッドで ~QObject が実行され、GIL × signalSlotLock の
    デッドロックになり得る (#1657)。切替経路は GUI スレッドで回収しきる。
    """
    from lorairo.gui.window import main_window as main_window_module

    monkeypatch.setattr("PySide6.QtWidgets.QMessageBox.critical", lambda *args: None)
    monkeypatch.setattr("lorairo.gui.message_box.build_message_box", lambda *a, **k: Mock())
    # タグ DB の背景準備 (HF Hub 確認を伴う) はこのテストの対象外
    monkeypatch.setattr(MainWindow, "start_tag_db_warmup", lambda self: None)

    previous = _create_main_window()
    main_window_module._PROJECT_SWITCH_WINDOWS.append(previous)
    current = MainWindow._replace_with_project_window(previous)
    del previous
    try:
        # 旧ウィンドウの deleteLater と、その後に予約される GUI スレッドでの回収を処理する
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        for _ in range(3):
            qapp.processEvents()
        assert _live_qobjects_in_cyclic_garbage() == []
    finally:
        if current in main_window_module._PROJECT_SWITCH_WINDOWS:
            main_window_module._PROJECT_SWITCH_WINDOWS.remove(current)
        _dispose_main_window(current)


class TestMainWindowTabInitialization:
    """MainWindowタブ初期化テスト"""

    def test_tabwidgetmainmode_created(self, main_window_with_tabs):
        """tabWidgetMainModeが作成される"""
        assert hasattr(main_window_with_tabs, "tabWidgetMainMode")
        assert main_window_with_tabs.tabWidgetMainMode is not None
        assert isinstance(main_window_with_tabs.tabWidgetMainMode, QTabWidget)

    def test_six_tabs_created(self, main_window_with_tabs):
        """6 つのタブ（検索/アノテーション/データセット/エクスポート/マップ/CLI）が作成される (#1683)

        ジョブ / 結果 / エラータブは廃止し (#1682)、データセットの版管理をメインタブへ昇格した (#1683)。
        """
        tab_widget = main_window_with_tabs.tabWidgetMainMode
        assert tab_widget.count() == 6
        assert [tab_widget.tabText(i) for i in range(tab_widget.count())] == [
            "検索",
            "アノテーション",
            "データセット",
            "エクスポート",
            "マップ",
            "CLI",
        ]

    def test_removed_tabs_are_gone(self, main_window_with_tabs):
        """ジョブ / 結果 / エラータブのコンテナは存在しない (#1682)"""
        window = main_window_with_tabs
        for name in ("tabResults", "tabErrors", "jobs_tab", "results_tab", "errors_tab"):
            assert not hasattr(window, name)
        tab_widget = window.tabWidgetMainMode
        names = [tab_widget.widget(i).objectName() for i in range(tab_widget.count())]
        assert "tabResults" not in names
        assert "tabErrors" not in names

    def test_tab_order(self, main_window_with_tabs):
        """タブ順序: 検索 → アノテーション → データセット → エクスポート → マップ → CLI"""
        window = main_window_with_tabs
        tab_widget = window.tabWidgetMainMode
        assert tab_widget.widget(0) is window.tabWorkspace
        assert tab_widget.widget(1) is window.tabBatchTag
        assert tab_widget.widget(2) is window.dataset_tab
        assert tab_widget.widget(3) is window.tabExport
        assert tab_widget.widget(4) is window.tabMap
        assert tab_widget.widget(5) is window.cli_tab

    def test_dataset_tab_embeds_version_panel(self, main_window_with_tabs):
        """データセットタブが DatasetTabWidget で常設され、版の一覧・操作パネルを内包する (#1683)"""
        from lorairo.gui.tab.dataset_tab import DatasetTabWidget
        from lorairo.gui.widgets.kohya_version_panel import KohyaVersionPanel

        window = main_window_with_tabs
        dataset_tab = window.tabWidgetMainMode.widget(2)
        assert isinstance(dataset_tab, DatasetTabWidget)
        assert dataset_tab.objectName() == "tabDataset"
        assert window.dataset_tab is dataset_tab
        assert isinstance(dataset_tab.version_panel, KohyaVersionPanel)

    def test_export_tab_button_switches_to_dataset_tab(self, main_window_with_tabs):
        """エクスポートタブの「データセットの版を管理…」でデータセットタブへ切り替わる (#1683)"""
        window = main_window_with_tabs
        window.tabWidgetMainMode.setCurrentWidget(window.tabExport)

        window.export_tab._kohya_export_button.click()

        assert window.tabWidgetMainMode.currentWidget() is window.dataset_tab

    def test_dataset_tab_build_request_opens_search_tab_dialog(self, main_window_with_tabs, monkeypatch):
        """「+ 新しい版を作成…」は検索タブの選択画像で版の作成ダイアログを開き、作成後に一覧を読み直す"""
        window = main_window_with_tabs
        dialog = Mock()
        monkeypatch.setattr(window.search_tab, "create_version_build_dialog", lambda: dialog)

        window.dataset_tab.build_version_button.click()

        dialog.version_built.connect.assert_called_once_with(window.dataset_tab.refresh)
        dialog.exec.assert_called_once_with()

    def test_dataset_tab_build_request_without_selection_shows_status(
        self, main_window_with_tabs, monkeypatch
    ):
        """画像が選ばれていなければダイアログを開かず、ステータスバーで案内する (#1683)"""
        window = main_window_with_tabs
        monkeypatch.setattr(window.search_tab, "create_version_build_dialog", lambda: None)

        window.dataset_tab.build_version_button.click()

        assert "検索タブで選んで" in window.statusBar().currentMessage()

    def test_dataset_tab_tags_mutated_refreshes_export_tab(self, main_window_with_tabs, monkeypatch):
        """データセットタブのタグ反映・取り消しでエクスポートタブを読み直す (#1490 → #1683)"""
        window = main_window_with_tabs
        calls: list[bool] = []
        # 接続済みの bound method の中から呼ばれる処理を差し替えて、呼ばれたことを見る
        monkeypatch.setattr(
            window.export_tab, "_invalidate_staged_metadata_cache", lambda: calls.append(True)
        )
        monkeypatch.setattr(window.export_tab, "_image_ids", [1])
        monkeypatch.setattr(window.export_tab, "_ensure_staged_metadata_cached", lambda _ids: None)
        monkeypatch.setattr(window.export_tab, "_on_filter_tag_changed", lambda _tag: None)
        monkeypatch.setattr(window.export_tab, "_aggregation_service", None)
        monkeypatch.setattr(window.export_tab, "_dataset_state_manager", None)

        window.dataset_tab.tags_mutated.emit()

        assert calls == [True]

    def test_error_list_dialog_embeds_triage_widget(self, main_window_with_tabs):
        """エラー一覧はモードレスダイアログで ErrorsTriageWidget を内包する (#871, #1682)"""
        from lorairo.gui.widgets.error_list_dialog import ErrorListDialog

        dialog = main_window_with_tabs.error_list_dialog
        assert isinstance(dialog, ErrorListDialog)
        assert dialog.parent() is main_window_with_tabs
        assert not dialog.isModal()
        viewer = dialog.findChild(ErrorsTriageWidget)
        assert viewer is not None
        assert dialog.panel.triage_widget is viewer

    def test_export_tab_embeds_three_pane_panel(self, main_window_with_tabs):
        """エクスポートタブが ExportTabWidget で常設され 3ペイン + ExportOverlayBar を内包する (#949)"""
        from lorairo.gui.tab.export_tab import ExportTabWidget
        from lorairo.gui.widgets.export_overlay_bar import ExportOverlayBar
        from lorairo.gui.widgets.staging_tag_panel import StagingTagPanel

        export_container = main_window_with_tabs.tabWidgetMainMode.widget(3)
        assert export_container.objectName() == "tabExport"
        export_tab = main_window_with_tabs.export_tab
        assert isinstance(export_tab, ExportTabWidget)
        assert isinstance(export_tab.staging_tag_panel, StagingTagPanel)
        assert isinstance(export_tab.overlay_bar, ExportOverlayBar)
        assert export_tab.main_splitter.count() == 3

    def test_cli_tab_embeds_reference_widget(self, main_window_with_tabs):
        """CLI タブが CliTabWidget で常設され、CliReferenceWidget を内包する (Frame 8, #873)"""
        from lorairo.gui.tab.cli_tab import CliTabWidget
        from lorairo.gui.widgets.cli_reference_widget import CliReferenceWidget

        window = main_window_with_tabs
        tab_widget = window.tabWidgetMainMode
        cli_tab = tab_widget.widget(5)
        assert isinstance(cli_tab, CliTabWidget)
        assert window.cli_tab is cli_tab
        assert isinstance(cli_tab.reference, CliReferenceWidget)
        # コンテンツは初回表示まで遅延生成される
        assert cli_tab.reference.content_loaded is False

    def test_pipeline_panel_embedded_in_annotation_group(self, main_window_with_tabs):
        """アノテーショングループにパイプライン構成ビューが常設される (#868 で AnnotateTab へ移送)"""
        annotate_tab = main_window_with_tabs.annotate_tab
        assert annotate_tab is not None
        assert annotate_tab.pipeline_stage_table is not None
        assert annotate_tab.inference_ledger_widget is not None
        assert annotate_tab.pipeline_stage_table.parent() is annotate_tab.groupBoxAnnotation
        assert annotate_tab.inference_ledger_widget.parent() is annotate_tab.groupBoxAnnotation

    def test_errors_resolve_marks_resolved(self, main_window_with_tabs):
        """resolve_requested シグナルで mark_errors_resolved_batch が呼ばれる"""
        window = main_window_with_tabs
        mark = Mock(return_value=(True, 1))
        window.db_manager.mark_errors_resolved_batch = mark
        window.error_list_dialog.panel.triage_widget.resolve_requested.emit(7)
        mark.assert_called_once_with([7])

    def test_errors_resolve_group_marks_all(self, main_window_with_tabs):
        """resolve_group_requested シグナルで複数 error_id が一括解決される"""
        window = main_window_with_tabs
        mark = Mock(return_value=(True, 3))
        window.db_manager.mark_errors_resolved_batch = mark
        window.error_list_dialog.panel.triage_widget.resolve_group_requested.emit([1, 2, 3])
        mark.assert_called_once_with([1, 2, 3])

    def test_errors_resolve_updates_status_bar_badge(self, main_window_with_tabs):
        """エラー一覧で resolve するとステータスバーのエラーバッジを再計算する"""
        window = main_window_with_tabs
        window.db_manager.mark_errors_resolved_batch = Mock(return_value=(True, 1))
        window.error_notification_widget.update_error_count = Mock()
        window.error_list_dialog.panel.triage_widget.resolve_requested.emit(7)
        window.error_notification_widget.update_error_count.assert_called_once_with()

    def test_error_notification_click_opens_error_list_dialog(self, main_window_with_tabs):
        """エラー通知バッジのクリックでエラー一覧ダイアログを開く (タブは移動しない, #1682)"""
        window = main_window_with_tabs
        current_index = window.tabWidgetMainMode.currentIndex()
        window.error_notification_widget.clicked.emit()
        assert window.error_list_dialog.isVisible()
        assert window.tabWidgetMainMode.currentIndex() == current_index
        window.error_list_dialog.close()

    def test_export_tab_button_opens_annotation_review_dialog(self, main_window_with_tabs):
        """エクスポートタブの「アノテーション点検…」で点検ダイアログを開く (旧結果タブから移設, #1682)"""
        from PySide6.QtWidgets import QPushButton

        from lorairo.gui.widgets.annotation_review_batch_widget import AnnotationReviewBatchWidget
        from lorairo.gui.widgets.annotation_review_dialog import AnnotationReviewDialog

        window = main_window_with_tabs
        dialog = window.annotation_review_dialog
        assert isinstance(dialog, AnnotationReviewDialog)
        assert dialog.findChild(AnnotationReviewBatchWidget) is dialog.annotation_review_widget
        button = window.export_tab.findChild(QPushButton, "annotationReviewButton")
        assert button is not None
        button.click()
        assert dialog.isVisible()
        dialog.close()

    def test_workspace_tab_contains_splitter(self, main_window_with_tabs):
        """ワークスペースタブに 3 ペイン作業領域 splitter が含まれる (#869: SearchTab 所有)"""
        workspace_tab = main_window_with_tabs.tabWidgetMainMode.widget(0)
        assert workspace_tab is not None

        # 作業領域 splitter は SearchTabWidget が所有し、main_splitter プロパティで公開する
        splitter = main_window_with_tabs.search_tab.main_splitter
        assert splitter is not None

        # splitterの親を辿ってworkspace_tabに到達できる
        parent = splitter.parent()
        found = False
        while parent is not None:
            if parent == workspace_tab:
                found = True
                break
            parent = parent.parent()
        assert found, "splitterMainWorkArea should be a descendant of workspace tab"

    def test_batch_tag_tab_structure(self, main_window_with_tabs):
        """アノテーションタブが適切な構造を持つ"""
        batch_tag_tab = main_window_with_tabs.tabBatchTag
        assert batch_tag_tab is not None
        assert batch_tag_tab.objectName() == "tabBatchTag"

        # 操作パネルが存在
        operations_group = batch_tag_tab.findChild(object, "groupBoxBatchOperations")
        assert operations_group is not None

    def test_batch_jobs_panel_lives_in_run_details_dialog(self, main_window_with_tabs):
        """旧ジョブタブ (BatchJobsPanel) は「内訳」パネルに載る (#874, #1682)"""
        from lorairo.gui.widgets.annotation_run_details_dialog import AnnotationRunDetailsDialog

        window = main_window_with_tabs
        panel = window.batch_jobs_panel
        assert panel is not None
        # パネル本体は BatchJobsPanel、内部に ProviderBatchJobWidget を内包する
        assert panel.provider_batch_job_widget.objectName() == "providerBatchJobWidget"
        dialog = window.run_details_dialog
        assert isinstance(dialog, AnnotationRunDetailsDialog)
        assert dialog.isAncestorOf(panel)
        assert window.tabWidgetMainMode.indexOf(panel) < 0


class TestAnnotationRunStatusBar:
    """#1682: ステータスバーのアノテーション 1 行・中止・内訳の配線"""

    def test_details_entry_is_reachable_before_any_run(self, main_window_with_tabs):
        """#1682 Codex P1: 起動直後 (進捗受信前) でも「内訳」から Batch API ジョブ一覧を開ける。"""
        from lorairo.gui.widgets.annotation_run_status_widget import AnnotationRunStatusWidget

        window = main_window_with_tabs
        widget = window.progress_state_service.annotation_status_widget
        assert isinstance(widget, AnnotationRunStatusWidget)
        assert window.statusBar().isAncestorOf(widget)
        # 進捗の 1 行と「中止」は実行まで出さないが、「内訳」は常設する
        assert not widget.isHidden()
        assert not widget.details_button.isHidden()
        assert widget.progress_widget.isHidden()
        assert widget.cancel_button.isHidden()

        widget.details_button.click()
        assert window.run_details_dialog.isVisible()
        assert window.run_details_dialog.isAncestorOf(window.batch_jobs_panel)
        window.run_details_dialog.close()

    def test_progress_updates_line_and_details_panel(self, main_window_with_tabs):
        from lorairo.gui.workers.base import WorkerProgress
        from lorairo.services.annotation_progress import (
            AnnotationPhase,
            AnnotationProgress,
            ModelRunState,
            ModelRunStatus,
        )

        window = main_window_with_tabs
        progress = AnnotationProgress(
            AnnotationPhase.RUNNING,
            24,
            2,
            0.0,
            model_states=(
                ModelRunState("a", "wd-tagger", ModelRunStatus.COMPLETED),
                ModelRunState("b", "gemini", ModelRunStatus.RUNNING),
            ),
        )
        current_index = window.tabWidgetMainMode.currentIndex()

        window.worker_service.worker_progress_updated.emit(
            "annotation_1", WorkerProgress(0, "", annotation_progress=progress)
        )

        widget = window.progress_state_service.annotation_status_widget
        assert not widget.isHidden()
        assert widget.progress_widget.phase_label.text() == "アノテーション実行中: モデル 2 / 2 (gemini)"
        assert widget.progress_widget.progress_bar.value() == 1
        assert window.run_details_dialog.table_models.rowCount() == 2
        # 実行中の表示でタブは移動しない
        assert window.tabWidgetMainMode.currentIndex() == current_index

    def test_cancel_button_routes_to_worker_service(self, main_window_with_tabs):
        from lorairo.gui.workers.base import WorkerProgress
        from lorairo.services.annotation_progress import AnnotationPhase, AnnotationProgress

        window = main_window_with_tabs
        cancel_mock = Mock(return_value=True)
        window.worker_service.cancel_job = cancel_mock
        progress = AnnotationProgress(AnnotationPhase.RUNNING, 3, 1, 0.0)
        window.worker_service.worker_progress_updated.emit(
            "annotation_cancel", WorkerProgress(0, "", annotation_progress=progress)
        )

        window.progress_state_service.annotation_status_widget.cancel_button.click()

        cancel_mock.assert_called_once_with("annotation_cancel")
        assert "中止" in window.statusBar().currentMessage()

    def test_details_button_opens_run_details_dialog(self, main_window_with_tabs):
        window = main_window_with_tabs
        window.progress_state_service.annotation_status_widget.details_button.click()
        assert window.run_details_dialog.isVisible()
        window.run_details_dialog.close()

    def test_details_panel_opens_error_list(self, main_window_with_tabs):
        window = main_window_with_tabs
        window.run_details_dialog.button_open_errors.click()
        assert window.error_list_dialog.isVisible()
        window.error_list_dialog.close()


class TestBatchJobsPanelSyncLedgerWiring:
    """ADR 0066: Batch API ジョブパネル (旧ジョブタブ) と WorkerService 同期ジョブ台帳の配線テスト"""

    def test_job_ledger_changed_refreshes_sync_jobs_table(self, main_window_with_tabs):
        """job_ledger_changed シグナルで同期ジョブテーブルが更新される"""
        window = main_window_with_tabs
        table = window.batch_jobs_panel.provider_batch_job_widget.get_sync_jobs_widget().tableSyncJobs
        assert table.rowCount() == 0

        window.worker_service.job_ledger.register("annotation_wiring", "annotation", "アノテーション処理")
        window.worker_service.job_ledger_changed.emit()

        assert table.rowCount() == 1
        assert table.item(0, 1).text() == "アノテーション処理"
        # 状態 (col2) は DS chip 文法で cellWidget 化 (Issue #790)
        assert table.cellWidget(0, 2).text() == "実行中"

    def test_sync_job_cancel_routes_to_worker_service(self, main_window_with_tabs):
        """同期ジョブ行のキャンセル要求が WorkerService.cancel_job へ委譲される (ADR 0066 §4)"""
        window = main_window_with_tabs
        cancel_mock = Mock(return_value=True)
        window.worker_service.cancel_job = cancel_mock

        window.batch_jobs_panel.provider_batch_job_widget.sync_job_cancel_requested.emit("annotation_busy")

        cancel_mock.assert_called_once_with("annotation_busy")
        assert "annotation_busy" in window.statusBar().currentMessage()

    def test_sync_job_started_shows_statusbar_notification(self, main_window_with_tabs):
        """同期ジョブ開始時は statusbar 通知のみ (自動タブ遷移はしない、ADR 0066 §4 / #1682)"""
        window = main_window_with_tabs
        current_index = window.tabWidgetMainMode.currentIndex()

        window.worker_service.enhanced_annotation_started.emit("annotation_started")

        assert "内訳" in window.statusBar().currentMessage()
        assert window.tabWidgetMainMode.currentIndex() == current_index


class TestTabSwitching:
    """タブ切り替えテスト"""

    def test_default_tab_is_workspace(self, main_window_with_tabs):
        """デフォルトで表示されるタブはワークスペース"""
        tab_widget = main_window_with_tabs.tabWidgetMainMode
        assert tab_widget.currentIndex() == 0

    def test_can_switch_to_batch_tag_tab(self, main_window_with_tabs, qtbot):
        """アノテーションタブに切り替えられる"""
        window = main_window_with_tabs
        tab_widget = window.tabWidgetMainMode

        # アノテーションタブに切り替え
        tab_widget.setCurrentWidget(window.tabBatchTag)

        # イベント処理を待つ
        qtbot.wait(10)

        assert tab_widget.currentWidget() is window.tabBatchTag

    def test_can_switch_back_to_workspace(self, main_window_with_tabs, qtbot):
        """検索（ワークスペース）タブに戻せる"""
        window = main_window_with_tabs
        tab_widget = window.tabWidgetMainMode

        # アノテーションタブに切り替え
        tab_widget.setCurrentWidget(window.tabBatchTag)
        qtbot.wait(10)

        # 検索タブに戻す
        tab_widget.setCurrentWidget(window.tabWorkspace)
        qtbot.wait(10)

        assert tab_widget.currentWidget() is window.tabWorkspace

    def test_provider_batch_is_monitor_only(self, main_window_with_tabs):
        """Batch API ジョブパネルは監視専用で、作成入口 (ステージング / モデルピッカー) を持たない (ADR 0076 §3)。"""
        provider_widget = main_window_with_tabs.batch_jobs_panel.provider_batch_job_widget

        assert not hasattr(provider_widget, "get_staging_widget")
        assert not hasattr(provider_widget, "get_model_selection_widget")
        assert not hasattr(provider_widget, "buttonSubmit")

    def test_navigate_menu_actions_for_all_tabs(self, main_window_with_tabs):
        """「移動」メニューに Ctrl+1〜N 付きアクションがタブ数分登録される"""
        window = main_window_with_tabs
        sequences = {a.shortcut().toString() for a in window.menuNavigate.actions()}
        expected = {f"Ctrl+{i + 1}" for i in range(window.tabWidgetMainMode.count())}
        assert expected.issubset(sequences)

    def test_navigate_menu_action_switches_tab(self, main_window_with_tabs):
        """移動メニューのアクション発火でメインタブが切り替わる (#1683: Ctrl+1..6 = 表示順)。"""
        window = main_window_with_tabs
        tab_widget = window.tabWidgetMainMode
        action_by_seq = {a.shortcut().toString(): a for a in window.menuNavigate.actions()}

        expected = {
            "Ctrl+1": window.tabWorkspace,
            "Ctrl+2": window.tabBatchTag,
            "Ctrl+3": window.dataset_tab,
            "Ctrl+4": window.tabExport,
            "Ctrl+5": window.tabMap,
            "Ctrl+6": window.cli_tab,
        }
        for sequence, tab in expected.items():
            action_by_seq[sequence].trigger()
            assert tab_widget.currentWidget() is tab


class TestBatchTagWidgetIntegration:
    """BatchTagAddWidget統合テスト"""

    def test_stage_toolbar_button_treats_clicked_bool_as_selection_request(
        self, main_window_with_tabs, monkeypatch, qtbot
    ):
        """ツールバーボタンは clicked(bool) を通常選択要求としてステージングへ送る。"""
        main_window_with_tabs.dataset_state_manager.set_selected_images([101, 102])
        add_to_staging = Mock()
        # #868: ステージング導線は AnnotateTabWidget へ委譲される
        monkeypatch.setattr(main_window_with_tabs.annotate_tab, "add_image_ids_to_staging", add_to_staging)
        information = Mock()
        monkeypatch.setattr("lorairo.gui.window.main_window.show_information", information)

        # #869: ステージング導線ボタンは SearchTabWidget が所有する
        main_window_with_tabs.search_tab.pushButtonStageToBatchTag.click()
        qtbot.wait(10)

        add_to_staging.assert_called_once_with([101, 102])
        information.assert_not_called()
        # #1059: ステージング追加でアノテーションタブへ強制遷移しない (検索タブに留まる)
        assert (
            main_window_with_tabs.tabWidgetMainMode.currentWidget() is not main_window_with_tabs.tabBatchTag
        )

    def test_batchtagaddwidget_in_batch_tag_tab(self, main_window_with_tabs):
        """BatchTagAddWidgetがアノテーションタブ内に配置されている"""
        batch_tag_tab = main_window_with_tabs.tabBatchTag
        batch_tag_widget = main_window_with_tabs.annotate_tab.batch_tag_add_widget

        # BatchTagAddWidgetの親を辿ってbatch_tag_tabに到達できる
        parent = batch_tag_widget.parent()
        found = False
        while parent is not None:
            if parent == batch_tag_tab:
                found = True
                break
            parent = parent.parent()
        assert found, "BatchTagAddWidget should be a descendant of batch tag tab"

    def test_batchtagaddwidget_placeholder_replaced(self, main_window_with_tabs):
        """BatchTagAddWidgetプレースホルダーが置換されている"""
        # プレースホルダーは deleteLater() で非同期削除されるため、
        # 置換後のウィジェットが正しく配置されていることを検証
        annotate_tab = main_window_with_tabs.annotate_tab
        batch_tag_widget = annotate_tab.batch_tag_add_widget
        assert batch_tag_widget is not None
        assert batch_tag_widget.objectName() == "batchTagAddWidget"

        # BatchTagAddWidgetがスプリッター内に正しく配置されている (#868: AnnotateTab が所有)
        splitter = annotate_tab.splitterBatchTagMain
        if splitter:
            found_in_splitter = False
            for i in range(splitter.count()):
                if splitter.widget(i) == batch_tag_widget:
                    found_in_splitter = True
                    break
            assert found_in_splitter, "BatchTagAddWidget should be in splitter"


class TestAnnotationDataDisplayWidget:
    """AnnotationDataDisplayWidget 除去の回帰テスト (#850)。

    バッチタグタブの常設アノテーション詳細表示 (batchTagAnnotationDisplay) は
    #850 で AnnotateTab から除去された。MainWindow / AnnotateTabWidget の
    どちらにも残存しないことを確認する。
    """

    def test_annotation_display_removed_from_main_window(self, main_window_with_tabs):
        """MainWindow は batchTagAnnotationDisplay 属性を持たない (#850)"""
        assert not hasattr(main_window_with_tabs, "batchTagAnnotationDisplay")

    def test_annotation_display_removed_from_annotate_tab(self, main_window_with_tabs):
        """アノテーションタブ配下に batchTagAnnotationDisplay が残っていない (#850)"""
        annotate_tab = main_window_with_tabs.annotate_tab
        assert annotate_tab is not None
        assert annotate_tab.findChild(QWidget, "batchTagAnnotationDisplay") is None

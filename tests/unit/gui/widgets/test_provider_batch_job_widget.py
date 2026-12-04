"""ProviderBatchJobWidget tests (ADR 0076 §3 — 監視専用台帳 / Issue #1103 — 追跡カード).

作成入口 (ステージング + モデルピッカー + Submit) は Annotate の dispatch 射影へ移したため
(ADR 0076)、本 widget は Provider Batch ジョブの監視・lifecycle / 復旧操作のみを持つ。
Issue #1103 でフラットテーブルを追跡カード (ProviderBatchJobCard) に置き換えた。
本テストは監視台帳としての振る舞い (カード台帳 / 状態確認 / キャンセル / fetch+import 連鎖 /
展開詳細 / empty state / 同期ジョブ台帳) と、作成入口が存在しないことを検証する。
"""

from __future__ import annotations

import threading
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QLabel

import lorairo.gui.widgets.provider_batch_job_widget as widget_module
from lorairo.gui.widgets.provider_batch_job_card import (
    ProviderBatchJobCard,
    derive_view_state,
)
from lorairo.gui.widgets.provider_batch_job_widget import ProviderBatchJobWidget


def _job(**overrides):
    values = {
        "id": 42,
        "provider": "openai",
        "provider_job_id": "batch_42",
        "status": "submitted",
        "provider_status": "validating",
        "endpoint": "/v1/chat/completions",
        "model_id": 7,
        "request_count": 2,
        "succeeded_count": 0,
        "failed_count": 1,
        "canceled_count": 0,
        "expired_count": 0,
        "submitted_at": datetime(2026, 1, 1, tzinfo=UTC),
        "completed_at": None,
        "canceled_at": None,
        "expires_at": None,
        "imported_at": None,
        "created_at": datetime(2026, 1, 1, tzinfo=UTC),
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _item(**overrides):
    values = {
        "custom_id": "img-1",
        "image_id": 1,
        "status": "failed",
        "error_type": "provider_error",
        "error_message": "bad request",
    }
    values.update(overrides)
    return SimpleNamespace(**values)


@pytest.fixture
def widget(qtbot):
    provider_widget = ProviderBatchJobWidget()
    qtbot.addWidget(provider_widget)
    return provider_widget


@pytest.fixture
def dependencies():
    """監視台帳が使う workflow_service / repository の最小モック。"""
    workflow = MagicMock()
    repository = MagicMock()

    repository.list_provider_batch_jobs.return_value = [_job()]
    repository.get_provider_batch_job.return_value = _job()
    repository.list_provider_batch_items.return_value = [_item()]
    workflow.refresh.return_value = _job()
    workflow.fetch_results.return_value = SimpleNamespace(items=(_item(),))
    workflow.import_results.return_value = SimpleNamespace(
        imported_count=1,
        skipped_count=0,
        error_count=0,
        total_count=1,
    )
    return workflow, repository


def _card(widget, job_id: int = 42) -> ProviderBatchJobCard:
    card = widget.cards().get(job_id)
    assert card is not None, f"card for job {job_id} not found"
    return card


def _wait_collect(widget, qtbot, job_id: int = 42, timeout: int = 5000) -> None:
    """#1158: check_job_status を起動し、結果回収 worker の完了まで待つ。

    worker 化で refresh→fetch→import は QThread で非同期実行される。保存済みの
    即答パス (worker 未起動) はそのまま同期完了するため、``_collecting_job_ids`` が
    空になるまで待てば両パスとも決着する。
    """
    widget.check_job_status(job_id)
    qtbot.waitUntil(lambda: job_id not in widget._collecting_job_ids, timeout=timeout)


class _BlockingWorkflow:
    """worker の refresh を Event で保留し、in-flight 状態を決定的にする (#1158 Codex P2)。

    モック workflow は worker が即完走して finished を emit するため、in-flight 状態を
    そのまま assert するとレースする。refresh を release されるまで block させることで、
    「worker 実行中」の assert を確実に成立させる。
    """

    def __init__(self, base: MagicMock) -> None:
        self._base = base
        self.release = threading.Event()
        self.refresh_started = threading.Event()

    def refresh(self, job_id: int):
        self.refresh_started.set()
        # release されるまで worker スレッドを保留 (in-flight を確定させる)
        self.release.wait(5)
        return self._base.refresh(job_id)

    def fetch_results(self, *args, **kwargs):
        return self._base.fetch_results(*args, **kwargs)

    def import_results(self, *args, **kwargs):
        return self._base.import_results(*args, **kwargs)


# === 監視台帳の基本 UI (Issue #1103 — カード台帳) ===


@pytest.mark.unit
@pytest.mark.gui
def test_initial_ui_is_card_ledger_without_flat_table(widget):
    """フラットテーブル UI が撤去され、カード台帳 + empty state で初期化される。"""
    assert not hasattr(widget, "tableJobs")
    assert not hasattr(widget, "tableItems")
    assert not hasattr(widget, "textEditJobDetail")
    assert not hasattr(widget, "comboBoxItemStatus")
    assert not hasattr(widget, "buttonRefreshStatus")
    assert not hasattr(widget, "buttonCancel")
    assert widget.cards() == {}
    assert widget.emptyStateWidget is not None
    assert widget.labelStatus.text() == "Ready"


# === ADR 0076 §3: 作成入口 (ステージング / モデルピッカー / Submit) が無いこと ===


@pytest.mark.unit
@pytest.mark.gui
def test_submit_authoring_controls_removed(widget):
    """作成入口の UI コントロールが撤去されていること (ADR 0076 §3)。"""
    assert not hasattr(widget, "buttonSubmit")
    assert not hasattr(widget, "stagingWidget")
    assert not hasattr(widget, "buttonAddSelected")
    assert not hasattr(widget, "comboBoxTaskType")
    assert not hasattr(widget, "labelTarget")
    assert not hasattr(widget, "lineEditPromptProfile")
    assert not hasattr(widget, "lineEditDescription")
    assert not hasattr(widget, "modelSelectionPlaceholder")


@pytest.mark.unit
@pytest.mark.gui
def test_monitor_only_intent_is_explicit_in_ui(widget):
    """監視専用であることが UI 上で明示されること (ADR 0076 §3 / Phase 4c)。"""
    hint_text = widget.labelMonitorOnlyHint.text()
    assert "監視専用" in hint_text
    # #1682: 作成導線は実在するボタン名 (アノテーションタブの「▶ Batch API 実行」) で案内する
    assert "アノテーションタブ" in hint_text
    assert "▶ Batch API 実行" in hint_text


@pytest.mark.unit
@pytest.mark.gui
def test_submit_authoring_methods_removed(widget):
    """作成入口のメソッド / 状態管理ハンドラが撤去されていること (ADR 0076 §3)。"""
    assert not hasattr(widget, "submit_job")
    assert not hasattr(widget, "get_staging_widget")
    assert not hasattr(widget, "get_model_selection_widget")
    assert not hasattr(widget, "set_staging_state_manager")
    assert not hasattr(widget, "set_dataset_state_manager")


@pytest.mark.unit
@pytest.mark.gui
def test_recovery_context_menu_removed(widget):
    """右クリック復旧メニューが撤去されていること (Issue #1103 — 右クリック隠蔽なし)。"""
    assert not hasattr(widget, "_action_fetch_results")
    assert not hasattr(widget, "_action_import_results")


@pytest.mark.unit
@pytest.mark.gui
def test_set_dependencies_builds_cards(widget, dependencies):
    """set_dependencies は workflow_service / repository のみでカード台帳を構築する。"""
    workflow, repository = dependencies

    widget.set_dependencies(workflow, repository)

    assert len(widget.cards()) == 1
    assert not widget.emptyStateWidget.isVisible()
    assert widget.labelJobCount.text() == "· 1"


@pytest.mark.unit
@pytest.mark.gui
def test_empty_state_shown_when_no_jobs(widget, dependencies, qtbot):
    """0 件のとき empty state を表示する (テーブルの空白では表現しない)。"""
    workflow, repository = dependencies
    repository.list_provider_batch_jobs.return_value = []

    widget.set_dependencies(workflow, repository)
    widget.show()
    qtbot.waitExposed(widget)

    assert widget.cards() == {}
    assert widget.emptyStateWidget.isVisible()
    assert widget.labelJobCount.text() == "· 0"


@pytest.mark.unit
@pytest.mark.gui
def test_list_failure_shows_error_banner_and_keeps_cards(widget, dependencies):
    """一覧取得失敗時はエラーバナーを出し、最終既知状態のカードを保持する。"""
    workflow, repository = dependencies
    widget.set_dependencies(workflow, repository)
    assert len(widget.cards()) == 1

    repository.list_provider_batch_jobs.side_effect = RuntimeError("network timeout")
    widget.refresh_jobs()

    assert len(widget.cards()) == 1  # 台帳保持
    assert not widget._error_banner.isHidden() or widget._error_banner.isVisibleTo(widget)
    assert "取得できません" in widget.labelStatus.text()


# === 追跡カードの表示状態 (Issue #1103 デザイン Frame B) ===


@pytest.mark.unit
@pytest.mark.gui
@pytest.mark.parametrize(
    ("job_kwargs", "expected"),
    [
        ({"status": "submitted"}, "active"),
        ({"status": "validating"}, "active"),
        ({"status": "running"}, "active"),
        ({"status": "canceling"}, "active"),
        ({"status": "completed"}, "collectable"),
        ({"status": "imported"}, "imported"),
        ({"status": "completed", "imported_at": datetime(2026, 1, 2, tzinfo=UTC)}, "imported"),
        ({"status": "failed"}, "failed"),
        ({"status": "canceled"}, "canceled"),
        ({"status": "expired"}, "expired"),
        ({"status": "unrecoverable", "provider_status": "completed"}, "unrecoverable"),
    ],
)
def test_derive_view_state(job_kwargs, expected):
    assert derive_view_state(_job(**job_kwargs)) == expected


@pytest.mark.unit
@pytest.mark.gui
def test_active_card_has_check_and_cancel_buttons(widget, dependencies):
    """進行中カードは「↻ 状態を確認」(primary) と「キャンセル」を footer に持つ。"""
    workflow, repository = dependencies
    widget.set_dependencies(workflow, repository)

    card = _card(widget)
    assert card.view_state == "active"
    assert card.check_button is not None
    assert card.check_button.text() == "↻ 状態を確認"
    assert card.cancel_button is not None
    assert card.cancel_button.isEnabled()


@pytest.mark.unit
@pytest.mark.gui
def test_collectable_card_has_collect_button_only(widget, dependencies):
    """完了・未回収カードは「↓ 結果を取得」のみ (キャンセル不可)。"""
    workflow, repository = dependencies
    repository.list_provider_batch_jobs.return_value = [
        _job(status="completed", provider_status="completed")
    ]
    widget.set_dependencies(workflow, repository)

    card = _card(widget)
    assert card.view_state == "collectable"
    assert card.check_button is not None
    assert card.check_button.text() == "↓ 結果を取得"
    assert card.cancel_button is None


@pytest.mark.unit
@pytest.mark.gui
@pytest.mark.parametrize("status", ["imported", "failed", "canceled", "expired", "unrecoverable"])
def test_terminal_cards_have_no_action_buttons(widget, dependencies, status):
    """terminal カード (取込済み/失敗/キャンセル/期限切れ) はアクションを持たない。"""
    workflow, repository = dependencies
    repository.list_provider_batch_jobs.return_value = [_job(status=status)]
    widget.set_dependencies(workflow, repository)

    card = _card(widget)
    assert card.check_button is None
    assert card.cancel_button is None


@pytest.mark.unit
@pytest.mark.gui
def test_card_shows_shortened_batch_id_and_request_count(widget, dependencies):
    """カードヘッダにジョブ ID 短縮表記と requests 数を表示する。"""
    workflow, repository = dependencies
    repository.list_provider_batch_jobs.return_value = [
        _job(provider_job_id="batch_68a41f0e2c9f2c", request_count=512)
    ]
    widget.set_dependencies(workflow, repository)

    card = _card(widget)
    labels = [w.text() for w in card.findChildren(QLabel)]
    assert any("batch_68a…9f2c" in text for text in labels)
    assert any("512 requests" in text for text in labels)
    batch_id_label = card.findChild(QLabel, "labelCardBatchId")
    assert batch_id_label is not None
    assert batch_id_label.toolTip() == "batch_68a41f0e2c9f2c"
    flags = batch_id_label.textInteractionFlags()
    assert flags & Qt.TextInteractionFlag.TextSelectableByMouse
    assert flags & Qt.TextInteractionFlag.TextSelectableByKeyboard


# === 状態確認 (refresh → fetch → import) ===


@pytest.mark.unit
@pytest.mark.gui
def test_check_status_for_incomplete_job_only_refreshes_status(widget, dependencies, qtbot):
    workflow, repository = dependencies
    widget.set_dependencies(workflow, repository)

    _wait_collect(widget, qtbot)

    workflow.refresh.assert_called_once_with(42)
    workflow.fetch_results.assert_not_called()
    workflow.import_results.assert_not_called()
    assert "検証中" in widget.labelStatus.text()


@pytest.mark.unit
@pytest.mark.gui
def test_check_status_via_card_button_click(widget, dependencies, qtbot):
    """カード footer の「↻ 状態を確認」クリックで状態確認が走る。"""
    workflow, repository = dependencies
    widget.set_dependencies(workflow, repository)

    card = _card(widget)
    assert card.check_button is not None
    card.check_button.click()
    # #1158: 「状態を確認」は worker 化されたため完了まで待つ (未完了ジョブは refresh のみ)
    qtbot.waitUntil(lambda: 42 not in widget._collecting_job_ids, timeout=5000)

    workflow.refresh.assert_called_once_with(42)


@pytest.mark.unit
@pytest.mark.gui
def test_check_status_for_completed_job_fetches_and_imports(widget, dependencies, qtbot):
    workflow, repository = dependencies
    workflow.refresh.return_value = _job(status="completed", provider_status="completed")
    fetch_result = SimpleNamespace(items=(_item(),))
    import_result = SimpleNamespace(imported_count=1, skipped_count=0, error_count=0, total_count=1)
    workflow.fetch_results.return_value = fetch_result
    workflow.import_results.return_value = import_result
    widget.set_dependencies(workflow, repository)

    _wait_collect(widget, qtbot)

    workflow.refresh.assert_called_once_with(42)
    workflow.fetch_results.assert_called_once_with(42)
    workflow.import_results.assert_called_once_with(42, fetch_result)
    assert "処理完了" in widget.labelStatus.text()
    assert "DB保存が完了" in widget.labelStatus.text()


def test_check_status_result_file_gone_is_handled_not_crash(widget, dependencies, qtbot):
    """#1152: 結果ファイル削除済み(404)→ProviderBatchError を widget が処理し未処理例外にしない。"""
    from lorairo.services.provider_batch_service import ProviderBatchError

    workflow, repository = dependencies
    workflow.refresh.return_value = _job(status="completed", provider_status="completed")
    workflow.fetch_results.side_effect = ProviderBatchError(
        "結果ファイルは provider 側で削除済みです（保存期限切れの可能性）。"
        "このジョブの結果は回収できません。再送は Annotate から行ってください。"
    )
    widget.set_dependencies(workflow, repository)

    # 未処理例外を出さず (catch されている)、専用メッセージ表示 + WARNING ログ (#1150)
    # #1158: worker 化で例外は failed シグナル経由。完了まで待って捕捉する。
    messages = _capture_warnings(lambda: _wait_collect(widget, qtbot))

    assert "削除済み" in widget.labelStatus.text()
    assert "回収できません" in widget.labelStatus.text()
    assert any("status check failed (job 42)" in m and "削除済み" in m for m in messages)


@pytest.mark.unit
@pytest.mark.gui
def test_check_status_result_file_gone_redraws_card_as_unrecoverable(widget, dependencies, qtbot):
    """#1739: 結果ファイル削除済みで失敗したら台帳を再描画し、カードを回収不能表示にする。"""
    from lorairo.services.provider_batch_service import ProviderBatchError

    workflow, repository = dependencies
    repository.list_provider_batch_jobs.return_value = [
        _job(status="completed", provider_status="completed")
    ]
    workflow.refresh.return_value = _job(status="completed", provider_status="completed")

    def _fail_and_mark(job_id):
        # service が回収不能へ移した後の DB 状態を再現する
        repository.list_provider_batch_jobs.return_value = [
            _job(status="unrecoverable", provider_status="completed")
        ]
        raise ProviderBatchError(
            "結果ファイルは provider 側で削除済みです", details={"reason": "result_file_missing"}
        )

    workflow.fetch_results.side_effect = _fail_and_mark
    widget.set_dependencies(workflow, repository)
    assert _card(widget).view_state == "collectable"

    _capture_warnings(lambda: _wait_collect(widget, qtbot))

    card = _card(widget)
    assert card.view_state == "unrecoverable"
    assert "削除済み" in widget.labelStatus.text()


@pytest.mark.unit
@pytest.mark.gui
def test_unrecoverable_card_shows_unrecoverable_label(widget, dependencies):
    """#1739: 回収不能ジョブのカードは「回収不能」と分かる表示を持つ。"""
    workflow, repository = dependencies
    repository.list_provider_batch_jobs.return_value = [
        _job(status="unrecoverable", provider_status="completed")
    ]
    widget.set_dependencies(workflow, repository)

    card = _card(widget)
    labels = [w.text() for w in card.findChildren(QLabel)]
    assert any("回収不能" in text for text in labels)
    note = card.findChild(QLabel, "labelCardNote")
    assert note is not None
    assert "削除済み" in note.text()


@pytest.mark.unit
@pytest.mark.gui
def test_unrecoverable_jobs_are_excluded_from_badge_and_bulk_import(widget, dependencies, monkeypatch):
    """#1739: 回収不能ジョブは未取込バッジと「完了分を一括取込」の対象から外れる。"""
    workflow, repository = dependencies
    repository.list_provider_batch_jobs.return_value = [
        _job(id=30, status="completed", imported_at=None),
        _job(id=31, status="unrecoverable", provider_status="completed", imported_at=None),
    ]
    widget.set_dependencies(workflow, repository)

    badge = widget.findChild(QLabel, "labelUncollectedBatchBadge")
    assert badge is not None
    assert badge.text() == "未取込の完了ジョブ: 1件"

    imported: list[int] = []
    monkeypatch.setattr(widget, "import_job_results", imported.append)
    widget.pushButtonImportAllCompleted.click()

    assert imported == [30]


@pytest.mark.unit
@pytest.mark.gui
def test_check_status_runs_off_gui_thread_via_worker(widget, dependencies, qtbot):
    """#1158: 結果回収は worker thread で実行され GUI スレッドをブロックしない。

    refresh は worker スレッドで呼ばれるため、check_job_status が即座に return した
    直後 (worker 完了前) は GUI スレッドから見て refresh はまだ呼ばれておらず、
    回収中フラグが立っている。完了後に refresh が呼ばれ、フラグが下りる。
    """
    workflow, repository = dependencies
    workflow.refresh.return_value = _job(status="completed", provider_status="completed")
    blocking = _BlockingWorkflow(workflow)
    widget.set_dependencies(blocking, repository)

    try:
        widget.check_job_status(42)
        # worker が refresh で保留中 = 確実に in-flight。GUI スレッドはブロックされていない
        qtbot.waitUntil(blocking.refresh_started.is_set, timeout=5000)
        assert 42 in widget._collecting_job_ids
        assert widget.labelStatus.text() == "バッチAPIジョブ 42 の結果を取得中…"
    finally:
        blocking.release.set()

    qtbot.waitUntil(lambda: 42 not in widget._collecting_job_ids, timeout=5000)
    workflow.refresh.assert_called_once_with(42)


@pytest.mark.unit
@pytest.mark.gui
def test_check_status_reentry_guarded_while_collecting(widget, dependencies):
    """#1158: 回収中の同一ジョブへの再要求は弾く (連打・二重 import 防止)。"""
    workflow, repository = dependencies
    widget.set_dependencies(workflow, repository)
    workflow.refresh.reset_mock()

    # 回収中を模擬 (worker 実行中相当)
    widget._collecting_job_ids.add(42)
    widget.check_job_status(42)

    # 既に回収中なので新規 worker を起動しない
    workflow.refresh.assert_not_called()
    assert 42 not in widget._collect_runners


@pytest.mark.unit
@pytest.mark.gui
def test_collect_worker_reference_retained_until_thread_finished(widget, dependencies, qtbot):
    """#1158: 実行中は (thread, worker) を保持し GC-during-run クラッシュを防ぐ。"""
    workflow, repository = dependencies
    blocking = _BlockingWorkflow(workflow)
    widget.set_dependencies(blocking, repository)

    try:
        widget.check_job_status(42)
        # worker を保留させ、実行中に runner を保持していることを確定的に検証する
        qtbot.waitUntil(blocking.refresh_started.is_set, timeout=5000)
        assert 42 in widget._collect_runners
    finally:
        blocking.release.set()

    qtbot.waitUntil(lambda: 42 not in widget._collecting_job_ids, timeout=5000)
    # 完了後は解放される (リーク防止)
    assert 42 not in widget._collect_runners


@pytest.mark.unit
@pytest.mark.gui
def test_collect_worker_is_destroyed_on_gui_thread_not_worker_thread(widget, dependencies, qtbot):
    """Python 製 worker の C++ 破棄は GUI スレッドで行い、worker スレッドで行わない。

    worker スレッドの deferred delete (``worker.deleteLater``) で破棄すると、``~QObject`` が
    Qt の signal/slot プールミューテックスを保持したまま PySide の override 解決で GIL を
    要求する。同時に GIL を握った GUI スレッドが ``QObject::connect`` で同じプールミューテックスを
    待つと ABBA デッドロックになり、pytest-timeout も発動しない無期限ハングになる。
    """
    workflow, repository = dependencies
    blocking = _BlockingWorkflow(workflow)
    widget.set_dependencies(blocking, repository)

    destroyed_thread_ids: list[int] = []
    try:
        widget.check_job_status(42)
        qtbot.waitUntil(blocking.refresh_started.is_set, timeout=5000)
        worker = widget._collect_runners[42][1]
        # destroyed は破棄したスレッドで同期発火させ、どのスレッドで ~QObject が走ったかを記録する
        worker.destroyed.connect(
            lambda: destroyed_thread_ids.append(threading.get_ident()),
            Qt.ConnectionType.DirectConnection,
        )
        del worker
    finally:
        blocking.release.set()

    qtbot.waitUntil(lambda: 42 not in widget._collecting_job_ids, timeout=5000)
    qtbot.waitUntil(lambda: bool(destroyed_thread_ids), timeout=5000)
    assert destroyed_thread_ids == [threading.get_ident()]


@pytest.mark.unit
@pytest.mark.gui
def test_check_status_initial_read_failure_falls_through_to_worker(widget, dependencies, qtbot):
    """#1158 Codex P2: 保存済み判定の初回読みが transient エラーで raise しても未処理に
    せず、最適化を諦めて worker 経路へ回す (皮肉にも #1158 が直す経路を再発させない)。"""
    workflow, repository = dependencies
    workflow.refresh.return_value = _job(status="completed", provider_status="completed")
    widget.set_dependencies(workflow, repository)
    # 初回読み (get_provider_batch_job) が locked 相当で失敗する状況
    repository.get_provider_batch_job.side_effect = RuntimeError("database is locked")

    # 未処理例外を出さず、worker が起動して回収まで到達する
    _wait_collect(widget, qtbot)

    workflow.refresh.assert_called_once_with(42)


@pytest.mark.unit
@pytest.mark.gui
def test_shutdown_stops_active_collect_workers(widget, dependencies, qtbot):
    """#1158 Codex P2: shutdown() は実行中の worker thread を停止し runner を解放する。"""
    workflow, repository = dependencies
    blocking = _BlockingWorkflow(workflow)
    widget.set_dependencies(blocking, repository)

    widget.check_job_status(42)
    qtbot.waitUntil(blocking.refresh_started.is_set, timeout=5000)
    assert 42 in widget._collect_runners

    # worker が完走できるよう解放してから shutdown (quit + wait) を呼ぶ
    blocking.release.set()
    widget.shutdown()

    assert widget._collect_runners == {}
    assert widget._collecting_job_ids == set()


@pytest.mark.unit
@pytest.mark.gui
def test_shutdown_retains_reference_when_worker_exceeds_timeout(widget, dependencies, qtbot, monkeypatch):
    """#1159 Codex P2 (2巡目): wait timeout で実行中スレッドの参照を落とさない。

    ``thread.quit()`` は run() を中断しないため、timeout 時にスレッドはまだ生きている。
    参照を切ると実行中スレッドが解放済みオブジェクトに触ってクラッシュする。timeout 後も
    (thread, worker) を保持し、実際の finished で解放されることを検証する。
    """
    # wait を短くして timeout を即発生させる (worker は release 待ちで停止中)
    monkeypatch.setattr(widget_module, "_COLLECT_SHUTDOWN_WAIT_MS", 50)
    workflow, repository = dependencies
    blocking = _BlockingWorkflow(workflow)
    widget.set_dependencies(blocking, repository)

    widget.check_job_status(42)
    qtbot.waitUntil(blocking.refresh_started.is_set, timeout=5000)
    runner = widget._collect_runners[42]

    # worker は refresh で保留中 → wait(50) が timeout → 参照は保持されたまま
    widget.shutdown()
    assert 42 in widget._collect_runners
    assert runner in widget_module._ACTIVE_COLLECT_RUNNERS

    # worker を解放して完走させると finished で参照が解放される
    blocking.release.set()
    qtbot.waitUntil(lambda: 42 not in widget._collect_runners, timeout=5000)
    assert runner not in widget_module._ACTIVE_COLLECT_RUNNERS


@pytest.mark.unit
@pytest.mark.gui
def test_check_status_for_imported_job_does_not_save_again(widget, dependencies):
    workflow, repository = dependencies
    repository.get_provider_batch_job.return_value = _job(
        status="imported", imported_at=datetime(2026, 1, 2, tzinfo=UTC)
    )
    widget.set_dependencies(workflow, repository)

    widget.check_job_status(42)

    workflow.refresh.assert_not_called()
    workflow.fetch_results.assert_not_called()
    workflow.import_results.assert_not_called()
    assert "保存済み" in widget.labelStatus.text()


@pytest.mark.unit
@pytest.mark.gui
def test_check_status_for_partial_import_shows_summary(widget, dependencies, qtbot):
    workflow, repository = dependencies
    workflow.refresh.return_value = _job(status="completed", provider_status="completed")
    workflow.import_results.return_value = SimpleNamespace(
        imported_count=1,
        skipped_count=1,
        error_count=1,
        total_count=3,
    )
    widget.set_dependencies(workflow, repository)

    _wait_collect(widget, qtbot)

    assert "保存 1/3 件" in widget.labelStatus.text()
    assert "スキップ 1 件" in widget.labelStatus.text()
    assert "エラー 1 件" in widget.labelStatus.text()


@pytest.mark.unit
@pytest.mark.gui
@pytest.mark.parametrize(
    ("status", "expected"),
    [
        ("failed", "失敗"),
        ("expired", "期限切れ"),
        ("canceled", "キャンセル済み"),
    ],
)
def test_check_status_for_terminal_non_importable_jobs_shows_distinct_status(
    widget, dependencies, status, expected, qtbot
):
    workflow, repository = dependencies
    workflow.refresh.return_value = _job(status=status, provider_status=status)
    widget.set_dependencies(workflow, repository)

    _wait_collect(widget, qtbot)

    workflow.fetch_results.assert_not_called()
    workflow.import_results.assert_not_called()
    assert expected in widget.labelStatus.text()


# === lifecycle / 復旧操作 ===


@pytest.mark.unit
@pytest.mark.gui
def test_cancel_job_calls_workflow(widget, dependencies, qtbot, monkeypatch):
    from PySide6.QtWidgets import QMessageBox

    workflow, repository = dependencies
    widget.set_dependencies(workflow, repository)
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.StandardButton.Yes)

    widget.cancel_job(42)
    qtbot.waitUntil(lambda: 42 not in widget._canceling_job_ids, timeout=5000)

    workflow.cancel.assert_called_once_with(42)
    assert "キャンセルを要求しました" in widget.labelStatus.text()


@pytest.mark.unit
@pytest.mark.gui
def test_cancel_job_aborts_when_confirmation_declined(widget, dependencies, monkeypatch):
    """#1546: キャンセル確認ダイアログで No が選ばれた場合は cancel を実行しない。"""
    from PySide6.QtWidgets import QMessageBox

    workflow, repository = dependencies
    widget.set_dependencies(workflow, repository)
    captured_args: list[tuple] = []

    def fake_question(*args, **kwargs):
        captured_args.append(args)
        return QMessageBox.StandardButton.No

    monkeypatch.setattr(QMessageBox, "question", fake_question)

    widget.cancel_job(42)

    assert len(captured_args) == 1
    assert captured_args[0][4] == QMessageBox.StandardButton.No
    workflow.cancel.assert_not_called()


@pytest.mark.unit
@pytest.mark.gui
def test_cancel_job_runs_off_gui_thread_and_guards_reentry(widget, dependencies, qtbot, monkeypatch):
    """#1546: キャンセルは専用 QThread で非同期実行され、同一ジョブの連打を弾き shutdown で回収される。"""
    from PySide6.QtWidgets import QMessageBox

    workflow, repository = dependencies
    widget.set_dependencies(workflow, repository)
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.StandardButton.Yes)

    cancel_started = threading.Event()
    release_cancel = threading.Event()

    def slow_cancel(job_id: int):
        cancel_started.set()
        release_cancel.wait(timeout=5.0)
        return _job(id=job_id, status="canceling")

    workflow.cancel.side_effect = slow_cancel

    try:
        widget.cancel_job(42)
        qtbot.waitUntil(cancel_started.is_set, timeout=5000)
        assert 42 in widget._canceling_job_ids
        assert 42 in widget._cancel_runners
        assert widget.labelStatus.text() == "バッチAPIジョブ 42 をキャンセル中…"

        # 連打は再入ガードで弾かれる
        widget.cancel_job(42)
        assert workflow.cancel.call_count == 1
    finally:
        release_cancel.set()

    widget.shutdown()
    assert 42 not in widget._canceling_job_ids
    assert 42 not in widget._cancel_runners


def _capture_warnings(func) -> list[str]:
    """loguru の WARNING 以上を捕捉して func 実行中のメッセージを返す (#1150)。"""
    from lorairo.utils.log import logger

    messages: list[str] = []
    sink_id = logger.add(lambda m: messages.append(m.record["message"]), level="WARNING")
    try:
        func()
    finally:
        logger.remove(sink_id)
    return messages


def test_check_job_status_provider_error_logs_warning(widget, dependencies, qtbot):
    """#1150: check_job_status の ProviderBatchError が WARNING ログに残る (事後診断可能)。"""
    from lorairo.services.provider_batch_service import ProviderBatchError

    workflow, repository = dependencies
    workflow.refresh.side_effect = ProviderBatchError("adapter 未登録")
    widget.set_dependencies(workflow, repository)

    # #1158: worker 化で例外は failed シグナル経由。完了まで待って WARNING を捕捉する。
    messages = _capture_warnings(lambda: _wait_collect(widget, qtbot))

    assert any("status check failed (job 42)" in m and "adapter 未登録" in m for m in messages)
    # ダイアログ / labelStatus のフィードバックは維持
    assert "adapter 未登録" in widget.labelStatus.text()


def test_cancel_job_provider_error_logs_warning(widget, dependencies, qtbot, monkeypatch):
    """#1150: cancel_job の ProviderBatchError が WARNING ログに残る。"""
    from PySide6.QtWidgets import QMessageBox

    from lorairo.services.provider_batch_service import ProviderBatchError

    workflow, repository = dependencies
    workflow.cancel.side_effect = ProviderBatchError("ジョブは既に完了しています")
    widget.set_dependencies(workflow, repository)
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.StandardButton.Yes)

    def _run_and_wait():
        widget.cancel_job(42)
        qtbot.waitUntil(lambda: 42 not in widget._canceling_job_ids, timeout=5000)

    messages = _capture_warnings(_run_and_wait)

    assert any("cancel failed (job 42)" in m and "既に完了" in m for m in messages)
    assert "既に完了" in widget.labelStatus.text()


@pytest.mark.unit
@pytest.mark.gui
def test_cancel_via_card_button_click(widget, dependencies, qtbot, monkeypatch):
    """カード footer のキャンセルボタンクリックでキャンセルが走る。"""
    from PySide6.QtWidgets import QMessageBox

    workflow, repository = dependencies
    widget.set_dependencies(workflow, repository)
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.StandardButton.Yes)

    card = _card(widget)
    assert card.cancel_button is not None
    card.cancel_button.click()
    qtbot.waitUntil(lambda: 42 not in widget._canceling_job_ids, timeout=5000)

    workflow.cancel.assert_called_once_with(42)


@pytest.mark.unit
@pytest.mark.gui
def test_action_handlers_catch_unexpected_errors(widget, dependencies, qtbot, monkeypatch):
    from PySide6.QtWidgets import QMessageBox

    workflow, repository = dependencies
    widget.set_dependencies(workflow, repository)
    workflow.cancel.side_effect = RuntimeError("adapter exploded")
    critical = MagicMock()
    monkeypatch.setattr(widget_module, "show_critical", critical)
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.StandardButton.Yes)

    widget.cancel_job(42)
    qtbot.waitUntil(lambda: 42 not in widget._canceling_job_ids, timeout=5000)

    critical.assert_called_once()
    assert widget.labelStatus.text() == "cancel に失敗しました"


# === 展開詳細 (progressive disclosure) ===


@pytest.mark.unit
@pytest.mark.gui
def test_card_expansion_loads_detail_and_items(widget, dependencies, qtbot):
    """「詳細 ▸」で展開すると kv 詳細と項目テーブルが読み込まれる。"""
    workflow, repository = dependencies
    widget.set_dependencies(workflow, repository)

    card = _card(widget)
    assert not card.expanded
    card._disc_button.click()

    assert card.expanded
    repository.list_provider_batch_items.assert_called_with(42, status=None)
    assert card.items_table.rowCount() == 1
    assert card.items_table.item(0, 3).text() == "provider_error"
    # kv 詳細に主要フィールドが含まれる
    labels = [w.text() for w in card._expansion.findChildren(QLabel)]
    assert any("batch_42" in text for text in labels)
    assert any("validating" in text for text in labels)
    provider_id_label = next(w for w in card._expansion.findChildren(QLabel) if w.text() == "batch_42")
    flags = provider_id_label.textInteractionFlags()
    assert flags & Qt.TextInteractionFlag.TextSelectableByMouse
    assert flags & Qt.TextInteractionFlag.TextSelectableByKeyboard
    for expected_heading in ("ジョブ識別情報", "リクエスト内訳", "タイムライン", "明細"):
        assert any(expected_heading in text for text in labels)
    headers = [card.items_table.horizontalHeaderItem(i).text() for i in range(5)]
    assert headers == ["リクエストID", "画像ID", "状態", "エラー種別", "エラー内容"]


@pytest.mark.unit
@pytest.mark.gui
def test_expanded_state_survives_refresh(widget, dependencies):
    """refresh_jobs でカードを再構築しても展開状態を維持する。"""
    workflow, repository = dependencies
    widget.set_dependencies(workflow, repository)

    _card(widget)._disc_button.click()
    widget.refresh_jobs()

    assert _card(widget).expanded


# === ADR 0066: 統一 Jobs lifecycle ビュー (同期ジョブ台帳セクション) ===


@pytest.mark.unit
@pytest.mark.gui
def test_sync_jobs_section_inserted_at_top_of_right_splitter(widget):
    """同期ジョブ台帳セクションが右ペイン先頭に拡張方式で追加される"""
    sync_widget = widget.get_sync_jobs_widget()
    assert widget.splitterRight.indexOf(sync_widget) == 0
    # Provider Batch バンド (Issue #1103 カード台帳) は sync 台帳の直後
    assert widget.splitterRight.indexOf(widget.batchBandWidget) == 1


@pytest.mark.unit
@pytest.mark.gui
def test_sync_jobs_empty_state_keeps_table_frame(widget):
    """台帳未注入でも空テーブル枠を表示する (ADR 0066 §1)"""
    table = widget.get_sync_jobs_widget().tableSyncJobs
    assert table.columnCount() == 7
    assert table.rowCount() == 0


@pytest.mark.unit
@pytest.mark.gui
def test_set_job_ledger_renders_entries(widget):
    from lorairo.services.job_ledger_service import JobLedgerService

    ledger = JobLedgerService()
    ledger.register("annotation_1", "annotation", "アノテーション処理")

    widget.set_job_ledger(ledger)

    table = widget.get_sync_jobs_widget().tableSyncJobs
    assert table.rowCount() == 1
    assert table.item(0, 1).text() == "アノテーション処理"


@pytest.mark.unit
@pytest.mark.gui
def test_refresh_sync_jobs_reflects_ledger_changes(widget):
    from lorairo.services.job_ledger_service import JobLedgerService, JobStatus

    ledger = JobLedgerService()
    widget.set_job_ledger(ledger)
    assert widget.get_sync_jobs_widget().tableSyncJobs.rowCount() == 0

    ledger.register("annotation_1", "annotation", "アノテーション処理")
    ledger.finish("annotation_1", JobStatus.FINISHED, "完了")
    widget.refresh_sync_jobs()

    table = widget.get_sync_jobs_widget().tableSyncJobs
    assert table.rowCount() == 1
    # 状態 (col2) は DS chip 文法で cellWidget 化 (Issue #790)
    assert table.cellWidget(0, 2).text() == "完了"


@pytest.mark.unit
@pytest.mark.gui
def test_sync_job_cancel_button_emits_widget_signal(widget, qtbot):
    """行のキャンセルボタンが sync_job_cancel_requested として再発行される"""
    from lorairo.services.job_ledger_service import JobLedgerService

    ledger = JobLedgerService()
    ledger.register("annotation_busy", "annotation", "アノテーション処理")
    widget.set_job_ledger(ledger)

    button = widget.get_sync_jobs_widget().tableSyncJobs.cellWidget(0, 6)
    with qtbot.waitSignal(widget.sync_job_cancel_requested, timeout=1000) as blocker:
        button.click()

    assert blocker.args == ["annotation_busy"]


# === Issue #1560: 一括状態確認・一括取込・未取込完了バッジ・Results 遷移 ===


@pytest.mark.unit
@pytest.mark.gui
def test_bulk_header_buttons_and_tooltips(widget):
    """帯ヘッダに一括状態確認・一括取込ボタンが配置されている (#1560)。"""
    assert widget.pushButtonRefreshAllStatuses.objectName() == "pushButtonRefreshAllStatuses"
    assert widget.pushButtonRefreshAllStatuses.text() == "すべて状態確認"
    assert (
        widget.pushButtonRefreshAllStatuses.toolTip()
        == "進行中ジョブの状態を一括でプロバイダーへ照会します"
    )

    assert widget.pushButtonImportAllCompleted.objectName() == "pushButtonImportAllCompleted"
    assert widget.pushButtonImportAllCompleted.text() == "完了分を一括取込"
    assert (
        widget.pushButtonImportAllCompleted.toolTip()
        == "プロバイダー側で完了済みの未反映ジョブを一括でDBへ取り込みます"
    )


@pytest.mark.unit
@pytest.mark.gui
def test_uncollected_completed_badge_counts_unimported_completed_jobs(widget, dependencies):
    """未取込の完了ジョブがあるとき labelUncollectedBatchBadge に件数を表示する (#1560)。"""
    workflow, repository = dependencies
    repository.list_provider_batch_jobs.return_value = [
        _job(id=1, status="completed", imported_at=None),
        _job(id=2, status="completed", imported_at=None),
        _job(id=3, status="imported", imported_at=datetime(2026, 1, 2, tzinfo=UTC)),
        _job(id=4, status="submitted", imported_at=None),
    ]

    widget.set_dependencies(workflow, repository)

    badge = widget.findChild(QLabel, "labelUncollectedBatchBadge")
    assert badge is not None
    assert badge.text() == "未取込の完了ジョブ: 2件"
    assert not badge.isHidden()


@pytest.mark.unit
@pytest.mark.gui
def test_refresh_all_active_jobs_calls_refresh_job_status_for_active_only(
    widget, dependencies, monkeypatch
):
    """すべて状態確認は進行中ジョブのみ refresh_job_status を呼ぶ (#1560)。"""
    workflow, repository = dependencies
    repository.list_provider_batch_jobs.return_value = [
        _job(id=10, status="submitted"),
        _job(id=11, status="IN_PROGRESS"),
        _job(id=12, status="completed"),
        _job(id=13, status="failed"),
    ]
    widget.set_dependencies(workflow, repository)

    refreshed: list[int] = []
    monkeypatch.setattr(widget, "refresh_job_status", refreshed.append)

    widget.pushButtonRefreshAllStatuses.click()

    assert refreshed == [10, 11]


@pytest.mark.unit
@pytest.mark.gui
def test_import_all_completed_jobs_calls_import_job_results_for_uncollected_only(
    widget, dependencies, monkeypatch
):
    """完了分を一括取込は未取込の完了ジョブのみ import_job_results を呼ぶ (#1560)。"""
    workflow, repository = dependencies
    repository.list_provider_batch_jobs.return_value = [
        _job(id=20, status="completed", imported_at=None),
        _job(id=21, status="COMPLETED", imported_at=None),
        _job(id=22, status="completed", imported_at=datetime(2026, 1, 2, tzinfo=UTC)),
        _job(id=23, status="submitted", imported_at=None),
    ]
    widget.set_dependencies(workflow, repository)

    imported: list[int] = []
    monkeypatch.setattr(widget, "import_job_results", imported.append)

    widget.pushButtonImportAllCompleted.click()

    assert imported == [20, 21]


@pytest.mark.unit
@pytest.mark.gui
def test_import_completion_emits_open_results_and_switches_nav(widget, dependencies, qtbot):
    """結果取込成功時に open_results_requested を発行し _switch_top_nav('tabResults') を呼ぶ (#1560)。"""
    workflow, repository = dependencies
    workflow.refresh.return_value = _job(status="completed", provider_status="completed")
    widget.set_dependencies(workflow, repository)
    widget._switch_top_nav = MagicMock()  # type: ignore[attr-defined]

    with qtbot.waitSignal(widget.open_results_requested, timeout=5000):
        _wait_collect(widget, qtbot, job_id=42)

    widget._switch_top_nav.assert_called_once_with("tabResults")  # type: ignore[attr-defined]


@pytest.mark.gui
def test_current_jobs_snapshot_paginates_older_jobs(qtbot) -> None:
    widget = ProviderBatchJobWidget()
    qtbot.addWidget(widget)
    repo = MagicMock()
    page1 = [SimpleNamespace(id=i, status="completed", imported_at=None) for i in range(1, 101)]
    page2 = [SimpleNamespace(id=101, status="running", imported_at=None)]

    def fake_list(*, limit: int = 100, offset: int = 0):
        if offset == 0:
            return page1
        if offset == 100:
            return page2
        return []

    repo.list_provider_batch_jobs.side_effect = fake_list
    widget._repository = repo

    snapshot = widget._current_jobs_snapshot()
    assert len(snapshot) == 101
    assert snapshot[-1].id == 101


@pytest.mark.gui
def test_uncollected_badge_counts_across_paginated_snapshot(qtbot) -> None:
    widget = ProviderBatchJobWidget()
    qtbot.addWidget(widget)
    repo = MagicMock()
    page1 = [SimpleNamespace(id=i, status="imported", imported_at=None) for i in range(1, 101)]
    page2 = [SimpleNamespace(id=101, status="completed", imported_at=None)]

    def fake_list(*, limit: int = 100, offset: int = 0):
        if offset == 0:
            return page1
        if offset == 100:
            return page2
        return []

    repo.list_provider_batch_jobs.side_effect = fake_list
    widget._repository = repo
    widget._update_uncollected_badge(page1)
    assert widget.labelUncollectedBadge.text() == "未取込の完了ジョブ: 1件"


@pytest.mark.gui
def test_on_collect_succeeded_refreshes_results_tab(widget, dependencies, qtbot) -> None:
    workflow, repository = dependencies
    workflow.refresh.return_value = _job(status="completed", provider_status="completed")
    widget.set_dependencies(workflow, repository)
    fake_results = MagicMock()
    fake_window = SimpleNamespace(
        tabWidgetMainMode=MagicMock(),
        tabResults=fake_results,
        results_tab=fake_results,
    )
    widget.window = lambda: fake_window  # type: ignore[method-assign]

    _wait_collect(widget, qtbot, job_id=42)

    fake_results.refresh.assert_called_once_with()


# === 一括操作の同時実行上限・まとめ表示 (Issue #1735) ===


class _ConcurrencyProbeWorkflow:
    """refresh を Event で保留し、同時に走っている回収 worker 数の最大値を記録する (#1735)。"""

    def __init__(self, base: MagicMock) -> None:
        self._base = base
        self.release = threading.Event()
        self._lock = threading.Lock()
        self.active = 0
        self.max_active = 0
        self.started = 0

    def refresh(self, job_id: int):
        with self._lock:
            self.active += 1
            self.started += 1
            self.max_active = max(self.max_active, self.active)
        try:
            self.release.wait(5)
            return self._base.refresh(job_id)
        finally:
            with self._lock:
                self.active -= 1

    def fetch_results(self, *args, **kwargs):
        return self._base.fetch_results(*args, **kwargs)

    def import_results(self, *args, **kwargs):
        return self._base.import_results(*args, **kwargs)


def _completed_jobs(job_ids: list[int]) -> list[SimpleNamespace]:
    return [_job(id=job_id, status="completed", provider_status="completed") for job_id in job_ids]


def _wait_bulk_done(widget, qtbot, timeout: int = 10000) -> None:
    qtbot.waitUntil(
        lambda: widget._bulk_run is None and not widget._collecting_job_ids,
        timeout=timeout,
    )


def _capture_logs(func, level: str = "INFO") -> list[tuple[str, str]]:
    """loguru の指定レベル以上を (level, message) で捕捉する。"""
    from lorairo.utils.log import logger

    records: list[tuple[str, str]] = []
    sink_id = logger.add(
        lambda m: records.append((m.record["level"].name, m.record["message"])), level=level
    )
    try:
        func()
    finally:
        logger.remove(sink_id)
    return records


@pytest.mark.unit
@pytest.mark.gui
def test_bulk_import_limits_concurrent_collect_workers(widget, dependencies, qtbot, monkeypatch):
    """#1735: 一括取込は回収 worker の同時実行数を上限で抑え、超過分は順番待ちにする。"""
    monkeypatch.setattr(widget_module, "show_warning", MagicMock())
    monkeypatch.setattr(widget_module, "show_critical", MagicMock())
    workflow, repository = dependencies
    job_ids = list(range(100, 106))
    repository.list_provider_batch_jobs.return_value = _completed_jobs(job_ids)
    repository.get_provider_batch_job.side_effect = lambda job_id: _job(id=job_id, status="completed")
    workflow.refresh.side_effect = lambda job_id: _job(id=job_id, status="completed")
    probe = _ConcurrencyProbeWorkflow(workflow)
    widget.set_dependencies(probe, repository)
    limit = widget_module._BULK_MAX_CONCURRENT_COLLECTS
    assert 1 <= limit < len(job_ids)

    try:
        widget.pushButtonImportAllCompleted.click()
        qtbot.waitUntil(lambda: probe.started == limit, timeout=5000)
        # 上限ぶんだけ worker が走り、残りは待ち行列
        assert len(widget._collect_runners) == limit
        assert widget._bulk_run is not None
        assert len(widget._bulk_run.pending) == len(job_ids) - limit
    finally:
        probe.release.set()

    _wait_bulk_done(widget, qtbot)
    assert probe.started == len(job_ids)
    assert probe.max_active <= limit
    assert workflow.import_results.call_count == len(job_ids)


@pytest.mark.unit
@pytest.mark.gui
def test_bulk_import_rebuilds_cards_and_results_tab_once(widget, dependencies, qtbot, monkeypatch):
    """#1735: 一括中はカード再構築・結果タブ再読込をジョブごとに行わず、終了時に 1 回だけ行う。"""
    monkeypatch.setattr(widget_module, "show_warning", MagicMock())
    workflow, repository = dependencies
    job_ids = [200, 201, 202, 203]
    repository.list_provider_batch_jobs.return_value = _completed_jobs(job_ids)
    repository.get_provider_batch_job.side_effect = lambda job_id: _job(id=job_id, status="completed")
    workflow.refresh.side_effect = lambda job_id: _job(id=job_id, status="completed")
    widget.set_dependencies(workflow, repository)
    fake_results = MagicMock()
    fake_window = SimpleNamespace(
        tabWidgetMainMode=MagicMock(), tabResults=fake_results, results_tab=fake_results
    )
    widget.window = lambda: fake_window  # type: ignore[method-assign]
    rebuilds: list[int] = []
    original_rebuild = widget._rebuild_cards
    monkeypatch.setattr(
        widget, "_rebuild_cards", lambda jobs: (rebuilds.append(len(jobs)), original_rebuild(jobs))
    )
    opened: list[bool] = []
    widget.open_results_requested.connect(lambda: opened.append(True))

    widget.import_all_completed_jobs()
    _wait_bulk_done(widget, qtbot)

    assert workflow.import_results.call_count == len(job_ids)
    assert len(rebuilds) == 1
    fake_results.refresh.assert_called_once_with()
    fake_window.tabWidgetMainMode.setCurrentWidget.assert_called_once_with(fake_results)
    assert opened == [True]
    assert f"{len(job_ids)}/{len(job_ids)}" in widget.labelStatus.text()


@pytest.mark.unit
@pytest.mark.gui
def test_bulk_failures_show_single_dialog_listing_job_ids_and_reasons(
    widget, dependencies, qtbot, monkeypatch
):
    """#1735: 一括で複数失敗してもモーダルは 1 回で、失敗ジョブ ID と理由を一覧で示す。"""
    from lorairo.services.provider_batch_service import ProviderBatchError

    warning = MagicMock()
    critical = MagicMock()
    monkeypatch.setattr(widget_module, "show_warning", warning)
    monkeypatch.setattr(widget_module, "show_critical", critical)
    workflow, repository = dependencies
    job_ids = [300, 301, 302]
    repository.list_provider_batch_jobs.return_value = _completed_jobs(job_ids)
    repository.get_provider_batch_job.side_effect = lambda job_id: _job(id=job_id, status="completed")
    workflow.refresh.side_effect = lambda job_id: _job(id=job_id, status="completed")

    def failing_fetch(job_id: int):
        if job_id == 301:
            return SimpleNamespace(items=())
        raise ProviderBatchError(f"結果ファイルは provider 側で削除済みです (job {job_id})")

    workflow.fetch_results.side_effect = failing_fetch
    widget.set_dependencies(workflow, repository)

    widget.import_all_completed_jobs()
    _wait_bulk_done(widget, qtbot)

    assert warning.call_count + critical.call_count == 1
    message = warning.call_args.args[2]
    for job_id in (300, 302):
        assert f"job {job_id}" in message
        assert f"削除済みです (job {job_id})" in message
    assert "301" not in message.split("\n", 1)[1]


@pytest.mark.unit
@pytest.mark.gui
def test_bulk_logs_one_info_line_at_start_and_end(widget, dependencies, qtbot, monkeypatch):
    """#1735: 一括の開始と終了を INFO に 1 行ずつ (対象件数・成功/失敗/変化なしの内訳) 出す。"""
    from lorairo.services.provider_batch_service import ProviderBatchError

    monkeypatch.setattr(widget_module, "show_warning", MagicMock())
    workflow, repository = dependencies
    repository.list_provider_batch_jobs.return_value = [
        _job(id=400, status="submitted"),
        _job(id=401, status="running"),
        _job(id=402, status="running"),
    ]

    def refresh(job_id: int):
        if job_id == 400:
            return _job(id=400, status="completed", provider_status="completed")
        if job_id == 401:
            raise ProviderBatchError("adapter 未登録")
        return _job(id=job_id, status="running", provider_status="in_progress")

    workflow.refresh.side_effect = refresh
    widget.set_dependencies(workflow, repository)

    def run() -> None:
        widget.refresh_all_active_jobs()
        _wait_bulk_done(widget, qtbot)

    records = _capture_logs(run)
    info = [message for level, message in records if level == "INFO" and "一括" in message]
    assert len(info) == 2
    assert "対象 3 件" in info[0]
    assert "成功 1" in info[1]
    assert "失敗 1" in info[1]
    assert "変化なし 1" in info[1]


@pytest.mark.unit
@pytest.mark.gui
def test_single_job_failure_still_shows_dialog_immediately(widget, dependencies, qtbot, monkeypatch):
    """#1735: 単発操作 (1 ジョブのボタン) の失敗は従来どおりその場でダイアログを出す。"""
    from lorairo.services.provider_batch_service import ProviderBatchError

    warning = MagicMock()
    monkeypatch.setattr(widget_module, "show_warning", warning)
    workflow, repository = dependencies
    workflow.refresh.side_effect = ProviderBatchError("adapter 未登録")
    widget.set_dependencies(workflow, repository)

    _wait_collect(widget, qtbot)

    warning.assert_called_once()
    assert warning.call_args.args[2] == "adapter 未登録"


@pytest.mark.unit
@pytest.mark.gui
def test_shutdown_during_bulk_stops_queue_without_dialogs(widget, dependencies, qtbot, monkeypatch):
    """#1735: 一括中の shutdown は待ち行列を破棄し、残り結果でダイアログを出さない。"""
    from lorairo.services.provider_batch_service import ProviderBatchError

    warning = MagicMock()
    monkeypatch.setattr(widget_module, "show_warning", warning)
    workflow, repository = dependencies
    job_ids = list(range(500, 505))
    repository.list_provider_batch_jobs.return_value = _completed_jobs(job_ids)
    repository.get_provider_batch_job.side_effect = lambda job_id: _job(id=job_id, status="completed")
    workflow.refresh.side_effect = ProviderBatchError("adapter 未登録")
    probe = _ConcurrencyProbeWorkflow(workflow)
    widget.set_dependencies(probe, repository)
    limit = widget_module._BULK_MAX_CONCURRENT_COLLECTS

    widget.import_all_completed_jobs()
    qtbot.waitUntil(lambda: probe.started == limit, timeout=5000)
    probe.release.set()
    widget.shutdown()
    _wait_bulk_done(widget, qtbot)

    assert probe.started == limit
    warning.assert_not_called()


@pytest.mark.unit
@pytest.mark.gui
def test_bulk_summary_lists_partial_imports(widget, dependencies, qtbot, monkeypatch):
    """#1735 Codex P2: スキップ・エラーが残った取込は成功に数えつつ、終了時の一覧に件数を示す。"""
    warning = MagicMock()
    monkeypatch.setattr(widget_module, "show_warning", warning)
    workflow, repository = dependencies
    job_ids = [600, 601]
    repository.list_provider_batch_jobs.return_value = _completed_jobs(job_ids)
    repository.get_provider_batch_job.side_effect = lambda job_id: _job(id=job_id, status="completed")
    workflow.refresh.side_effect = lambda job_id: _job(id=job_id, status="completed")

    def import_results(job_id: int, _fetch):
        if job_id == 600:
            return SimpleNamespace(imported_count=0, skipped_count=0, error_count=3, total_count=3)
        return SimpleNamespace(imported_count=2, skipped_count=0, error_count=0, total_count=2)

    workflow.import_results.side_effect = import_results
    widget.set_dependencies(workflow, repository)

    records = _capture_logs(lambda: (widget.import_all_completed_jobs(), _wait_bulk_done(widget, qtbot)))

    warning.assert_called_once()
    message = warning.call_args.args[2]
    assert "job 600: 保存 0/3 件, スキップ 0 件, エラー 3 件" in message
    assert "job 601" not in message
    end = [m for level, m in records if level == "INFO" and "一括取込完了" in m]
    assert end and "スキップ・エラーあり 1" in end[0]

"""取り込み完了の知らせと、完了後の再検索の統合テスト (#1680)。

画像とテキストの登録と学習データセットの取り込みの 2 経路が、同じサマリー欄に結果を出し、
完了後にいまの条件で検索をやり直すことを、MainWindow を組み立てて確かめる。
"""

from pathlib import Path

import pytest

from lorairo.gui.window.main_window import MainWindow
from lorairo.gui.workers.registration_worker import DatabaseRegistrationResult
from lorairo.services.dataset_import_service import DatasetImportResult


@pytest.fixture
def main_window(qtbot, tmp_path, monkeypatch):
    """MainWindow を全フローで組み立てる。"""
    monkeypatch.setenv("LORAIRO_DATA_DIR", str(tmp_path))
    window = MainWindow()
    qtbot.addWidget(window)
    qtbot.wait(100)
    return window


@pytest.mark.integration
@pytest.mark.gui
def test_registration_completion_reruns_search(main_window, monkeypatch):
    calls = []
    monkeypatch.setattr(main_window.search_tab, "load_images_from_db", lambda: calls.append("search"))
    main_window._on_batch_registration_finished(
        DatabaseRegistrationResult(1, 0, 0, [], 0.1, directory=Path("d"))
    )
    assert calls == ["search"]
    assert main_window.registration_summary_widget.isVisibleTo(main_window)


@pytest.mark.integration
@pytest.mark.gui
def test_dataset_import_completion_reruns_search_without_popup(main_window, monkeypatch):
    calls, popups = [], []
    monkeypatch.setattr(main_window.search_tab, "load_images_from_db", lambda: calls.append("search"))
    monkeypatch.setattr(
        "lorairo.gui.services.result_handler_service.show_information",
        lambda *a, **k: popups.append(a),
    )
    result = DatasetImportResult(
        dataset_id=999,
        version_id=1,
        folder_count=1,
        image_count=2,
        skipped_images=0,
        training_config_ids=[],
    )
    main_window._on_dataset_import_finished(result)
    assert calls == ["search"]
    assert popups == []
    assert "データセット #999" in main_window.registration_summary_widget._header_label.text()


@pytest.mark.integration
@pytest.mark.gui
def test_cancelled_registration_still_reruns_search(main_window, monkeypatch):
    calls = []
    monkeypatch.setattr(main_window.search_tab, "load_images_from_db", lambda: calls.append("search"))
    result = DatabaseRegistrationResult(
        1, 0, 0, [], 0.1, directory=Path("d"), cancelled=True, total_count=5
    )
    main_window._on_batch_registration_finished(result)
    assert calls == ["search"]


@pytest.mark.integration
@pytest.mark.gui
def test_worker_service_dataset_import_signals_reach_main_window(main_window, monkeypatch):
    """WorkerService の取り込み完了・失敗が MainWindow の受け取り口に届く。"""
    calls, errors = [], []
    monkeypatch.setattr(main_window.search_tab, "load_images_from_db", lambda: calls.append("search"))
    monkeypatch.setattr(
        main_window.result_handler_service,
        "handle_import_error",
        lambda title, message: errors.append((title, message)),
    )
    result = DatasetImportResult(
        dataset_id=5, version_id=1, folder_count=1, image_count=2, skipped_images=0, training_config_ids=[]
    )
    main_window.worker_service.dataset_import_finished.emit(result)
    main_window.worker_service.dataset_import_error.emit("boom")
    assert calls == ["search"]
    assert errors == [("取り込みエラー", "boom")]


@pytest.mark.integration
@pytest.mark.gui
def test_menu_action_is_named_import(main_window):
    assert main_window.actionRegisterImages.text() == "取り込み…"
    assert main_window.actionRegisterImages.shortcut().toString() == "Ctrl+I"


@pytest.mark.integration
@pytest.mark.gui
def test_dataset_import_cancel_reruns_search_and_shows_canceled_status(main_window, monkeypatch, qtbot):
    """#1700: 取り込みの中止終端で、一覧を読み直しステータスバーに中止を表示する。"""
    from lorairo.gui.workers.terminal import CancelReason, WorkerOutcome, WorkerTerminalEvent

    calls = []
    monkeypatch.setattr(main_window.search_tab, "load_images_from_db", lambda: calls.append("search"))
    worker_id = "dataset_import_cancel01"
    service = main_window.worker_service
    service.current_dataset_import_worker_id = worker_id
    with qtbot.waitSignal(service.dataset_import_canceled, timeout=2000) as blocker:
        service._on_worker_terminal(
            WorkerTerminalEvent(
                worker_id=worker_id,
                worker_type="dataset_import",
                outcome=WorkerOutcome.CANCELED,
                cancel_reason=CancelReason.USER_REQUESTED,
            )
        )
    assert blocker.args == [worker_id]
    assert calls == ["search"]
    assert main_window.statusBar().currentMessage() == "データセット取り込みをキャンセルしました"

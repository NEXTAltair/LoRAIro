"""ExportTabWidget の GUI テスト (Epic #942 #949 / 旧 #867 #872 #896)。

エクスポート前タグ編集パネルへ再構成 (#949): 3ペイン splitter + ExportOverlayBar。
レイアウト構成・ステージング集合の自治同期 (骨格) に加え、ウィジェット間配線
(タグ絞り込み / overlay 受け / DB reject / 選択→プレビュー / スコープ) を検証する。
"""

from __future__ import annotations

from datetime import datetime
from typing import ClassVar
from unittest.mock import Mock

import pytest

from lorairo.domain.quality_tag import ScoreLabelSource
from lorairo.domain.tag_source import TagSource
from lorairo.gui.state.staging_state import StagingStateManager
from lorairo.gui.tab.export_tab import ExportTabWidget
from lorairo.gui.widgets.export_overlay_bar import ExportOverlayBar
from lorairo.gui.widgets.staging_tag_panel import StagingTagPanel
from lorairo.services.service_container import SERVICE_WIRING_ERRORS


@pytest.fixture
def service_container() -> Mock:
    container = Mock()
    container.dataset_export_service = Mock()
    # MergedTagReader 無し (None) で構築 → 詳細ウィジェットの言語セレクタ初期化を回避し、
    # ExportOverlayBar は convert スキップで動作する。
    container.db_manager.annotation_repo.peek_merged_reader.return_value = None
    # #1106: エクスポート前検証・実在解像度取得はデフォルトで「全て有効」を返す
    # (個別テストで欠落ケースを上書きする)。
    container.dataset_export_service.validate_export_requirements.return_value = {
        "total_images": 0,
        "valid_images": 1,
        "missing_processed": 0,
        "missing_metadata": 0,
        "issues": [],
    }
    container.dataset_export_service.get_available_resolutions.return_value = {}
    # ADR 0118: タグの出所の選択肢はデフォルトで無し (個別テストで上書きする)。
    container.dataset_export_service.get_tag_sources.return_value = []
    # ADR 0119: 品質タグの選択肢もデフォルトで無し (個別テストで上書きする)。
    container.dataset_export_service.get_score_label_sources.return_value = []
    return container


@pytest.fixture
def staging_manager() -> StagingStateManager:
    """実 StagingStateManager (メタ解決は Mock DatasetStateManager)。"""
    manager = StagingStateManager()
    dataset_state = Mock()
    dataset_state.get_image_by_id.side_effect = lambda image_id: {
        "stored_image_path": f"/images/{image_id}.png"
    }
    manager.set_dataset_state_manager(dataset_state)
    return manager


@pytest.fixture
def export_tab_with_staging(
    qtbot, service_container: Mock, staging_manager: StagingStateManager
) -> tuple[ExportTabWidget, StagingStateManager]:
    tab = ExportTabWidget(
        service_container=service_container,
        staging_state_manager=staging_manager,
    )
    qtbot.addWidget(tab)
    return tab, staging_manager


@pytest.mark.gui
def test_export_tab_refinement_ignore_routes_to_injected_db_manager(
    qtbot, service_container: Mock, staging_manager: StagingStateManager
) -> None:
    """db_manager 注入時、ignore 保存先がその session factory に追従する (#978)。"""
    db_manager = Mock()
    widget = ExportTabWidget(
        service_container=service_container,
        db_manager=db_manager,
        staging_state_manager=staging_manager,
    )
    qtbot.addWidget(widget)

    service_container.create_refinement_service.assert_called_once_with(
        db_manager.image_repo.session_factory
    )
    assert (
        widget._selected_image_details_widget._refinement_service
        is service_container.create_refinement_service.return_value
    )


@pytest.mark.gui
def test_export_tab_refinement_falls_back_to_active_db_without_db_manager(
    qtbot, service_container: Mock, staging_manager: StagingStateManager
) -> None:
    """db_manager 未注入時は container のアクティブ DB プロパティへフォールバックする (#978)。"""
    widget = ExportTabWidget(
        service_container=service_container,
        staging_state_manager=staging_manager,
    )
    qtbot.addWidget(widget)

    service_container.create_refinement_service.assert_not_called()
    assert widget._selected_image_details_widget._refinement_service is service_container.refinement_service


class _UnexpectedWiringError(Exception):
    """SERVICE_WIRING_ERRORS のどれにも当たらない、想定外の例外 (#1610)。"""


def _raise_in_refinement_wiring(exc: Exception):
    def _raise(_self: ExportTabWidget) -> None:
        raise exc

    return _raise


@pytest.mark.gui
@pytest.mark.parametrize("exception_type", [pytest.param(e, id=e.__name__) for e in SERVICE_WIRING_ERRORS])
def test_export_tab_refinement_wiring_known_failure_keeps_tab_alive(
    qtbot,
    monkeypatch: pytest.MonkeyPatch,
    service_container: Mock,
    staging_manager: StagingStateManager,
    exception_type: type[Exception],
) -> None:
    """refinement の配線で既知の失敗 (tagdb 不可等) が起きてもタブは構築できる (#1610)。"""
    monkeypatch.setattr(
        ExportTabWidget,
        "_resolve_refinement_service",
        _raise_in_refinement_wiring(exception_type("no tagdb")),
    )

    widget = ExportTabWidget(service_container=service_container, staging_state_manager=staging_manager)
    qtbot.addWidget(widget)

    assert widget._selected_image_details_widget._refinement_service is None


@pytest.mark.gui
def test_export_tab_refinement_wiring_unexpected_failure_propagates(
    monkeypatch: pytest.MonkeyPatch, service_container: Mock, staging_manager: StagingStateManager
) -> None:
    """想定外の例外は握らず、タブ構築 (MainWindow の初期化失敗経路) へ伝播する (#1610)。"""
    monkeypatch.setattr(
        ExportTabWidget,
        "_resolve_refinement_service",
        _raise_in_refinement_wiring(_UnexpectedWiringError()),
    )

    with pytest.raises(_UnexpectedWiringError):
        ExportTabWidget(service_container=service_container, staging_state_manager=staging_manager)


@pytest.mark.gui
def test_export_tab_builds_three_pane_layout(
    qtbot, service_container: Mock, staging_manager: StagingStateManager
) -> None:
    """3ペイン splitter + 下部 ExportOverlayBar が構成されること。"""
    widget = ExportTabWidget(service_container=service_container, staging_state_manager=staging_manager)
    qtbot.addWidget(widget)

    # 左/中/右の3ペイン
    assert widget.main_splitter.count() == 3
    assert isinstance(widget.staging_tag_panel, StagingTagPanel)
    assert widget.main_splitter.widget(0) is widget.staging_tag_panel
    assert widget.main_splitter.widget(1) is widget.thumbnail_selector
    assert widget.main_splitter.widget(2) is widget.preview_splitter
    # 右ペインは縦 splitter[プレビュー, 詳細]
    assert widget.preview_splitter.count() == 2
    # 下部 overlay バー
    assert isinstance(widget.overlay_bar, ExportOverlayBar)


@pytest.mark.gui
def test_export_tab_keeps_unconfigured_clef_review_hidden(qtbot, export_tab_with_staging) -> None:
    """共有詳細ペインにサービス未配線の Clef 操作を表示しない。"""
    tab, _staging = export_tab_with_staging
    tab.show()
    details = tab._selected_image_details_widget
    details._on_image_data_received({"id": 5, "tags": [], "caption_text": "original"})

    assert details.annotation_review_widget.isHidden()
    assert details.annotation_review_widget._service is None
    assert details.annotation_review_widget._manager is None


@pytest.mark.gui
def test_set_image_ids_updates_current_export_ids(
    qtbot, service_container: Mock, staging_manager: StagingStateManager
) -> None:
    """非表示時の set_image_ids は ID だけ更新し、重い再描画は遅延する。"""
    widget = ExportTabWidget(service_container=service_container, staging_state_manager=staging_manager)
    qtbot.addWidget(widget)
    widget._populate = Mock()

    widget.set_image_ids([4, 5, 6])

    assert widget.current_export_ids() == [4, 5, 6]
    widget._populate.assert_not_called()
    assert widget._staging_refresh_pending is True


@pytest.mark.gui
def test_hidden_staging_change_populates_once_when_shown(qtbot, export_tab_with_staging) -> None:
    """非表示中に受けた staging 変更は表示時に 1 回だけ反映する (#1272)。"""
    tab, staging = export_tab_with_staging
    tab._populate = Mock()

    staging.add_image_ids([1, 2, 3])

    assert tab.current_export_ids() == [1, 2, 3]
    tab._populate.assert_not_called()

    tab.show()
    qtbot.waitUntil(lambda: tab.isVisible(), timeout=1000)

    tab._populate.assert_called_once_with([1, 2, 3])
    assert tab._staging_refresh_pending is False

    tab.refresh()

    tab._populate.assert_called_once_with([1, 2, 3])


@pytest.mark.gui
def test_visible_staging_change_populates_immediately(qtbot, export_tab_with_staging) -> None:
    """表示中の staging 変更は従来通り即時反映する。"""
    tab, staging = export_tab_with_staging
    tab.show()
    qtbot.waitUntil(lambda: tab.isVisible(), timeout=1000)
    tab._populate = Mock()

    staging.add_image_ids([1, 2, 3])

    tab._populate.assert_called_once_with([1, 2, 3])
    assert tab._staging_refresh_pending is False


@pytest.mark.gui
def test_export_tab_refreshes_on_staging_change(qtbot, export_tab_with_staging) -> None:
    """staging 変更時に export 対象が自治購読でライブ更新される (#896)。"""
    tab, staging = export_tab_with_staging
    staging.add_image_ids([1, 2, 3])  # staged_images_changed 発火

    assert tab.current_export_ids() == [1, 2, 3]


@pytest.mark.gui
def test_export_tab_refreshes_to_empty_on_staging_clear(qtbot, export_tab_with_staging) -> None:
    """staging クリア時に export 対象も空集合へ同期する (#896, clear は changed([]) も発火)。"""
    tab, staging = export_tab_with_staging
    staging.add_image_ids([1, 2, 3])
    assert tab.current_export_ids() == [1, 2, 3]

    staging.clear()

    assert tab.current_export_ids() == []


@pytest.mark.gui
def test_export_tab_refresh_reads_staging_set(qtbot, export_tab_with_staging) -> None:
    """refresh() は staging 集合を読んで export 対象へ反映する (ADR 0055 安全網, #896)。"""
    tab, staging = export_tab_with_staging
    staging.add_image_ids([7, 8])
    # 直接 set_image_ids で別状態へ汚しても refresh で staging 集合へ戻る
    tab.set_image_ids([99])
    assert tab.current_export_ids() == [99]

    tab.refresh()

    assert tab.current_export_ids() == [7, 8]


@pytest.mark.gui
def test_uses_tab_local_dataset_state_manager(
    qtbot, service_container: Mock, staging_manager: StagingStateManager
) -> None:
    """選択 SSoT はタブローカルに生成され、共有 manager を汚染しないこと (#961 P1)。"""
    from lorairo.gui.state.dataset_state import DatasetStateManager

    widget = ExportTabWidget(service_container=service_container, staging_state_manager=staging_manager)
    qtbot.addWidget(widget)

    # 内部 DSM は専用インスタンス (検索タブと共有しない)
    assert isinstance(widget._dataset_state_manager, DatasetStateManager)


@pytest.mark.gui
def test_export_requested_runs_worker(
    qtbot, monkeypatch, service_container: Mock, staging_manager: StagingStateManager
) -> None:
    """エクスポートボタンが出力先選択 → DatasetExportService 経由で書き出すこと (#961 P1)。

    実 QThread を起動すると loguru queued writer + Qt teardown の race で segfault する
    ため、_start_export_worker を同期実行へ差し替えて配線のみを決定的に検証する。
    """
    from PySide6.QtWidgets import QFileDialog, QMessageBox

    monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *a, **k: "/tmp/export_out")
    monkeypatch.setattr(QMessageBox, "information", lambda *a, **k: QMessageBox.StandardButton.Ok)
    monkeypatch.setattr(
        "lorairo.gui.tab.export_tab.show_warning", lambda *a, **k: QMessageBox.StandardButton.Ok
    )
    export_service = service_container.dataset_export_service
    export_service.export_with_criteria.return_value = "/tmp/export_out"

    widget = ExportTabWidget(service_container=service_container, staging_state_manager=staging_manager)
    qtbot.addWidget(widget)
    staging_manager.add_image_ids([1, 2, 3])
    # 実スレッドを起動せず worker.run() を同期実行する。
    monkeypatch.setattr(widget, "_start_export_worker", lambda worker: worker.run())

    widget._overlay_bar._export_btn.click()

    assert export_service.export_with_criteria.called
    # 対象 ID が worker (= criteria) へ正しく渡ること
    _, kwargs = export_service.export_with_criteria.call_args
    assert kwargs.get("format_type") in {"txt", "json"}


@pytest.mark.gui
@pytest.mark.parametrize(
    ("export_format", "expected_candidates"),
    [("txt_separate", False), ("txt_merged", False), ("txt_candidates", True)],
)
def test_export_passes_caption_candidates_only_for_candidates_format(
    qtbot,
    monkeypatch,
    service_container: Mock,
    staging_manager: StagingStateManager,
    export_format: str,
    expected_candidates: bool,
) -> None:
    """複数候補形式を選んだときだけ caption_candidates=True が書き出しへ渡る (#1758)。"""
    from PySide6.QtWidgets import QFileDialog, QMessageBox

    monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *a, **k: "/tmp/export_out")
    monkeypatch.setattr(QMessageBox, "information", lambda *a, **k: QMessageBox.StandardButton.Ok)
    monkeypatch.setattr(
        "lorairo.gui.tab.export_tab.show_warning", lambda *a, **k: QMessageBox.StandardButton.Ok
    )
    export_service = service_container.dataset_export_service
    export_service.export_with_criteria.return_value = "/tmp/export_out"

    widget = ExportTabWidget(service_container=service_container, staging_state_manager=staging_manager)
    qtbot.addWidget(widget)
    staging_manager.add_image_ids([1, 2, 3])
    monkeypatch.setattr(widget, "_start_export_worker", lambda worker: worker.run())
    combo = widget._overlay_bar._format_combo
    combo.setCurrentIndex(combo.findData(export_format))

    widget._overlay_bar._export_btn.click()

    _, kwargs = export_service.export_with_criteria.call_args
    assert kwargs["format_type"] == "txt"
    assert kwargs["caption_candidates"] is expected_candidates


_TAG_SOURCES = [
    TagSource(model_id=1, name="KOHYA_DATASET", tag_count=30, image_count=3),
    TagSource(model_id=2, name="MANUAL_EDIT", tag_count=6, image_count=3),
    TagSource(model_id=3, name="wd-vit-tagger", tag_count=9, image_count=1),
]


def _prepare_source_export(
    qtbot, monkeypatch, service_container: Mock, staging_manager: StagingStateManager
) -> ExportTabWidget:
    """出所の選択肢 3 件を持つエクスポートタブを作り、書き出しを同期実行にして返す。"""
    from PySide6.QtWidgets import QFileDialog, QMessageBox

    monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *a, **k: "/tmp/export_out")
    monkeypatch.setattr(QMessageBox, "information", lambda *a, **k: QMessageBox.StandardButton.Ok)
    monkeypatch.setattr(
        "lorairo.gui.tab.export_tab.show_warning", lambda *a, **k: QMessageBox.StandardButton.Ok
    )
    export_service = service_container.dataset_export_service
    export_service.export_with_criteria.return_value = "/tmp/export_out"
    export_service.get_tag_sources.return_value = _TAG_SOURCES

    widget = ExportTabWidget(service_container=service_container, staging_state_manager=staging_manager)
    qtbot.addWidget(widget)
    widget.show()
    qtbot.waitUntil(lambda: widget.isVisible(), timeout=1000)
    staging_manager.add_image_ids([1, 2, 3])
    monkeypatch.setattr(widget, "_start_export_worker", lambda worker: worker.run())
    return widget


@pytest.mark.gui
def test_staging_change_loads_tag_sources_into_overlay_bar(
    qtbot, monkeypatch, service_container: Mock, staging_manager: StagingStateManager
) -> None:
    """ステージング集合が変わると、その画像にあるタグの出所が出力バーの選択肢になる (#1760)。"""
    widget = _prepare_source_export(qtbot, monkeypatch, service_container, staging_manager)

    service_container.dataset_export_service.get_tag_sources.assert_called_with([1, 2, 3])
    assert list(widget._overlay_bar._source_actions) == [1, 2, 3]


@pytest.mark.gui
@pytest.mark.parametrize("export_format", ["txt_separate", "json"])
def test_export_without_source_selection_passes_no_restriction(
    qtbot,
    monkeypatch,
    service_container: Mock,
    staging_manager: StagingStateManager,
    export_format: str,
) -> None:
    """出所を絞らない既定では tag_model_ids=None が渡り、従来どおり全出所を書き出す (#1760)。"""
    widget = _prepare_source_export(qtbot, monkeypatch, service_container, staging_manager)
    combo = widget._overlay_bar._format_combo
    combo.setCurrentIndex(combo.findData(export_format))

    widget._overlay_bar._export_btn.click()

    _, kwargs = service_container.dataset_export_service.export_with_criteria.call_args
    assert kwargs["tag_model_ids"] is None


@pytest.mark.gui
@pytest.mark.parametrize("export_format", ["txt_separate", "json"])
def test_export_passes_selected_tag_sources(
    qtbot,
    monkeypatch,
    service_container: Mock,
    staging_manager: StagingStateManager,
    export_format: str,
) -> None:
    """外した出所を除いた model_id 集合が書き出しへ渡る (#1760)。"""
    widget = _prepare_source_export(qtbot, monkeypatch, service_container, staging_manager)
    combo = widget._overlay_bar._format_combo
    combo.setCurrentIndex(combo.findData(export_format))
    widget._overlay_bar._source_actions[2].setChecked(False)

    widget._overlay_bar._export_btn.click()

    _, kwargs = service_container.dataset_export_service.export_with_criteria.call_args
    assert kwargs["tag_model_ids"] == frozenset({1, 3})


@pytest.mark.gui
@pytest.mark.parametrize("refresh", ["annotation_edit", "db_mutation"])
def test_tag_sources_are_reloaded_after_tag_edits(
    qtbot, monkeypatch, service_container: Mock, staging_manager: StagingStateManager, refresh: str
) -> None:
    """タグの追加・reject で出所の構成が変わったら、選択肢を取り直し、外した出所は外したままにする (Codex P2)。"""
    widget = _prepare_source_export(qtbot, monkeypatch, service_container, staging_manager)
    widget._overlay_bar._source_actions[2].setChecked(False)
    # 手動編集 (出所 4) が追加された状態を DB が返す
    new_source = TagSource(model_id=4, name="MANUAL_EDIT2", tag_count=1, image_count=1)
    service_container.dataset_export_service.get_tag_sources.return_value = [*_TAG_SOURCES, new_source]

    if refresh == "annotation_edit":
        widget._refresh_after_annotation_edit()
    else:
        widget._refresh_after_db_mutation([1])

    assert list(widget._overlay_bar._source_actions) == [1, 2, 3, 4]
    assert widget._overlay_bar.selected_tag_model_ids() == frozenset({1, 3, 4})


@pytest.mark.gui
def test_export_is_blocked_when_no_tag_source_is_selected(
    qtbot, monkeypatch, service_container: Mock, staging_manager: StagingStateManager
) -> None:
    """出所を 1 つも選んでいないときは、タグが空の出力を作らず警告して止める (#1760)。"""
    warnings: list[str] = []
    widget = _prepare_source_export(qtbot, monkeypatch, service_container, staging_manager)
    monkeypatch.setattr(
        "lorairo.gui.tab.export_tab.show_warning", lambda _parent, _title, message: warnings.append(message)
    )
    for action in widget._overlay_bar._source_actions.values():
        action.setChecked(False)

    widget._overlay_bar._export_btn.click()

    service_container.dataset_export_service.export_with_criteria.assert_not_called()
    assert warnings == ["含めるタグの出所が 1 つも選ばれていません。"]


@pytest.mark.gui
def test_preview_follows_selected_tag_sources(
    qtbot, monkeypatch, service_container: Mock, staging_manager: StagingStateManager
) -> None:
    """選択画像の出力プレビューも、選んだ出所のタグだけになる (#1760)。"""
    widget = _prepare_source_export(qtbot, monkeypatch, service_container, staging_manager)
    widget._on_current_image_data_changed(
        {
            "id": 1,
            "tags": [
                {"tag": "kohya_a", "model_id": 1},
                {"tag": "stamp", "model_id": 2},
                {"tag": "tagger_a", "model_id": 3},
            ],
        }
    )
    assert widget._overlay_bar._selected_db_tags == ["kohya_a", "stamp", "tagger_a"]

    widget._overlay_bar._source_actions[2].setChecked(False)

    assert widget._overlay_bar._selected_db_tags == ["kohya_a", "tagger_a"]


@pytest.mark.gui
def test_export_applies_changed_since_filter(
    qtbot, monkeypatch, service_container: Mock, staging_manager: StagingStateManager
) -> None:
    """changed-since 有効時は filter_changed_since の結果だけを worker へ渡す (#962)。"""
    from PySide6.QtWidgets import QFileDialog, QMessageBox

    monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *a, **k: "/tmp/export_out")
    monkeypatch.setattr(QMessageBox, "information", lambda *a, **k: QMessageBox.StandardButton.Ok)
    monkeypatch.setattr(
        "lorairo.gui.tab.export_tab.show_warning", lambda *a, **k: QMessageBox.StandardButton.Ok
    )
    export_service = service_container.dataset_export_service
    export_service.export_with_criteria.return_value = "/tmp/export_out"
    cutoff = datetime(2026, 6, 28, 10, 30)
    export_service.filter_changed_since.return_value = [2, 3]

    widget = ExportTabWidget(service_container=service_container, staging_state_manager=staging_manager)
    qtbot.addWidget(widget)
    staging_manager.add_image_ids([1, 2, 3])
    widget._overlay_bar._changed_since_filter.set_filter(True, cutoff)
    monkeypatch.setattr(widget, "_start_export_worker", lambda worker: worker.run())

    widget._overlay_bar._export_btn.click()

    export_service.filter_changed_since.assert_called_once_with([1, 2, 3], cutoff)
    _, kwargs = export_service.export_with_criteria.call_args
    assert kwargs["criteria"].image_ids == [2, 3]


@pytest.mark.gui
def test_export_changed_since_empty_warns_before_directory_dialog(
    qtbot, monkeypatch, service_container: Mock, staging_manager: StagingStateManager
) -> None:
    """changed-since 結果が空なら出力先選択へ進まない (#962)。"""
    from PySide6.QtWidgets import QFileDialog

    warned: list[bool] = []
    monkeypatch.setattr("lorairo.gui.tab.export_tab.show_warning", lambda *a, **k: warned.append(True))
    file_dialog_called: list[bool] = []
    monkeypatch.setattr(
        QFileDialog,
        "getExistingDirectory",
        lambda *a, **k: file_dialog_called.append(True) or "",
    )
    export_service = service_container.dataset_export_service
    export_service.filter_changed_since.return_value = []

    widget = ExportTabWidget(service_container=service_container, staging_state_manager=staging_manager)
    qtbot.addWidget(widget)
    staging_manager.add_image_ids([1, 2, 3])
    widget._overlay_bar._changed_since_filter.set_filter(True, datetime(2026, 6, 28, 10, 30))

    widget._overlay_bar._export_btn.click()

    assert warned == [True]
    assert file_dialog_called == []


@pytest.mark.gui
def test_export_passes_overlay_plan(
    qtbot, monkeypatch, service_container: Mock, staging_manager: StagingStateManager
) -> None:
    """overlay を追加した状態で export すると ExportOverlayPlan が渡ること (#961 P1)。"""
    from PySide6.QtWidgets import QFileDialog, QMessageBox

    from lorairo.services.export_overlay import ExportOverlayPlan

    monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *a, **k: "/tmp/export_out")
    monkeypatch.setattr(QMessageBox, "information", lambda *a, **k: QMessageBox.StandardButton.Ok)
    export_service = service_container.dataset_export_service
    export_service.export_with_criteria.return_value = "/tmp/export_out"

    widget = ExportTabWidget(service_container=service_container, staging_state_manager=staging_manager)
    qtbot.addWidget(widget)
    staging_manager.add_image_ids([1, 2, 3])
    widget._overlay_bar.add_overlay_exclude("smile")  # overlay 非空にする
    monkeypatch.setattr(widget, "_start_export_worker", lambda worker: worker.run())

    widget._overlay_bar._export_btn.click()

    _, kwargs = export_service.export_with_criteria.call_args
    assert isinstance(kwargs.get("overlay_plan"), ExportOverlayPlan)


@pytest.mark.gui
def test_empty_overlay_passes_none_plan(
    qtbot, monkeypatch, service_container: Mock, staging_manager: StagingStateManager
) -> None:
    """overlay が空なら overlay_plan=None でレガシー挙動を維持すること (#955 契約)。"""
    from PySide6.QtWidgets import QFileDialog, QMessageBox

    monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *a, **k: "/tmp/export_out")
    monkeypatch.setattr(QMessageBox, "information", lambda *a, **k: QMessageBox.StandardButton.Ok)
    export_service = service_container.dataset_export_service
    export_service.export_with_criteria.return_value = "/tmp/export_out"

    widget = ExportTabWidget(service_container=service_container, staging_state_manager=staging_manager)
    qtbot.addWidget(widget)
    staging_manager.add_image_ids([1, 2, 3])  # overlay 未設定
    monkeypatch.setattr(widget, "_start_export_worker", lambda worker: worker.run())

    widget._overlay_bar._export_btn.click()

    _, kwargs = export_service.export_with_criteria.call_args
    assert kwargs.get("overlay_plan") is None


@pytest.mark.gui
def test_populate_clears_stale_current_image(
    qtbot, service_container: Mock, staging_manager: StagingStateManager
) -> None:
    """staging 変更で消えた画像が current image なら clear されること (#961 P2)。"""
    widget = ExportTabWidget(service_container=service_container, staging_state_manager=staging_manager)
    qtbot.addWidget(widget)
    dsm = widget._dataset_state_manager
    dsm.set_current_image(42)
    assert dsm.current_image_id == 42

    # 42 を含まない新集合で populate (db_manager=None なので metadata は空、画像集合だけ評価)
    widget._populate([1, 2, 3])

    assert dsm.current_image_id is None


@pytest.fixture
def wired_tab(qtbot, service_container: Mock, staging_manager: StagingStateManager):
    """db_manager 付きで配線を有効化したタブ (集計・サムネ I/O はスタブ)。

    StagingTagAggregationService は実 DB セッションを使うため、集計 (panel.load_tags) と
    サムネ読込 (load_thumbnails_from_paths) をスタブし、シグナル配線ロジックだけを検証する。
    """
    db_manager = Mock()
    db_manager.get_image_metadata.side_effect = lambda image_id: {
        "id": image_id,
        "stored_image_path": f"/img/{image_id}.png",
    }
    db_manager.soft_reject_tag_batch.return_value = 3
    # current_image_data_changed の co-connected slot (詳細ペイン) が引く DB 取得を空に。
    db_manager.get_rejected_tags.return_value = []
    tab = ExportTabWidget(
        service_container=service_container,
        db_manager=db_manager,
        staging_state_manager=staging_manager,
    )
    qtbot.addWidget(tab)
    # 実 DB / 実ファイル I/O を避けるためスタブ化 (配線のみ検証)。
    tab._staging_tag_panel.load_tags = Mock()
    tab._thumbnail_selector.load_thumbnails_from_paths = Mock()
    tab._aggregation_service = Mock()
    # This fixture exercises signal wiring; refinement workers are tested separately.
    tab._selected_image_details_widget._refinement_service = None
    return tab, db_manager


@pytest.mark.gui
def test_filter_tag_changed_filters_thumbnails_and_scope_counts(qtbot, wired_tab) -> None:
    """左ペインのタグ絞り込みでサムネ再描画 + scope counts 更新 (#949)。"""
    tab, _db = wired_tab
    tab.set_image_ids([1, 2, 3])
    tab._aggregation_service.images_with_tag.return_value = [2]
    scope_counts: list[tuple[int, int]] = []
    tab._overlay_bar.set_scope_counts = lambda a, f: scope_counts.append((a, f))

    tab._staging_tag_panel.filter_tag_changed.emit("smile")

    tab._aggregation_service.images_with_tag.assert_called_once_with([1, 2, 3], "smile")
    assert tab._filtered_ids == [2]
    assert scope_counts[-1] == (3, 1)


@pytest.mark.gui
def test_filter_reset_restores_all(qtbot, wired_tab) -> None:
    """絞り込みリセット (None) で全 staged に戻る (#949)。"""
    tab, _db = wired_tab
    tab.set_image_ids([1, 2, 3])
    tab._aggregation_service.images_with_tag.return_value = [2]
    tab._staging_tag_panel.filter_tag_changed.emit("smile")
    assert tab._filtered_ids == [2]

    tab._staging_tag_panel.filter_tag_changed.emit(None)

    assert tab._filtered_ids == [1, 2, 3]
    assert tab._active_filter_tag is None


@pytest.mark.gui
def test_overlay_exclude_wired_to_bar(qtbot, wired_tab) -> None:
    """⊘ 出力除外が overlay bar の overlay に反映される (#949)。"""
    tab, _db = wired_tab

    tab._staging_tag_panel.overlay_exclude_requested.emit("smile")

    assert "smile" in tab._overlay_bar.current_overlay().exclude


@pytest.mark.gui
def test_overlay_replace_wired_to_bar(qtbot, wired_tab) -> None:
    """⇄ 置換が overlay bar の overlay に反映される (#949)。"""
    tab, _db = wired_tab

    tab._staging_tag_panel.overlay_replace_requested.emit("girl", "1girl")

    assert tab._overlay_bar.current_overlay().replace.get("girl") == "1girl"


@pytest.mark.gui
def test_db_reject_everywhere_confirmed(qtbot, monkeypatch, wired_tab) -> None:
    """✎ reject(DB): 確認 Yes で全 staged 画像へ batch soft-reject (#949)。"""
    from PySide6.QtWidgets import QMessageBox

    tab, db = wired_tab
    tab.set_image_ids([1, 2, 3])
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.StandardButton.Yes)

    tab._staging_tag_panel.db_reject_everywhere_requested.emit("smile")

    db.soft_reject_tag_batch.assert_called_once_with([1, 2, 3], "smile")


@pytest.mark.gui
def test_db_reject_everywhere_cancelled(qtbot, monkeypatch, wired_tab) -> None:
    """✎ reject(DB): 確認 No で DB 操作しない (#949)。"""
    from PySide6.QtWidgets import QMessageBox

    tab, db = wired_tab
    tab.set_image_ids([1, 2, 3])
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.StandardButton.No)

    tab._staging_tag_panel.db_reject_everywhere_requested.emit("smile")

    db.soft_reject_tag_batch.assert_not_called()


@pytest.mark.gui
def test_selection_updates_overlay_bar_preview(qtbot, wired_tab) -> None:
    """サムネ選択 (DSM 経由) が overlay bar のライブプレビューへ渡る (#949)。"""
    tab, _db = wired_tab
    calls: list[tuple] = []
    tab._overlay_bar.set_selected_image = lambda image_id, db_tags: calls.append((image_id, db_tags))

    tab._dataset_state_manager.current_image_data_changed.emit(
        {"id": 7, "tags": [{"tag": "flower"}, {"tag": "rose"}]}
    )

    assert calls == [(7, ["flower", "rose"])]


@pytest.mark.gui
def test_search_preview_clear_preserves_staging_and_export(
    qtbot, wired_tab, staging_manager: StagingStateManager
) -> None:
    """検索の詳細表示を空にしても、ステージングと独立した export 表示は保つ (#1388)。"""
    from lorairo.gui.state.dataset_state import DatasetStateManager
    from lorairo.gui.widgets.selected_image_details_widget import SelectedImageDetailsWidget
    from lorairo.services.staging_tag_aggregation import TagCount

    tab, db = wired_tab
    search_state = DatasetStateManager()
    images = [
        {"id": image_id, "stored_image_path": f"/img/{image_id}.png", "tags": [{"tag": "smile"}]}
        for image_id in (1, 2)
    ]
    search_state.set_dataset_images(images)
    staging_manager.set_dataset_state_manager(search_state)
    staging_manager.add_image_ids([1, 2])
    staged_items = staging_manager.get_staged_items().copy()

    # タグ集計自体は DB サービスで取得する。表示が検索通知でクリアされないことを確認する。
    counts = [TagCount(tag="smile", count=2, manual=False)]
    tab.staging_tag_panel._service = Mock()
    tab.staging_tag_panel._service.aggregate.return_value = counts
    StagingTagPanel.load_tags(tab.staging_tag_panel, [1, 2])
    tab._dataset_state_manager.set_dataset_images([image.copy() for image in images])
    tab._dataset_state_manager.set_current_image(1)

    search_details = SelectedImageDetailsWidget()
    qtbot.addWidget(search_details)
    search_details.connect_to_dataset_state_manager(search_state)
    search_state.set_current_image(1)
    assert search_details.current_details.annotation_data.tags == [{"tag": "smile"}]

    # 同じ画像を保持する通常検索は注釈なし行を通知する。このプレビューの空表示は許容する。
    search_state.update_from_search_results([{"id": 1, "stored_image_path": "/img/1.png"}])

    assert search_details.current_details.annotation_data.tags == []
    assert staging_manager.get_staged_items() == staged_items
    assert tab.current_export_ids() == [1, 2]
    assert tab.staging_tag_panel._all_tags == counts
    assert tab._selected_image_details_widget.current_details.annotation_data.tags == [{"tag": "smile"}]
    assert tab.overlay_bar._selected_db_tags == ["smile"]
    tab.staging_tag_panel.load_tags.assert_not_called()
    db.soft_reject_tag_batch.assert_not_called()


@pytest.mark.gui
def test_scope_filtered_keeps_all_export_ids(qtbot, wired_tab) -> None:
    """scope=filtered でもエクスポート対象は全 staged のまま (overlay 適用範囲のみ変わる, Codex P1)。"""
    tab, _db = wired_tab
    tab.set_image_ids([1, 2, 3])
    tab._aggregation_service.images_with_tag.return_value = [2]
    tab._staging_tag_panel.filter_tag_changed.emit("smile")

    tab._overlay_bar.scope_changed.emit("filtered")

    assert tab._scope == "filtered"
    # 非一致の staged 画像も落とさない
    assert tab._effective_export_ids() == [1, 2, 3]


@pytest.mark.gui
def test_overlay_rule_global_when_scope_all(qtbot, wired_tab) -> None:
    """scope=all の overlay rule は全画像適用 (image_ids=None) (#949)。"""
    from lorairo.services.export_overlay import ExportTagOverlay

    tab, _db = wired_tab
    tab.set_image_ids([1, 2, 3])
    overlay = ExportTagOverlay(add=["trigger"], exclude=set(), replace={})

    rule = tab._overlay_rule(overlay)

    assert rule.image_ids is None


@pytest.mark.gui
def test_overlay_rule_scoped_when_filtered(qtbot, wired_tab) -> None:
    """scope=filtered の overlay rule は絞り込み一致画像のみへ適用 + export 時 DB 再計算 (Codex P1/P2)。"""
    from lorairo.services.export_overlay import ExportTagOverlay

    tab, _db = wired_tab
    tab.set_image_ids([1, 2, 3])
    tab._aggregation_service.images_with_tag.return_value = [2]
    tab._staging_tag_panel.filter_tag_changed.emit("smile")
    tab._overlay_bar.scope_changed.emit("filtered")
    overlay = ExportTagOverlay(add=["trigger"], exclude=set(), replace={})

    rule = tab._overlay_rule(overlay)
    assert rule.image_ids == {2}

    # 詳細編集で image 2 が tag を失った想定 → export 時の再計算で scope が空になる
    tab._aggregation_service.images_with_tag.return_value = []
    assert tab._overlay_rule(overlay).image_ids == set()


@pytest.mark.gui
def test_filter_preserves_staging_order(qtbot, wired_tab) -> None:
    """絞り込み結果は staging 挿入順を保つ (images_with_tag の set 順崩れに耐える, Codex P3)。"""
    tab, _db = wired_tab
    tab.set_image_ids([3, 1, 2])
    # images_with_tag が順不同 (set 由来) で返しても staging 順 [3,1,2] に整列する
    tab._aggregation_service.images_with_tag.return_value = [2, 3]

    tab._staging_tag_panel.filter_tag_changed.emit("smile")

    assert tab._filtered_ids == [3, 2]


@pytest.mark.gui
def test_inplace_tag_edit_refreshes_filter(qtbot, wired_tab) -> None:
    """詳細ペインで現在画像のタグを編集すると集計/絞り込みが再計算される (Codex P2)。"""
    tab, _db = wired_tab
    tab.set_image_ids([1, 2, 3])
    tab._aggregation_service.images_with_tag.return_value = [1, 2]
    tab._staging_tag_panel.filter_tag_changed.emit("smile")
    # 画像1を選択 (直近プレビュー状態を確立、タグ smile あり)
    tab._dataset_state_manager.current_image_data_changed.emit({"id": 1, "tags": [{"tag": "smile"}]})
    # 実 load_tags の filter リセット副作用を再現
    tab._staging_tag_panel.load_tags = lambda ids: tab._staging_tag_panel.filter_tag_changed.emit(None)

    # in-place 編集: 画像1が smile を失う (同一 image_id でタグ集合変化)。集計は [2] を返す。
    tab._aggregation_service.images_with_tag.return_value = [2]
    tab._dataset_state_manager.current_image_data_changed.emit({"id": 1, "tags": []})

    assert tab._active_filter_tag == "smile"  # 絞り込みは維持
    assert tab._filtered_ids == [2]  # 編集を反映して再計算


@pytest.mark.gui
def test_mere_selection_does_not_refresh_filter(qtbot, wired_tab) -> None:
    """通常の画像選択 (別 image_id) では集計/絞り込みを再計算しない (Codex P2 の誤発火防止)。"""
    tab, _db = wired_tab
    tab.set_image_ids([1, 2, 3])
    tab._aggregation_service.images_with_tag.return_value = [1, 2]
    tab._staging_tag_panel.filter_tag_changed.emit("smile")
    load_calls: list = []
    tab._staging_tag_panel.load_tags = lambda ids: load_calls.append(ids)

    # 別画像の選択 → in-place 編集ではないので再集計しない
    tab._dataset_state_manager.current_image_data_changed.emit({"id": 1, "tags": [{"tag": "smile"}]})
    tab._dataset_state_manager.current_image_data_changed.emit({"id": 2, "tags": [{"tag": "smile"}]})

    assert load_calls == []


@pytest.mark.gui
def test_preview_dedupes_duplicate_tags(qtbot, wired_tab) -> None:
    """ライブプレビューは重複タグ (複数モデル由来) を出現順で unique 化する (Codex P2)。"""
    tab, _db = wired_tab
    calls: list[tuple] = []
    tab._overlay_bar.set_selected_image = lambda image_id, db_tags: calls.append((image_id, db_tags))

    tab._dataset_state_manager.current_image_data_changed.emit(
        {"id": 7, "tags": [{"tag": "smile"}, {"tag": "rose"}, {"tag": "smile"}]}
    )

    assert calls == [(7, ["smile", "rose"])]


@pytest.mark.gui
def test_current_image_cleared_clears_overlay_preview(qtbot, wired_tab) -> None:
    """選択クリアで overlay bar のライブプレビューも空になる (Codex P2)。"""
    tab, _db = wired_tab
    calls: list[tuple] = []
    tab._overlay_bar.set_selected_image = lambda image_id, db_tags: calls.append((image_id, db_tags))

    tab._dataset_state_manager.current_image_cleared.emit()

    assert calls == [(None, [])]


@pytest.mark.gui
def test_db_reject_preserves_active_filter(qtbot, monkeypatch, wired_tab) -> None:
    """DB reject 後もアクティブな絞り込みが維持される (load_tags の filter リセットに耐える, Codex P2)。"""
    from PySide6.QtWidgets import QMessageBox

    tab, _db = wired_tab
    tab.set_image_ids([1, 2, 3])
    tab._aggregation_service.images_with_tag.return_value = [2]
    tab._staging_tag_panel.filter_tag_changed.emit("smile")
    assert tab._active_filter_tag == "smile"
    # 実 StagingTagPanel.load_tags は filter をリセットし filter_tag_changed(None) を同期 emit する。
    # その挙動を stub で再現し、リセットに耐えて絞り込みが復元されることを検証する。
    tab._staging_tag_panel.load_tags = lambda ids: tab._staging_tag_panel.filter_tag_changed.emit(None)
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.StandardButton.Yes)

    tab._staging_tag_panel.db_reject_everywhere_requested.emit("other")

    assert tab._active_filter_tag == "smile"
    assert tab._filtered_ids == [2]


@pytest.mark.gui
def test_export_requested_without_targets_warns(
    qtbot, monkeypatch, service_container: Mock, staging_manager: StagingStateManager
) -> None:
    """対象が空のエクスポート要求は警告し、出力先選択へ進まないこと。"""
    from PySide6.QtWidgets import QFileDialog

    warned: list[bool] = []
    monkeypatch.setattr("lorairo.gui.tab.export_tab.show_warning", lambda *a, **k: warned.append(True))
    file_dialog_called: list[bool] = []
    monkeypatch.setattr(
        QFileDialog,
        "getExistingDirectory",
        lambda *a, **k: file_dialog_called.append(True) or "",
    )

    widget = ExportTabWidget(service_container=service_container, staging_state_manager=staging_manager)
    qtbot.addWidget(widget)  # staging 空

    widget._overlay_bar._export_btn.click()

    assert warned == [True]
    assert file_dialog_called == []


@pytest.mark.gui
def test_export_blocks_when_no_valid_processed_images(
    qtbot, monkeypatch, service_container: Mock, staging_manager: StagingStateManager
) -> None:
    """#1106: 指定解像度の処理済み画像が 0 枚なら警告して出力先選択へ進まない。"""
    from PySide6.QtWidgets import QFileDialog

    warned: list[bool] = []
    monkeypatch.setattr("lorairo.gui.tab.export_tab.show_warning", lambda *a, **k: warned.append(True))
    file_dialog_called: list[bool] = []
    monkeypatch.setattr(
        QFileDialog, "getExistingDirectory", lambda *a, **k: file_dialog_called.append(True) or ""
    )
    export_service = service_container.dataset_export_service
    export_service.validate_export_requirements.return_value = {
        "total_images": 3,
        "valid_images": 0,
        "missing_processed": 3,
        "missing_metadata": 0,
        "issues": [],
    }

    widget = ExportTabWidget(service_container=service_container, staging_state_manager=staging_manager)
    qtbot.addWidget(widget)
    staging_manager.add_image_ids([1, 2, 3])

    widget._overlay_bar._export_btn.click()

    assert warned == [True]
    assert file_dialog_called == []
    assert not export_service.export_with_criteria.called


@pytest.mark.gui
def test_export_confirms_when_some_processed_images_missing(
    qtbot, monkeypatch, service_container: Mock, staging_manager: StagingStateManager
) -> None:
    """#1106: 一部の解像度欠落は続行確認 (No なら中止)。"""
    from PySide6.QtWidgets import QFileDialog, QMessageBox

    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.StandardButton.No)
    file_dialog_called: list[bool] = []
    monkeypatch.setattr(
        QFileDialog, "getExistingDirectory", lambda *a, **k: file_dialog_called.append(True) or ""
    )
    export_service = service_container.dataset_export_service
    export_service.validate_export_requirements.return_value = {
        "total_images": 3,
        "valid_images": 2,
        "missing_processed": 1,
        "missing_metadata": 0,
        "issues": [],
    }

    widget = ExportTabWidget(service_container=service_container, staging_state_manager=staging_manager)
    qtbot.addWidget(widget)
    staging_manager.add_image_ids([1, 2, 3])

    widget._overlay_bar._export_btn.click()

    assert file_dialog_called == []  # No 選択で中止
    assert not export_service.export_with_criteria.called


@pytest.mark.gui
def test_export_validates_effective_ids_and_resolution(
    qtbot, monkeypatch, service_container: Mock, staging_manager: StagingStateManager
) -> None:
    """#1106: 検証は effective_ids と選択解像度で呼ばれ、全 valid なら続行する。"""
    from PySide6.QtWidgets import QFileDialog, QMessageBox

    monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *a, **k: "/tmp/export_out")
    monkeypatch.setattr(QMessageBox, "information", lambda *a, **k: QMessageBox.StandardButton.Ok)
    export_service = service_container.dataset_export_service
    export_service.export_with_criteria.return_value = "/tmp/export_out"

    widget = ExportTabWidget(service_container=service_container, staging_state_manager=staging_manager)
    qtbot.addWidget(widget)
    staging_manager.add_image_ids([1, 2, 3])
    monkeypatch.setattr(widget, "_start_export_worker", lambda worker: worker.run())

    widget._overlay_bar._export_btn.click()

    resolution = widget._overlay_bar.selected_resolution()
    export_service.validate_export_requirements.assert_called_with([1, 2, 3], resolution)
    assert export_service.export_with_criteria.called


@pytest.mark.gui
def test_populate_updates_available_resolutions_from_service(
    qtbot, service_container: Mock, staging_manager: StagingStateManager
) -> None:
    """#1106: staging 更新で実在解像度の union が overlay bar に反映される。"""
    export_service = service_container.dataset_export_service
    export_service.get_available_resolutions.return_value = {1: [512, 1024], 2: [1024, 1536]}

    widget = ExportTabWidget(service_container=service_container, staging_state_manager=staging_manager)
    qtbot.addWidget(widget)
    widget.show()
    qtbot.waitUntil(lambda: widget.isVisible(), timeout=1000)
    staging_manager.add_image_ids([1, 2])

    combo = widget._overlay_bar._resolution_combo
    choices = [combo.itemText(i) for i in range(combo.count())]
    assert choices == ["512", "1024", "1536"]
    export_service.get_available_resolutions.assert_called_with([1, 2])


@pytest.mark.gui
def test_dataset_tab_button_requests_dataset_tab(qtbot, export_tab_with_staging) -> None:
    """版の管理はデータセットタブへ移した (#1683)。旧 Kohya 版ボタンは切り替えの導線になる。"""
    tab, _ = export_tab_with_staging

    assert tab._kohya_export_button.objectName() == "openDatasetTabButton"
    assert tab._kohya_export_button.isEnabled()
    with qtbot.waitSignal(tab.dataset_tab_requested, timeout=1000):
        tab._kohya_export_button.click()


@pytest.mark.gui
def test_export_tab_no_longer_opens_kohya_version_dialog() -> None:
    """エクスポートタブは版管理ダイアログを持たない (入口はデータセットタブ, #1683)。"""
    import lorairo.gui.tab.export_tab as export_tab_module

    assert not hasattr(export_tab_module, "KohyaVersionExportDialog")
    assert not hasattr(ExportTabWidget, "open_kohya_version_export_dialog")


@pytest.mark.gui
def test_export_non_empty_directory_asks_confirmation(
    qtbot,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
    service_container: Mock,
    staging_manager: StagingStateManager,
) -> None:
    """#1562: 既存ファイルがある出力先フォルダでは上書き・追加出力の確認ダイアログを表示する。"""
    from PySide6.QtWidgets import QFileDialog, QMessageBox

    out_dir = tmp_path / "non_empty_out"
    out_dir.mkdir()
    (out_dir / "existing.txt").write_text("tag1", encoding="utf-8")

    monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *a, **k: str(out_dir))
    monkeypatch.setattr(QMessageBox, "information", lambda *a, **k: QMessageBox.StandardButton.Ok)
    export_service = service_container.dataset_export_service
    export_service.export_with_criteria.return_value = str(out_dir)

    asked: list[str] = []
    decision = QMessageBox.StandardButton.No

    def fake_question(_parent, _title, text, *_args, **_kwargs):
        asked.append(str(text))
        return decision

    monkeypatch.setattr(QMessageBox, "question", fake_question)

    widget = ExportTabWidget(service_container=service_container, staging_state_manager=staging_manager)
    qtbot.addWidget(widget)
    staging_manager.add_image_ids([1, 2])
    monkeypatch.setattr(widget, "_start_export_worker", lambda worker: worker.run())

    # 1. No でキャンセルされた場合はエクスポートを実行しない
    widget._overlay_bar._export_btn.click()
    assert len(asked) == 1
    assert (
        "指定した出力先フォルダには既にファイルが存在します。上書き・追加出力しますか？"  # noqa: RUF001
        in asked[0]
    )
    assert not export_service.export_with_criteria.called

    # 2. Yes で承認された場合はエクスポートを実行し、_last_export_dir を保存する
    decision = QMessageBox.StandardButton.Yes
    widget._overlay_bar._export_btn.click()
    assert len(asked) == 2
    assert export_service.export_with_criteria.called
    assert widget._last_export_dir == str(out_dir)


@pytest.mark.gui
def test_render_thumbnails_uses_batch_metadata_and_caches_across_filter_changes(
    qtbot, service_container: Mock, staging_manager: StagingStateManager
) -> None:
    """_populate で get_images_metadata_batch / get_low_res_image_paths_batch を一括取得し、
    タグ絞り込みの切り替えでは DB を再クエリしない (#1546)。"""
    db_manager = Mock()
    db_manager.get_images_metadata_batch.side_effect = lambda ids: [
        {"id": iid, "stored_image_path": f"/orig/{iid}.png"} for iid in ids
    ]
    db_manager.get_low_res_image_paths_batch.side_effect = lambda ids: {
        iid: f"/thumb/{iid}_512.webp" for iid in ids
    }
    db_manager.get_rejected_tags.return_value = []

    tab = ExportTabWidget(
        service_container=service_container,
        db_manager=db_manager,
        staging_state_manager=staging_manager,
    )
    qtbot.addWidget(tab)
    tab._staging_tag_panel.load_tags = Mock()
    tab._thumbnail_selector.load_thumbnails_from_paths = Mock()
    tab._aggregation_service = Mock()
    tab._selected_image_details_widget._refinement_service = None

    tab._populate([1, 2, 3])

    db_manager.get_images_metadata_batch.assert_called_once_with([1, 2, 3])
    db_manager.get_low_res_image_paths_batch.assert_called_once_with([1, 2, 3])
    db_manager.get_image_metadata.assert_not_called()
    assert tab._staged_low_res_paths == {
        1: "/thumb/1_512.webp",
        2: "/thumb/2_512.webp",
        3: "/thumb/3_512.webp",
    }

    # タグ絞り込みと解除を繰り返してもキャッシュから解決し DB 再クエリしない
    db_manager.get_images_metadata_batch.reset_mock()
    db_manager.get_low_res_image_paths_batch.reset_mock()
    tab._aggregation_service.images_with_tag.return_value = [2]

    tab._staging_tag_panel.filter_tag_changed.emit("smile")
    tab._staging_tag_panel.filter_tag_changed.emit(None)

    db_manager.get_images_metadata_batch.assert_not_called()
    db_manager.get_low_res_image_paths_batch.assert_not_called()
    db_manager.get_image_metadata.assert_not_called()


@pytest.mark.gui
def test_staged_metadata_cache_invalidated_on_db_reject_and_kohya_mutation(
    qtbot, monkeypatch, service_container: Mock, staging_manager: StagingStateManager
) -> None:
    """DB reject および Kohya タグ更新時にステージングメタデータキャッシュを再取得する (#1546)。"""
    from PySide6.QtWidgets import QMessageBox

    db_manager = Mock()
    db_manager.get_images_metadata_batch.side_effect = lambda ids: [
        {"id": iid, "stored_image_path": f"/orig/{iid}.png"} for iid in ids
    ]
    db_manager.get_low_res_image_paths_batch.return_value = {}
    db_manager.soft_reject_tag_batch.return_value = 2
    db_manager.get_rejected_tags.return_value = []

    tab = ExportTabWidget(
        service_container=service_container,
        db_manager=db_manager,
        staging_state_manager=staging_manager,
    )
    qtbot.addWidget(tab)
    tab._staging_tag_panel.load_tags = Mock()
    tab._thumbnail_selector.load_thumbnails_from_paths = Mock()
    tab._aggregation_service = Mock()
    tab._selected_image_details_widget._refinement_service = None

    tab._image_ids = [1, 2]
    tab._populate([1, 2])
    assert db_manager.get_images_metadata_batch.call_count == 1

    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.StandardButton.Yes)
    tab._on_db_reject_everywhere("smile")
    assert db_manager.get_images_metadata_batch.call_count == 2

    tab.refresh_after_dataset_tags_mutated()
    assert db_manager.get_images_metadata_batch.call_count == 3


@pytest.mark.gui
def test_export_tab_refresh_invalidates_cache_even_when_image_ids_unchanged(
    qtbot, service_container: Mock, staging_manager: StagingStateManager
) -> None:
    """refresh() は staged_ids が同一でもメタデータキャッシュを破棄し再取得する (#1546 Codex P2)。"""
    db_manager = Mock()
    db_manager.get_images_metadata_batch.side_effect = lambda ids: [
        {"id": iid, "stored_image_path": f"/orig/{iid}.png"} for iid in ids
    ]
    db_manager.get_low_res_image_paths_batch.return_value = {}

    tab = ExportTabWidget(
        service_container=service_container,
        db_manager=db_manager,
        staging_state_manager=staging_manager,
    )
    qtbot.addWidget(tab)
    tab._staging_tag_panel.load_tags = Mock()
    tab._thumbnail_selector.load_thumbnails_from_paths = Mock()
    tab._aggregation_service = Mock()
    tab._selected_image_details_widget._refinement_service = None

    staging_manager.add_image_ids([1, 2])
    tab.show()

    assert db_manager.get_images_metadata_batch.call_count == 1
    assert set(tab._staged_metadata_by_id.keys()) == {1, 2}

    # staged_ids が変わっていなくても refresh() でキャッシュが破棄され再取得される
    tab.refresh()
    assert db_manager.get_images_metadata_batch.call_count == 2
    assert set(tab._staged_metadata_by_id.keys()) == {1, 2}

    # 絞り込み切り替え時は再クエリせずキャッシュが維持される
    db_manager.get_images_metadata_batch.reset_mock()
    tab._aggregation_service.images_with_tag.return_value = [1]
    tab._staging_tag_panel.filter_tag_changed.emit("tag")
    tab._staging_tag_panel.filter_tag_changed.emit(None)
    db_manager.get_images_metadata_batch.assert_not_called()


@pytest.mark.gui
def test_export_tab_refresh_preserves_active_filter_tag(
    qtbot, service_container: Mock, staging_manager: StagingStateManager
) -> None:
    """refresh() で staged_ids が同一のときアクティブなタグ絞り込みが維持される (#1546 Codex P2)。"""
    db_manager = Mock()
    db_manager.get_images_metadata_batch.side_effect = lambda ids: [
        {"id": iid, "stored_image_path": f"/orig/{iid}.png"} for iid in ids
    ]
    db_manager.get_low_res_image_paths_batch.return_value = {}

    tab = ExportTabWidget(
        service_container=service_container,
        db_manager=db_manager,
        staging_state_manager=staging_manager,
    )
    qtbot.addWidget(tab)
    tab._staging_tag_panel.load_tags = Mock(
        side_effect=lambda ids: tab._staging_tag_panel.filter_tag_changed.emit(None)
    )
    tab._thumbnail_selector.load_thumbnails_from_paths = Mock()
    tab._aggregation_service = Mock()
    tab._aggregation_service.images_with_tag.return_value = [1]
    tab._selected_image_details_widget._refinement_service = None

    staging_manager.add_image_ids([1, 2])
    tab.show()

    # タグ "tag1" で絞り込みを適用
    tab._on_filter_tag_changed("tag1")
    assert tab._active_filter_tag == "tag1"
    assert tab._filtered_ids == [1]

    # refresh() 後もアクティブタグと filtered_ids が保持される
    tab.refresh()
    assert tab._active_filter_tag == "tag1"
    assert tab._filtered_ids == [1]


@pytest.mark.gui
def test_export_uses_configured_export_directory_as_initial_dir(
    qtbot, monkeypatch, service_container: Mock, staging_manager: StagingStateManager, tmp_path
) -> None:
    """Issue #1566: config_service.get_export_directory() が QFileDialog の初期パスに渡される。"""
    from PySide6.QtCore import QSettings
    from PySide6.QtWidgets import QFileDialog

    QSettings("LoRAIro", "LoRAIro").remove("export/last_output_dir")
    configured_dir = tmp_path / "configured_exports"
    service_container.config_service = Mock()
    service_container.config_service.get_export_directory.return_value = configured_dir

    captured_args: list[tuple[object, ...]] = []

    def fake_get_dir(*args: object, **_kwargs: object) -> str:
        captured_args.append(args)
        return ""

    monkeypatch.setattr(QFileDialog, "getExistingDirectory", fake_get_dir)

    widget = ExportTabWidget(service_container=service_container, staging_state_manager=staging_manager)
    qtbot.addWidget(widget)
    staging_manager.add_image_ids([1, 2])

    widget._overlay_bar._export_btn.click()

    assert len(captured_args) == 1
    assert captured_args[0][2] == str(configured_dir)


# ------------------------------------------------------------------
# 一括タグ追加・スコープ別 reject・キャプション直接/一括編集 (#1685)
# ------------------------------------------------------------------


class _FakeWriteService:
    """ImageDBWriteService の代わりに呼び出しを記録する書き込みサービス。"""

    calls: ClassVar[list[tuple[str, tuple[object, ...]]]] = []
    add_ok: ClassVar[bool] = True

    def __init__(self, _db_manager: object) -> None:
        pass

    def add_tag_batch(self, image_ids: list[int], tag: str) -> bool:
        _FakeWriteService.calls.append(("add_tag_batch", (list(image_ids), tag)))
        return _FakeWriteService.add_ok

    def save_manual_caption(self, image_id: int, caption: str) -> bool:
        _FakeWriteService.calls.append(("save_manual_caption", (image_id, caption)))
        return True

    def edit_caption(self, image_id: int, caption_id: int, text: str, *, expected_text: str) -> bool:
        _FakeWriteService.calls.append(("edit_caption", (image_id, caption_id, text, expected_text)))
        return True


@pytest.fixture
def db_tab(
    qtbot, monkeypatch: pytest.MonkeyPatch, service_container: Mock, staging_manager: StagingStateManager
) -> ExportTabWidget:
    """db_manager 付きでステージング [1, 2, 3] を表示したタブ (書き込みは _FakeWriteService)。"""
    captions = {
        1: [{"id": 11, "caption": "a girl", "is_edited_manually": False, "rejected_at": None}],
        2: [],
        3: [],
    }
    db_manager = Mock()
    db_manager.get_images_metadata_batch.side_effect = lambda ids: [
        {"id": iid, "stored_image_path": f"/orig/{iid}.png", "captions": captions.get(iid, [])}
        for iid in ids
    ]
    db_manager.get_low_res_image_paths_batch.return_value = {}
    db_manager.soft_reject_tag_batch.return_value = 1
    _FakeWriteService.calls = []
    _FakeWriteService.add_ok = True
    monkeypatch.setattr("lorairo.gui.tab.export_tab.ImageDBWriteService", _FakeWriteService)
    tab = ExportTabWidget(
        service_container=service_container,
        db_manager=db_manager,
        staging_state_manager=staging_manager,
    )
    qtbot.addWidget(tab)
    tab._staging_tag_panel.load_tags = Mock()
    tab._thumbnail_selector.load_thumbnails_from_paths = Mock()
    tab._aggregation_service = Mock()
    tab._aggregation_service.images_with_tag.return_value = [2, 3]
    tab._dataset_state_manager.refresh_images = Mock()
    tab._image_ids = [1, 2, 3]
    tab._populate([1, 2, 3])
    return tab


@pytest.mark.gui
def test_export_tab_enables_inline_caption_editor(db_tab: ExportTabWidget) -> None:
    """右ペインにキャプション直接編集欄が差し込まれること (モーダル不要)。"""
    assert db_tab.selected_image_details_widget.inline_caption_editor is not None


@pytest.mark.gui
def test_caption_batch_bar_toggles(qtbot, db_tab: ExportTabWidget) -> None:
    """キャプション一括編集バーは既定で閉じ、トグルで開くこと (縦幅を編集領域へ譲る)。"""
    db_tab.show()
    qtbot.waitExposed(db_tab)
    assert not db_tab._caption_batch_bar.isVisible()
    db_tab._caption_batch_toggle.click()
    assert db_tab._caption_batch_bar.isVisible()


@pytest.mark.gui
@pytest.mark.parametrize(
    ("scope", "expected_ids"),
    [("all", [1, 2, 3]), ("filtered", [2, 3]), ("selected", [3, 1])],
)
def test_db_add_tags_applies_to_scope(db_tab: ExportTabWidget, scope: str, expected_ids: list[int]) -> None:
    """一括タグ追加は適用先スコープの画像へタグごとに add_tag_batch し、集計とキャッシュを更新する。"""
    db_tab._on_filter_tag_changed("smile")  # 絞り込み結果 = [2, 3]
    db_tab._dataset_state_manager._selected_image_ids = [3, 1]
    db_tab._on_db_add_tags(["blue sky", "smile"], scope)

    expected_order = [iid for iid in [1, 2, 3] if iid in expected_ids]
    assert _FakeWriteService.calls == [
        ("add_tag_batch", (expected_order, "blue sky")),
        ("add_tag_batch", (expected_order, "smile")),
    ]
    db_tab._dataset_state_manager.refresh_images.assert_called_with(expected_order)
    # 絞り込みは維持される
    assert db_tab._active_filter_tag == "smile"


@pytest.mark.gui
def test_db_add_tags_warns_without_targets_and_on_failure(
    monkeypatch: pytest.MonkeyPatch, db_tab: ExportTabWidget
) -> None:
    warned: list[str] = []
    monkeypatch.setattr("lorairo.gui.tab.export_tab.show_warning", lambda _p, _t, msg: warned.append(msg))
    db_tab._dataset_state_manager._selected_image_ids = []
    db_tab._dataset_state_manager.clear_current_image()
    db_tab._on_db_add_tags(["x"], "selected")
    assert _FakeWriteService.calls == []
    assert warned == ["適用先の画像がありません。"]

    _FakeWriteService.add_ok = False
    db_tab._on_db_add_tags(["x"], "all")
    assert "x" in warned[-1]


@pytest.mark.gui
def test_panel_batch_add_signal_reaches_tab(db_tab: ExportTabWidget) -> None:
    """左ペインの一括追加ボタンから DB 書き込みまで配線されていること。"""
    panel = db_tab.staging_tag_panel
    panel._batch_tag_edit.setText("smile")
    panel._batch_add_btn.click()
    assert _FakeWriteService.calls == [("add_tag_batch", ([1, 2, 3], "smile"))]


@pytest.mark.gui
def test_db_reject_uses_panel_scope(monkeypatch: pytest.MonkeyPatch, db_tab: ExportTabWidget) -> None:
    """reject(DB) は左ペインの適用先スコープ (ここでは絞り込み結果) の画像だけに適用されること。"""
    from PySide6.QtWidgets import QMessageBox

    messages: list[str] = []

    def fake_question(_parent, _title, text, *_args, **_kwargs):
        messages.append(text)
        return QMessageBox.StandardButton.Yes

    monkeypatch.setattr(QMessageBox, "question", fake_question)
    db_tab._on_filter_tag_changed("smile")
    db_tab.staging_tag_panel.set_db_target_scope("filtered")
    db_tab._on_db_reject_everywhere("smile")

    db_tab._db_manager.soft_reject_tag_batch.assert_called_once_with([2, 3], "smile")
    assert "絞り込み結果の 2 枚" in messages[0]


@pytest.mark.gui
def test_caption_batch_apply_writes_and_reports(
    monkeypatch: pytest.MonkeyPatch, db_tab: ExportTabWidget
) -> None:
    """未設定への設定: 確認後、未設定画像だけ新規作成し、結果件数を通知すること。"""
    from PySide6.QtWidgets import QMessageBox

    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.StandardButton.Yes)
    infos: list[str] = []
    monkeypatch.setattr(
        "lorairo.gui.tab.export_tab.show_information", lambda _p, _t, msg: infos.append(msg)
    )

    db_tab._on_caption_batch_apply("set_if_empty", "default caption", "", "all")

    assert _FakeWriteService.calls == [
        ("save_manual_caption", (2, "default caption")),
        ("save_manual_caption", (3, "default caption")),
    ]
    assert infos == ["更新: 2 枚 / 変更なし: 1 枚 / 失敗: 0 枚"]
    db_tab._dataset_state_manager.refresh_images.assert_called_with([2, 3])


@pytest.mark.gui
def test_caption_batch_apply_edits_existing_row(
    monkeypatch: pytest.MonkeyPatch, db_tab: ExportTabWidget
) -> None:
    """末尾追記: 既存のエクスポート用キャプション行を edit_caption で書き換えること。"""
    from PySide6.QtWidgets import QMessageBox

    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.StandardButton.Yes)
    monkeypatch.setattr("lorairo.gui.tab.export_tab.show_information", lambda *a, **k: None)
    db_tab._dataset_state_manager._selected_image_ids = [1]

    db_tab._caption_batch_bar.set_mode("append")
    db_tab._caption_batch_bar.set_inputs("smiling.")
    db_tab._caption_batch_bar._apply_btn.click()

    assert _FakeWriteService.calls == [("edit_caption", (1, 11, "a girl smiling.", "a girl"))]


@pytest.mark.gui
def test_caption_batch_apply_cancel_does_not_write(
    monkeypatch: pytest.MonkeyPatch, db_tab: ExportTabWidget
) -> None:
    from PySide6.QtWidgets import QMessageBox

    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.StandardButton.No)
    db_tab._on_caption_batch_apply("append", "x", "", "all")
    assert _FakeWriteService.calls == []


@pytest.mark.gui
def test_scope_counts_reflect_selection(db_tab: ExportTabWidget) -> None:
    """選択変化で左ペインとキャプション一括編集の「選択中」件数が更新されること。"""
    db_tab._dataset_state_manager.set_selected_images([2, 3])
    assert db_tab.staging_tag_panel._db_scope_combo.itemText(2) == "選択中の画像 (2 枚)"
    assert db_tab._caption_batch_bar._scope_combo.itemText(0) == "選択中の画像 (2 枚)"


@pytest.mark.gui
def test_on_tag_db_ready_wires_panel_translation(db_tab: ExportTabWidget) -> None:
    """tag DB 準備完了後に左ペインへ翻訳リーダーが渡ること。"""
    reader = Mock()
    reader.get_tag_languages.return_value = ["ja"]
    db_tab._service_container.db_manager.annotation_repo.peek_merged_reader.return_value = reader
    db_tab._selected_image_details_widget.set_merged_reader = Mock()
    db_tab.on_tag_db_ready()
    assert db_tab.staging_tag_panel._reader is reader
    assert db_tab.staging_tag_panel._language_combo.isEnabled()


@pytest.mark.gui
def test_staging_change_loads_score_label_sources_into_overlay_bar(
    qtbot, monkeypatch, service_container: Mock, staging_manager: StagingStateManager
) -> None:
    """ステージング集合が変わると get_tag_sources と同じタイミングで get_score_label_sources が呼ばれる (#1765)。"""
    service_container.dataset_export_service.get_score_label_sources.return_value = [
        ScoreLabelSource("pony_v7_aesthetic", 2)
    ]
    widget = _prepare_source_export(qtbot, monkeypatch, service_container, staging_manager)

    service_container.dataset_export_service.get_score_label_sources.assert_called_with([1, 2, 3])
    assert widget._overlay_bar._quality_tag_combo.count() == 2
    assert widget._overlay_bar._quality_tag_combo.itemData(1) == "pony_v7_aesthetic"


@pytest.mark.gui
@pytest.mark.parametrize("export_format", ["txt_separate", "txt_merged", "txt_candidates"])
def test_export_txt_passes_selected_quality_tag_model(
    qtbot,
    monkeypatch,
    service_container: Mock,
    staging_manager: StagingStateManager,
    export_format: str,
) -> None:
    """TXT 系形式で品質タグを選ぶと worker 経由で quality_tag_model が渡る (#1765)。"""
    service_container.dataset_export_service.get_score_label_sources.return_value = [
        ScoreLabelSource("pony_v7_aesthetic", 3)
    ]
    widget = _prepare_source_export(qtbot, monkeypatch, service_container, staging_manager)
    fmt_combo = widget._overlay_bar._format_combo
    fmt_combo.setCurrentIndex(fmt_combo.findData(export_format))
    q_combo = widget._overlay_bar._quality_tag_combo
    q_combo.setCurrentIndex(q_combo.findData("pony_v7_aesthetic"))

    widget._overlay_bar._export_btn.click()

    _, kwargs = service_container.dataset_export_service.export_with_criteria.call_args
    assert kwargs["quality_tag_model"] == "pony_v7_aesthetic"


@pytest.mark.gui
def test_export_json_does_not_pass_quality_tag_model(
    qtbot,
    monkeypatch,
    service_container: Mock,
    staging_manager: StagingStateManager,
) -> None:
    """JSON 形式では worker が export_with_criteria に quality_tag_model を渡さない (#1765)。"""
    service_container.dataset_export_service.get_score_label_sources.return_value = [
        ScoreLabelSource("pony_v7_aesthetic", 3)
    ]
    widget = _prepare_source_export(qtbot, monkeypatch, service_container, staging_manager)
    fmt_combo = widget._overlay_bar._format_combo
    fmt_combo.setCurrentIndex(fmt_combo.findData("json"))
    q_combo = widget._overlay_bar._quality_tag_combo
    q_combo.setCurrentIndex(q_combo.findData("pony_v7_aesthetic"))

    widget._overlay_bar._export_btn.click()

    _, kwargs = service_container.dataset_export_service.export_with_criteria.call_args
    assert "quality_tag_model" not in kwargs


@pytest.mark.gui
def test_preview_includes_quality_tag_from_current_image_score_labels(
    qtbot, monkeypatch, service_container: Mock, staging_manager: StagingStateManager
) -> None:
    """選択画像の score_labels がプレビューに引き継がれ、品質タグ選択で先頭に反映される (#1765)。"""
    service_container.dataset_export_service.get_score_label_sources.return_value = [
        ScoreLabelSource("pony_v7_aesthetic", 2)
    ]
    widget = _prepare_source_export(qtbot, monkeypatch, service_container, staging_manager)
    widget._on_current_image_data_changed(
        {
            "id": 1,
            "tags": [{"tag": "1girl", "model_id": 1}],
            "score_labels": [{"model": "pony_v7_aesthetic", "label": "score_8"}],
        }
    )
    assert widget._overlay_bar._preview.toPlainText() == "1girl"

    q_combo = widget._overlay_bar._quality_tag_combo
    q_combo.setCurrentIndex(q_combo.findData("pony_v7_aesthetic"))
    assert widget._overlay_bar._preview.toPlainText() == "score_8, 1girl"


@pytest.mark.gui
def test_export_finished_reports_quality_tag_missing_count(
    qtbot, monkeypatch, service_container: Mock, staging_manager: StagingStateManager
) -> None:
    """品質タグ選択時は完了メッセージに品質タグ未付与件数を表示する (#1765)。"""
    service_container.dataset_export_service.get_score_label_sources.return_value = [
        ScoreLabelSource("pony_v7_aesthetic", 1)
    ]
    infos: list[str] = []
    monkeypatch.setattr(
        "lorairo.gui.tab.export_tab.show_information", lambda _p, _t, msg: infos.append(msg)
    )
    widget = _prepare_source_export(qtbot, monkeypatch, service_container, staging_manager)

    def _mock_export(**kwargs):
        report = kwargs["report"]
        report.quality_tag_missing_ids.extend([2, 3])
        for iid in [1, 2, 3]:
            report.completed[iid] = {"txt"}
        return "/tmp/export_out"

    service_container.dataset_export_service.export_with_criteria.side_effect = _mock_export
    q_combo = widget._overlay_bar._quality_tag_combo
    q_combo.setCurrentIndex(q_combo.findData("pony_v7_aesthetic"))
    widget._overlay_bar._export_btn.click()

    assert len(infos) == 1
    assert "品質タグ未付与: 2 件" in infos[0]

    # 「付けない」のときは品質タグ未付与行を表示しない
    infos.clear()
    q_combo.setCurrentIndex(0)
    widget._overlay_bar._export_btn.click()
    assert len(infos) == 1
    assert "品質タグ未付与" not in infos[0]

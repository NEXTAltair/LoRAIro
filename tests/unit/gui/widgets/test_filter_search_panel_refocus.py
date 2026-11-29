"""検索の絞り込みパネルの組み直し (Issue #1681) の GUI テスト。

折りたたみのまとまり・「効いている条件」の一覧と個別解除・常に見える「検索実行」「クリア」・
レーティングの整理・最低解像度・データセット / 版の絞り込み・お気に入りの互換を、
offscreen の実 widget で確かめる。(QMessageBox は tests/unit/gui/conftest.py の autouse でモック済み)
"""

from __future__ import annotations

from unittest.mock import Mock

import pytest
from PySide6.QtCore import QPoint, Qt

from lorairo.database.repository.dataset import VersionSummary
from lorairo.domain.registration_date_range import PRESET_LAST_7_DAYS
from lorairo.gui.services.search_filter_service import SearchFilterService
from lorairo.gui.widgets.ds_removable_chip import RemovableChip
from lorairo.gui.widgets.filter_search_panel import FilterSearchPanel
from lorairo.gui.workers.search_facets_worker import SearchFacetsResult
from lorairo.services import search_condition_summary as summary

pytestmark = [pytest.mark.unit, pytest.mark.gui]

_SECTION_KEYS = ["image_state", "rating_score", "resolution", "date", "dataset", "model", "generation"]


@pytest.fixture()
def panel(qtbot):
    widget = FilterSearchPanel()
    qtbot.addWidget(widget)
    # 実サービスで条件を組む (DB は使わない)。ファセット取得 worker は起動しない
    widget.search_filter_service = SearchFilterService(db_manager=Mock(), model_selection_service=Mock())
    yield widget
    widget.shutdown()


def _version(dataset: str, name: str, version_id: int, *, images: int = 3, working: bool = False):
    return VersionSummary(
        version_id=version_id,
        version_name=name,
        dataset_id=1 if dataset == "char_a" else 2,
        dataset_name=dataset,
        parent_version_id=None,
        created_at=None,
        folder_count=1,
        image_count=images,
        is_working=working,
    )


def _versions() -> list[VersionSummary]:
    return [
        _version("char_a", "v1", 1),
        _version("char_a", "v2", 2, images=5),
        _version("char_a", "draft", 3, working=True),
        _version("style_b", "v1", 4),
    ]


def _chips(panel: FilterSearchPanel) -> list[RemovableChip]:
    layout = panel._active_conditions_layout
    chips = []
    for i in range(layout.count()):
        item = layout.itemAt(i)
        widget = item.widget() if item is not None else None
        if isinstance(widget, RemovableChip):
            chips.append(widget)
    return chips


def _chip_keys(panel: FilterSearchPanel) -> list[str]:
    return [str(chip.property("conditionKey")) for chip in _chips(panel)]


def _visible_in_panel(panel: FilterSearchPanel, widget) -> bool:
    """widget が実際に表示され、パネルの領域内に収まっているか。"""
    if not widget.isVisible():
        return False
    top_left = widget.mapTo(panel, QPoint(0, 0))
    bottom_right = widget.mapTo(panel, QPoint(widget.width() - 1, widget.height() - 1))
    return panel.rect().contains(top_left) and panel.rect().contains(bottom_right)


class TestLayout:
    def test_keyword_area_is_outside_scroll_and_sections_start_collapsed(self, panel):
        """キーワード欄は折りたたまずスクロール領域の外にあり、その他のまとまりは閉じて始まる。"""
        assert not panel.ui.scrollAreaFilters.isAncestorOf(panel.ui.lineEditSearch)
        assert panel.ui.frameKeyword.isAncestorOf(panel.ui.lineEditSearch)
        for key in _SECTION_KEYS:
            assert panel.is_section_expanded(key) is False
        assert panel.ui.bodyImageState.isHidden()

    def test_section_toggle_shows_body(self, qtbot, panel):
        qtbot.mouseClick(panel.ui.toggleDataset, Qt.MouseButton.LeftButton)
        assert panel.is_section_expanded("dataset") is True
        assert not panel.ui.bodyDataset.isHidden()

    def test_aspect_ratio_combo_removed(self, panel):
        """アスペクト比コンボと固定サイズの解像度コンボは無い。"""
        assert not hasattr(panel.ui, "comboAspectRatio")
        assert not hasattr(panel.ui, "comboResolution")

    def test_apply_and_clear_visible_regardless_of_scroll(self, qtbot, panel):
        """「検索実行」「クリア」はスクロール領域の外にあり、スクロール位置によらず見える (offscreen 実測)。"""
        panel.resize(360, 420)
        panel.show()
        qtbot.waitExposed(panel)
        for key in _SECTION_KEYS:
            panel.set_section_expanded(key, True)
        scrollbar = panel.ui.scrollAreaFilters.verticalScrollBar()
        qtbot.waitUntil(lambda: scrollbar.maximum() > 0, timeout=3000)

        assert not panel.ui.scrollAreaFilters.isAncestorOf(panel.ui.buttonApply)
        for position in (scrollbar.maximum(), scrollbar.minimum(), scrollbar.maximum() // 2):
            scrollbar.setValue(position)
            qtbot.wait(10)
            assert _visible_in_panel(panel, panel.ui.buttonApply)
            assert _visible_in_panel(panel, panel.ui.buttonClear)
            assert _visible_in_panel(panel, panel.ui.lineEditSearch)


class TestActiveConditions:
    def test_no_conditions_shows_placeholder(self, panel):
        assert _chips(panel) == []
        assert not panel.ui.labelNoActiveConditions.isHidden()

    def test_changed_condition_appears_as_chip_and_counts_in_section_title(self, panel):
        panel.ui.checkboxOnlyUntagged.setChecked(True)
        panel._rating_chips.set_value("PG")

        assert _chip_keys(panel) == [summary.KEY_ONLY_UNTAGGED, summary.KEY_MANUAL_RATING]
        assert panel.ui.labelNoActiveConditions.isHidden()
        assert panel.ui.toggleImageState.text() == "画像の状態 (1)"
        assert panel.ui.toggleRatingScore.text() == "レーティングとスコア (1)"
        assert panel.ui.toggleDate.text() == "登録日"

    def test_keywords_are_not_listed_as_chips(self, panel):
        """キーワードは最上段の入力欄に見えているので、一覧には出さない。"""
        panel.ui.lineEditSearch.setText("1girl")
        assert _chips(panel) == []

    def test_remove_chip_clears_only_that_condition_without_search(self, qtbot, panel, monkeypatch):
        searches: list[int] = []
        monkeypatch.setattr(panel, "_on_search_requested", lambda: searches.append(1))
        panel.ui.checkboxOnlyUntagged.setChecked(True)
        panel.ui.checkboxExcludeDuplicates.setChecked(True)
        (untagged_chip,) = [
            c for c in _chips(panel) if c.property("conditionKey") == summary.KEY_ONLY_UNTAGGED
        ]

        qtbot.mouseClick(untagged_chip._remove_btn, Qt.MouseButton.LeftButton)

        assert panel.ui.checkboxOnlyUntagged.isChecked() is False
        assert panel.ui.checkboxExcludeDuplicates.isChecked() is True
        assert _chip_keys(panel) == [summary.KEY_EXCLUDE_DUPLICATES]
        assert searches == []

    @pytest.mark.parametrize(
        ("setup", "key"),
        [
            (lambda p: p._ai_rating_chips.set_value("UNRATED"), summary.KEY_AI_RATING),
            (lambda p: p.score_range_slider.slider.setValue((200, 800)), summary.KEY_SCORE),
            (lambda p: p._restore_min_resolution(1024, "short"), summary.KEY_MIN_RESOLUTION),
            (lambda p: p._on_date_preset_selected(PRESET_LAST_7_DAYS), summary.KEY_DATE),
            (lambda p: p._search_facets_sidebar._error_buttons[1].click(), summary.KEY_ERROR_STATE),
            (lambda p: p._search_facets_sidebar._reviewed_buttons[2].click(), summary.KEY_REVIEWED),
            (lambda p: p.ui.lineEditGenerationLora.setText("lineart"), summary.KEY_GENERATION_LORA),
        ],
    )
    def test_every_listed_condition_can_be_removed(self, panel, setup, key):
        setup(panel)
        assert key in _chip_keys(panel)

        panel.remove_condition(key)

        assert key not in _chip_keys(panel)
        assert key not in [item.key for item in panel.active_condition_labels()]

    def test_section_with_condition_is_expanded(self, panel):
        """お気に入りの適用などで条件が効いたまとまりは開く。"""
        conditions = panel.get_current_conditions()
        conditions["generation_model"] = "animagine"
        panel.apply_conditions(conditions)
        assert panel.is_section_expanded("generation") is True
        assert panel.is_section_expanded("dataset") is False


class TestPendingChanges:
    def test_pending_label_shows_after_change_and_hides_after_search(self, panel):
        panel.worker_service = Mock()
        panel.worker_service.start_search.return_value = "search_1"

        panel._on_search_requested()
        assert panel.has_pending_changes() is False
        assert panel.ui.labelPendingChanges.isHidden()

        panel.ui.checkboxOnlyUncaptioned.setChecked(True)
        assert panel.has_pending_changes() is True
        assert not panel.ui.labelPendingChanges.isHidden()

        panel._on_search_requested()
        assert panel.has_pending_changes() is False
        assert panel.ui.labelPendingChanges.isHidden()

    @pytest.mark.parametrize(
        "change",
        [
            lambda p: p._search_facets_sidebar._manual_edit_buttons[1].click(),
            lambda p: p._search_facets_sidebar._reviewed_buttons[1].click(),
            lambda p: p._search_facets_sidebar._error_buttons[1].click(),
            lambda p: p._search_facets_sidebar._model_list.item(0).setSelected(True),
        ],
        ids=["manual_edit", "reviewed", "error_state", "model"],
    )
    def test_facet_change_after_search_is_pending(self, panel, change):
        """PR #1690 Codex P2: 検索後にファセットだけを変えても未反映の変更として検出する。"""
        panel._search_facets_sidebar.update_models(["openai/gpt-4o"])
        panel.worker_service = Mock()
        panel.worker_service.start_search.return_value = "search_1"
        panel._on_search_requested()
        assert panel.has_pending_changes() is False

        change(panel)

        assert panel.has_pending_changes() is True
        assert not panel.ui.labelPendingChanges.isHidden()

    @staticmethod
    def _select_data(combo, value) -> None:
        combo.setCurrentIndex(combo.findData(value))

    def _input_changes(self):
        """検索条件になる入力ごとの、利用者と同じ経路での変更 (PR #1690 Codex P2 の棚卸し)。"""

        def sidebar_click(attr: str, index: int):
            return lambda p: getattr(p._search_facets_sidebar, attr)[index].click()

        return {
            "keyword": lambda p: p.ui.lineEditSearch.setText("1girl"),
            "target_tags": lambda p: p.ui.checkboxTags.setChecked(False),
            "target_caption": lambda p: p.ui.checkboxCaption.setChecked(True),
            "tag_logic": lambda p: p.ui.radioOr.setChecked(True),
            "only_untagged": lambda p: p.ui.checkboxOnlyUntagged.setChecked(True),
            "only_uncaptioned": lambda p: p.ui.checkboxOnlyUncaptioned.setChecked(True),
            "exclude_duplicates": lambda p: p.ui.checkboxExcludeDuplicates.setChecked(True),
            "manual_edit": sidebar_click("_manual_edit_buttons", 1),
            "reviewed": sidebar_click("_reviewed_buttons", 1),
            "review_warnings": sidebar_click("_review_warnings_buttons", 1),
            "error_state": sidebar_click("_error_buttons", 1),
            "model": lambda p: p._search_facets_sidebar._model_list.item(0).setSelected(True),
            "manual_rating": lambda p: p._rating_chips._buttons["PG"].click(),
            "ai_rating": lambda p: p._ai_rating_chips._buttons["UNRATED"].click(),
            "rating_combine": lambda p: p._rating_combine_toggle._on_click("or"),
            "score": lambda p: p.score_range_slider.slider.setValue((100, 900)),
            "min_resolution": lambda p: self._select_data(p.ui.comboMinResolution, 768),
            "min_resolution_side": lambda p: p._min_resolution_side_control._on_click("long"),
            "date_preset": lambda p: p._date_preset_control._on_click(PRESET_LAST_7_DAYS),
            "dataset": lambda p: self._select_data(p.ui.comboDataset, "char_a"),
            "generation_status": lambda p: self._select_data(p.ui.comboGenerationStatus, "parsed"),
            "generation_tool": lambda p: self._select_data(p.ui.comboGenerationTool, "comfyui"),
            "generation_model": lambda p: p.ui.lineEditGenerationModel.setText("anim"),
            "generation_lora": lambda p: p.ui.lineEditGenerationLora.setText("line"),
            "generation_prompt": lambda p: p.ui.lineEditGenerationPrompt.setText("solo"),
        }

    def test_every_input_change_after_search_shows_pending(self, panel):
        """検索後、検索条件になるどの入力を変えても「未反映の変更」の表示が出る。"""
        panel.set_dataset_versions(_versions())
        panel._search_facets_sidebar.update_models(["openai/gpt-4o"])
        panel.worker_service = Mock()
        panel.worker_service.start_search.return_value = "search_1"
        not_shown = []
        for name, change in self._input_changes().items():
            panel._clear_all_inputs()
            panel._on_search_requested()
            assert panel.ui.labelPendingChanges.isHidden(), name

            change(panel)

            if panel.ui.labelPendingChanges.isHidden() or not panel.has_pending_changes():
                not_shown.append(name)
        assert not_shown == []

    def test_dataset_version_change_after_search_shows_pending(self, panel):
        panel.set_dataset_versions(_versions())
        self._select_data(panel.ui.comboDataset, "char_a")
        panel.worker_service = Mock()
        panel.worker_service.start_search.return_value = "search_1"
        panel._on_search_requested()

        self._select_data(panel.ui.comboDatasetVersion, "v2")

        assert not panel.ui.labelPendingChanges.isHidden()

    def test_changing_value_does_not_start_search(self, panel):
        panel.worker_service = Mock()
        panel._rating_chips.set_value("R")
        panel._search_facets_sidebar._manual_edit_buttons[1].click()
        panel.worker_service.start_search.assert_not_called()


class TestRating:
    def test_no_rating_condition_includes_nsfw_and_unrated(self, panel):
        """レーティング条件が無ければ R / X / XXX と未設定の画像も対象にする。"""
        conditions = panel._build_search_conditions_from_ui(show_status=False)
        assert conditions is not None
        criteria = conditions.to_filter_criteria()
        assert criteria.include_nsfw is True
        assert criteria.include_unrated is True
        assert criteria.manual_rating_filter == []

    def test_unrated_only_is_still_selectable(self, panel):
        """「未設定のみ」(番兵 UNRATED) は手動・AI とも選べる。"""
        panel._rating_chips.set_value("UNRATED")
        panel._ai_rating_chips.set_value("UNRATED")
        conditions = panel._build_search_conditions_from_ui(show_status=False)
        assert conditions is not None
        assert conditions.rating_filter == ["UNRATED"]
        assert conditions.ai_rating_filter == ["UNRATED"]
        labels = [item.label for item in panel.active_condition_labels()]
        assert "手動レーティング: 未設定のみ" in labels
        assert "AIレーティング: 未設定のみ" in labels


class TestMinResolution:
    def test_presets(self, panel):
        combo = panel.ui.comboMinResolution
        assert [combo.itemText(i) for i in range(combo.count())] == [
            "指定なし",
            "512px 以上",
            "768px 以上",
            "1024px 以上",
            "1536px 以上",
            "任意…",
        ]
        assert panel._condition_kwargs()["min_resolution"] is None

    def test_short_side_preset_builds_min_short_side(self, panel):
        panel.ui.comboMinResolution.setCurrentIndex(panel.ui.comboMinResolution.findData(1024))
        conditions = panel._build_search_conditions_from_ui(show_status=False)
        assert conditions is not None
        criteria = conditions.to_filter_criteria()
        assert (criteria.min_short_side, criteria.min_long_side, criteria.resolution) == (1024, None, 0)

    def test_custom_value_on_long_side(self, qtbot, panel):
        panel._min_resolution_side_control._on_click("long")
        combo = panel.ui.comboMinResolution
        assert panel.ui.spinMinResolution.isHidden()
        combo.setCurrentIndex(combo.findData("custom"))
        assert not panel.ui.spinMinResolution.isHidden()
        panel.ui.spinMinResolution.setValue(900)

        conditions = panel._build_search_conditions_from_ui(show_status=False)
        assert conditions is not None
        criteria = conditions.to_filter_criteria()
        assert (criteria.min_short_side, criteria.min_long_side) == (None, 900)
        assert "解像度: 長辺 900px 以上" in [item.label for item in panel.active_condition_labels()]


class TestDatasetFilter:
    def test_versions_exclude_working_and_follow_dataset(self, panel):
        panel.set_dataset_versions(_versions())
        datasets = panel.ui.comboDataset
        versions = panel.ui.comboDatasetVersion
        assert [datasets.itemText(i) for i in range(datasets.count())] == ["指定なし", "char_a", "style_b"]
        assert versions.isEnabled() is False

        datasets.setCurrentIndex(datasets.findData("char_a"))

        assert versions.isEnabled() is True
        assert [versions.itemData(i) for i in range(versions.count())] == [None, "v1", "v2"]
        assert versions.itemText(2) == "v2 (5 枚)"

    def test_dataset_and_version_reach_conditions(self, panel):
        panel.set_dataset_versions(_versions())
        panel.ui.comboDataset.setCurrentIndex(panel.ui.comboDataset.findData("char_a"))
        conditions = panel._build_search_conditions_from_ui(show_status=False)
        assert conditions is not None
        assert (conditions.dataset_name, conditions.dataset_version_name) == ("char_a", None)

        panel.ui.comboDatasetVersion.setCurrentIndex(panel.ui.comboDatasetVersion.findData("v2"))
        criteria = panel._build_search_conditions_from_ui(show_status=False).to_filter_criteria()
        assert (criteria.dataset_name, criteria.dataset_version_name) == ("char_a", "v2")
        assert _chip_keys(panel) == [summary.KEY_DATASET, summary.KEY_DATASET_VERSION]

    def test_removing_dataset_chip_clears_version_too(self, panel):
        panel.set_dataset_versions(_versions())
        panel.ui.comboDataset.setCurrentIndex(panel.ui.comboDataset.findData("char_a"))
        panel.ui.comboDatasetVersion.setCurrentIndex(panel.ui.comboDatasetVersion.findData("v1"))

        panel.remove_condition(summary.KEY_DATASET)

        assert panel._condition_kwargs()["dataset_name"] is None
        assert panel._condition_kwargs()["dataset_version_name"] is None
        assert _chip_keys(panel) == []

    def test_facets_reload_keeps_selected_models(self, panel):
        """PR #1690 Codex P2: 取り込み後などにファセットを読み直しても、選択中のモデル条件は外れない。"""
        sidebar = panel._search_facets_sidebar
        sidebar.update_models(["model-a", "model-b"])
        sidebar._model_list.item(1).setSelected(True)
        panel.worker_service = Mock()
        panel.worker_service.start_search.return_value = "search_1"
        panel._on_search_requested()

        panel._facets_generation = 3
        panel._on_facets_loaded(3, SearchFacetsResult(model_ids=["model-c", "model-a"]))

        assert panel._condition_kwargs()["model_filter"] == ["model-b"]
        assert panel.has_pending_changes() is False
        assert summary.KEY_MODEL in _chip_keys(panel)

    def test_facets_result_populates_datasets(self, panel):
        panel._facets_generation = 7
        panel._on_facets_loaded(7, SearchFacetsResult(dataset_versions=_versions()))
        assert panel.ui.comboDataset.findData("style_b") > 0

    def test_reload_keeps_selection_by_name(self, panel):
        panel.set_dataset_versions(_versions())
        panel.ui.comboDataset.setCurrentIndex(panel.ui.comboDataset.findData("char_a"))
        panel.ui.comboDatasetVersion.setCurrentIndex(panel.ui.comboDatasetVersion.findData("v2"))

        panel.set_dataset_versions([*_versions(), _version("char_a", "v3", 9)])

        assert panel._condition_kwargs()["dataset_name"] == "char_a"
        assert panel._condition_kwargs()["dataset_version_name"] == "v2"

    def test_cross_project_query_drops_dataset(self, panel):
        """データセット / 版はプロジェクトごとのものなので、横断検索には渡さない。"""
        panel.set_dataset_versions(_versions())
        panel.ui.comboDataset.setCurrentIndex(panel.ui.comboDataset.findData("char_a"))
        panel.search_filter_service.build_filter_criteria_factory = Mock(return_value=Mock())

        query = panel.build_cross_project_query()

        assert query is not None
        (conditions,), _ = panel.search_filter_service.build_filter_criteria_factory.call_args
        assert conditions.dataset_name is None
        assert "データセット" not in query[1]


class TestWidthIsBounded:
    """PR #1690 Codex P2: 長い条件や名前でパネルの最小幅が広がり、ウィンドウを押し広げない。"""

    def test_long_conditions_do_not_widen_panel(self, qtbot, panel):
        baseline = panel.minimumSizeHint().width()
        panel.ui.lineEditGenerationPrompt.setText("masterpiece, best quality, " * 40)
        models = [f"provider/very-long-model-name-for-width-check-{i:02d}" for i in range(12)]
        panel._search_facets_sidebar.update_models(models)
        for i in range(len(models)):
            panel._search_facets_sidebar._model_list.item(i).setSelected(True)
        panel.set_dataset_versions([_version("d" * 120, "v" * 80, 1)])
        panel.ui.comboDataset.setCurrentIndex(1)

        assert len(_chips(panel)) >= 3
        assert panel.minimumSizeHint().width() <= max(baseline, 400)
        for chip in _chips(panel):
            assert chip.sizeHint().width() < 300
            assert chip._body.toolTip() == chip.text() or not chip._body.text().endswith("…")

    def test_long_favorite_name_does_not_widen_panel(self, panel):
        baseline = panel.minimumSizeHint().width()
        long_name = "お気に入り" * 40
        chip = panel._favorite_filter._build_query_chip(long_name, {"min_resolution": 1024})
        panel._favorite_filter._chip_layout.addWidget(chip)
        panel._favorite_filter.setChecked(True)

        assert chip.sizeHint().width() < 300
        assert panel.minimumSizeHint().width() <= max(baseline, 400)

    def test_panel_fits_narrow_window_with_long_conditions(self, qtbot, panel):
        """スクロール外の枠の中身が長くても、狭い幅のまま「検索実行」がパネル内に見える (offscreen 実測)。"""
        panel.ui.lineEditGenerationPrompt.setText("x" * 800)
        panel.resize(300, 600)
        panel.show()
        qtbot.waitExposed(panel)
        qtbot.wait(20)
        assert panel.width() == 300
        assert _visible_in_panel(panel, panel.ui.buttonApply)


class TestFavorites:
    def test_roundtrip_saves_dataset_and_resolution_by_name(self, panel):
        panel.set_dataset_versions(_versions())
        panel.ui.comboDataset.setCurrentIndex(panel.ui.comboDataset.findData("char_a"))
        panel.ui.comboDatasetVersion.setCurrentIndex(panel.ui.comboDatasetVersion.findData("v1"))
        panel._restore_min_resolution(2000, "long")
        saved = panel.get_current_conditions()
        assert saved["version"] == 3
        assert (saved["dataset_name"], saved["dataset_version_name"]) == ("char_a", "v1")
        assert (saved["min_resolution"], saved["min_resolution_side"]) == (2000, "long")

        panel._clear_all_inputs()
        assert panel.get_current_conditions() != saved
        panel.apply_conditions(saved)

        assert panel.get_current_conditions() == saved
        assert panel.ui.comboMinResolution.currentData() == "custom"

    def test_favorite_before_versions_load_is_kept_and_applied_later(self, panel):
        """PR #1690 Codex P2: 版の一覧が届く前に選んだお気に入りのデータセット / 版を捨てない。"""
        saved = panel.get_current_conditions()
        saved.update({"dataset_name": "char_a", "dataset_version_name": "v2"})

        panel.apply_conditions(saved)

        # 一覧が届く前も条件は名前のまま効いており、「見つからない」通知も出さない
        kwargs = panel._condition_kwargs()
        assert (kwargs["dataset_name"], kwargs["dataset_version_name"]) == ("char_a", "v2")
        assert panel._status_label.isHidden()
        assert summary.KEY_DATASET in _chip_keys(panel)

        panel.set_dataset_versions(_versions())

        assert panel.ui.comboDataset.currentData() == "char_a"
        assert panel.ui.comboDatasetVersion.currentData() == "v2"
        assert panel.get_current_conditions()["dataset_version_name"] == "v2"
        assert panel._status_label.isHidden()

    def test_pending_missing_dataset_is_dropped_after_load(self, panel):
        saved = panel.get_current_conditions()
        saved.update({"dataset_name": "gone", "dataset_version_name": None})
        panel.apply_conditions(saved)

        panel.set_dataset_versions(_versions())

        assert panel._condition_kwargs()["dataset_name"] is None
        assert "gone" in panel._status_label.text()

    def test_pending_dataset_can_be_removed_before_load(self, panel):
        saved = panel.get_current_conditions()
        saved.update({"dataset_name": "char_a", "dataset_version_name": "v2"})
        panel.apply_conditions(saved)

        panel.remove_condition(summary.KEY_DATASET_VERSION)
        assert panel._condition_kwargs()["dataset_version_name"] is None
        panel.remove_condition(summary.KEY_DATASET)
        assert panel._condition_kwargs()["dataset_name"] is None

        panel.set_dataset_versions(_versions())
        assert panel._condition_kwargs()["dataset_name"] is None

    def test_missing_dataset_is_dropped_with_notice(self, panel):
        panel.set_dataset_versions(_versions())
        saved = panel.get_current_conditions()
        saved.update({"dataset_name": "gone", "dataset_version_name": "v1", "only_untagged": True})

        panel.apply_conditions(saved)

        assert panel._condition_kwargs()["dataset_name"] is None
        assert panel.ui.checkboxOnlyUntagged.isChecked() is True
        assert "gone" in panel._status_label.text()
        assert not panel._status_label.isHidden()

    def test_missing_version_keeps_dataset(self, panel):
        panel.set_dataset_versions(_versions())
        saved = panel.get_current_conditions()
        saved.update({"dataset_name": "char_a", "dataset_version_name": "v9"})

        panel.apply_conditions(saved)

        assert panel._condition_kwargs()["dataset_name"] == "char_a"
        assert panel._condition_kwargs()["dataset_version_name"] is None
        assert "v9" in panel._status_label.text()

    def test_version_2_favorite_is_read_without_obsolete_fields(self, panel):
        """版 2 の保存 (固定解像度・アスペクト比・未設定を含める) は、新しい条件なしとして読める。"""
        saved_v2 = {
            "version": 2,
            "search_text": "1girl",
            "search_tags": True,
            "search_caption": False,
            "tag_logic": "and",
            "resolution": "1024x1024",
            "aspect_ratio": "正方形 (1:1)",
            "date_filter_enabled": False,
            "date_range": ["2026-11-01", "2026-11-29"],
            "only_untagged": True,
            "only_uncaptioned": False,
            "exclude_duplicates": False,
            "annotation_review_warnings_only": False,
            "rating_filter": ["PG"],
            "ai_rating_filter": [],
            "rating_combine": "and",
            "include_unrated": False,
            "include_nsfw": False,
            "score_range": [0, 1000],
            "generation_status": "no_metadata",
            "generation_tool": None,
            "generation_model": None,
            "generation_lora": None,
            "generation_prompt": None,
        }

        panel.apply_conditions(saved_v2)

        kwargs = panel._condition_kwargs()
        assert panel.ui.lineEditSearch.text() == "1girl"
        assert kwargs["only_untagged"] is True
        assert kwargs["rating_filter"] == ["PG"]
        assert kwargs["min_resolution"] is None
        assert kwargs["dataset_name"] is None
        # 旧表記 no_metadata は none (生成メタデータなし) として読む
        assert kwargs["generation_status"] == "none"
        criteria = panel._build_search_conditions_from_ui(show_status=False).to_filter_criteria()
        assert criteria.include_unrated is True
        assert criteria.include_nsfw is True

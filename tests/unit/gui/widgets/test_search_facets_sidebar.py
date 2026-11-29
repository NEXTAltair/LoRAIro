from __future__ import annotations

import datetime

import pytest

from lorairo.gui.widgets.search_facets_sidebar import SearchFacetsSidebar


@pytest.mark.unit
@pytest.mark.gui
class TestSearchFacetsSidebar:
    def test_review_warnings_facet_does_not_replace_manual_review(self, qtbot):
        sidebar = SearchFacetsSidebar()
        qtbot.addWidget(sidebar)
        sidebar._reviewed_buttons[1].click()
        with qtbot.waitSignal(sidebar.facets_changed) as emitted:
            sidebar._review_warnings_buttons[1].click()
        assert emitted.args[0]["annotation_review_warnings_only"] is True
        assert emitted.args[0]["reviewed_at_filter"] == "unreviewed"
        sidebar.clear_all()
        assert sidebar.get_facet_values()["annotation_review_warnings_only"] is None

    def test_initial_facet_values_all_none(self, qtbot: pytest.FixtureRequest) -> None:
        """初期状態で全ファセット値が None であることを確認する。"""
        sidebar = SearchFacetsSidebar()
        qtbot.addWidget(sidebar)
        vals = sidebar.get_facet_values()
        assert vals["manual_edit_filter"] is None
        assert vals["reviewed_at_filter"] is None
        assert vals["error_state_filter"] is None
        assert vals["model_filter"] is None
        # 登録日の範囲はファセット値に持たない (スライダーが唯一の状態, ADR 0100)
        assert "created_at_range" not in vals

    def test_facets_changed_signal_emitted_on_radio_change(self, qtbot: pytest.FixtureRequest) -> None:
        """ラジオボタン変更時に facets_changed シグナルが発火することを確認する。"""
        sidebar = SearchFacetsSidebar()
        qtbot.addWidget(sidebar)
        with qtbot.waitSignal(sidebar.facets_changed, timeout=3000):
            sidebar._manual_edit_buttons[1].click()

    def test_get_facet_values_manual_edit_true(self, qtbot: pytest.FixtureRequest) -> None:
        """「あり」選択時に manual_edit_filter が True になることを確認する。"""
        sidebar = SearchFacetsSidebar()
        qtbot.addWidget(sidebar)
        sidebar._manual_edit_buttons[1].click()
        vals = sidebar.get_facet_values()
        assert vals["manual_edit_filter"] is True

    def test_get_facet_values_manual_edit_false(self, qtbot: pytest.FixtureRequest) -> None:
        """「なし」選択時に manual_edit_filter が False になることを確認する。"""
        sidebar = SearchFacetsSidebar()
        qtbot.addWidget(sidebar)
        sidebar._manual_edit_buttons[2].click()
        vals = sidebar.get_facet_values()
        assert vals["manual_edit_filter"] is False

    def test_get_facet_values_reviewed_unreviewed(self, qtbot: pytest.FixtureRequest) -> None:
        """「未レビュー」選択時に reviewed_at_filter が "unreviewed" になることを確認する。"""
        sidebar = SearchFacetsSidebar()
        qtbot.addWidget(sidebar)
        sidebar._reviewed_buttons[1].click()
        vals = sidebar.get_facet_values()
        assert vals["reviewed_at_filter"] == "unreviewed"

    def test_get_facet_values_reviewed_reviewed(self, qtbot: pytest.FixtureRequest) -> None:
        """「済み」選択時に reviewed_at_filter が "reviewed" になることを確認する。"""
        sidebar = SearchFacetsSidebar()
        qtbot.addWidget(sidebar)
        sidebar._reviewed_buttons[2].click()
        vals = sidebar.get_facet_values()
        assert vals["reviewed_at_filter"] == "reviewed"

    def test_get_facet_values_error_has_error(self, qtbot: pytest.FixtureRequest) -> None:
        """「あり」選択時に error_state_filter が "has_error" になることを確認する。"""
        sidebar = SearchFacetsSidebar()
        qtbot.addWidget(sidebar)
        sidebar._error_buttons[1].click()
        vals = sidebar.get_facet_values()
        assert vals["error_state_filter"] == "has_error"

    def test_get_facet_values_error_no_error(self, qtbot: pytest.FixtureRequest) -> None:
        """「なし」選択時に error_state_filter が "no_error" になることを確認する。"""
        sidebar = SearchFacetsSidebar()
        qtbot.addWidget(sidebar)
        sidebar._error_buttons[2].click()
        vals = sidebar.get_facet_values()
        assert vals["error_state_filter"] == "no_error"

    def test_update_models_populates_list(self, qtbot: pytest.FixtureRequest) -> None:
        """update_models がモデルリストに items を設定することを確認する。"""
        sidebar = SearchFacetsSidebar()
        qtbot.addWidget(sidebar)
        sidebar.update_models(["openai/gpt-4o", "anthropic/claude-3-5-haiku"])
        assert sidebar._model_list.count() == 2

    def test_model_filter_none_when_no_selection(self, qtbot: pytest.FixtureRequest) -> None:
        """モデル未選択時に model_filter が None になることを確認する。"""
        sidebar = SearchFacetsSidebar()
        qtbot.addWidget(sidebar)
        sidebar.update_models(["openai/gpt-4o", "anthropic/claude-3-5-haiku"])
        vals = sidebar.get_facet_values()
        assert vals["model_filter"] is None

    def test_model_filter_returns_selected_models(self, qtbot: pytest.FixtureRequest) -> None:
        """モデル選択時に model_filter が選択済みモデルのリストを返すことを確認する。"""
        sidebar = SearchFacetsSidebar()
        qtbot.addWidget(sidebar)
        sidebar.update_models(["openai/gpt-4o", "anthropic/claude-3-5-haiku"])
        sidebar._model_list.item(0).setSelected(True)
        vals = sidebar.get_facet_values()
        assert vals["model_filter"] == ["openai/gpt-4o"]

    def test_facets_changed_emitted_on_model_selection(self, qtbot: pytest.FixtureRequest) -> None:
        """モデル選択変更時に facets_changed シグナルが発火することを確認する。"""
        sidebar = SearchFacetsSidebar()
        qtbot.addWidget(sidebar)
        sidebar.update_models(["openai/gpt-4o"])
        with qtbot.waitSignal(sidebar.facets_changed, timeout=3000):
            sidebar._model_list.item(0).setSelected(True)

    def test_clear_all_resets_to_initial(self, qtbot: pytest.FixtureRequest) -> None:
        """clear_all() が全ファセットを初期値にリセットすることを確認する。"""
        sidebar = SearchFacetsSidebar()
        qtbot.addWidget(sidebar)
        sidebar._manual_edit_buttons[1].click()
        sidebar._reviewed_buttons[2].click()
        sidebar._error_buttons[1].click()
        sidebar.clear_all()
        vals = sidebar.get_facet_values()
        assert vals["manual_edit_filter"] is None
        assert vals["reviewed_at_filter"] is None
        assert vals["error_state_filter"] is None

    def test_histogram_click_forwards_day_range_without_facets_change(
        self, qtbot: pytest.FixtureRequest
    ) -> None:
        """ヒストグラムのバー選択は date_range_selected で転送し、facets_changed は出さない (ADR 0100)。"""
        sidebar = SearchFacetsSidebar()
        qtbot.addWidget(sidebar)
        start, end = datetime.date(2026, 11, 1), datetime.date(2026, 11, 3)
        facets_emitted: list[dict] = []
        sidebar.facets_changed.connect(facets_emitted.append)

        with qtbot.waitSignal(sidebar.date_range_selected, timeout=3000) as blocker:
            sidebar._histogram.range_selected.emit(start, end)

        assert blocker.args == [start, end]
        assert facets_emitted == []

    def test_update_histogram_delegates_to_histogram_widget(self, qtbot: pytest.FixtureRequest) -> None:
        """update_histogram が内部の DateHistogramWidget に委譲されることを確認する。"""
        sidebar = SearchFacetsSidebar()
        qtbot.addWidget(sidebar)
        bins = [(datetime.date(2026, 11, 7), datetime.date(2026, 11, 8), 3)]
        sidebar.update_histogram(bins)
        assert sidebar._histogram._bins == bins

    def test_model_search_filters_visible_items(self, qtbot: pytest.FixtureRequest) -> None:
        """モデル名検索入力で一致しない項目が非表示になることを確認する。"""
        sidebar = SearchFacetsSidebar()
        qtbot.addWidget(sidebar)
        sidebar.update_models(["openai/gpt-4o", "anthropic/claude-3-5-haiku", "wd-v1-4-tagger"])

        sidebar._model_search.setText("claude")

        visible = [
            sidebar._model_list.item(i).text()
            for i in range(sidebar._model_list.count())
            if not sidebar._model_list.item(i).isHidden()
        ]
        assert visible == ["anthropic/claude-3-5-haiku"]

    def test_model_search_empty_shows_all_items(self, qtbot: pytest.FixtureRequest) -> None:
        """検索語をクリアすると全項目が再表示されることを確認する。"""
        sidebar = SearchFacetsSidebar()
        qtbot.addWidget(sidebar)
        sidebar.update_models(["openai/gpt-4o", "wd-v1-4-tagger"])
        sidebar._model_search.setText("gpt")
        sidebar._model_search.clear()

        hidden = [sidebar._model_list.item(i).isHidden() for i in range(sidebar._model_list.count())]
        assert hidden == [False, False]

    def test_no_nested_scroll_area_and_updated_headers(self, qtbot: pytest.FixtureRequest) -> None:
        """Issue #1571 / #1568: 入れ子の QScrollArea を持たず、見出しが日本語化され内部カラム名が露出しない。"""
        from PySide6.QtWidgets import QLabel, QScrollArea

        sidebar = SearchFacetsSidebar()
        qtbot.addWidget(sidebar)

        assert sidebar.findChildren(QScrollArea) == []
        label_texts = {lbl.text() for lbl in sidebar.findChildren(QLabel)}
        assert "アノテーション状態" in label_texts
        # 使用モデル / 登録日の見出しは、検索パネルのまとまりの見出しが持つ (Issue #1681)
        assert sidebar._model_search.placeholderText() == "モデル名で検索…"
        for internal_name in (
            "is_edited_manually",
            "reviewed_at",
            "Clef",
            "ErrorRecord",
            "Model.name",
            "Image.created_at",
        ):
            assert internal_name not in label_texts


def test_update_models_keeps_selection_without_emitting(qtbot) -> None:
    """PR #1690 Codex P2: モデル一覧を読み直しても選択を保ち、facets_changed を出さない。"""
    sidebar = SearchFacetsSidebar()
    qtbot.addWidget(sidebar)
    sidebar.update_models(["model-a", "model-b"])
    sidebar._model_list.item(0).setSelected(True)
    emitted: list[dict[str, object]] = []
    sidebar.facets_changed.connect(emitted.append)

    sidebar.update_models(["model-b", "model-c"])

    # 新しい一覧に無い選択中のモデル (model-a) も条件として残す
    assert sidebar.get_facet_values()["model_filter"] == ["model-a"]
    assert sidebar._model_list.count() == 3
    assert emitted == []

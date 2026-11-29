# tests/unit/gui/widgets/test_filter_widgets.py

import datetime
from unittest.mock import Mock

import pytest
from PySide6.QtWidgets import QWidget

from lorairo.domain.registration_date_range import PRESET_ALL, LocalDayRange
from lorairo.gui.widgets.custom_range_slider import CustomRangeSlider
from lorairo.gui.widgets.filter_search_panel import FilterSearchPanel, PipelineState
from lorairo.services.search_models import SearchConditions


class TestCustomRangeSlider:
    """CustomRangeSlider のユニットテスト"""

    @pytest.fixture
    def parent_widget(self, qtbot):
        """テスト用親ウィジェット (pytest-qt対応)"""
        widget = QWidget()
        qtbot.addWidget(widget)
        yield widget

    @pytest.fixture
    def range_slider(self, parent_widget, qtbot):
        """テスト用CustomRangeSlider"""
        slider = CustomRangeSlider(parent_widget, min_value=100, max_value=10000)
        qtbot.addWidget(slider)
        return slider

    def test_initialization_numeric_mode(self, range_slider):
        """数値モードでの初期化テスト"""
        assert range_slider.min_value == 100
        assert range_slider.max_value == 10000
        assert range_slider.is_date_mode is False
        assert hasattr(range_slider, "slider")
        assert hasattr(range_slider, "min_label")
        assert hasattr(range_slider, "max_label")

    def test_initialization_default_values(self, parent_widget, qtbot):
        """デフォルト値での初期化テスト"""
        slider = CustomRangeSlider(parent_widget)
        qtbot.addWidget(slider)

        assert slider.min_value == 0
        assert slider.max_value == 100000
        assert slider.is_date_mode is False

    def test_scale_to_value_edge_cases(self, range_slider):
        """簡素化後の直接値操作テスト（対数スケール除去）"""
        # 簡素化後は直接値を使用するため、スライダーの範囲をテスト
        assert range_slider.slider.minimum() == range_slider.min_value
        assert range_slider.slider.maximum() == range_slider.max_value

        # 初期値が正しく設定されているか確認
        min_val, max_val = range_slider.slider.value()
        assert min_val == range_slider.min_value
        assert max_val == range_slider.max_value

    def test_get_range(self, range_slider):
        """範囲取得テスト（簡素化後の直接値使用）"""
        # 範囲内の具体的な値を設定（100-10000の範囲内）
        test_min = 500
        test_max = 8000
        range_slider.slider.setValue((test_min, test_max))
        min_val, max_val = range_slider.get_range()

        assert isinstance(min_val, int)
        assert isinstance(max_val, int)
        assert min_val == test_min
        assert max_val == test_max
        assert min_val < max_val

    def test_set_range(self, range_slider):
        """範囲設定テスト"""
        new_min, new_max = 500, 50000
        range_slider.set_range(new_min, new_max)

        assert range_slider.min_value == new_min
        assert range_slider.max_value == new_max

    def test_set_date_range(self, range_slider):
        """日付範囲設定テスト (暦日単位、既定は 2023-01-01 から今日まで)"""
        range_slider.set_date_range()

        assert range_slider.is_date_mode is True
        assert range_slider.min_value == datetime.date(2023, 1, 1).toordinal()
        assert range_slider.max_value == datetime.date.today().toordinal()
        assert range_slider.full_day_range() == LocalDayRange(
            datetime.date(2023, 1, 1), datetime.date.today()
        )

    def test_day_range_round_trip_and_extends_bounds(self, range_slider):
        """暦日範囲の設定・取得。範囲外の日は目盛りを広げて受け入れる。"""
        range_slider.set_date_range(datetime.date(2026, 1, 1), datetime.date(2026, 11, 8))
        day_range = LocalDayRange(datetime.date(2026, 11, 1), datetime.date(2026, 11, 7))
        range_slider.set_day_range(day_range)
        assert range_slider.get_day_range() == day_range
        assert range_slider.min_label.text() == "2026-11-01"
        assert range_slider.max_label.text() == "2026-11-07"

        later = LocalDayRange(datetime.date(2026, 11, 9), datetime.date(2026, 11, 9))
        range_slider.set_day_range(later)
        assert range_slider.get_day_range() == later
        assert not range_slider.is_full_range()

    def test_fractional_drag_value_rounds_to_nearest_day(self, range_slider):
        """ドラッグ中の小数値は最寄りの日に丸める (1 目盛り = 1 日)。"""
        base = datetime.date(2026, 11, 1)
        range_slider.set_date_range(base, datetime.date(2026, 11, 30))
        range_slider.slider.setValue((base.toordinal() + 0.4, base.toordinal() + 2.6))
        assert range_slider.get_day_range() == LocalDayRange(base, datetime.date(2026, 11, 4))

    def test_date_mode_labels(self, range_slider):
        """日付モード時のラベル表示テスト"""
        range_slider.set_date_range()
        range_slider.slider.setValue((10, 90))
        range_slider.update_labels()

        # ラベルが日付形式 (YYYY-MM-DD) になっているかチェック
        min_text = range_slider.min_label.text()
        max_text = range_slider.max_label.text()

        assert len(min_text) == 10  # YYYY-MM-DD format
        assert min_text.count("-") == 2
        assert len(max_text) == 10
        assert max_text.count("-") == 2

    def test_numeric_mode_labels(self, range_slider):
        """数値モード時のラベル表示テスト"""
        range_slider.slider.setValue((25, 75))
        range_slider.update_labels()

        min_text = range_slider.min_label.text()
        max_text = range_slider.max_label.text()

        # 数値にカンマが含まれているかチェック（1000以上の場合）
        assert min_text.replace(",", "").isdigit()
        assert max_text.replace(",", "").isdigit()

    def test_value_changed_signal(self, range_slider, qtbot):
        """valueChangedシグナルのテスト"""
        with qtbot.waitSignal(range_slider.valueChanged, timeout=1000):
            range_slider.slider.setValue((30, 70))

    def test_score_mode_initialization(self, range_slider):
        """スコアモード初期化テスト"""
        range_slider.set_score_mode()

        assert range_slider.is_score_mode is True
        assert range_slider.is_date_mode is False

    def test_score_mode_labels_formatting(self, range_slider):
        """スコアモードのラベル表示フォーマットテスト（0.00-10.00形式）"""
        # スコアモード設定（内部値0-1000）
        range_slider.set_range(0, 1000)
        range_slider.set_score_mode()

        # デフォルト範囲（0-1000 -> 0.00-10.00）
        min_text = range_slider.min_label.text()
        max_text = range_slider.max_label.text()

        assert min_text == "0.00"
        assert max_text == "10.00"

    def test_score_mode_range_conversion(self, range_slider):
        """スコアモードの値変換テスト（内部値300-750 -> 3.00-7.50）"""
        range_slider.set_range(0, 1000)
        range_slider.set_score_mode()

        # 内部値300-750を設定
        range_slider.slider.setValue((300, 750))

        min_text = range_slider.min_label.text()
        max_text = range_slider.max_label.text()

        assert min_text == "3.00"
        assert max_text == "7.50"

    def test_score_mode_get_range_returns_internal_values(self, range_slider):
        """スコアモードでget_range()が内部値を返すことを確認"""
        range_slider.set_range(0, 1000)
        range_slider.set_score_mode()
        range_slider.slider.setValue((500, 800))

        min_val, max_val = range_slider.get_range()

        # 内部値（0-1000）で返されることを確認
        assert min_val == 500
        assert max_val == 800

    def test_score_mode_signal_emission(self, range_slider, qtbot):
        """スコアモードでvalueChangedシグナルが正しく発火することを確認"""
        range_slider.set_range(0, 1000)
        range_slider.set_score_mode()

        with qtbot.waitSignal(range_slider.valueChanged, timeout=1000) as blocker:
            range_slider.slider.setValue((300, 750))

        # シグナルの引数が内部値であることを確認
        assert blocker.args[0] == 300
        assert blocker.args[1] == 750

    def test_score_mode_edge_cases(self, range_slider):
        """スコアモードの境界値テスト"""
        range_slider.set_range(0, 1000)
        range_slider.set_score_mode()

        # 最小値-最大値
        range_slider.slider.setValue((0, 1000))
        assert range_slider.min_label.text() == "0.00"
        assert range_slider.max_label.text() == "10.00"

        # 同じ値
        range_slider.slider.setValue((500, 500))
        assert range_slider.min_label.text() == "5.00"
        assert range_slider.max_label.text() == "5.00"

    def test_mode_switching_numeric_to_score(self, range_slider):
        """数値モードからスコアモードへの切り替えテスト"""
        # 初期状態（数値モード）
        assert not range_slider.is_score_mode
        assert not range_slider.is_date_mode

        # スコアモードに切り替え
        range_slider.set_range(0, 1000)
        range_slider.set_score_mode()

        assert range_slider.is_score_mode is True
        assert range_slider.is_date_mode is False

    def test_mode_switching_date_to_score(self, range_slider):
        """日付モードからスコアモードへの切り替えテスト"""
        # 日付モードに設定
        range_slider.set_date_range()
        assert range_slider.is_date_mode is True

        # スコアモードに切り替え
        range_slider.set_range(0, 1000)
        range_slider.set_score_mode()

        assert range_slider.is_score_mode is True
        assert range_slider.is_date_mode is False


class TestFilterSearchPanel:
    """FilterSearchPanel のユニットテスト (実 widget。Issue #1681 でモックの組み立てをやめた)"""

    @pytest.fixture
    def filter_panel(self, qtbot):
        """SearchFilterService をモックにした実 FilterSearchPanel。"""
        panel = FilterSearchPanel()
        qtbot.addWidget(panel)
        panel.search_filter_service = Mock()
        panel.search_filter_service.parse_search_input.return_value = ([], [])
        # 件数見積もりの表示はラベルのモックで確かめる
        panel._count_estimate._estimated_count_label = Mock()
        yield panel
        panel.shutdown()

    def test_initialization(self, filter_panel):
        """初期化テスト"""
        assert hasattr(filter_panel.ui, "lineEditSearch")
        assert isinstance(filter_panel.date_range_slider, CustomRangeSlider)
        assert filter_panel.logic_button_group is not None
        assert hasattr(filter_panel, "search_requested")

    def test_on_search_canceled_terminates_pipeline_state(self, filter_panel):
        """検索キャンセル時にUI状態が終端 (CANCELED) することを確認"""
        filter_panel._current_search_worker_id = "search-123"

        filter_panel._on_search_canceled("search-123")

        assert filter_panel._current_search_worker_id is None
        assert filter_panel.get_current_pipeline_state() == PipelineState.CANCELED

    def test_get_filter_conditions_basic_search(self, filter_panel):
        """基本検索条件取得テスト"""
        filter_panel.ui.lineEditSearch.setText("test search")

        # #1060: get_current_conditions は service ではなく UI の現在状態を直列化する
        conditions = filter_panel.get_current_conditions()

        assert conditions["version"] == filter_panel.CONDITIONS_SCHEMA_VERSION
        assert conditions["search_text"] == "test search"
        assert conditions["search_tags"] is True
        assert conditions["tag_logic"] == "and"
        assert conditions["min_resolution"] is None
        assert conditions["min_resolution_side"] == "short"
        assert conditions["date_filter_enabled"] is False
        assert conditions["only_untagged"] is False
        assert conditions["only_uncaptioned"] is False
        assert conditions["exclude_duplicates"] is False
        assert conditions["dataset_name"] is None

    def test_get_filter_conditions_caption_search(self, filter_panel):
        """キャプション検索条件テスト"""
        filter_panel.ui.lineEditSearch.setText("beautiful landscape")
        filter_panel.ui.checkboxTags.setChecked(False)
        filter_panel.ui.checkboxCaption.setChecked(True)
        filter_panel.ui.radioOr.setChecked(True)

        # #1060: UI の現在状態 (キャプション検索 + OR) が直列化される
        conditions = filter_panel.get_current_conditions()

        assert conditions["search_text"] == "beautiful landscape"
        assert conditions["search_tags"] is False
        assert conditions["search_caption"] is True
        assert conditions["tag_logic"] == "or"

    def test_get_filter_conditions_date_range(self, filter_panel):
        """日付範囲条件テスト"""
        day_range = LocalDayRange(datetime.date(2022, 1, 1), datetime.date(2023, 12, 30))
        filter_panel._set_date_filter_state(True, day_range)

        # #1060: 日付フィルター有効時、slider の範囲が date_range として直列化される
        conditions = filter_panel.get_current_conditions()

        assert conditions["date_filter_enabled"] is True
        # ADR 0100: スライダーの暦日を ISO 日付で保存する
        assert conditions["date_range"] == ["2022-01-01", "2023-12-30"]

    def test_get_filter_conditions_all_options(self, filter_panel):
        """全オプション有効時の条件テスト"""
        ui = filter_panel.ui
        ui.lineEditSearch.setText("test")
        ui.comboMinResolution.setCurrentIndex(ui.comboMinResolution.findData(1024))
        filter_panel._set_date_filter_state(True)
        ui.checkboxOnlyUntagged.setChecked(True)
        ui.checkboxOnlyUncaptioned.setChecked(True)
        ui.checkboxExcludeDuplicates.setChecked(True)

        # #1060: 全オプションが UI 状態から直列化される
        conditions = filter_panel.get_current_conditions()

        assert conditions["search_text"] == "test"
        assert conditions["min_resolution"] == 1024
        assert conditions["date_filter_enabled"] is True
        assert conditions["only_untagged"] is True
        assert conditions["only_uncaptioned"] is True
        assert conditions["exclude_duplicates"] is True
        assert conditions["score_range"] == [0, 1000]
        # Issue #1681: 「未設定を含める」は廃止したので保存しない
        assert "include_unrated" not in conditions

    def test_on_clear_filter(self, filter_panel):
        """フィルタークリアで全入力が既定値に戻る"""
        ui = filter_panel.ui
        ui.lineEditSearch.setText("x")
        ui.checkboxTags.setChecked(False)
        ui.checkboxCaption.setChecked(True)
        ui.radioOr.setChecked(True)
        ui.comboMinResolution.setCurrentIndex(2)
        filter_panel._on_date_preset_selected("today")
        ui.checkboxOnlyUntagged.setChecked(True)
        ui.checkboxOnlyUncaptioned.setChecked(True)
        ui.checkboxExcludeDuplicates.setChecked(True)

        filter_panel._on_clear_clicked()

        assert ui.lineEditSearch.text() == ""
        assert ui.checkboxTags.isChecked() is True
        assert ui.checkboxCaption.isChecked() is False
        assert ui.radioAnd.isChecked() is True
        assert ui.comboMinResolution.currentIndex() == 0
        assert filter_panel._date_filter_enabled is False
        assert filter_panel._date_preset_control.value() == PRESET_ALL
        assert ui.checkboxOnlyUntagged.isChecked() is False
        assert ui.checkboxOnlyUncaptioned.isChecked() is False
        assert ui.checkboxExcludeDuplicates.isChecked() is False

    def test_dropdown_items_preserved_after_clear(self, filter_panel):
        """クリアしても選択肢そのものは消えない (バグ修正確認)"""
        combo = filter_panel.ui.comboMinResolution
        before = [combo.itemText(i) for i in range(combo.count())]
        combo.setCurrentIndex(3)

        filter_panel._on_clear_clicked()

        assert [combo.itemText(i) for i in range(combo.count())] == before
        assert combo.currentIndex() == 0

    def test_on_apply_filter_signal(self, filter_panel):
        """WorkerService が無いときは同期検索し、結果を search_requested で知らせる"""
        mock_search_service = Mock()
        mock_search_service.parse_search_input.return_value = (["test"], [])
        mock_search_service.create_search_conditions.return_value = SearchConditions(
            search_type="tags", keywords=["test"], tag_logic="and"
        )
        mock_search_service.criteria_processor.execute_search_with_filters.return_value = ([], 0)
        filter_panel.search_filter_service = mock_search_service
        filter_panel.ui.lineEditSearch.setText("test")
        emitted: list[dict] = []
        filter_panel.search_requested.connect(emitted.append)

        filter_panel._on_apply_clicked()

        assert len(emitted) == 1
        assert {"results", "count", "conditions"} <= set(emitted[0])

    @pytest.mark.parametrize(
        ("tags", "caption", "selected", "primary"),
        [
            (True, False, ["tags"], "tags"),
            (True, True, ["tags", "caption"], "tags"),
            (False, True, ["caption"], "caption"),
            (False, False, [], "tags"),
        ],
    )
    def test_checkbox_search_types(self, filter_panel, tags, caption, selected, primary):
        """チェックボックス式検索タイプ選択 (両方選択時はタグ優先、未選択時の既定はタグ)"""
        filter_panel.ui.checkboxTags.setChecked(tags)
        filter_panel.ui.checkboxCaption.setChecked(caption)

        assert filter_panel._get_selected_search_types() == selected
        assert filter_panel._get_primary_search_type() == primary

    def test_qbuttongroup_logic_operators(self, filter_panel):
        """AND / OR のラジオは排他"""
        assert filter_panel.logic_button_group is not None
        filter_panel.ui.radioOr.setChecked(True)
        assert filter_panel.ui.radioAnd.isChecked() is False
        filter_panel.ui.radioAnd.setChecked(True)
        assert filter_panel.ui.radioOr.isChecked() is False

    def test_search_type_input_state_update(self, filter_panel):
        """未タグ検索有効時は検索入力が無効になる"""
        filter_panel.ui.checkboxTags.setChecked(True)
        filter_panel.ui.checkboxOnlyUntagged.setChecked(True)

        filter_panel._update_search_input_state()

        assert filter_panel.ui.lineEditSearch.isEnabled() is False

    def test_search_type_input_state_normal(self, filter_panel):
        """通常の検索時は検索入力が有効のまま"""
        filter_panel.ui.checkboxTags.setChecked(True)
        filter_panel.ui.checkboxOnlyUntagged.setChecked(False)

        filter_panel._update_search_input_state()

        assert filter_panel.ui.lineEditSearch.isEnabled() is True

    def test_realtime_count_update_requests_async_estimate(self, filter_panel):
        """リアルタイム件数更新は同期DB集計を直接呼ばず、非同期見積もりを予約する。

        ADR 0036 で件数見積もりは CountEstimateWidget に移譲済み。
        """
        ce = filter_panel._count_estimate
        conditions = Mock()
        ce.set_conditions_builder(lambda: conditions)
        ce._request_count_estimate = Mock()
        filter_panel.search_filter_service.get_estimated_count.side_effect = AssertionError(
            "get_estimated_count must not run on the UI thread"
        )
        ce.set_search_filter_service(filter_panel.search_filter_service)

        ce._update_realtime_count()

        ce._estimated_count_label.setText.assert_called_with("該当件数: 計算中...")
        ce._request_count_estimate.assert_called_once_with(conditions)
        filter_panel.search_filter_service.get_estimated_count.assert_not_called()

    def test_realtime_count_update_invalidates_active_estimate_when_conditions_empty(self, filter_panel):
        """条件なしになったら実行中の古い件数見積もり結果を無効化して反映しない。"""
        ce = filter_panel._count_estimate
        ce.set_conditions_builder(lambda: None)
        ce.set_search_filter_service(filter_panel.search_filter_service)
        ce._active_count_estimate_request_id = 1
        ce._latest_count_estimate_request_id = 1
        ce._count_estimate_request_seq = 1
        ce._count_estimate_in_flight = True
        ce._pending_count_estimate = (2, Mock())

        ce._update_realtime_count()

        ce._estimated_count_label.setText.assert_called_with("該当件数: -")
        assert ce._pending_count_estimate is None
        assert ce._latest_count_estimate_request_id == 2

        ce._estimated_count_label.setText.reset_mock()
        ce._on_count_estimate_finished(1, 1234)

        ce._estimated_count_label.setText.assert_not_called()
        assert ce._count_estimate_in_flight is False

    def test_filter_value_changed_invalidates_active_estimate_before_debounce(self, filter_panel):
        """条件変更直後、デバウンス実行前でも古い件数見積もり結果を反映しない。"""
        ce = filter_panel._count_estimate
        ce.set_search_filter_service(filter_panel.search_filter_service)
        ce._active_count_estimate_request_id = 1
        ce._latest_count_estimate_request_id = 1
        ce._count_estimate_request_seq = 1
        ce._count_estimate_in_flight = True
        ce._pending_count_estimate = (2, Mock())
        ce._realtime_count_timer = Mock()

        filter_panel._on_filter_value_changed()

        assert ce._pending_count_estimate is None
        assert ce._latest_count_estimate_request_id == 2
        ce._realtime_count_timer.start.assert_called_once_with()

        ce._on_count_estimate_finished(1, 1234)

        ce._estimated_count_label.setText.assert_not_called()
        assert ce._count_estimate_in_flight is False

    def test_count_estimate_request_coalesces_while_in_flight(self, filter_panel):
        """件数見積もり実行中の変更は最新条件だけを保留する。"""
        ce = filter_panel._count_estimate
        ce.set_search_filter_service(filter_panel.search_filter_service)
        first_conditions = Mock()
        latest_conditions = Mock()
        ce._count_estimate_in_flight = True
        ce._start_count_estimate_task = Mock()

        ce._request_count_estimate(first_conditions)
        ce._request_count_estimate(latest_conditions)

        ce._start_count_estimate_task.assert_not_called()
        pending_request_id, pending_conditions = ce._pending_count_estimate
        assert pending_request_id == ce._latest_count_estimate_request_id
        assert pending_conditions is latest_conditions

    def test_finish_count_estimate_starts_pending_latest_request(self, filter_panel):
        """実行中の件数見積もり完了後、保留中の最新リクエストを開始する。"""
        ce = filter_panel._count_estimate
        pending_conditions = Mock()
        ce._count_estimate_in_flight = True
        ce._active_count_estimate_request_id = 10
        ce._pending_count_estimate = (11, pending_conditions)
        ce._start_count_estimate_task = Mock()

        ce._finish_count_estimate_request(10)

        assert ce._count_estimate_in_flight is False
        ce._start_count_estimate_task.assert_called_once_with(11, pending_conditions)
        assert ce._pending_count_estimate is None


class TestFilterWidgetIntegration:
    """フィルターウィジェット統合テスト"""

    @pytest.fixture
    def parent_widget(self, qtbot):
        """テスト用親ウィジェット"""
        widget = QWidget()
        qtbot.addWidget(widget)
        yield widget

    def test_range_slider_in_filter_panel_integration(self, parent_widget, qtbot):
        """FilterSearchPanel内でのCustomRangeSlider統合テスト"""
        # CustomRangeSliderを単体で作成
        range_slider = CustomRangeSlider(parent_widget, min_value=1000, max_value=100000)
        qtbot.addWidget(range_slider)

        # 日付モードに設定
        range_slider.set_date_range()
        assert range_slider.is_date_mode is True

        # set_date_range() 後はタイムスタンプ範囲内の値を設定する必要がある
        quarter = (range_slider.max_value - range_slider.min_value) // 4
        range_slider.slider.setValue((range_slider.min_value + quarter, range_slider.max_value - quarter))
        min_val, max_val = range_slider.get_range()

        assert min_val < max_val
        assert min_val >= range_slider.min_value
        assert max_val <= range_slider.max_value

    def test_signal_connections_mock(self, parent_widget):
        """シグナル接続のモックテスト"""
        # CustomRangeSliderのシグナル接続テスト
        range_slider = CustomRangeSlider(parent_widget)
        callback_mock = Mock()

        # シグナル接続
        range_slider.valueChanged.connect(callback_mock)

        # スライダー値変更をシミュレート
        range_slider.slider.setValue((10, 90))
        range_slider.update_labels()  # 手動でupdate_labelsを呼び出し

        # シグナルが発行されたことを確認
        assert callback_mock.call_count >= 1

    def test_qbuttongroup_integration_real(self, parent_widget, qtbot):
        """QButtonGroup統合テスト（実際のウィジェット、新機能）"""
        # QButtonGroupが正しく動作することを確認
        from PySide6.QtWidgets import QButtonGroup, QRadioButton, QVBoxLayout

        layout = QVBoxLayout(parent_widget)
        radio1 = QRadioButton("AND")
        radio2 = QRadioButton("OR")

        layout.addWidget(radio1)
        layout.addWidget(radio2)

        button_group = QButtonGroup(parent_widget)
        button_group.addButton(radio1)
        button_group.addButton(radio2)

        # 片方を選択すると、もう片方が自動的に無効になることを確認
        radio1.setChecked(True)
        assert radio1.isChecked()
        assert not radio2.isChecked()

        radio2.setChecked(True)
        assert not radio1.isChecked()
        assert radio2.isChecked()

        # デフォルト設定テスト
        radio1.setChecked(True)  # ANDをデフォルトに設定
        assert radio1.isChecked()  # ANDが選択されている

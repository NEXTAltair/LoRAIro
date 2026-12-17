"""ExportOverlayBar の pytest-qt テストスイート（Issue #948）。

テストカバレッジ:
- trigger 追加 → overlay_changed emit + プレビュー先頭反映
- 出力除外 → プレビューから消える
- 漢字 trigger のリテラルプレビュー表示
- scope 切替 → scope_changed emit
- chip の追加・削除
- 公開メソッド add_overlay_exclude / add_overlay_replace
- validate/export ボタン → シグナル emit
- in-memory スタブ vocab での動作（vocab 未注入）
"""

from __future__ import annotations

from datetime import datetime
from unittest.mock import MagicMock

import pytest
from PySide6.QtWidgets import QLabel

from lorairo.domain.quality_tag import ScoreLabelSource
from lorairo.domain.tag_source import TagSource
from lorairo.gui.widgets.export_overlay_bar import ExportOverlayBar
from lorairo.services.export_overlay import ExportTagOverlay
from lorairo.services.trigger_vocab import VocabEntry

pytestmark = pytest.mark.gui


@pytest.fixture
def bar(qtbot) -> ExportOverlayBar:
    """reader=None（convert スキップ）の ExportOverlayBar フィクスチャ。"""
    w = ExportOverlayBar(reader=None)
    qtbot.addWidget(w)
    return w


@pytest.fixture
def loaded_bar(qtbot) -> ExportOverlayBar:
    """選択画像を設定済みの ExportOverlayBar フィクスチャ。"""
    w = ExportOverlayBar(reader=None)
    qtbot.addWidget(w)
    w.set_selected_image(1, ["1girl", "smile"])
    return w


# ------------------------------------------------------------------
# trigger 追加
# ------------------------------------------------------------------


class TestTriggerAdd:
    """trigger 追加の overlay_changed emit とプレビュー反映テスト。"""

    def test_add_trigger_emits_overlay_changed(self, qtbot, loaded_bar: ExportOverlayBar) -> None:
        """trigger 追加で overlay_changed が ExportTagOverlay を emit すること。"""
        loaded_bar._trigger_edit.setText("magic")

        with qtbot.waitSignal(loaded_bar.overlay_changed, timeout=1000) as blocker:
            loaded_bar._add_trigger_btn.click()

        overlay = blocker.args[0]
        assert isinstance(overlay, ExportTagOverlay)
        assert overlay.add == ["magic"]

    def test_add_trigger_prepends_to_preview(self, loaded_bar: ExportOverlayBar) -> None:
        """trigger がプレビュー先頭に literal prepend されること。"""
        loaded_bar._trigger_edit.setText("magic")
        loaded_bar._add_trigger_btn.click()

        assert loaded_bar._preview.toPlainText() == "magic, 1girl, smile"

    def test_add_kanji_trigger_literal_in_preview(self, loaded_bar: ExportOverlayBar) -> None:
        """漢字 trigger がプレビューにリテラルのまま先頭表示されること。"""
        loaded_bar._trigger_edit.setText("魔法少女")
        loaded_bar._add_trigger_btn.click()

        assert loaded_bar._preview.toPlainText() == "魔法少女, 1girl, smile"

    def test_add_trigger_clears_input(self, loaded_bar: ExportOverlayBar) -> None:
        """trigger 追加後に入力欄がクリアされること。"""
        loaded_bar._trigger_edit.setText("magic")
        loaded_bar._add_trigger_btn.click()

        assert loaded_bar._trigger_edit.text() == ""

    def test_add_duplicate_trigger_ignored(self, loaded_bar: ExportOverlayBar) -> None:
        """同一 trigger の重複追加は無視されること。"""
        loaded_bar._trigger_edit.setText("magic")
        loaded_bar._add_trigger_btn.click()
        loaded_bar._trigger_edit.setText("magic")
        loaded_bar._add_trigger_btn.click()

        assert loaded_bar.current_overlay().add == ["magic"]

    def test_empty_trigger_not_added(self, loaded_bar: ExportOverlayBar) -> None:
        """空入力の追加は overlay を変更しないこと。"""
        loaded_bar._trigger_edit.setText("   ")
        loaded_bar._add_trigger_btn.click()

        assert loaded_bar.current_overlay().add == []

    def test_comma_separated_triggers_split_and_added(self, loaded_bar: ExportOverlayBar) -> None:
        """カンマ区切りの trigger 入力は個別トークンに分割して順番に追加されること (#1562)。"""
        loaded_bar._trigger_edit.setText("1girl, solo, smile, , ")
        loaded_bar._add_trigger_btn.click()

        assert loaded_bar.current_overlay().add == ["1girl", "solo", "smile"]
        assert loaded_bar._chip_layout.count() == 3
        assert loaded_bar._trigger_edit.text() == ""


# ------------------------------------------------------------------
# 出力除外 / 置換（公開メソッド）
# ------------------------------------------------------------------


class TestExcludeAndReplace:
    """add_overlay_exclude / add_overlay_replace の overlay 反映テスト。"""

    def test_exclude_removes_from_preview(self, loaded_bar: ExportOverlayBar) -> None:
        """exclude するとプレビューから当該タグが消えること。"""
        loaded_bar.add_overlay_exclude("smile")

        assert loaded_bar._preview.toPlainText() == "1girl"

    def test_exclude_emits_overlay_changed(self, qtbot, loaded_bar: ExportOverlayBar) -> None:
        """exclude で overlay_changed が emit されること。"""
        with qtbot.waitSignal(loaded_bar.overlay_changed, timeout=1000) as blocker:
            loaded_bar.add_overlay_exclude("smile")

        assert blocker.args[0].exclude == {"smile"}

    def test_duplicate_exclude_ignored(self, loaded_bar: ExportOverlayBar) -> None:
        """同一タグの重複 exclude は無視されること。"""
        loaded_bar.add_overlay_exclude("smile")
        loaded_bar.add_overlay_exclude("smile")

        assert loaded_bar.current_overlay().exclude == {"smile"}

    def test_replace_applies_to_preview(self, loaded_bar: ExportOverlayBar) -> None:
        """replace するとプレビューのタグが置換されること。"""
        loaded_bar.add_overlay_replace("smile", "grin")

        assert loaded_bar._preview.toPlainText() == "1girl, grin"

    def test_replace_same_tag_ignored(self, loaded_bar: ExportOverlayBar) -> None:
        """from == to の replace は無視されること。"""
        loaded_bar.add_overlay_replace("smile", "smile")

        assert loaded_bar.current_overlay().replace == {}


# ------------------------------------------------------------------
# chip 描画・削除
# ------------------------------------------------------------------


class TestChips:
    """overlay chip の追加・削除テスト。"""

    def test_trigger_chip_added(self, loaded_bar: ExportOverlayBar) -> None:
        """trigger 追加で chip が1つ増えること。"""
        loaded_bar._trigger_edit.setText("magic")
        loaded_bar._add_trigger_btn.click()

        assert loaded_bar._chip_layout.count() == 1

    def test_remove_trigger_updates_overlay_and_preview(self, loaded_bar: ExportOverlayBar) -> None:
        """trigger を内部削除すると overlay とプレビューが更新されること。"""
        loaded_bar._trigger_edit.setText("magic")
        loaded_bar._add_trigger_btn.click()

        loaded_bar._remove_trigger("magic")

        assert loaded_bar.current_overlay().add == []
        assert loaded_bar._preview.toPlainText() == "1girl, smile"

    def test_chips_for_all_overlay_kinds(self, loaded_bar: ExportOverlayBar) -> None:
        """trigger/exclude/replace の3種すべてが chip 表示されること。"""
        loaded_bar._trigger_edit.setText("magic")
        loaded_bar._add_trigger_btn.click()
        loaded_bar.add_overlay_exclude("smile")
        loaded_bar.add_overlay_replace("1girl", "1woman")

        assert loaded_bar._chip_layout.count() == 3

    def test_chip_remove_button_removes_trigger(self, loaded_bar: ExportOverlayBar) -> None:
        """chip の × (RemovableChip.removed) 押下で trigger が削除されること (#1105)。"""
        from PySide6.QtWidgets import QPushButton

        loaded_bar._trigger_edit.setText("magic")
        loaded_bar._add_trigger_btn.click()

        chip = loaded_bar._chip_layout.itemAt(0).widget()
        remove_btn = chip.findChild(QPushButton, "dsRemovableChipRemove")
        assert remove_btn is not None
        remove_btn.click()

        assert loaded_bar.current_overlay().add == []
        assert loaded_bar._chip_layout.count() == 0


# ------------------------------------------------------------------
# scope
# ------------------------------------------------------------------


class TestScope:
    """適用先スコープ切替テスト。"""

    def test_scope_change_emits_filtered(self, qtbot, bar: ExportOverlayBar) -> None:
        """絞込ボタンで scope_changed('filtered') が emit されること。"""
        with qtbot.waitSignal(bar.scope_changed, timeout=1000) as blocker:
            bar._scope_control._buttons["filtered"].click()

        assert blocker.args[0] == "filtered"

    def test_scope_change_back_to_all(self, qtbot, bar: ExportOverlayBar) -> None:
        """全ボタンで scope_changed('all') が emit されること。"""
        bar._scope_control._buttons["filtered"].click()

        with qtbot.waitSignal(bar.scope_changed, timeout=1000) as blocker:
            bar._scope_control._buttons["all"].click()

        assert blocker.args[0] == "all"

    def test_same_scope_click_no_emit(self, qtbot, bar: ExportOverlayBar) -> None:
        """既に選択中のスコープを再クリックしても emit しないこと。"""
        received: list[str] = []
        bar.scope_changed.connect(received.append)

        bar._scope_control._buttons["all"].click()  # 既定で all 選択済み

        assert received == []

    def test_set_scope_counts_updates_labels(self, bar: ExportOverlayBar) -> None:
        """set_scope_counts でセグメントの件数表示と適用先バッジが更新されること (#1562)。"""
        bar.set_scope_counts(all_count=10, filtered_count=3)

        assert "10" in bar._scope_control._buttons["all"].text()
        assert "3" in bar._scope_control._buttons["filtered"].text()
        assert bar._scope_badge.text() == "オーバーレイ適用先: 全 10 枚"

        bar._scope_control._buttons["filtered"].click()
        assert bar._scope_badge.text() == "オーバーレイ適用先: 絞込 3 / 10 枚"

    def test_set_scope_counts_preserves_selection(self, qtbot, bar: ExportOverlayBar) -> None:
        """件数更新でセグメントを作り替えても選択スコープが維持されること (#1105)。"""
        bar._scope_control._buttons["filtered"].click()
        received: list[str] = []
        bar.scope_changed.connect(received.append)

        bar.set_scope_counts(all_count=10, filtered_count=3)

        assert bar._scope_control.value() == "filtered"
        assert bar._scope_control._buttons["filtered"].isChecked()
        # 作り替えは value_changed を emit しない → scope_changed も出ない
        assert received == []


# ------------------------------------------------------------------
# プレビュー / 選択画像
# ------------------------------------------------------------------


class TestPreview:
    """ライブプレビュー更新テスト。"""

    def test_preview_empty_without_selection(self, bar: ExportOverlayBar) -> None:
        """選択画像なしのときプレビューは空であること。"""
        assert bar._preview.toPlainText() == ""

    def test_preview_updates_on_selection_change(self, bar: ExportOverlayBar) -> None:
        """set_selected_image でプレビューが更新されること。"""
        bar.set_selected_image(2, ["cat", "dog"])

        assert bar._preview.toPlainText() == "cat, dog"

    def test_preview_clears_when_selection_none(self, loaded_bar: ExportOverlayBar) -> None:
        """選択画像を None にするとプレビューが空になること。"""
        loaded_bar.set_selected_image(None, [])

        assert loaded_bar._preview.toPlainText() == ""


# ------------------------------------------------------------------
# エクスポート操作
# ------------------------------------------------------------------


class TestExportActions:
    """検証/エクスポートボタンと選択値テスト。"""

    def test_validate_button_emits(self, qtbot, bar: ExportOverlayBar) -> None:
        """検証ボタンで validate_requested が emit されること。"""
        with qtbot.waitSignal(bar.validate_requested, timeout=1000):
            bar._validate_btn.click()

    def test_export_button_emits(self, qtbot, bar: ExportOverlayBar) -> None:
        """エクスポートボタンで export_requested が emit されること。"""
        with qtbot.waitSignal(bar.export_requested, timeout=1000):
            bar._export_btn.click()

    def test_selected_resolution_and_format(self, bar: ExportOverlayBar) -> None:
        """解像度・形式の選択値（canonical 値）が取得できること。"""
        assert bar.selected_resolution() == 512
        assert bar.selected_format() == "txt_separate"

    def test_resolution_includes_1536(self, bar: ExportOverlayBar) -> None:
        """高解像度 1536px が選択肢に含まれること（既存 UI と同等）。"""
        options = [bar._resolution_combo.itemText(i) for i in range(bar._resolution_combo.count())]
        assert "1536" in options
        bar._resolution_combo.setCurrentText("1536")
        assert bar.selected_resolution() == 1536

    def test_format_includes_txt_merged(self, bar: ExportOverlayBar) -> None:
        """キャプション統合形式 txt_merged が選択可能であること（既存 UI と同等）。"""
        values = [bar._format_combo.itemData(i) for i in range(bar._format_combo.count())]
        assert "txt_merged" in values
        idx = values.index("txt_merged")
        bar._format_combo.setCurrentIndex(idx)
        assert bar.selected_format() == "txt_merged"

    def test_format_includes_txt_candidates(self, bar: ExportOverlayBar) -> None:
        """タグ候補とキャプション候補の複数候補形式 txt_candidates が選択可能であること (#1758)。"""
        values = [bar._format_combo.itemData(i) for i in range(bar._format_combo.count())]
        assert "txt_candidates" in values
        bar._format_combo.setCurrentIndex(values.index("txt_candidates"))
        assert bar.selected_format() == "txt_candidates"

    def test_changed_since_filter_defaults_disabled(self, bar: ExportOverlayBar) -> None:
        """changed-since フィルタは既定で無効であること。"""
        assert bar.changed_since_enabled() is False

    def test_changed_since_filter_can_be_enabled(self, bar: ExportOverlayBar) -> None:
        """changed-since フィルタの cutoff 日時を取得できること。"""
        cutoff = datetime(2026, 6, 28, 10, 30)
        bar._changed_since_filter.set_filter(True, cutoff)

        assert bar.changed_since_enabled() is True
        assert bar.changed_since() == cutoff


# ------------------------------------------------------------------
# in-memory スタブ vocab
# ------------------------------------------------------------------


class TestVocabStub:
    """vocab 未注入時の in-memory スタブ動作テスト。"""

    def test_registered_trigger_appears_in_suggestions(self, bar: ExportOverlayBar) -> None:
        """追加した trigger が以降の補完候補に出ること（in-memory スタブ）。"""
        bar._trigger_edit.setText("magic")
        bar._add_trigger_btn.click()

        # 新たに "mag" と打つと補完候補に "magic" が出る
        bar._trigger_edit.setText("mag")

        suggestions = [bar._suggest_combo.itemText(i) for i in range(bar._suggest_combo.count())]
        assert "magic" in suggestions

    def test_injected_vocab_used_for_suggestions(self, qtbot) -> None:
        """注入した vocab の search が補完候補に使われること。"""

        class FakeVocab:
            def search(self, prefix: str) -> list[VocabEntry]:
                return [VocabEntry(word="魔法少女", freq=3)]

            def register(self, word: str) -> None:
                pass

        bar = ExportOverlayBar(vocab=FakeVocab(), reader=None)
        qtbot.addWidget(bar)

        bar._trigger_edit.setText("魔")

        suggestions = [bar._suggest_combo.itemText(i) for i in range(bar._suggest_combo.count())]
        assert suggestions == ["魔法少女"]


class TestAvailableResolutions:
    """#1106: set_available_resolutions で解像度候補を実在値に置き換える。"""

    def _resolutions(self, bar: ExportOverlayBar) -> list[str]:
        return [bar._resolution_combo.itemText(i) for i in range(bar._resolution_combo.count())]

    def test_replaces_choices_with_real_resolutions(self, bar: ExportOverlayBar) -> None:
        bar.set_available_resolutions([1024, 512])
        assert self._resolutions(bar) == ["512", "1024"]

    def test_empty_falls_back_to_defaults(self, bar: ExportOverlayBar) -> None:
        bar.set_available_resolutions([768])
        bar.set_available_resolutions([])  # 対象未確定 → 既定候補へ戻る
        assert self._resolutions(bar) == ["512", "768", "1024", "1536"]

    def test_preserves_current_selection_when_still_available(self, bar: ExportOverlayBar) -> None:
        bar.set_available_resolutions([512, 768, 1024])
        bar._resolution_combo.setCurrentText("768")
        bar.set_available_resolutions([768, 1024, 1536])
        assert bar.selected_resolution() == 768

    def test_dedupes_and_sorts(self, bar: ExportOverlayBar) -> None:
        bar.set_available_resolutions([1024, 512, 1024, 512])
        assert self._resolutions(bar) == ["512", "1024"]


class TestLateReaderInjection:
    """tag DB 背景準備後の reader 後付け注入 (#1438)。"""

    def test_set_reader_refreshes_preview_with_conversion(
        self, loaded_bar: ExportOverlayBar, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """reader 注入時に表示中プレビューが reader 付きの変換結果へ更新されること。"""
        sentinel_reader = MagicMock(name="merged_reader")
        calls: list[object] = []

        def fake_apply_overlay(db_tags, overlay, reader, tag_format):
            calls.append(reader)
            return ["converted"] if reader is sentinel_reader else list(db_tags)

        monkeypatch.setattr("lorairo.gui.widgets.export_overlay_bar.apply_overlay", fake_apply_overlay)

        loaded_bar.set_reader(sentinel_reader)

        assert calls == [sentinel_reader]
        assert loaded_bar._preview.toPlainText() == "converted"


# ------------------------------------------------------------------
# 1 行化と常設プレビュー廃止 (#1685)
# ------------------------------------------------------------------


class TestSingleRowWithoutPermanentPreview:
    """下部バーは 1 行で、出力プレビューは必要時に開くダイアログになる (#1685)。"""

    def test_bar_is_single_horizontal_row(self, bar: ExportOverlayBar) -> None:
        """ルートレイアウトが横 1 行 (QHBoxLayout) であること。"""
        from PySide6.QtWidgets import QHBoxLayout

        assert isinstance(bar.layout(), QHBoxLayout)

    def test_preview_is_not_embedded_in_bar(self, qtbot, bar: ExportOverlayBar) -> None:
        """プレビュー欄はバーに常設されず、表示してもバー上に出ないこと。"""
        bar.show()
        qtbot.waitExposed(bar)
        assert bar._preview.window() is bar._preview_dialog
        assert not bar._preview_dialog.isVisible()
        assert not bar._preview.isVisible()

    def test_preview_button_opens_live_preview(self, qtbot, loaded_bar: ExportOverlayBar) -> None:
        """プレビューボタンでダイアログが開き、開いている間も overlay 変更で更新されること。"""
        loaded_bar._preview_btn.click()
        qtbot.waitUntil(loaded_bar._preview_dialog.isVisible, timeout=1000)
        assert loaded_bar._preview.toPlainText() == "1girl, smile"
        loaded_bar.add_overlay_exclude("smile")
        assert loaded_bar._preview.toPlainText() == "1girl"
        loaded_bar._preview_dialog.close()

    def test_scope_text_shown_as_tooltip(self, bar: ExportOverlayBar) -> None:
        """1 行化で隠した適用先ラベルの文言はスコープセグメントの tooltip で示すこと。"""
        bar.set_scope_counts(10, 3)
        assert bar._scope_control.toolTip() == "オーバーレイ適用先: 全 10 枚"


class TestOverlayWording:
    """経路 D: GUI では trigger ではなく「出力時に先頭へ付ける語」と表記する (ADR 0115)。"""

    def test_trigger_row_label_describes_prepend_behavior(self, bar: ExportOverlayBar) -> None:
        texts = [label.text() for label in bar.findChildren(QLabel)]
        assert "出力時に先頭へ付ける語" in texts
        assert "trigger" not in texts
        assert "先頭へ付ける語" in bar._trigger_edit.placeholderText()


class TestTagSourceSelection:
    """含めるタグの出所の選択 (ADR 0118, #1760)。"""

    @staticmethod
    def _sources() -> list[TagSource]:
        return [
            TagSource(model_id=1, name="KOHYA_DATASET", tag_count=30, image_count=3),
            TagSource(model_id=2, name="MANUAL_EDIT", tag_count=6, image_count=3),
            TagSource(model_id=3, name="wd-vit-tagger", tag_count=9, image_count=1),
        ]

    def test_hidden_and_unrestricted_before_sources_are_set(self, bar: ExportOverlayBar) -> None:
        """選択肢が未設定のときは選択ボタンを出さず、出所で絞らない (None)。"""
        assert bar._source_btn.isHidden()
        assert bar.selected_tag_model_ids() is None

    def test_all_sources_checked_means_no_restriction(self, bar: ExportOverlayBar) -> None:
        """出所を設定した直後は全部含める側で、絞り込みなし (None) になる。"""
        bar.set_tag_sources(self._sources())

        assert not bar._source_btn.isHidden()
        assert bar.selected_tag_model_ids() is None
        assert bar._source_btn.text() == "タグの出所: すべて"

    def test_unchecking_a_source_restricts_to_the_rest(self, bar: ExportOverlayBar) -> None:
        """出所を外すと、残りの出所の model_id だけが返る。"""
        bar.set_tag_sources(self._sources())

        bar._source_actions[2].setChecked(False)

        assert bar.selected_tag_model_ids() == frozenset({1, 3})
        assert bar._source_btn.text() == "タグの出所: 2/3"

    def test_unchecking_every_source_returns_empty_set(self, bar: ExportOverlayBar) -> None:
        """全部外すと空集合を返す (None と区別でき、呼び出し側が止められる)。"""
        bar.set_tag_sources(self._sources())

        for action in bar._source_actions.values():
            action.setChecked(False)

        assert bar.selected_tag_model_ids() == frozenset()

    def test_toggle_emits_tag_sources_changed(self, bar: ExportOverlayBar, qtbot) -> None:
        """出所の選択を変えると tag_sources_changed が emit される。"""
        bar.set_tag_sources(self._sources())

        with qtbot.waitSignal(bar.tag_sources_changed, timeout=1000):
            bar._source_actions[1].setChecked(False)

    def test_single_source_hides_the_selector(self, bar: ExportOverlayBar) -> None:
        """出所が 1 つしかなければ選ぶ意味が無いので隠し、絞り込みなしのままにする。"""
        bar.set_tag_sources(self._sources()[:1])

        assert bar._source_btn.isHidden()
        assert bar.selected_tag_model_ids() is None

    def test_exclusion_survives_when_only_the_excluded_source_remains(self, bar: ExportOverlayBar) -> None:
        """外した出所だけが残る集合に変わっても除外を解かず、選択ボタンも出し続ける (Codex P2)。"""
        bar.set_tag_sources(self._sources())
        bar._source_actions[2].setChecked(False)

        bar.set_tag_sources(self._sources()[1:2])

        assert bar.selected_tag_model_ids() == frozenset()
        assert not bar._source_btn.isHidden()

    def test_exclusion_survives_when_other_source_is_removed(self, bar: ExportOverlayBar) -> None:
        """外した出所と含める出所が 1 つずつに減っても、含める側だけが返る。"""
        bar.set_tag_sources(self._sources())
        bar._source_actions[2].setChecked(False)

        bar.set_tag_sources([self._sources()[0], self._sources()[1]])

        assert bar.selected_tag_model_ids() == frozenset({1})

    def test_selector_hides_again_once_nothing_is_excluded(self, bar: ExportOverlayBar) -> None:
        """除外が無く出所が 1 つに減ったときは、従来どおり選択ボタンを隠して絞り込まない。"""
        bar.set_tag_sources(self._sources())

        bar.set_tag_sources(self._sources()[:1])

        assert bar._source_btn.isHidden()
        assert bar.selected_tag_model_ids() is None

    def test_refresh_keeps_unchecked_source_unchecked(self, bar: ExportOverlayBar) -> None:
        """対象が変わって選択肢を作り直しても、外した出所は外したままにする。"""
        bar.set_tag_sources(self._sources())
        bar._source_actions[2].setChecked(False)

        bar.set_tag_sources(self._sources())

        assert bar.selected_tag_model_ids() == frozenset({1, 3})

    def test_refresh_checks_newly_appearing_source(self, bar: ExportOverlayBar) -> None:
        """新しく現れた出所は含める側で始まる。"""
        bar.set_tag_sources(self._sources()[:2])
        bar._source_actions[2].setChecked(False)

        bar.set_tag_sources(self._sources())

        assert bar.selected_tag_model_ids() == frozenset({1, 3})


class TestQualityTagSelection:
    """品質タグコンボの選択状態・再読み込み・tooltip (ADR 0119, #1765)。"""

    def test_initial_and_empty_sources_have_only_none_option(self, bar: ExportOverlayBar) -> None:
        """初期状態と空ソース設定後は「付けない」のみが選ばれ None を返す。"""
        assert bar.selected_quality_tag_model() is None
        assert bar._quality_tag_combo.count() == 1
        assert bar._quality_tag_combo.itemText(0) == "付けない"

        bar.set_score_label_sources([])
        assert bar.selected_quality_tag_model() is None
        assert bar._quality_tag_combo.count() == 1

    def test_selects_score_label_source_model_name(self, bar: ExportOverlayBar) -> None:
        """モデル候補を設定して選択すると、選択中モデル名を返す。"""
        bar.set_score_label_sources([ScoreLabelSource("pony_v7_aesthetic", 2)])

        assert bar._quality_tag_combo.count() == 2
        assert bar._quality_tag_combo.itemText(1) == "pony_v7_aesthetic (2枚)"
        bar._quality_tag_combo.setCurrentIndex(1)
        assert bar.selected_quality_tag_model() == "pony_v7_aesthetic"

    def test_resetting_sources_clears_missing_selection_back_to_none(self, bar: ExportOverlayBar) -> None:
        """再設定で選択中のモデルが消えたら None に戻り、残っていれば選択を保つ。"""
        bar.set_score_label_sources(
            [
                ScoreLabelSource("pony_v7_aesthetic", 2),
                ScoreLabelSource("aesthetic_shadow_v1", 1),
            ]
        )
        bar._quality_tag_combo.setCurrentIndex(bar._quality_tag_combo.findData("pony_v7_aesthetic"))
        assert bar.selected_quality_tag_model() == "pony_v7_aesthetic"

        # 残っている場合は保持
        bar.set_score_label_sources([ScoreLabelSource("pony_v7_aesthetic", 3)])
        assert bar.selected_quality_tag_model() == "pony_v7_aesthetic"

        # 消えたら「付けない」(None) に戻る
        bar.set_score_label_sources([ScoreLabelSource("aesthetic_shadow_v1", 1)])
        assert bar.selected_quality_tag_model() is None

    def test_quality_tag_combo_tooltip_mentions_keep_tokens(self, bar: ExportOverlayBar) -> None:
        """品質タグコンボの tooltip に keep_tokens の注意書きを含む。"""
        assert "keep_tokens" in bar._quality_tag_combo.toolTip()

    def test_preview_prepends_selected_quality_tag_before_trigger_and_skips_json(
        self, bar: ExportOverlayBar
    ) -> None:
        """TXT 形式の出力プレビューには品質タグが trigger より前に含まれ、JSON 形式では付かない。"""
        bar._trigger_edit.setText("mychar")
        bar._on_trigger_commit()
        bar.set_score_label_sources([ScoreLabelSource("pony_v7_aesthetic", 2)])
        bar.set_selected_score_labels([{"model": "pony_v7_aesthetic", "label": "score_7"}])
        bar.set_selected_image(1, ["1girl"])
        assert bar._preview.toPlainText() == "mychar, 1girl"

        bar._quality_tag_combo.setCurrentIndex(bar._quality_tag_combo.findData("pony_v7_aesthetic"))
        assert bar._preview.toPlainText() == "score_7, mychar, 1girl"

        # JSON 形式に切り替えるとプレビューから品質タグが外れる
        bar._format_combo.setCurrentIndex(bar._format_combo.findData("json"))
        assert bar._preview.toPlainText() == "mychar, 1girl"

        # TXT に戻すと再表示され、ソース再設定でモデルが消えると外れる
        bar._format_combo.setCurrentIndex(bar._format_combo.findData("txt_separate"))
        assert bar._preview.toPlainText() == "score_7, mychar, 1girl"
        bar.set_score_label_sources([])
        assert bar._preview.toPlainText() == "mychar, 1girl"

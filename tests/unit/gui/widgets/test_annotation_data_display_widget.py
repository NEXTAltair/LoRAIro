# tests/unit/gui/widgets/test_annotation_data_display_widget.py

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QTableWidgetSelectionRange

from lorairo.gui.widgets.annotation_data_display_widget import (
    AnnotationData,
    AnnotationDataDisplayWidget,
)
from lorairo.gui.widgets.tag_panel_widget import SelectableTagChip


class TestAnnotationDataDisplayWidget:
    """AnnotationDataDisplayWidget単体テスト（言語切り替え機能含む）"""

    @pytest.fixture
    def widget(self, qtbot):
        """テスト用AnnotationDataDisplayWidget"""
        w = AnnotationDataDisplayWidget()
        qtbot.addWidget(w)
        return w

    @pytest.fixture
    def sample_tags(self):
        """テスト用タグリスト（tag_id付き）"""
        return [
            {
                "tag": "1girl",
                "tag_id": 10,
                "model_name": "wd",
                "source": "AI",
                "confidence_score": 0.9,
                "is_edited_manually": False,
            },
            {
                "tag": "flower",
                "tag_id": 20,
                "model_name": "wd",
                "source": "AI",
                "confidence_score": 0.8,
                "is_edited_manually": False,
            },
            {
                "tag": "solo",
                "tag_id": None,
                "model_name": "wd",
                "source": "AI",
                "confidence_score": 0.7,
                "is_edited_manually": False,
            },
        ]

    # ─── initialize_language_selector ───────────────────────────────────

    def test_language_bar_hidden_by_default(self, widget):
        """デフォルト状態では言語バーが非表示であること"""
        # isHidden()はisVisible()と異なり親ウィジェットの表示状態に依存しない
        assert widget._lang_bar.isHidden()

    def test_language_bar_hidden_when_empty_list(self, widget):
        """空リスト渡しで言語バーが非表示になること"""
        widget.initialize_language_selector([])
        assert widget._lang_bar.isHidden()

    def test_language_bar_visible_when_languages_provided(self, widget):
        """言語リスト渡しで言語バーが表示されること"""
        widget.initialize_language_selector(["japanese", "chinese"])
        assert not widget._lang_bar.isHidden()

    def test_combo_includes_english_as_first_item(self, widget):
        """コンボボックスの先頭は常にenglishであること"""
        widget.initialize_language_selector(["japanese", "chinese"])
        assert widget._lang_combo.itemText(0) == "english"

    def test_combo_total_count_includes_english(self, widget):
        """コンボボックスのアイテム数は言語数+1（english）"""
        widget.initialize_language_selector(["japanese", "chinese"])
        assert widget._lang_combo.count() == 3  # english + japanese + chinese

    def test_combo_excludes_english_from_additional_items(self, widget):
        """english を含む言語リストでも english が重複しないこと"""
        widget.initialize_language_selector(["english", "japanese"])
        # english は先頭の1つだけ
        texts = [widget._lang_combo.itemText(i) for i in range(widget._lang_combo.count())]
        assert texts.count("english") == 1

    # ─── _refresh_tags_for_language ──────────────────────────────────────

    def test_compact_label_shows_english_by_default(self, widget, sample_tags):
        """初期表示は英語タグ名のコンパクトラベルであること"""
        data = AnnotationData(tags=sample_tags)
        widget.update_data(data)
        assert "1girl" in widget._tags_compact_label.text()
        assert "flower" in widget._tags_compact_label.text()

    def test_compact_labels_are_selectable(self, widget):
        """compact表示のQLabelは選択・コピー可能であること"""
        flags = (
            Qt.TextInteractionFlag.TextSelectableByMouse | Qt.TextInteractionFlag.TextSelectableByKeyboard
        )

        assert widget._tags_compact_label.textInteractionFlags() & flags == flags
        assert widget._caption_compact_label.textInteractionFlags() & flags == flags
        assert widget._tags_compact_label.focusPolicy() == Qt.FocusPolicy.StrongFocus
        assert widget._caption_compact_label.focusPolicy() == Qt.FocusPolicy.StrongFocus

    def test_caption_placeholder_is_visually_distinct_from_real_caption(self, widget):
        """未設定 placeholder は本文と見分けられる style で表示する。"""
        widget.update_data(AnnotationData(caption=""))

        assert widget._caption_compact_label.text() == "キャプションが表示されます"
        assert "font-style: italic" in widget._caption_compact_label.styleSheet()

        widget.update_data(AnnotationData(caption="real caption"))

        assert widget._caption_compact_label.text() == "real caption"
        assert widget._caption_compact_label.styleSheet() == ""

        widget.clear_data()

        assert widget._caption_compact_label.text() == "キャプションが表示されます"
        assert "font-style: italic" in widget._caption_compact_label.styleSheet()

    def test_label_clipboard_text_prefers_selected_text(self, widget):
        """QLabelのcontext copyは選択範囲を優先すること"""
        widget._tags_compact_label.setText("1girl, flower, solo")
        widget._tags_compact_label.setSelection(7, 6)

        assert widget._label_clipboard_text(widget._tags_compact_label) == "flower"

    def test_displayed_tags_text_returns_current_compact_label(self, widget, sample_tags):
        """現在表示中のタグ文字列を取得できること"""
        translations = {10: {"japanese": "1人の女の子"}, 20: {"japanese": "花"}}
        data = AnnotationData(
            tags=sample_tags,
            tag_translations=translations,
            available_languages=["japanese"],
        )
        widget.update_data(data)
        widget.initialize_language_selector(["japanese"])
        widget._lang_combo.setCurrentText("japanese")

        assert widget.displayed_tags_text() == "1人の女の子, 花, solo"

    def test_copy_selected_tag_cells_to_clipboard(self, widget, sample_tags):
        """タグテーブル選択範囲をTSVとしてコピーできること"""
        widget.update_data(AnnotationData(tags=sample_tags))
        widget.tableWidgetTags.setRangeSelected(QTableWidgetSelectionRange(0, 0, 1, 1), True)

        assert widget.copy_selected_tag_cells_to_clipboard() is True
        assert QApplication.clipboard().text() == "1girl\twd\nflower\twd"

    def test_copy_selected_tag_cells_exports_edited_checkbox_state(self, widget, sample_tags):
        """Edited列はcheckbox状態をTSVへ出力すること"""
        sample_tags[0]["is_edited_manually"] = True
        sample_tags[1]["is_edited_manually"] = False
        widget.update_data(AnnotationData(tags=sample_tags))
        widget.tableWidgetTags.setRangeSelected(QTableWidgetSelectionRange(0, 4, 1, 4), True)

        assert widget.copy_selected_tag_cells_to_clipboard() is True
        assert QApplication.clipboard().text() == "true\nfalse"

    def test_compact_label_switches_to_japanese(self, widget, sample_tags):
        """japanese選択でラベルが翻訳テキストに切り替わること"""
        translations = {10: {"japanese": "1人の女の子"}, 20: {"japanese": "花"}}
        data = AnnotationData(
            tags=sample_tags,
            tag_translations=translations,
            available_languages=["japanese"],
        )
        widget.update_data(data)
        widget.initialize_language_selector(["japanese"])

        widget._lang_combo.setCurrentText("japanese")

        assert "1人の女の子" in widget._tags_compact_label.text()
        assert "花" in widget._tags_compact_label.text()

    def test_fallback_to_english_when_no_translation(self, widget, sample_tags):
        """翻訳がないタグは英語原文でフォールバックすること"""
        # 翻訳データなし（空dict）
        data = AnnotationData(
            tags=sample_tags,
            tag_translations={},
            available_languages=["japanese"],
        )
        widget.update_data(data)
        widget.initialize_language_selector(["japanese"])

        widget._lang_combo.setCurrentText("japanese")

        # 翻訳なしなので英語のまま
        assert "1girl" in widget._tags_compact_label.text()
        assert "flower" in widget._tags_compact_label.text()

    def test_tag_without_tag_id_shows_english(self, widget, sample_tags):
        """tag_id=Noneのタグは言語切り替えに関わらず英語原文を表示すること"""
        translations = {10: {"japanese": "1人の女の子"}, 20: {"japanese": "花"}}
        data = AnnotationData(
            tags=sample_tags,
            tag_translations=translations,
            available_languages=["japanese"],
        )
        widget.update_data(data)
        widget.initialize_language_selector(["japanese"])

        widget._lang_combo.setCurrentText("japanese")

        label_text = widget._tags_compact_label.text()
        # tag_id=Noneの"solo"は英語原文のまま
        assert "solo" in label_text

    def test_switch_back_to_english_restores_original(self, widget, sample_tags):
        """englishに戻すと英語タグ名が復元されること"""
        translations = {10: {"japanese": "1人の女の子"}, 20: {"japanese": "花"}}
        data = AnnotationData(
            tags=sample_tags,
            tag_translations=translations,
            available_languages=["japanese"],
        )
        widget.update_data(data)
        widget.initialize_language_selector(["japanese"])

        widget._lang_combo.setCurrentText("japanese")
        widget._lang_combo.setCurrentText("english")

        label_text = widget._tags_compact_label.text()
        assert "1girl" in label_text
        assert "flower" in label_text

    def test_table_tag_column_updates_on_language_change(self, widget, sample_tags):
        """言語切り替え時にテーブルTag列（列0）も更新されること"""
        translations = {10: {"japanese": "1人の女の子"}}
        data = AnnotationData(
            tags=sample_tags,
            tag_translations=translations,
            available_languages=["japanese"],
        )
        widget.update_data(data)

        # テーブルを表示状態にして確認
        widget.tableWidgetTags.setVisible(True)
        widget.initialize_language_selector(["japanese"])
        widget._lang_combo.setCurrentText("japanese")

        # 行0（1girl / tag_id=10）のTag列が翻訳テキストに更新されていること
        item = widget.tableWidgetTags.item(0, 0)
        assert item is not None
        assert item.text() == "1人の女の子"

    # ─── update_data との統合 ───────────────────────────────────────────

    def test_update_data_with_translations_applies_current_language(self, widget, sample_tags):
        """update_data呼び出し時に選択中言語が適用されること"""
        widget.initialize_language_selector(["japanese"])
        widget._lang_combo.setCurrentText("japanese")

        translations = {10: {"japanese": "1人の女の子"}, 20: {"japanese": "花"}}
        data = AnnotationData(
            tags=sample_tags,
            tag_translations=translations,
            available_languages=["japanese"],
        )
        widget.update_data(data)

        assert "1人の女の子" in widget._tags_compact_label.text()

    # ─── タグチップ表示 (Issue #785 / DS chip 文法) ──────────────────────

    def _chip_texts(self, widget):
        """チップコンテナ内の QLabel テキストを順序付きで返す。"""
        layout = widget._tags_chip_layout
        texts = []
        for i in range(layout.count()):
            item = layout.itemAt(i)
            w = item.widget() if item is not None else None
            if w is not None:
                texts.append(w.text())
        return texts

    def test_chips_render_english_tags(self, widget, sample_tags):
        """英語表示でタグ数ぶんのチップが描画されること。"""
        widget.update_data(AnnotationData(tags=sample_tags))
        assert self._chip_texts(widget) == ["1girl", "flower", "solo"]

    def test_chips_render_translated_tags(self, widget, sample_tags):
        """言語切り替えでチップが翻訳テキストになること。"""
        translations = {10: {"japanese": "1人の女の子"}, 20: {"japanese": "花"}}
        data = AnnotationData(
            tags=sample_tags,
            tag_translations=translations,
            available_languages=["japanese"],
        )
        widget.update_data(data)
        widget.initialize_language_selector(["japanese"])
        widget._lang_combo.setCurrentText("japanese")

        # tag_id=None の solo は英語原文へフォールバック
        assert self._chip_texts(widget) == ["1人の女の子", "花", "solo"]

    def test_untranslated_chip_uses_dashed_style(self, widget, sample_tags):
        """翻訳のないタグのチップは点線スタイル (faint) になること。"""
        from lorairo.gui import theme

        translations = {10: {"japanese": "1人の女の子"}}  # flower(20) は翻訳なし
        data = AnnotationData(
            tags=sample_tags,
            tag_translations=translations,
            available_languages=["japanese"],
        )
        widget.update_data(data)
        widget.initialize_language_selector(["japanese"])
        widget._lang_combo.setCurrentText("japanese")

        layout = widget._tags_chip_layout
        flower_chip = layout.itemAt(1).widget()  # row1 = flower (翻訳なし)
        assert flower_chip.styleSheet() == theme.tag_chip_untranslated_qss()

    def test_translation_note_visible_only_when_translated(self, widget, sample_tags):
        """脚注は非英語選択時のみ表示されること。"""
        translations = {10: {"japanese": "1人の女の子"}}
        data = AnnotationData(
            tags=sample_tags,
            tag_translations=translations,
            available_languages=["japanese"],
        )
        widget.update_data(data)
        widget.initialize_language_selector(["japanese"])

        # 英語選択中は脚注非表示
        assert widget._tags_translation_note.isHidden()

        widget._lang_combo.setCurrentText("japanese")
        assert not widget._tags_translation_note.isHidden()
        assert "canonical" in widget._tags_translation_note.text()

        # 英語へ戻すと再び非表示
        widget._lang_combo.setCurrentText("english")
        assert widget._tags_translation_note.isHidden()

    def test_clear_data_removes_chips(self, widget, sample_tags):
        """clear_data でチップが空になること。"""
        widget.update_data(AnnotationData(tags=sample_tags))
        assert len(self._chip_texts(widget)) == 3

        widget.clear_data()
        # placeholder ("-") のみ
        assert self._chip_texts(widget) == ["-"]

    # ─── score_labels compact pill display (Issue #284 / ADR 0028) ─────

    @pytest.fixture
    def sample_score_labels(self):
        """canonical scorer の score_labels (ADR 0028 のデータ形状)"""
        return [
            {
                "label": "very aesthetic",
                "model": "aesthetic_shadow_v1",
                "model_id": 1,
                "is_edited_manually": False,
            },
            {
                "label": "aesthetic",
                "model": "cafe_aesthetic",
                "model_id": 2,
                "is_edited_manually": False,
            },
        ]

    def test_score_labels_empty_shows_placeholder(self, widget):
        """score_labels 空時、container が hidden で placeholder のみ。"""
        widget.update_data(AnnotationData(score_labels=[]))
        # placeholder は visible 設定で残る (qtbot 上は親 invisible だが isHidden() は False)
        assert not widget.labelScoreLabelsPlaceholder.isHidden()
        assert widget._score_labels_container.isHidden()

    def test_score_labels_single_pill(self, widget):
        """1 scorer で 1 pill が描画され、[model] label を含む。"""
        data = AnnotationData(
            score_labels=[
                {
                    "label": "very aesthetic",
                    "model": "aesthetic_shadow_v1",
                    "model_id": 1,
                    "is_edited_manually": False,
                }
            ]
        )
        widget.update_data(data)

        # pill (1) + stretch (1)
        assert widget._score_labels_layout.count() == 2
        pill = widget._score_labels_layout.itemAt(0).widget()
        assert pill is not None
        assert "aesthetic_shadow_v1" in pill.text()
        assert "very aesthetic" in pill.text()
        # container は visible 設定、placeholder は hidden 設定
        assert not widget._score_labels_container.isHidden()
        assert widget.labelScoreLabelsPlaceholder.isHidden()

    def test_score_labels_multi_pills(self, widget, sample_score_labels):
        """複数 scorer で複数 pill が描画される。"""
        widget.update_data(AnnotationData(score_labels=sample_score_labels))

        # 2 pill + 1 stretch
        assert widget._score_labels_layout.count() == 3
        pill_texts = [widget._score_labels_layout.itemAt(i).widget().text() for i in range(2)]
        assert any("aesthetic_shadow_v1" in t for t in pill_texts)
        assert any("cafe_aesthetic" in t for t in pill_texts)

    def test_score_labels_re_render_clears_previous(self, widget, sample_score_labels):
        """update_data 再呼出しで前 pill がクリアされて再描画される。"""
        widget.update_data(AnnotationData(score_labels=sample_score_labels))
        assert widget._score_labels_layout.count() == 3

        widget.update_data(AnnotationData(score_labels=[sample_score_labels[0]]))
        # 1 pill + 1 stretch
        assert widget._score_labels_layout.count() == 2

    def test_set_group_box_visibility_score_labels_false(self, widget):
        """score_labels=False で groupBoxScoreLabels が hidden になる。"""
        widget.set_group_box_visibility(score_labels=False)
        assert widget.groupBoxScoreLabels.isHidden()

    def test_set_group_box_visibility_backward_compatible(self, widget):
        """score_labels 省略時 (既存 caller) は default True で表示維持。"""
        widget.set_group_box_visibility(tags=False)
        # score_labels は default で visible 設定 → isHidden() は False
        assert not widget.groupBoxScoreLabels.isHidden()

    @pytest.fixture
    def sample_ratings(self):
        """Issue #334: model 別 rating record のデータ形状。"""
        return [
            {
                "model": "wd-vit-tagger-v3",
                "model_id": 42,
                "normalized_rating": "R",
                "raw_rating_value": "questionable",
                "confidence_score": 0.91,
                "source": "AI",
            },
            {
                "model": "MANUAL_EDIT",
                "model_id": 1,
                "normalized_rating": "PG",
                "raw_rating_value": "PG",
                "confidence_score": None,
                "source": "Manual",
            },
        ]

    def test_ratings_empty_shows_placeholder(self, widget):
        """ratings 空時、table が hidden で placeholder のみ。"""
        widget.update_data(AnnotationData(ratings=[]))

        assert not widget.labelRatingsPlaceholder.isHidden()
        assert widget.tableWidgetRatings.isHidden()

    def test_ratings_table_rows(self, widget, sample_ratings):
        """複数 rating record を model 別 table として表示する。"""
        widget.update_data(AnnotationData(ratings=sample_ratings))

        assert widget.tableWidgetRatings.rowCount() == 2
        assert widget.tableWidgetRatings.item(0, 0).text() == "wd-vit-tagger-v3"
        assert widget.tableWidgetRatings.item(0, 1).text() == "R"
        assert widget.tableWidgetRatings.item(0, 2).text() == "questionable"
        assert widget.tableWidgetRatings.item(0, 3).text() == "0.91"
        assert widget.tableWidgetRatings.item(0, 4).text() == "AI"
        assert widget.tableWidgetRatings.item(1, 0).text() == "MANUAL_EDIT"
        assert widget.tableWidgetRatings.item(1, 3).text() == "-"
        assert widget.tableWidgetRatings.item(1, 4).text() == "Manual"
        assert not widget.tableWidgetRatings.isHidden()
        assert widget.labelRatingsPlaceholder.isHidden()

    def test_ratings_re_render_clears_previous(self, widget, sample_ratings):
        """update_data 再呼出しで前 rating rows がクリアされる。"""
        widget.update_data(AnnotationData(ratings=sample_ratings))
        assert widget.tableWidgetRatings.rowCount() == 2

        widget.update_data(AnnotationData(ratings=[sample_ratings[0]]))

        assert widget.tableWidgetRatings.rowCount() == 1
        assert widget.tableWidgetRatings.item(0, 0).text() == "wd-vit-tagger-v3"

    def test_set_group_box_visibility_ratings_false(self, widget):
        """ratings=False で groupBoxRatings が hidden になる。"""
        widget.set_group_box_visibility(ratings=False)
        assert widget.groupBoxRatings.isHidden()

    def test_copy_selected_rating_cells_to_clipboard(self, widget, sample_ratings):
        """rating 詳細テーブルの選択セルを TSV としてコピーする。"""
        widget.update_data(AnnotationData(ratings=sample_ratings))
        widget.tableWidgetRatings.setRangeSelected(QTableWidgetSelectionRange(0, 0, 0, 2), True)

        assert widget.copy_selected_rating_cells_to_clipboard() is True
        assert QApplication.clipboard().text() == "wd-vit-tagger-v3\tR\tquestionable"


class TestAnnotationTagChipSelectionCopy:
    """タグ chip 選択コピー (Issue #814): カンマ区切りで canonical 原文を取得する。"""

    @pytest.fixture
    def widget(self, qtbot):
        w = AnnotationDataDisplayWidget()
        qtbot.addWidget(w)
        return w

    @pytest.fixture
    def sample_tags(self):
        return [
            {"tag": "1girl", "tag_id": 10, "model_name": "wd", "source": "AI"},
            {"tag": "flower", "tag_id": 20, "model_name": "wd", "source": "AI"},
            {"tag": "solo", "tag_id": None, "model_name": "wd", "source": "AI"},
        ]

    def test_chips_are_selectable_instances(self, widget, sample_tags):
        """描画される chip は SelectableTagChip インスタンスであること。"""
        widget.update_data(AnnotationData(tags=sample_tags))
        assert len(widget._tag_chips) == 3
        assert all(isinstance(chip, SelectableTagChip) for chip in widget._tag_chips)
        assert [chip.canonical for chip in widget._tag_chips] == ["1girl", "flower", "solo"]

    def test_ctrl_click_toggles_selection_and_style(self, widget, sample_tags):
        """Ctrl+クリックで選択がトグルし、選択時は base_qss と異なる強調 QSS になる (ADR 0083)。"""
        widget.update_data(AnnotationData(tags=sample_tags))
        chip = widget._tag_chips[0]
        assert chip.selected is False
        base = chip.styleSheet()

        chip.ctrl_clicked.emit()
        assert chip.selected is True
        assert chip.styleSheet() != base

        chip.ctrl_clicked.emit()
        assert chip.selected is False
        assert chip.styleSheet() == chip.base_qss

    def test_copy_without_selection_copies_all_comma_separated(self, widget, sample_tags):
        """無選択時は全タグをカンマ区切りでコピーすること。"""
        widget.update_data(AnnotationData(tags=sample_tags))
        assert widget.copy_selected_tags_to_clipboard() is True
        assert QApplication.clipboard().text() == "1girl, flower, solo"

    def test_copy_with_selection_copies_only_selected(self, widget, sample_tags):
        """選択時は選択中タグのみをカンマ区切りでコピーすること。"""
        widget.update_data(AnnotationData(tags=sample_tags))
        widget._tag_chips[0].ctrl_clicked.emit()  # 1girl を選択
        widget._tag_chips[2].ctrl_clicked.emit()  # solo を選択

        assert widget.copy_selected_tags_to_clipboard() is True
        assert QApplication.clipboard().text() == "1girl, solo"

    def test_copy_uses_canonical_not_translated(self, widget, sample_tags):
        """言語切替で表示が翻訳でも、コピーは canonical 原文を使うこと。"""
        translations = {10: {"japanese": "1人の女の子"}, 20: {"japanese": "花"}}
        data = AnnotationData(
            tags=sample_tags,
            tag_translations=translations,
            available_languages=["japanese"],
        )
        widget.update_data(data)
        widget.initialize_language_selector(["japanese"])
        widget._lang_combo.setCurrentText("japanese")

        # 表示は翻訳テキストだが canonical は原文
        assert [chip.text() for chip in widget._tag_chips] == ["1人の女の子", "花", "solo"]
        assert widget.copy_selected_tags_to_clipboard() is True
        assert QApplication.clipboard().text() == "1girl, flower, solo"

    def test_copy_returns_false_when_no_tags(self, widget):
        """タグが無ければコピーは False を返すこと。"""
        widget.clear_data()
        assert widget._tag_chips == []
        assert widget.copy_selected_tags_to_clipboard() is False

    def test_selection_reset_on_re_render(self, widget, sample_tags):
        """再描画 (言語切替等) で選択状態がリセットされること。"""
        widget.update_data(AnnotationData(tags=sample_tags))
        widget._tag_chips[0].ctrl_clicked.emit()
        assert widget._tag_chips[0].selected is True

        widget.update_data(AnnotationData(tags=sample_tags))
        assert all(chip.selected is False for chip in widget._tag_chips)


class TestQualityTierBadge:
    """ADR 0029: 統一品質 tier badge の表示挙動。"""

    @pytest.fixture
    def widget(self, qtbot):
        w = AnnotationDataDisplayWidget()
        qtbot.addWidget(w)
        return w

    def test_badge_hidden_initially(self, widget):
        """初期状態で badge が hidden。"""
        assert widget._quality_tier_label.isHidden()

    def test_badge_hidden_when_quality_summary_empty(self, widget):
        """quality_summary が空 dict のとき badge は hidden (旧データ互換)。"""
        widget.update_data(AnnotationData(quality_summary={}))
        assert widget._quality_tier_label.isHidden()

    def test_badge_shows_no_score_sentinel(self, widget):
        """tier='no score' のとき badge が表示され known_count=0 用の text を出す。"""
        widget.update_data(
            AnnotationData(
                quality_summary={
                    "tier": "no score",
                    "is_unanimous": False,
                    "known_count": 0,
                    "unknown_count": 0,
                    "no_score": True,
                    "votes": [],
                }
            )
        )
        assert not widget._quality_tier_label.isHidden()
        assert "no score" in widget._quality_tier_label.text()

    def test_badge_shows_unknown_sentinel(self, widget):
        """tier='unknown' のとき badge が表示される。"""
        widget.update_data(
            AnnotationData(
                quality_summary={
                    "tier": "unknown",
                    "is_unanimous": False,
                    "known_count": 0,
                    "unknown_count": 1,
                    "no_score": False,
                    "votes": [],
                }
            )
        )
        assert not widget._quality_tier_label.isHidden()
        assert "unknown" in widget._quality_tier_label.text()

    def test_badge_shows_tier_with_count(self, widget):
        """known_count >= 1 のとき '品質: <tier> (<n> scorer)' フォーマット。"""
        widget.update_data(
            AnnotationData(
                quality_summary={
                    "tier": "best quality",
                    "is_unanimous": False,
                    "known_count": 2,
                    "unknown_count": 0,
                    "no_score": False,
                    "votes": [],
                }
            )
        )
        text = widget._quality_tier_label.text()
        assert "best quality" in text
        assert "2 scorer" in text
        assert "一致" not in text

    def test_badge_shows_unanimous_suffix(self, widget):
        """is_unanimous=True で全 scorer 一致 suffix が付与される。"""
        widget.update_data(
            AnnotationData(
                quality_summary={
                    "tier": "masterpiece",
                    "is_unanimous": True,
                    "known_count": 3,
                    "unknown_count": 0,
                    "no_score": False,
                    "votes": [],
                }
            )
        )
        text = widget._quality_tier_label.text()
        assert "masterpiece" in text
        assert "3 scorer" in text
        assert "全 scorer 一致" in text

    def test_badge_clear_data_hides_badge(self, widget):
        """clear_data で badge が hidden に戻る。"""
        widget.update_data(
            AnnotationData(
                quality_summary={
                    "tier": "best quality",
                    "is_unanimous": True,
                    "known_count": 1,
                    "unknown_count": 0,
                    "no_score": False,
                    "votes": [],
                }
            )
        )
        assert not widget._quality_tier_label.isHidden()

        widget.clear_data()
        assert widget._quality_tier_label.isHidden()


class TestAnnotationDataDisplaySoftRejectEdit:
    """TagEdit soft-reject 編集モード (Issue #792)。"""

    @pytest.fixture
    def widget(self, qtbot):
        w = AnnotationDataDisplayWidget()
        qtbot.addWidget(w)
        return w

    def test_edit_mode_off_renders_plain_chip_no_reject_button(self, widget):
        from PySide6.QtWidgets import QToolButton

        widget.update_data(AnnotationData(tags=[{"tag": "1girl", "tag_id": 10}]))
        assert widget.findChildren(QToolButton, "tagRejectButton") == []

    def test_edit_mode_on_adds_exclude_button_emitting_canonical_tag(self, widget, qtbot):
        from PySide6.QtWidgets import QToolButton

        widget.set_tag_edit_enabled(True)
        widget.update_data(AnnotationData(tags=[{"tag": "1girl", "tag_id": 10}]))
        buttons = widget.findChildren(QToolButton, "tagRejectButton")
        assert len(buttons) == 1
        with qtbot.waitSignal(widget.tag_exclude_requested, timeout=1000) as blocker:
            buttons[0].click()
        assert blocker.args == ["1girl"]

    def test_manual_add_input_emits_tag_add_requested(self, widget, qtbot):
        widget.set_tag_edit_enabled(True)
        widget._tag_add_input.setText("new_tag")
        with qtbot.waitSignal(widget.tag_add_requested, timeout=1000) as blocker:
            widget._tag_add_input.returnPressed.emit()
        assert blocker.args == ["new_tag"]
        assert widget._tag_add_input.text() == ""

    def test_set_rejected_tags_renders_inline_dashed_restore_chip(self, widget, qtbot):
        """soft-rejected はインライン破線 chip で表示し、クリックで復活する (ADR 0083 §3)。"""
        from lorairo.gui import theme

        widget.set_tag_edit_enabled(True)
        widget.update_data(AnnotationData(tags=[{"tag": "1girl", "tag_id": 10}]))
        widget.set_rejected_tags([{"tag": "bad_tag", "reject_reason": "not_needed"}])
        chip = next((c for c in widget._tag_chips if c.canonical == "bad_tag"), None)
        assert chip is not None
        assert chip.styleSheet() == theme.tag_chip_untranslated_qss()
        with qtbot.waitSignal(widget.tag_restore_requested, timeout=1000) as blocker:
            chip.clicked.emit()
        assert blocker.args == ["bad_tag"]

    def test_rejected_chip_click_noop_when_edit_off(self, widget):
        """編集モード無効時は破線 chip クリックで復活を出さない。"""
        widget.update_data(AnnotationData(tags=[{"tag": "1girl", "tag_id": 10}]))
        widget.set_rejected_tags([{"tag": "bad_tag", "reject_reason": "not_needed"}])
        chip = next((c for c in widget._tag_chips if c.canonical == "bad_tag"), None)
        assert chip is not None
        received: list[str] = []
        widget.tag_restore_requested.connect(received.append)
        chip.clicked.emit()
        assert received == []

    def test_tag_replace_requested_relayed_from_tag_panel(self, widget, qtbot):
        """TagPanelWidget の tag_replace_requested が委譲再公開されること (#1007)。"""
        with qtbot.waitSignal(widget.tag_replace_requested, timeout=1000) as blocker:
            widget._tag_panel.tag_replace_requested.emit("1girl", "1boy")
        assert blocker.args == ["1girl", "1boy"]

    def test_tag_move_to_caption_requested_relayed_from_tag_panel(self, widget, qtbot):
        """TagPanelWidget の tag_move_to_caption_requested が委譲再公開されること (#1240)。"""
        with qtbot.waitSignal(widget.tag_move_to_caption_requested, timeout=1000) as blocker:
            widget._tag_panel.tag_move_to_caption_requested.emit("caption candidate")
        assert blocker.args == ["caption candidate"]


class TestMainLayoutTrailingStretch:
    """#823: 主レイアウト末尾の stretch で最下部グループの過大化を防ぐ。"""

    @pytest.fixture
    def widget(self, qtbot):
        w = AnnotationDataDisplayWidget()
        qtbot.addWidget(w)
        return w

    def test_main_layout_ends_with_stretch(self, widget):
        """verticalLayoutMain の最後尾に spacer (stretch) が存在する。

        親が本 widget を縦に展開させても、余剰高さが末尾 stretch に逃げ
        groupBoxRatings (レーティング詳細) が余白を吸収しないことを担保する。
        """
        layout = widget.verticalLayoutMain
        last_item = layout.itemAt(layout.count() - 1)
        assert last_item.spacerItem() is not None
        # 最後尾が groupBoxRatings 自体ではない (= ratings の後ろに stretch がある)
        assert last_item.widget() is None


class TestTagsChipBoundedScroll:
    """#835: タグチップを高さ上限付きスクロール箱に収め、タグ数で高さが膨張しない。"""

    @pytest.fixture
    def widget(self, qtbot):
        w = AnnotationDataDisplayWidget()
        w.resize(400, 600)
        qtbot.addWidget(w)
        w.show()
        qtbot.waitExposed(w)
        return w

    def _make_data(self, ntags: int) -> AnnotationData:
        return AnnotationData(
            tags=[{"tag": f"tag{i}", "tag_id": i} for i in range(ntags)],
        )

    def test_tags_box_height_capped_for_many_tags(self, widget, qtbot):
        """タグが多くてもタグ箱の高さは上限以内 (= 親の高さが膨張しない)。"""
        widget.update_data(self._make_data(284))
        qtbot.waitUntil(lambda: widget._tags_scroll.height() > 0, timeout=2000)
        assert widget._tags_scroll.height() <= widget._TAGS_MAX_HEIGHT

    def test_all_tags_rendered_even_when_capped(self, widget, qtbot):
        """上限に達しても全タグ chip は生成され、箱内スクロールで到達できる。"""
        widget.update_data(self._make_data(284))
        qtbot.waitUntil(lambda: len(widget.findChildren(SelectableTagChip)) == 284, timeout=2000)
        # 箱の中身 (chip コンテナ) は上限より高い = スクロールで全件到達可能
        assert widget._tags_chip_container.height() >= widget._tags_scroll.height()

    def test_few_tags_box_fits_content(self, widget, qtbot):
        """タグが少なければ箱は内容ぴったり (上限より十分小さい)。"""
        widget.update_data(self._make_data(2))
        qtbot.waitUntil(lambda: widget._tags_scroll.height() > 0, timeout=2000)
        assert widget._tags_scroll.height() < widget._TAGS_MAX_HEIGHT


class TestTagSourceSwitch:
    """タグの出所 (model_id) 別の表示切り替え (ADR 0118, #1760)。"""

    @pytest.fixture
    def widget(self, qtbot):
        w = AnnotationDataDisplayWidget()
        qtbot.addWidget(w)
        return w

    @staticmethod
    def _tag(name: str, model_id: int | None, model_name: str) -> dict:
        return {"tag": name, "tag_id": None, "model_id": model_id, "model_name": model_name}

    @pytest.fixture
    def mixed(self) -> AnnotationData:
        """KOHYA_DATASET / MANUAL_EDIT / タガーの 3 出所が混在する画像。"""
        return AnnotationData(
            tags=[
                self._tag("kohya_a", 1, "KOHYA_DATASET"),
                self._tag("stamp", 2, "MANUAL_EDIT"),
                self._tag("tagger_a", 3, "wd-vit-tagger"),
            ]
        )

    def test_default_is_merged_view_of_every_source(self, widget, mixed):
        """既定は全出所を統合した従来どおりの表示で、切り替えコンボが現れる。"""
        widget.update_data(mixed, image_id=1)

        assert widget.displayed_tags_text() == "kohya_a, stamp, tagger_a"
        assert not widget._source_combo.isHidden()
        assert widget._source_combo.count() == 4
        assert widget._source_combo.currentData() is None

    def test_selecting_a_source_shows_only_its_tags(self, widget, mixed):
        """出所を選ぶと、その出所のタグだけが表示される。"""
        widget.update_data(mixed, image_id=1)

        widget._source_combo.setCurrentIndex(widget._source_combo.findData(2))

        assert widget.displayed_tags_text() == "stamp"

    def test_switching_back_to_merged_restores_every_tag(self, widget, mixed):
        """統合表示へ戻すと全出所のタグが再び表示される。"""
        widget.update_data(mixed, image_id=1)
        widget._source_combo.setCurrentIndex(widget._source_combo.findData(2))

        widget._source_combo.setCurrentIndex(0)

        assert widget.displayed_tags_text() == "kohya_a, stamp, tagger_a"

    def test_selection_is_kept_for_next_image_with_same_source(self, widget, mixed):
        """次の画像にも同じ出所があれば、選択した出所のまま表示する。"""
        widget.update_data(mixed, image_id=1)
        widget._source_combo.setCurrentIndex(widget._source_combo.findData(3))

        widget.update_data(mixed, image_id=2)

        assert widget._source_combo.currentData() == 3
        assert widget.displayed_tags_text() == "tagger_a"

    def test_selection_falls_back_to_merged_when_source_missing(self, widget, mixed):
        """次の画像に選択中の出所が無ければ、統合表示へ戻す。"""
        widget.update_data(mixed, image_id=1)
        widget._source_combo.setCurrentIndex(widget._source_combo.findData(3))
        other = AnnotationData(tags=[self._tag("x", 1, "KOHYA_DATASET"), self._tag("y", 2, "MANUAL_EDIT")])

        widget.update_data(other, image_id=2)

        assert widget._source_combo.currentData() is None
        assert widget.displayed_tags_text() == "x, y"

    def test_combo_hidden_when_image_has_single_source(self, widget):
        """出所が 1 つしかない画像では切り替えコンボを出さず、表示は従来のまま。"""
        data = AnnotationData(tags=[self._tag("a", 1, "KOHYA_DATASET"), self._tag("b", 1, "KOHYA_DATASET")])

        widget.update_data(data, image_id=1)

        assert widget._source_combo.isHidden()
        assert widget.displayed_tags_text() == "a, b"

    def test_selection_resets_when_combo_gets_hidden(self, widget, mixed):
        """選択中の出所があっても、次の画像でコンボが隠れるなら統合表示へ戻し、全タグを出す (Codex P2)。"""
        widget.update_data(mixed, image_id=1)
        widget._source_combo.setCurrentIndex(widget._source_combo.findData(1))
        one_named_source = AnnotationData(
            tags=[self._tag("a", 1, "KOHYA_DATASET"), {"tag": "orphan", "tag_id": None, "model_id": None}]
        )

        widget.update_data(one_named_source, image_id=2)

        assert widget._source_combo.isHidden()
        assert widget._source_combo.currentData() is None
        assert widget.displayed_tags_text() == "a, orphan"

    def test_combo_hidden_when_tags_have_no_model_id(self, widget):
        """model_id を持たないタグ行 (従来データ) では切り替えコンボを出さず、全タグを表示する。"""
        data = AnnotationData(tags=[{"tag": "a", "tag_id": None}, {"tag": "b", "tag_id": None}])

        widget.update_data(data, image_id=1)

        assert widget._source_combo.isHidden()
        assert widget.displayed_tags_text() == "a, b"

    def test_current_data_keeps_every_tag_while_filtered(self, widget, mixed):
        """表示を絞っても保持するデータは全タグのまま (他の処理が出所に影響されない)。"""
        widget.update_data(mixed, image_id=1)

        widget._source_combo.setCurrentIndex(widget._source_combo.findData(1))

        assert [t["tag"] for t in widget.current_data.tags] == ["kohya_a", "stamp", "tagger_a"]

    def test_switching_source_keeps_tag_types_resolved_by_worker(self, widget, mixed):
        """出所を切り替えても、worker が解決済みのタグ type は消えない (Codex P2)。"""
        widget.update_data(mixed, image_id=1)
        widget.apply_tag_metadata({}, {}, {"kohya_a": "character", "stamp": "general"})

        widget._source_combo.setCurrentIndex(widget._source_combo.findData(1))
        assert widget._tag_panel._tag_types == {"kohya_a": "character", "stamp": "general"}

        widget._source_combo.setCurrentIndex(0)
        assert widget._tag_panel._tag_types == {"kohya_a": "character", "stamp": "general"}

    def test_new_image_still_replaces_tag_types(self, widget, mixed):
        """別画像へ切り替えたときは、従来どおりその画像の type 情報で置き換わる。"""
        widget.update_data(mixed, image_id=1)
        widget.apply_tag_metadata({}, {}, {"kohya_a": "character"})

        widget.update_data(
            AnnotationData(tags=mixed.tags, tag_types={"stamp": "general"}),
            image_id=2,
        )

        assert widget._tag_panel._tag_types == {"stamp": "general"}

    def test_switching_source_keeps_review_warnings_for_displayed_rows(self, widget):
        """出所を切り替えても Clef レビューの警告は、表示中の行に付け直される (Codex P2)。"""
        from lorairo.services.annotation_review_service import AnnotationReviewItem, AnnotationReviewResult

        data = AnnotationData(
            tags=[
                {"id": 7, "tag": "dog", "tag_id": 1, "model_id": 1, "model_name": "KOHYA_DATASET"},
                {"id": 8, "tag": "solo", "tag_id": 2, "model_id": 2, "model_name": "MANUAL_EDIT"},
            ]
        )
        widget.update_data(data, image_id=5)
        review = AnnotationReviewResult(
            5,
            "fingerprint",
            "clef-flash",
            (
                AnnotationReviewItem("tag_7", "tag", "dog", 0.125, "warning"),
                AnnotationReviewItem("tag_8", "tag", "solo", 0.875, "ok"),
            ),
            "completed",
        )
        widget.set_annotation_review_result(review)

        def warned() -> set[str]:
            return {chip.canonical for chip in widget._tag_chips if chip.review_warning}

        assert warned() == {"dog"}

        widget._source_combo.setCurrentIndex(widget._source_combo.findData(1))
        assert warned() == {"dog"}

        widget._source_combo.setCurrentIndex(widget._source_combo.findData(2))
        assert warned() == set()

        widget._source_combo.setCurrentIndex(0)
        assert warned() == {"dog"}

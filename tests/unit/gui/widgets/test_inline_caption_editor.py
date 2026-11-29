"""InlineCaptionEditor と詳細ペインのキャプション直接編集のテスト (Issue #1685)。"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from unittest.mock import MagicMock

import pytest

from lorairo.gui.widgets.inline_caption_editor import InlineCaptionEditor
from lorairo.gui.widgets.selected_image_details_widget import SelectedImageDetailsWidget

pytestmark = pytest.mark.gui


def _rows(text: str = "a girl", caption_id: int = 5) -> list[dict[str, Any]]:
    return [
        {
            "id": caption_id,
            "caption": text,
            "is_edited_manually": False,
            "rejected_at": None,
            "updated_at": datetime(2026, 1, 1, tzinfo=UTC),
        }
    ]


@pytest.fixture
def editor(qtbot) -> InlineCaptionEditor:
    w = InlineCaptionEditor()
    qtbot.addWidget(w)
    return w


class TestInlineCaptionEditor:
    def test_disabled_without_image(self, editor: InlineCaptionEditor) -> None:
        assert not editor._editor.isEnabled()
        assert not editor._save_btn.isEnabled()

    def test_shows_export_caption_and_saves_edit(self, qtbot, editor: InlineCaptionEditor) -> None:
        """エクスポート用キャプションを表示し、編集して保存すると (image_id, text) を emit する。"""
        editor.set_image(3, _rows("a girl"))
        assert editor.text() == "a girl"
        assert editor._status_label.text() == "保存済み"
        assert not editor._save_btn.isEnabled()

        editor.set_text("a girl smiling")
        assert editor._status_label.text() == "未保存"
        with qtbot.waitSignal(editor.save_requested, timeout=1000) as blocker:
            editor._save_btn.click()
        assert blocker.args == [3, "a girl smiling"]

    def test_new_caption_for_image_without_caption(self, qtbot, editor: InlineCaptionEditor) -> None:
        """キャプション未設定の画像でも入力して保存 (新規追加) できる。"""
        editor.set_image(4, [])
        assert editor._status_label.text() == "未設定"
        editor.set_text("new caption")
        with qtbot.waitSignal(editor.save_requested, timeout=1000) as blocker:
            editor._save_btn.click()
        assert blocker.args == [4, "new caption"]

    def test_empty_text_cannot_be_saved(self, editor: InlineCaptionEditor) -> None:
        editor.set_image(3, _rows("a"))
        editor.set_text("   ")
        assert not editor._save_btn.isEnabled()

    def test_draft_kept_on_same_image_reload_and_dropped_on_switch(
        self, editor: InlineCaptionEditor
    ) -> None:
        """同じ画像の再読込では未保存の入力を保持し、別画像へ切り替えたら破棄する。"""
        editor.set_image(3, _rows("a"))
        editor.set_text("draft")
        editor.set_image(3, _rows("a"))
        assert editor.text() == "draft"
        editor.set_image(9, _rows("other"))
        assert editor.text() == "other"

    def test_revert_restores_saved_text(self, editor: InlineCaptionEditor) -> None:
        editor.set_image(3, _rows("a"))
        editor.set_text("draft")
        editor._revert_btn.click()
        assert editor.text() == "a"
        assert not editor.is_dirty()


class TestDetailsWidgetInlineCaption:
    """SelectedImageDetailsWidget へ差し込んだ直接編集欄の保存経路。"""

    @pytest.fixture
    def details(self, qtbot) -> SelectedImageDetailsWidget:
        w = SelectedImageDetailsWidget()
        qtbot.addWidget(w)
        return w

    def test_not_enabled_by_default(self, details: SelectedImageDetailsWidget) -> None:
        """検索タブ等では従来どおり差し込まない (エクスポートタブだけが有効化する)。"""
        assert details.inline_caption_editor is None

    def test_enable_is_idempotent(self, details: SelectedImageDetailsWidget) -> None:
        first = details.enable_inline_caption_editor()
        assert details.enable_inline_caption_editor() is first

    def test_save_edits_existing_row_and_reloads(
        self, details: SelectedImageDetailsWidget, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """エクスポート用の行を edit_caption で書き換え、再読込する。"""
        editor = details.enable_inline_caption_editor()
        writer = MagicMock()
        writer.edit_caption.return_value = True
        details._image_db_write_service = writer
        details.current_image_id = 3
        editor.set_image(3, _rows("old", caption_id=8))
        reload_mock = MagicMock()
        monkeypatch.setattr(details, "_reload_current_image", reload_mock)

        editor.set_text("new text")
        editor._save_btn.click()

        writer.edit_caption.assert_called_once_with(3, 8, "new text", expected_text="old")
        reload_mock.assert_called_once()
        assert not editor.is_dirty()

    def test_save_creates_row_when_absent(
        self, details: SelectedImageDetailsWidget, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        editor = details.enable_inline_caption_editor()
        writer = MagicMock()
        writer.update_caption.return_value = True
        details._image_db_write_service = writer
        details.current_image_id = 4
        editor.set_image(4, [])
        monkeypatch.setattr(details, "_reload_current_image", MagicMock())

        editor.set_text("brand new")
        editor._save_btn.click()

        writer.update_caption.assert_called_once_with(4, "brand new")

    def test_save_failure_warns_and_keeps_draft(
        self, details: SelectedImageDetailsWidget, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """同時変更などで保存できないときは警告し、入力は残す。"""
        import lorairo.gui.widgets.selected_image_details_widget as module

        editor = details.enable_inline_caption_editor()
        writer = MagicMock()
        writer.edit_caption.return_value = False
        details._image_db_write_service = writer
        details.current_image_id = 3
        editor.set_image(3, _rows("old"))
        warn = MagicMock()
        monkeypatch.setattr(module, "show_warning", warn)

        editor.set_text("new")
        editor._save_btn.click()

        warn.assert_called_once()
        assert editor.text() == "new"
        assert editor.is_dirty()

    def test_clear_display_empties_editor(self, details: SelectedImageDetailsWidget) -> None:
        editor = details.enable_inline_caption_editor()
        editor.set_image(3, _rows("old"))
        details._clear_display()
        assert editor.image_id() is None
        assert editor.text() == ""

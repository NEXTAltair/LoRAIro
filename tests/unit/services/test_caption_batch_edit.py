"""キャプション直接編集・一括編集ロジックのテスト (Issue #1685)。"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from lorairo.services.caption_batch_edit import (
    apply_caption_batch_edit,
    compute_caption_edit,
    resolve_export_caption,
    save_caption,
)
from lorairo.services.dataset_export_service import DatasetExportService


class _FakeWriter:
    """ImageDBWriteService の代わりに呼び出しを記録する書き込み先。"""

    def __init__(self, *, edit_ok: bool = True, update_ok: bool = True) -> None:
        self.edits: list[tuple[int, int, str, str]] = []
        self.updates: list[tuple[int, str]] = []
        self._edit_ok = edit_ok
        self._update_ok = update_ok

    def save_manual_caption(self, image_id: int, caption: str) -> bool:
        self.updates.append((image_id, caption))
        return self._update_ok

    def edit_caption(self, image_id: int, caption_id: int, text: str, *, expected_text: str) -> bool:
        self.edits.append((image_id, caption_id, text, expected_text))
        return self._edit_ok


def _row(caption_id: int, text: str, *, manual: bool = False, updated: int = 1) -> dict[str, Any]:
    return {
        "id": caption_id,
        "caption": text,
        "is_edited_manually": manual,
        "rejected_at": None,
        "updated_at": datetime(2026, 1, updated, tzinfo=UTC),
    }


@pytest.mark.unit
class TestResolveExportCaption:
    def test_prefers_manual_then_newest(self) -> None:
        rows = [_row(1, "ai new", updated=5), _row(2, "manual old", manual=True, updated=1)]
        assert resolve_export_caption(rows)["id"] == 2

    def test_ignores_rejected_and_empty(self) -> None:
        rejected = _row(1, "gone")
        rejected["rejected_at"] = datetime(2026, 1, 1, tzinfo=UTC)
        assert resolve_export_caption([rejected, _row(2, "")]) is None

    def test_export_service_uses_same_rule(self) -> None:
        """エクスポート側の選択規則と直接編集の対象行が一致すること (SSoT の共有)。"""
        rows = [_row(1, "a", updated=2), _row(2, "b", updated=3)]
        assert DatasetExportService._resolve_export_caption(rows) is resolve_export_caption(rows)


@pytest.mark.unit
class TestComputeCaptionEdit:
    @pytest.mark.parametrize(
        ("current", "mode", "text", "find", "expected"),
        [
            ("a girl.", "prepend", "masterpiece.", "", "masterpiece. a girl."),
            ("", "prepend", "masterpiece.", "", "masterpiece."),
            ("a girl.", "append", "blue sky.", "", "a girl. blue sky."),
            ("", "append", "blue sky.", "", "blue sky."),
            ("a red dress", "replace", "blue", "red", "a blue dress"),
            ("a red dress", "replace", "", "red ", "a dress"),
            ("", "set_if_empty", "new caption", "", "new caption"),
            ("long_hair blue_eyes", "replace", " ", "_", "long hair blue eyes"),
        ],
    )
    def test_modes(self, current: str, mode: str, text: str, find: str, expected: str) -> None:
        assert compute_caption_edit(current, mode, text, find) == expected

    @pytest.mark.parametrize(
        ("current", "mode", "text", "find"),
        [
            ("already", "set_if_empty", "new", ""),
            ("no match", "replace", "x", "red"),
            ("", "replace", "x", "red"),
            ("a", "append", "  ", ""),
            ("red", "replace", "", "red"),
        ],
    )
    def test_no_change_returns_none(self, current: str, mode: str, text: str, find: str) -> None:
        assert compute_caption_edit(current, mode, text, find) is None

    def test_unknown_mode_raises(self) -> None:
        with pytest.raises(ValueError):
            compute_caption_edit("a", "bogus", "b")


@pytest.mark.unit
class TestSaveCaption:
    def test_edits_export_row_when_present(self) -> None:
        writer = _FakeWriter()
        assert save_caption(writer, 7, [_row(3, "old", manual=True)], " new ")
        assert writer.edits == [(7, 3, "new", "old")]
        assert writer.updates == []

    def test_creates_manual_row_when_absent(self) -> None:
        writer = _FakeWriter()
        assert save_caption(writer, 7, [], "brand new")
        assert writer.updates == [(7, "brand new")]
        assert writer.edits == []

    def test_empty_text_is_not_saved(self) -> None:
        writer = _FakeWriter()
        assert not save_caption(writer, 7, [], "   ")
        assert writer.updates == [] and writer.edits == []


@pytest.mark.unit
def test_apply_caption_batch_edit_counts_updated_skipped_failed() -> None:
    """未設定への設定: 未設定の画像だけ新規作成し、設定済みはスキップ、失敗は失敗に数える。"""
    writer = _FakeWriter(update_ok=True)
    captions = {1: [_row(10, "has caption")], 2: [], 3: []}
    result = apply_caption_batch_edit(writer, captions, [1, 2, 3], "set_if_empty", "default caption")
    assert result.updated == [2, 3]
    assert result.skipped == [1]
    assert result.failed == []
    assert writer.updates == [(2, "default caption"), (3, "default caption")]

    failing = _FakeWriter(edit_ok=False)
    result = apply_caption_batch_edit(failing, captions, [1], "append", "more")
    assert result.failed == [1]
    assert failing.edits == [(1, 10, "has caption more", "has caption")]

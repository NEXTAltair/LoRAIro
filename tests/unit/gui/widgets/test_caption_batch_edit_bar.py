"""CaptionBatchEditBar のテスト (Issue #1685)。"""

from __future__ import annotations

import pytest

from lorairo.gui.widgets.caption_batch_edit_bar import CaptionBatchEditBar

pytestmark = pytest.mark.gui


@pytest.fixture
def bar(qtbot) -> CaptionBatchEditBar:
    w = CaptionBatchEditBar()
    qtbot.addWidget(w)
    return w


def test_modes_and_default_scope(bar: CaptionBatchEditBar) -> None:
    """4 モード (先頭/末尾追記・置換・未設定への設定) を持ち、既定の適用先は選択中の画像。"""
    combo = bar._mode_combo
    assert [combo.itemData(i) for i in range(combo.count())] == [
        "prepend",
        "append",
        "replace",
        "set_if_empty",
    ]
    assert bar.scope() == "selected"


def test_find_field_only_for_replace(qtbot, bar: CaptionBatchEditBar) -> None:
    bar.show()
    qtbot.waitExposed(bar)
    assert not bar._find_edit.isVisible()
    bar.set_mode("replace")
    assert bar._find_edit.isVisible()


def test_apply_emits_mode_text_scope(qtbot, bar: CaptionBatchEditBar) -> None:
    bar.set_mode("append")
    bar.set_scope("filtered")
    bar.set_inputs("blue sky.")
    with qtbot.waitSignal(bar.apply_requested, timeout=1000) as blocker:
        bar._apply_btn.click()
    assert blocker.args == ["append", "blue sky.", "", "filtered"]


def test_replace_requires_find_and_allows_empty_replacement(qtbot, bar: CaptionBatchEditBar) -> None:
    bar.set_mode("replace")
    bar.set_inputs("anything", find="")
    with qtbot.assertNotEmitted(bar.apply_requested):
        bar._apply_btn.click()
    bar.set_inputs("", find="watermark")
    with qtbot.waitSignal(bar.apply_requested, timeout=1000) as blocker:
        bar._apply_btn.click()
    assert blocker.args == ["replace", "", "watermark", "selected"]


def test_empty_text_not_emitted_for_non_replace(qtbot, bar: CaptionBatchEditBar) -> None:
    bar.set_mode("set_if_empty")
    bar.set_inputs("  ")
    with qtbot.assertNotEmitted(bar.apply_requested):
        bar._apply_btn.click()


def test_scope_counts_keep_selection(bar: CaptionBatchEditBar) -> None:
    bar.set_scope("all")
    bar.set_scope_counts(10, 4, 2)
    assert bar._scope_combo.itemText(0) == "選択中の画像 (2 枚)"
    assert bar.scope() == "all"

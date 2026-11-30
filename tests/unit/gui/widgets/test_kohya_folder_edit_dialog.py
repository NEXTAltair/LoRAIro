"""`KohyaFolderEditDialog` の GUI テスト (Issue #1699)。"""

from __future__ import annotations

import pytest
from pytestqt.qtbot import QtBot

from lorairo.database.repository.dataset import FolderSnapshot
from lorairo.gui.widgets.kohya_folder_edit_dialog import KohyaFolderEditDialog
from lorairo.gui.workers.kohya_version_workers import FolderSettingsChange

pytestmark = [pytest.mark.unit, pytest.mark.gui]


def _folder(folder_id: int, dir_name: str, repeats: int, trigger: str | None) -> FolderSnapshot:
    return FolderSnapshot(
        id=folder_id,
        dir_name=dir_name,
        name=dir_name.split("_", 1)[1],
        num_repeats=repeats,
        trigger_word=trigger,
        position=folder_id,
        images=[],
    )


def test_shows_current_values_and_returns_only_changed_folders(qtbot: QtBot) -> None:
    dialog = KohyaFolderEditDialog(
        [_folder(1, "10_a", 10, "trig_a"), _folder(2, "5_b", 5, None), _folder(3, "2_c", 2, "c")]
    )
    qtbot.addWidget(dialog)
    assert dialog.table.rowCount() == 3
    assert dialog.table.item(0, 0).text() == "10_a"
    assert dialog.changes() == []

    dialog.set_values(0, 3, "trig_a")
    dialog.set_values(1, 5, "  trig_b ")
    # 空白だけのトリガーワードは未設定として扱う
    dialog.set_values(2, 2, "   ")

    assert dialog.changes() == [
        FolderSettingsChange(1, 3, "trig_a"),
        FolderSettingsChange(2, 5, "trig_b"),
        FolderSettingsChange(3, 2, None),
    ]


def test_repeats_cannot_go_below_one(qtbot: QtBot) -> None:
    dialog = KohyaFolderEditDialog([_folder(1, "10_a", 10, None)])
    qtbot.addWidget(dialog)
    dialog.set_values(0, 0, "")
    assert dialog.changes() == [FolderSettingsChange(1, 1, None)]

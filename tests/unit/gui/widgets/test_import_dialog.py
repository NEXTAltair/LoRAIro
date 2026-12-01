"""ImportDialog (取り込みダイアログの枠) のユニットテスト (#1680)。"""

import threading
from pathlib import Path

from PySide6.QtWidgets import QDialogButtonBox, QFileDialog, QLabel

from lorairo.gui.widgets.import_dialog import MODE_KOHYA, MODE_PAIR, ImportDialog
from lorairo.gui.widgets.import_requests import KohyaImportRequest, PairImportRequest
from lorairo.services.dataset_import_service import FolderScanSummary
from lorairo.services.folder_common_tags import ImageSubfolder


def _summary(images: int, without_text: int, candidate: str | None) -> FolderScanSummary:
    return FolderScanSummary(
        image_count=images,
        images_without_text=without_text,
        trigger_candidate=candidate,
        trigger_match_rate=1.0 if candidate else 0.0,
    )


ENTRIES = [
    ("10_mychar", 10, _summary(84, 0, "mychar")),
    ("5_mychar_alt", 5, _summary(36, 2, "mychar alt")),
]


def _dialog(qtbot, **kwargs):
    kwargs.setdefault("subfolder_scanner", lambda directory: [])
    kwargs.setdefault("folder_scanner", lambda directory: ENTRIES)
    dialog = ImportDialog(**kwargs)
    qtbot.addWidget(dialog)
    dialog.show()
    return dialog


def _ok(dialog):
    return dialog.button_box.button(QDialogButtonBox.StandardButton.Ok)


def test_opens_on_pair_page_and_hides_kohya_fields(qtbot):
    dialog = _dialog(qtbot)
    assert dialog.windowTitle() == "取り込み"
    assert dialog.mode_control.value() == MODE_PAIR
    assert dialog.pair_page.all_tags_edit.isVisibleTo(dialog)
    assert not dialog.kohya_page.dataset_name_edit.isVisibleTo(dialog)
    assert _ok(dialog).text() == "取り込む"
    dialog.reject()


def test_switching_mode_swaps_visible_fields(qtbot):
    dialog = _dialog(qtbot)
    dialog.mode_control.set_value(MODE_KOHYA)
    assert dialog.kohya_page.dataset_name_edit.isVisibleTo(dialog)
    assert not dialog.pair_page.all_tags_edit.isVisibleTo(dialog)
    dialog.reject()


def test_clicking_mode_button_swaps_visible_fields(qtbot):
    dialog = _dialog(qtbot)
    dialog.mode_control._buttons[MODE_KOHYA].click()
    assert dialog.mode_control.value() == MODE_KOHYA
    assert dialog.kohya_page.dataset_name_edit.isVisibleTo(dialog)
    dialog.reject()


def test_ok_is_disabled_without_directory(qtbot):
    dialog = _dialog(qtbot)
    assert _ok(dialog).isEnabled() is False
    assert dialog.request() is None
    dialog.reject()


def test_pair_request_is_available_before_scan_finishes(qtbot, tmp_path):
    dialog = _dialog(qtbot)
    dialog.pair_page.all_tags_edit.setText("mychar")
    dialog.directory_edit.setText(str(tmp_path))
    assert _ok(dialog).isEnabled() is True
    assert dialog.request() == PairImportRequest(directory=tmp_path, all_image_tags=("mychar",))
    dialog.reject()


def test_kohya_ok_waits_for_scan(qtbot, tmp_path):
    dialog = _dialog(qtbot)
    dialog.mode_control.set_value(MODE_KOHYA)
    dialog.directory_edit.setText(str(tmp_path / "mychar"))
    dialog.directory_edit.editingFinished.emit()
    qtbot.waitUntil(_ok(dialog).isEnabled, timeout=5000)
    assert isinstance(dialog.request(), KohyaImportRequest)
    dialog.reject()


def test_kohya_ok_is_disabled_after_directory_text_changes(qtbot, tmp_path):
    """走査が終わった後でフォルダ欄を書き換えたら、学習データセット側は確定できない。"""
    dialog = _dialog(qtbot)
    dialog.mode_control.set_value(MODE_KOHYA)
    dialog.directory_edit.setText(str(tmp_path / "mychar"))
    dialog.directory_edit.editingFinished.emit()
    qtbot.waitUntil(_ok(dialog).isEnabled, timeout=5000)
    dialog.directory_edit.setText(str(tmp_path / "other"))
    assert _ok(dialog).isEnabled() is False
    dialog.reject()


def test_values_survive_mode_round_trip(qtbot, tmp_path):
    dialog = _dialog(qtbot)
    dialog.pair_page.all_tags_edit.setText("mychar")
    dialog.mode_control.set_value(MODE_KOHYA)
    dialog.directory_edit.setText(str(tmp_path / "mychar"))
    dialog.directory_edit.editingFinished.emit()
    qtbot.waitUntil(lambda: dialog.kohya_page.folder_table.rowCount() == 2, timeout=5000)
    dialog.kohya_page.adopt_trigger(0)
    dialog.mode_control.set_value(MODE_PAIR)
    dialog.mode_control.set_value(MODE_KOHYA)
    assert dialog.pair_page.all_tags_edit.text() == "mychar"
    assert dialog.kohya_page.unset_trigger_count() == 1
    dialog.reject()


def test_switching_to_pair_scans_subfolders_for_current_directory(qtbot, tmp_path):
    dialog = _dialog(qtbot, subfolder_scanner=lambda directory: [ImageSubfolder(Path("sub"), 3)])
    dialog.mode_control.set_value(MODE_KOHYA)
    dialog.directory_edit.setText(str(tmp_path))
    dialog.directory_edit.editingFinished.emit()
    dialog.mode_control.set_value(MODE_PAIR)
    qtbot.waitUntil(lambda: dialog.pair_page.folder_table.rowCount() == 1, timeout=5000)
    dialog.reject()


def test_browse_sets_directory_and_scans(qtbot, tmp_path, monkeypatch):
    dialog = _dialog(qtbot, subfolder_scanner=lambda directory: [ImageSubfolder(Path("sub"), 3)])
    monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *a, **k: str(tmp_path))
    dialog.browse_button.click()
    assert dialog.directory_edit.text() == str(tmp_path)
    qtbot.waitUntil(lambda: dialog.pair_page.folder_table.rowCount() == 1, timeout=5000)
    assert dialog.browse_button.toolTip() != ""
    dialog.reject()


def test_summary_label_shows_current_page_summary(qtbot, tmp_path):
    dialog = _dialog(qtbot)
    dialog.mode_control.set_value(MODE_KOHYA)
    dialog.directory_edit.setText(str(tmp_path / "mychar"))
    dialog.directory_edit.editingFinished.emit()
    qtbot.waitUntil(lambda: "2 / 2" in dialog.summary_label.text(), timeout=5000)
    dialog.reject()


def test_closing_during_scan_leaves_no_running_scan(qtbot, tmp_path):
    gate = threading.Event()

    def slow_scanner(directory):
        gate.wait(5)
        return []

    dialog = _dialog(qtbot, subfolder_scanner=slow_scanner)
    dialog.directory_edit.setText(str(tmp_path))
    dialog.directory_edit.editingFinished.emit()
    assert dialog.pair_page.is_scanning() is True
    gate.set()
    dialog.reject()
    assert dialog.pair_page.is_scanning() is False
    assert dialog.kohya_page.is_scanning() is False


def test_pair_page_uses_all_images_tag_wording_not_trigger_word(qtbot):
    """経路 A: ペア取り込みの共通タグは「全画像に付けるタグ」で、トリガーワードとは呼ばない (ADR 0115)。"""
    dialog = _dialog(qtbot)
    texts = [label.text() for label in dialog.pair_page.findChildren(QLabel)]
    assert "全画像に付けるタグ" in texts
    assert all("トリガー" not in text for text in texts)
    assert "キャラ名" in dialog.pair_page.all_tags_edit.placeholderText()
    dialog.reject()

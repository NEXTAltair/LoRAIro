"""KohyaImportPage (取り込みダイアログの「学習に使ったデータセット」ページ) のユニットテスト (#1680)。"""

import threading
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QFileDialog

from lorairo.gui.widgets.ds_no_scroll_combo_box import DsNoScrollComboBox
from lorairo.gui.widgets.import_kohya_page import TRIGGER_COLUMN, KohyaImportPage
from lorairo.services.dataset_import_service import FolderOverride, FolderScanSummary


def _summary(images: int, without_text: int, candidate: str | None) -> FolderScanSummary:
    """FolderScanSummary を、このテストに要る 3 値だけ変えて作る。"""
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


def _page(qtbot, entries=ENTRIES, versions=None, scanner=None):
    page = KohyaImportPage(
        parent_versions_by_dataset=versions, folder_scanner=scanner or (lambda directory: entries)
    )
    qtbot.addWidget(page)
    page.show()
    return page


def _scanned(qtbot, page, directory, rows=len(ENTRIES)):
    page.set_directory(directory)
    qtbot.waitUntil(lambda: not page.is_scanning() and page.folder_table.rowCount() == rows, timeout=5000)


def test_not_ready_while_scanning_or_without_name(qtbot, tmp_path):
    page = _page(qtbot)
    assert page.is_ready() is False
    _scanned(qtbot, page, tmp_path / "mychar")
    assert page.dataset_name_edit.text() == "mychar"
    assert page.is_ready() is True
    page.dataset_name_edit.setText("")
    assert page.is_ready() is False
    page.shutdown()


def test_candidates_are_not_adopted_until_pressed(qtbot, tmp_path):
    page = _page(qtbot)
    _scanned(qtbot, page, tmp_path / "mychar")
    assert page.unset_trigger_count() == 2
    assert page.unset_trigger_label.isVisibleTo(page)
    assert page.unset_trigger_label.text() == "フォルダのトリガーワード未設定: 2 フォルダ"
    # #1699: 取り込み後に直す導線を示す
    assert "フォルダを編集" in page.unset_trigger_label.toolTip()
    page.adopt_trigger(0)
    assert page.unset_trigger_count() == 1
    assert page.unset_trigger_label.text() == "フォルダのトリガーワード未設定: 1 フォルダ"
    page.shutdown()


def test_unset_label_hides_when_all_set(qtbot, tmp_path):
    page = _page(qtbot)
    _scanned(qtbot, page, tmp_path / "mychar")
    page.adopt_trigger(0)
    page.adopt_trigger(1)
    assert not page.unset_trigger_label.isVisibleTo(page)
    page.shutdown()


def test_excluded_folders_do_not_count_as_unset(qtbot, tmp_path):
    page = _page(qtbot)
    _scanned(qtbot, page, tmp_path / "mychar")
    page.folder_table.item(1, 0).setCheckState(Qt.CheckState.Unchecked)
    assert page.unset_trigger_count() == 1
    page.shutdown()


def test_request_carries_overrides_and_parent_version(qtbot, tmp_path):
    page = _page(qtbot, versions={"mychar": [(7, "v01")]})
    _scanned(qtbot, page, tmp_path / "mychar")
    page.adopt_trigger(0)
    page.parent_version_combo.setCurrentIndex(page.parent_version_combo.findData(7))
    request = page.build_request(tmp_path / "mychar")
    assert request.dataset_name == "mychar"
    assert request.parent_version_id == 7
    assert [o.trigger_word for o in request.folder_overrides] == ["mychar", None]
    page.shutdown()


def test_overrides_are_none_when_table_is_for_another_directory(qtbot, tmp_path):
    page = _page(qtbot)
    _scanned(qtbot, page, tmp_path / "mychar")
    assert page.build_request(tmp_path / "elsewhere").folder_overrides is None
    page.shutdown()


def test_adding_config_json_lists_it(qtbot, tmp_path):
    page = _page(qtbot)
    config = tmp_path / "train.json"
    config.write_text("{}", encoding="utf-8")
    page.add_config_file(config)
    page.add_config_file(config)  # 重複は無視
    assert page.build_request(tmp_path).config_files == (config,)
    page.shutdown()


def test_remove_selected_config_and_browse_adds_json(qtbot, tmp_path, monkeypatch):
    page = _page(qtbot)
    monkeypatch.setattr(QFileDialog, "getOpenFileNames", lambda *a, **k: (["/cfg/c.json"], ""))
    page.add_config_button.click()
    assert page.build_request(tmp_path).config_files == (Path("/cfg/c.json"),)
    assert not page.remove_config_button.isEnabled()
    page.config_list.item(0).setSelected(True)
    assert page.remove_config_button.isEnabled()
    page.remove_config_button.click()
    assert page.build_request(tmp_path).config_files == ()
    page.shutdown()


def test_buttons_have_tooltips(qtbot):
    page = _page(qtbot)
    assert page.add_config_button.toolTip() != ""
    assert page.remove_config_button.toolTip() != ""
    page.shutdown()


def test_parent_version_combo_does_not_take_wheel(qtbot):
    page = _page(qtbot)
    assert isinstance(page.parent_version_combo, DsNoScrollComboBox)
    page.shutdown()


def test_parent_versions_follow_dataset_name(qtbot, tmp_path):
    """親の版の候補はデータセット名で切り替わり、既定は「なし」。"""
    page = _page(
        qtbot,
        versions={"mychar": [(11, "v01"), (12, "v02")], "other_ds": [(21, "v10")]},
    )
    _scanned(qtbot, page, tmp_path / "mychar")
    combo = page.parent_version_combo
    assert [combo.itemText(i) for i in range(combo.count())] == [
        "なし (親の版を指定しない)",
        "v01 (#11)",
        "v02 (#12)",
    ]
    assert page.selected_parent_version_id() is None
    combo.setCurrentIndex(combo.findData(12))
    assert page.build_request(tmp_path / "mychar").parent_version_id == 12

    page.dataset_name_edit.setText("other_ds")
    assert [combo.itemText(i) for i in range(combo.count())] == ["なし (親の版を指定しない)", "v10 (#21)"]
    assert page.selected_parent_version_id() is None
    page.dataset_name_edit.setText("brand_new")
    assert combo.count() == 1
    page.shutdown()


def test_manual_dataset_name_is_not_overwritten_by_directory(qtbot, tmp_path):
    page = _page(qtbot)
    page.note_directory(tmp_path / "a")
    assert page.dataset_name_edit.text() == "a"
    page.dataset_name_edit.setText("custom")
    page.note_directory(tmp_path / "b")
    assert page.dataset_name_edit.text() == "custom"
    page.shutdown()


def test_adopt_button_and_edits_are_collected(qtbot, tmp_path):
    entries = [("10_a", 10, _summary(3, 1, "trig_a")), ("5_b", 5, _summary(1, 1, None))]
    page = _page(qtbot, entries=entries)
    _scanned(qtbot, page, tmp_path, rows=2)
    table = page.folder_table
    row_a = page.folder_row("10_a")
    row_b = page.folder_row("5_b")
    table.cellWidget(row_a, 7).click()  # 採用
    table.cellWidget(row_a, 2).setValue(3)
    table.item(row_b, 0).setCheckState(Qt.CheckState.Unchecked)
    # 候補の無いフォルダの採用ボタンは押せない
    assert not table.cellWidget(row_b, 7).isEnabled()
    assert table.item(row_a, 5).text() == "trig_a"
    assert page.build_request(tmp_path).folder_overrides == (
        FolderOverride("10_a", include=True, num_repeats=3, trigger_word="trig_a"),
        FolderOverride("5_b", include=False, num_repeats=5, trigger_word=None),
    )
    page.shutdown()


def test_not_ready_when_no_folder_is_included(qtbot, tmp_path):
    page = _page(qtbot)
    _scanned(qtbot, page, tmp_path / "mychar")
    for row in range(page.folder_table.rowCount()):
        page.folder_table.item(row, 0).setCheckState(Qt.CheckState.Unchecked)
    assert page.is_ready() is False
    assert "0 / 2" in page.summary_text()
    page.shutdown()


def test_not_ready_when_directory_has_no_kohya_folder(qtbot, tmp_path):
    page = _page(qtbot, entries=[])
    _scanned(qtbot, page, tmp_path, rows=0)
    assert page.is_ready() is False
    assert "フォルダがありません" in page.summary_text()
    page.shutdown()


def test_rescan_same_directory_keeps_edits(qtbot, tmp_path):
    page = _page(qtbot)
    _scanned(qtbot, page, tmp_path / "mychar")
    page.folder_table.item(1, 5).setText("kept")
    page.set_directory(tmp_path / "mychar")
    assert not page.is_scanning()
    assert page.folder_table.item(1, 5).text() == "kept"
    page.shutdown()


def test_real_scan_reads_kohya_folders(qtbot, tmp_path):
    """既定の走査は <数字>_<名前> フォルダだけを並べ、候補は表示だけにする。"""
    from PIL import Image as PILImage

    for relative in ("10_a/1.png", "10_a/2.png", "10_a/3.png", "5_b/1.png", "img_extra/x.png"):
        path = tmp_path / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        PILImage.new("RGB", (8, 8)).save(path)
    (tmp_path / "10_a" / "1.txt").write_text("trig_a, smile", encoding="utf-8")
    (tmp_path / "10_a" / "2.txt").write_text("trig_a, red hair", encoding="utf-8")

    page = KohyaImportPage()
    qtbot.addWidget(page)
    _scanned(qtbot, page, tmp_path, rows=2)
    row = page.folder_row("10_a")
    assert page.folder_table.item(row, 3).text() == "3"
    assert page.folder_table.item(row, 4).text() == "1"
    assert page.folder_table.item(row, 6).text() == "trig_a (67%)"
    assert page.folder_table.item(row, 5).text() == ""
    assert "学習テキストの無い画像 2 枚" in page.summary_text()
    page.shutdown()


def test_not_ready_while_scanning(qtbot, tmp_path):
    gate = threading.Event()

    def slow_scanner(directory):
        gate.wait(5)
        return ENTRIES

    page = _page(qtbot, scanner=slow_scanner)
    page.set_directory(tmp_path / "mychar")
    assert page.is_scanning()
    assert page.is_ready() is False
    assert "スキャン中" in page.summary_text()
    gate.set()
    qtbot.waitUntil(lambda: not page.is_scanning(), timeout=5000)
    assert page.is_ready() is True
    page.shutdown()


def test_stale_scan_result_is_discarded_when_directory_changes(qtbot, tmp_path):
    root_a = tmp_path / "root_a"
    root_b = tmp_path / "root_b"
    gate_a = threading.Event()

    def scanner(directory):
        if directory == root_a:
            gate_a.wait(5)
            return [("10_only_a", 10, _summary(2, 0, "a"))]
        return [("7_only_b", 7, _summary(4, 0, "b"))]

    page = _page(qtbot, scanner=scanner)
    page.set_directory(root_a)
    page.set_directory(root_b)
    qtbot.waitUntil(lambda: not page.is_scanning(), timeout=5000)
    gate_a.set()
    page.shutdown()
    assert page.folder_row("7_only_b") == 0
    assert page.folder_row("10_only_a") is None
    assert page.build_request(root_b).folder_overrides == (
        FolderOverride("7_only_b", include=True, num_repeats=7, trigger_word=None),
    )


def test_folder_table_header_says_folder_trigger_word(qtbot, tmp_path):
    """経路 B: フォルダ単位の値は「フォルダのトリガーワード」と明記する (ADR 0115)。"""
    page = _page(qtbot)
    _scanned(qtbot, page, tmp_path / "mychar")
    header_item = page.folder_table.horizontalHeaderItem(TRIGGER_COLUMN)
    assert header_item is not None
    assert header_item.text() == "フォルダのトリガーワード"

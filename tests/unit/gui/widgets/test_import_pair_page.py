"""PairImportPage (取り込みダイアログの「画像とテキスト」ページ) のユニットテスト (#1680)。"""

import threading
from pathlib import Path

from lorairo.gui.widgets.import_pair_page import PairImportPage
from lorairo.gui.widgets.import_requests import PairImportRequest
from lorairo.services.folder_common_tags import ImageSubfolder

SUBFOLDERS = [ImageSubfolder(Path("outdoor"), 52), ImageSubfolder(Path("school"), 32)]


def _page(qtbot, subfolders=None, scanner=None):
    page = PairImportPage(subfolder_scanner=scanner or (lambda directory: subfolders))
    qtbot.addWidget(page)
    page.show()
    return page


def _make_tree(root: Path) -> None:
    from PIL import Image as PILImage

    for relative in ("root.png", "chara_a/1.png", "chara_a/2.jpg", "style/b/3.webp", "style/notes.txt"):
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.suffix == ".txt":
            path.write_text("x")
        else:
            PILImage.new("RGB", (8, 8)).save(path)


def test_all_tags_field_is_visible_without_subfolders(qtbot, tmp_path):
    page = _page(qtbot, [])
    page.set_directory(tmp_path)
    qtbot.waitUntil(lambda: not page.is_scanning(), timeout=5000)
    assert page.all_tags_edit.isVisibleTo(page)
    assert not page.folder_section.isVisibleTo(page)
    page.shutdown()


def test_subfolder_table_lists_scanned_folders(qtbot, tmp_path):
    page = _page(qtbot, SUBFOLDERS)
    page.set_directory(tmp_path)
    qtbot.waitUntil(lambda: page.folder_table.rowCount() == 2, timeout=5000)
    assert page.folder_section.isVisibleTo(page)
    assert page.folder_table.item(0, 0).text() == "outdoor"
    headers = [page.folder_table.horizontalHeaderItem(c).text() for c in range(3)]
    assert headers == ["サブフォルダ", "画像数", "追加するタグ"]
    page.shutdown()


def test_request_carries_all_tags_and_filled_folder_tags(qtbot, tmp_path):
    page = _page(qtbot, SUBFOLDERS)
    page.set_directory(tmp_path)
    qtbot.waitUntil(lambda: page.folder_table.rowCount() == 2, timeout=5000)
    page.all_tags_edit.setText("mychar, 1girl")
    page.folder_table.item(0, 2).setText("outdoors")
    request = page.build_request(tmp_path)
    assert request == PairImportRequest(
        directory=tmp_path,
        all_image_tags=("mychar", "1girl"),
        folder_tags={Path("outdoor"): ("outdoors",)},
    )
    page.shutdown()


def test_separator_only_all_tags_become_empty(qtbot, tmp_path):
    page = _page(qtbot, [])
    page.all_tags_edit.setText(" , ,, ")
    assert page.build_request(tmp_path).all_image_tags == ()
    page.shutdown()


def test_folder_tags_are_dropped_when_table_is_for_another_directory(qtbot, tmp_path):
    page = _page(qtbot, SUBFOLDERS)
    page.set_directory(tmp_path)
    qtbot.waitUntil(lambda: page.folder_table.rowCount() == 2, timeout=5000)
    page.all_tags_edit.setText("mychar")
    page.folder_table.item(0, 2).setText("outdoors")
    request = page.build_request(tmp_path / "elsewhere")
    assert request.all_image_tags == ("mychar",)
    assert request.folder_tags == {}
    page.shutdown()


def test_folder_tags_are_dropped_while_scan_is_running(qtbot, tmp_path):
    """走査が終わる前に確定したら、全画像タグだけが渡る。"""
    gate = threading.Event()

    def slow_scanner(directory):
        gate.wait(5)
        return SUBFOLDERS

    page = _page(qtbot, scanner=slow_scanner)
    page.all_tags_edit.setText("mychar")
    page.set_directory(tmp_path)
    assert page.is_scanning()
    assert page.summary_text() == "フォルダをスキャン中..."
    request = page.build_request(tmp_path)
    assert request == PairImportRequest(directory=tmp_path, all_image_tags=("mychar",))
    gate.set()
    page.shutdown()


def test_real_scan_lists_folders_with_direct_images(qtbot, tmp_path):
    """既定の走査は画像を直接含むサブフォルダだけを並べる (直下・画像の無いフォルダは除く)。"""
    _make_tree(tmp_path)
    page = PairImportPage()
    qtbot.addWidget(page)
    page.set_directory(tmp_path)
    qtbot.waitUntil(lambda: not page.is_scanning(), timeout=5000)
    rows = [
        (page.folder_table.item(r, 0).text(), page.folder_table.item(r, 1).text())
        for r in range(page.folder_table.rowCount())
    ]
    assert rows == [("chara_a", "2"), ("style/b", "1")]
    assert page.summary_text() == "取り込みます。"
    page.shutdown()


def test_folder_tags_are_parsed_verbatim(qtbot, tmp_path):
    page = _page(qtbot, SUBFOLDERS)
    page.set_directory(tmp_path)
    qtbot.waitUntil(lambda: page.folder_table.rowCount() == 2, timeout=5000)
    page.folder_table.item(0, 2).setText(" Chara A , blue_sky,, Chara A ")
    # 空欄のフォルダは含めない。表記は書き換えず、重複だけ除く
    assert page.build_request(tmp_path).folder_tags == {Path("outdoor"): ("Chara A", "blue_sky")}
    page.shutdown()


def test_same_directory_keeps_entered_tags(qtbot, tmp_path):
    page = _page(qtbot, SUBFOLDERS)
    page.set_directory(tmp_path)
    qtbot.waitUntil(lambda: page.folder_table.rowCount() == 2, timeout=5000)
    page.folder_table.item(1, 2).setText("kept")
    page.set_directory(tmp_path)
    assert not page.is_scanning()
    assert page.build_request(tmp_path).folder_tags == {Path("school"): ("kept",)}
    page.shutdown()


def test_nonexistent_directory_has_no_subfolder_rows(qtbot):
    page = PairImportPage()
    qtbot.addWidget(page)
    missing = Path("/nonexistent/path/for/test")
    page.set_directory(missing)
    qtbot.waitUntil(lambda: not page.is_scanning(), timeout=5000)
    assert page.folder_table.rowCount() == 0
    assert page.build_request(missing).folder_tags == {}
    page.shutdown()


def test_scan_failure_is_shown(qtbot, tmp_path):
    def failing_scanner(directory):
        raise PermissionError("denied")

    page = _page(qtbot, scanner=failing_scanner)
    page.set_directory(tmp_path)
    qtbot.waitUntil(lambda: not page.is_scanning(), timeout=5000)
    assert "PermissionError" in page.summary_text()
    assert page.scan_error_label.isVisibleTo(page)
    page.shutdown()
